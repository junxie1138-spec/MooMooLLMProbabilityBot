"""Execution: write-ahead intent ledger, order lifecycle, TTL revalidation,
startup recovery (PRD §10/§6.4, plan S11).

The broker is the authoritative fill ledger; the intent ledger records
attempts only. "Unknown is a state, not a retry": an undetermined order
blocks that ticker's entries until reconciled, never blindly resubmitted.
Gate 2 fails (docs/gate-findings.md: duplicates not rejected) ⇒ intent-ledger
reconciliation with operator confirmation for ambiguous matches is MANDATORY.
Only `approved` decisions may create orders; risk/flatten exits are authored
deterministically and bypass the agent path (§9.4).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from .broker.session import BrokerSession
from .broker.types import BrokerError, NotConnectedError, OrderRequest, OrderStatus
from .calendar import MarketCalendar
from .clock import now_utc, to_utc_iso
from .competition import CompetitionGuard
from .config import ConfigSnapshot
from .portfolio import PortfolioState
from .store.decision_log import append_transition, create_decision, current_state
from .store.schemas import OrderIntent, derive_client_order_id, derive_leg_client_order_id
from .store.store import EvidenceStore, Record
from .validation import ProposalValidator

log = logging.getLogger(__name__)

PRIORITY_RANK = {"flatten": 0, "kill": 0, "risk": 1, "entry": 2}
TERMINAL_ORDER_STATES = frozenset({"filled", "cancelled", "rejected", "expired"})


class OrderGate:
    """§6.4 global order gate: flatten/kill preempt everything, risk-reducing
    actions preempt entries; FIFO within a priority class."""

    def __init__(self) -> None:
        self._pending: list[tuple[int, int, dict]] = []
        self._seq = 0

    def enqueue(self, item: dict, priority: str) -> None:
        self._seq += 1
        self._pending.append((PRIORITY_RANK[priority], self._seq, item))
        self._pending.sort(key=lambda entry: (entry[0], entry[1]))

    def next(self) -> dict | None:
        return self._pending.pop(0)[2] if self._pending else None

    def cancel_entries(self) -> list[dict]:
        """flatten/kill drop pending entries; risk exits survive."""
        dropped = [e[2] for e in self._pending if e[0] >= PRIORITY_RANK["entry"]]
        self._pending = [e for e in self._pending if e[0] < PRIORITY_RANK["entry"]]
        return dropped


class ExecutionEngine:
    def __init__(self, store: EvidenceStore, session: BrokerSession,
                 portfolio: PortfolioState, validator: ProposalValidator,
                 calendar: MarketCalendar, config: ConfigSnapshot, *,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None,
                 operator_confirm: Callable[[dict, list[OrderStatus]], str | None] | None = None):
        self._store = store
        self._session = session
        self._portfolio = portfolio
        self._validator = validator
        self._calendar = calendar
        self._config = config
        self._now = now
        self._alert = alert
        self._operator_confirm = operator_confirm
        self._competition = CompetitionGuard(store, calendar, config, now=now)
        self._ttl = config.get("execution.decision_ttl_seconds", 1800)
        self._grace = config.get("execution.overnight_ttl_grace_seconds", 300)
        self._adverse = config.get("execution.max_adverse_move_pct", 0.015)
        self._order_timeout = config.get("execution.order_timeout_seconds", 300)
        self._partial_policy = config.get("execution.partial_fill_policy", "cancel_remainder")
        self._partial_grace = config.get("execution.partial_fill_grace_seconds", 60)
        self._extended = config.get("market.allow_extended_hours", False)
        self._gate = OrderGate()
        self._ready = False
        self._blocked_tickers: set[str] = set()
        self._moo_queue: list[dict] = []
        self._pending_exits: list[dict] = []  # exits awaiting fresh data (§9.4), retried by drain
        self.on_activity: Callable[[], None] | None = None  # S14 liveness heartbeat hook
        # broker state we cannot resolve: reported as a fact, routed as a
        # safety-critical trigger by the host (never inferred from alert text)
        self.on_reconciliation_anomaly: Callable[[str, str], None] | None = None
        self.control_state = None  # S14 operator control: pause/kill block entries, never exits

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def blocked_tickers(self) -> set[str]:
        return set(self._blocked_tickers)

    # -- submission path -----------------------------------------------------------

    def queue_decision(self, decision_id: str, *, priority: str = "entry",
                       side: str | None = None, quantity: float | None = None) -> None:
        self._gate.enqueue({"decision_id": decision_id, "priority": priority,
                            "side": side, "quantity": quantity}, priority)

    def author_exit(self, ticker: str, quantity: float, *, priority: str,
                    reason: str, producer: str = "risk_engine",
                    side: str = "sell") -> str:
        """Deterministic exit (§9.4/§13): authored without agents, fast-tracked
        to approved — the only state from which an order may be created.
        `side` is buy only when covering a short position."""
        did = create_decision(self._store, producer=producer,
                              trigger={"kind": priority, "reason": reason},
                              config_snapshot=self._config.as_dict(),
                              evidence_ids=[], ticker=ticker, recorded_at=self._now())
        for state in ("validated", "risk_checked", "approved"):
            self._transition(did,state, actor=producer,
                              reason=f"deterministic exit: {reason}")
        self.queue_decision(did, priority=priority, side=side, quantity=quantity)
        return did

    def drain(self) -> list[str]:
        """Process the gate in priority order. Locked until recovery completes."""
        if not self._ready:
            log.warning("execution not ready: reconciliation pending — gate locked")
            return []
        if self._pending_exits and self._portfolio.is_fresh():
            # §9.4: exits held for fresh data re-enter the gate once data returns
            for item in self._pending_exits:
                self._gate.enqueue(item, item["priority"])
            self._pending_exits = []
        outcomes = []
        while (item := self._gate.next()) is not None:
            outcomes.append(self._submit(item))
        if outcomes and self.on_activity is not None:
            self.on_activity()
        return outcomes

    def cancel_pending_entries(self) -> list[str]:
        """flatten/kill drop pending entry orders from the gate (S14); exits survive.
        Each dropped entry decision is abandoned explicitly, never left approved."""
        dropped = self._gate.cancel_entries()
        for item in dropped:
            did = item["decision_id"]
            if current_state(self._store, did) == "approved":
                self._transition(did, "abandoned", actor="operator",
                                 reason="operator preemption dropped pending entry")
                if self._alert:
                    self._alert(f"Pending buy dropped by operator stop — decision "
                                f"{did[:8]} cancelled.")
        return [item["decision_id"] for item in dropped]

    def cancel_open_orders(self, reason: str, *, entries_only: bool = False) -> int:
        """Operator cancel variant (S14): cancel live broker orders.
        entries_only keeps risk/flatten/kill exits (§9.4). Counts only cancels
        the broker actually accepted; failures alert and stay live."""
        cancelled, failed = 0, []
        for rec in self._store.query(type="order", limit=10000):
            state = self._order_state(rec.id)
            if state in TERMINAL_ORDER_STATES or state == "created":
                continue
            if entries_only and self._order_priority(rec) != "entry":
                continue
            if self._cancel(rec, reason):
                cancelled += 1
            else:
                failed.append(rec.payload["client_order_id"])
        if failed and self._alert:
            self._alert(f"Could not cancel {len(failed)} order(s) — still live at "
                        f"the broker: {', '.join(failed)}.")
        return cancelled

    def _order_priority(self, rec: Record) -> str:
        priority = rec.payload.get("priority")
        if priority in PRIORITY_RANK:
            return priority
        decision = self._store.get(rec.payload.get("decision_id", ""))
        kind = ((decision.payload.get("trigger") or {}) if decision else {}).get("kind")
        return kind if kind in PRIORITY_RANK else "entry"

    def has_open_order(self, decision_id: str) -> bool:
        """True when the decision owns a non-terminal order (live or MOO-queued)."""
        return any(rec.payload.get("decision_id") == decision_id
                   and self._order_state(rec.id) not in TERMINAL_ORDER_STATES
                   for rec in self._store.query(type="order", limit=10000))

    def has_pending_exit(self, ticker: str, side: str | None = None) -> bool:
        """True when a closing order for the ticker is live, partial, or
        MOO-queued. Defaults to sells (the long side); a short bracket passes
        side="buy" so its cover is distinguished from unrelated buys."""
        side = side or "sell"
        if any(m["ticker"] == ticker and (m.get("side") or "sell") == side
               for m in self._moo_queue):
            return True
        return any(rec.payload.get("ticker") == ticker
                   and rec.payload.get("side") == side
                   and self._order_state(rec.id) not in TERMINAL_ORDER_STATES
                   for rec in self._store.query(type="order", limit=10000))

    def pending_exit_is_fragile(self, ticker: str, side: str | None = None) -> bool:
        """A resting marketable-limit or partial exit can be cancelled by engine
        policy (timeout / cancel_remainder); a MOO or market exit fills reliably."""
        side = side or "sell"
        for rec in self._store.query(type="order", limit=10000):
            p = rec.payload
            if p.get("ticker") != ticker or p.get("side") != side:
                continue
            state = self._order_state(rec.id)
            if state in ("submitted", "accepted", "partially_filled") and (
                    p.get("order_type") == "marketable_limit" or state == "partially_filled"):
                return True
        return False

    def cancel_ticker_exits(self, ticker: str, reason: str,
                            side: str | None = None) -> None:
        """Cancel a ticker's pending exits (live + MOO) so flatten can re-author
        a preempting exit for the residual position (§13). `side` defaults to
        sells; short covers pass side="buy"."""
        side = side or "sell"
        keep = []
        for moo in self._moo_queue:
            if moo["ticker"] == ticker and (moo.get("side") or "sell") == side:
                self._order_transition(moo["order_id"], "cancelled", actor="operator", reason=reason)
                if current_state(self._store, moo["decision_id"]) == "approved":
                    self._transition(moo["decision_id"], "abandoned", actor="operator", reason=reason)
            else:
                keep.append(moo)
        self._moo_queue = keep
        for rec in self._store.query(type="order", limit=10000):
            p = rec.payload
            if p.get("ticker") != ticker or p.get("side") != side:
                continue
            state = self._order_state(rec.id)
            if state in TERMINAL_ORDER_STATES or state == "created":
                continue
            self._cancel(rec, reason)

    def _transition(self, did: str, to_state: str, *, actor: str, reason: str) -> None:
        append_transition(self._store, did, to_state, actor=actor, reason=reason,
                          recorded_at=self._now())

    def _decision_expires_at(self, decision_id: str) -> datetime | None:
        for rec in self._store.query(type="decision_transition", subject=decision_id,
                                     limit=10000):
            if rec.payload["to_state"] == "approved":
                approved_at = rec.recorded_at
                if self._calendar.is_regular_session(approved_at):
                    return approved_at + timedelta(seconds=self._ttl)
                # overnight approval: valid until next session open + grace (§10.3)
                return self._calendar.next_session_open(approved_at) + timedelta(seconds=self._grace)
        return None

    def _submit(self, item: dict) -> str:
        did = item["decision_id"]
        decision = self._store.get(did)
        if decision is None:
            return "unknown_decision"
        state = current_state(self._store, did)
        if state != "approved":
            log.info("decision %s not approved (%s) — no order", did, state)
            return "not_approved"
        ticker = decision.payload.get("ticker") or ""
        priority = item["priority"]
        if priority == "entry" and ticker in self._blocked_tickers:
            log.warning("entries for %s blocked: unreconciled unknown order", ticker)
            return "blocked_unknown"
        if priority == "entry" and self.control_state is not None \
                and self.control_state.entries_blocked():
            # §9.4/§13: pause/kill halt entries; risk-reducing exits never blocked
            self._abandon(did, "entries paused/killed by operator")
            return "paused"

        now = self._now()
        is_entry = priority == "entry"
        if is_entry:
            expires_at = self._decision_expires_at(did)
            if expires_at is None or now > expires_at:
                self._transition(did,"expired", actor="execution",
                                  reason="decision TTL elapsed before submission (§10.3)")
                return "expired"
        else:
            expires_at = now + timedelta(seconds=self._ttl)

        snapshot = self._portfolio.snapshot()
        quote = snapshot.quotes.get(ticker) if snapshot is not None else None
        fresh = snapshot is not None and self._portfolio.is_fresh() and quote is not None
        if not fresh:
            if is_entry:
                self._abandon(did, "stale or missing portfolio state at submission")
                return "stale_state"
            # §9.4: stale data never cancels an exit — size from the last known
            # state and queue; if still unsizable, hold approved until fresh
            side, quantity = item.get("side"), item.get("quantity")
            if quantity is None:
                proposal = self._store.latest("proposal", subject=did)
                if proposal is not None and snapshot is not None:
                    order = self._validator.size_order(
                        ticker, proposal.payload["target_weight"], snapshot)
                    if order is not None:
                        side, quantity = order["side"], order["quantity"]
            if side in ("buy", "sell") and quantity and quantity > 0:
                return self._queue_moo(did, ticker, quantity, item,
                                       reason="awaiting fresh data", side=side)
            self._pending_exits.append(item)
            log.info("exit %s held for fresh data (kept approved, §9.4)", did)
            return "awaiting_fresh"

        proposal = self._store.latest("proposal", subject=did)
        side, quantity = item.get("side"), item.get("quantity")
        if side is None or quantity is None:
            if proposal is None:
                self._abandon(did, "no proposal record to size from")
                return "no_proposal"
            # re-derive from current state: covers state_version drift (§10.3)
            order = self._validator.size_order(ticker, proposal.payload["target_weight"], snapshot)
            if order is None:
                self._abandon(did, "already at target weight — nothing to trade")
                return "at_target"
            side, quantity = order["side"], order["quantity"]
        reference = quote.price
        if proposal is not None and proposal.payload.get("reference_price"):
            reference = proposal.payload["reference_price"]
        if is_entry and reference > 0 and abs(quote.price / reference - 1.0) > self._adverse:
            self._abandon(did, f"quote moved {quote.price / reference - 1.0:+.2%} beyond "
                               f"max_adverse_move_pct — stale decision abandoned, not force-fit")
            return "adverse_move"

        # Re-check the caps at submission: equity, holdings and the daily order
        # count all move between validation and here. Exits skip this entirely —
        # a cap must never trap a risk-reducing order (§9.4).
        if is_entry:
            if not self._competition.order_budget_available():
                self._abandon(did, "competition: daily executed-order cap reached")
                return "competition_order_cap"
            if self._competition.position_cap_breach(ticker, snapshot):
                self._abandon(did, "competition: position cap reached")
                return "competition_position_cap"
            if self._competition.single_stock_breach(ticker, snapshot, quantity * quote.price):
                self._abandon(did, "competition: single-stock ceiling breached")
                return "competition_single_stock"
            equity = snapshot.account.equity
            target = proposal.payload.get("target_weight") if proposal is not None else None
            if target is None:
                # factor_breach wants the TOTAL post-trade weight, not the delta
                held = next((p.market_val for p in snapshot.positions
                             if p.ticker == ticker), 0.0)
                target = (held + quantity * quote.price) / equity if equity > 0 else 0.0
            breach = self._validator.factor_breach(ticker, float(target), snapshot)
            if breach:
                self._abandon(did, f"concentration cap breached at submission: {breach}")
                return "factor_cap"

        if not self._calendar.is_regular_session(now) and not self._extended:
            if side in ("buy", "sell"):
                return self._queue_moo(did, ticker, quantity, item, side=side)
            self._abandon(did, "entries are regular-session only")
            return "outside_session"

        return self._place_order(did, ticker, side, quantity, snapshot, expires_at, item)

    def _queue_moo(self, did: str, ticker: str, quantity: float, item: dict, *,
                   reason: str = "outside regular session",
                   side: str = "sell") -> str:
        """Outside-session exits queue as market-on-open, recorded as such (§10.4)."""
        if quantity <= 0:
            self._abandon(did, f"exit queued without quantity: {reason}")
            return "no_quantity"
        attempt = self._next_attempt(did)
        coid = derive_client_order_id(did, attempt)
        oid = self._store.append(
            "order", {"client_order_id": coid, "decision_id": did, "ticker": ticker,
                      "side": side, "quantity": quantity, "order_type": "market",
                      "initial_state": "created", "queued_moo": True, "attempt": attempt,
                      "priority": item.get("priority"),
                      "trade_id": None, "leg": None, "trigger_price": None,
                      "trigger_basis": None, "protection_mode": None, "reduce_only": False},
            producer="execution", subject=coid, recorded_at=self._now(),
            links=[{"rel": "decision", "id": did}])
        self._moo_queue.append({"decision_id": did, "order_id": oid, "ticker": ticker,
                                "quantity": quantity, "client_order_id": coid,
                                "attempt": attempt, "item": item, "side": side})
        log.info("%s: %s %s %s queued market-on-open", reason, ticker, side, quantity)
        return "queued_moo"

    def submit_moo_exits(self) -> list[str]:
        if not self._calendar.is_regular_session(self._now()):
            return []
        if not self._portfolio.is_fresh():
            return []  # exits wait for fresh data, never act on stale numbers
        outcomes = []
        index = 0
        while index < len(self._moo_queue):
            moo = self._moo_queue[index]
            did = moo["decision_id"]
            state = current_state(self._store, did)
            if state != "approved":
                # an operator kill/flatten may have abandoned this decision; drop
                # only this stale item, never the rest of the exit queue (§14)
                log.warning("dropping stale MOO exit for %s: decision %s is %s",
                            moo["ticker"], did, state)
                self._moo_queue.pop(index)
                continue
            snapshot = self._portfolio.snapshot()
            if snapshot is None or moo["ticker"] not in snapshot.quotes:
                index += 1
                continue
            expires = self._decision_expires_at(did) or self._now()
            try:
                outcome = self._place_order(
                    did, moo["ticker"], moo.get("side") or "sell", moo["quantity"],
                    snapshot, expires, moo["item"], order_id=moo["order_id"],
                    attempt=moo["attempt"])
            except Exception as exc:  # one bad item must not drop or trap the queue
                log.error("MOO exit for %s failed (%s) — kept for retry",
                          moo["ticker"], exc)
                if self._alert:
                    self._alert(f"After-hours exit-at-open order for {moo['ticker']} "
                                f"failed — will retry: {exc}")
                index += 1
                continue
            outcomes.append(outcome)
            self._moo_queue.pop(index)  # remove only after the attempt completed
        return outcomes

    def _next_attempt(self, did: str) -> int:
        intents = [r for r in self._store.query(type="order_intent", limit=10000)
                   if r.payload.get("decision_id") == did]
        return max((r.payload["attempt"] for r in intents), default=0) + 1

    def _next_attempt_for_leg(self, trade_id: str, leg: str) -> int:
        intents = [r for r in self._store.query(type="order_intent", limit=10000)
                   if r.payload.get("trade_id") == trade_id
                   and r.payload.get("leg") == leg]
        return max((r.payload["attempt"] for r in intents), default=0) + 1

    def block_ticker(self, ticker: str, reason: str = "") -> None:
        """Block new entries for a ticker until reconciliation clears it."""
        if ticker and ticker not in self._blocked_tickers:
            self._blocked_tickers.add(ticker)
            log.warning("entries blocked for %s: %s", ticker, reason or "unreconciled state")

    def unblock_ticker(self, ticker: str) -> None:
        self._blocked_tickers.discard(ticker)

    def submit_leg(self, *, trade_id: str, leg: str, ticker: str, side: str,
                   quantity: float, reference_price: float, reason: str,
                   priority: str = "risk", order_type: str = "market",
                   limit_price: float | None = None, trigger_price: float | None = None,
                   trigger_basis: str | None = None,
                   protection_mode: str | None = "managed",
                   reduce_only: bool = False,
                   extra_trigger: dict | None = None) -> dict:
        """Deterministic bracket-leg submission (§12.3–12.4).

        Creates its own approved decision (bracket legs are system-authored,
        never agent proposals) and then uses the SAME intent ledger, order
        record, and unknown-state handling as every other order. The intent is
        flushed before the broker call; a lost response is `unknown`, never a
        blind retry.
        """
        if leg not in ("entry", "stop", "target", "time_exit"):
            raise ValueError(f"bad leg {leg!r}")
        if quantity <= 0:
            return {"outcome": "no_quantity"}
        if not self._ready:
            return {"outcome": "recovery_pending"}
        if priority == "entry" and ticker in self._blocked_tickers:
            return {"outcome": "blocked_unknown"}
        if (priority == "entry" and self.control_state is not None
                and self.control_state.entries_blocked()):
            return {"outcome": "paused"}
        did = create_decision(
            self._store, producer="bracket_manager",
            trigger={"kind": priority, "reason": reason, "trade_id": trade_id,
                     "leg": leg, **(extra_trigger or {})},
            config_snapshot=self._config.as_dict(), evidence_ids=[], ticker=ticker,
            recorded_at=self._now())
        for state in ("validated", "risk_checked", "approved"):
            self._transition(did, state, actor="bracket_manager",
                             reason=f"deterministic bracket leg: {reason}")
        attempt = self._next_attempt_for_leg(trade_id, leg)
        coid = derive_leg_client_order_id(trade_id, leg, attempt)
        expires_at = self._now() + timedelta(seconds=self._ttl)
        snapshot = self._portfolio.snapshot() if self._portfolio is not None else None
        outcome = self._place_order(
            did, ticker, side, quantity, snapshot, expires_at,
            {"priority": priority}, attempt=attempt,
            leg_ctx={"trade_id": trade_id, "leg": leg, "order_type": order_type,
                     "limit_price": limit_price, "reference_price": reference_price,
                     "trigger_price": trigger_price, "trigger_basis": trigger_basis,
                     "protection_mode": protection_mode, "reduce_only": reduce_only})
        return {"outcome": outcome, "decision_id": did, "client_order_id": coid,
                "attempt": attempt}

    def cancel_client_order(self, client_order_id: str, reason: str) -> bool:
        """Cancel one order through the broker; True only when accepted."""
        order = next(iter(self._store.query(type="order", subject=client_order_id,
                                            limit=1)), None)
        if order is None:
            return False
        return self._cancel(order, reason)

    def leg_status(self, trade_id: str, leg: str) -> dict | None:
        """Latest local order state for one bracket leg (attempts are attempts)."""
        intents = [r for r in self._store.query(type="order_intent", limit=10000)
                   if r.payload.get("trade_id") == trade_id
                   and r.payload.get("leg") == leg]
        if not intents:
            return None
        coid = intents[0].payload["client_order_id"]  # query is newest-first
        order = next(iter(self._store.query(type="order", subject=coid, limit=1)), None)
        if order is None:
            return None
        transitions = self._store.query(type="order_transition", subject=order.id,
                                        limit=10000)
        filled = max((float(t.payload.get("filled_qty") or 0.0) for t in transitions),
                     default=0.0)
        avg = next((t.payload.get("avg_fill_price") for t in transitions
                    if t.payload.get("avg_fill_price") is not None), None)
        fees = next((t.payload.get("fees") for t in transitions
                     if t.payload.get("fees") is not None), None)
        broker_order_id = next((t.payload.get("broker_order_id") for t in transitions
                                if t.payload.get("broker_order_id")), None)
        return {"order_id": order.id, "client_order_id": coid,
                "attempt": intents[0].payload.get("attempt"),
                "state": self._order_state(order.id), "filled_qty": filled,
                "avg_fill_price": avg, "fees": fees,
                "broker_order_id": broker_order_id}

    def _place_order(self, did: str, ticker: str, side: str, quantity: float,
                     snapshot, expires_at: datetime, item: dict, *,
                     order_id: str | None = None, attempt: int | None = None,
                     leg_ctx: dict | None = None) -> str:
        if leg_ctx is not None:
            attempt = (attempt if attempt is not None
                       else self._next_attempt_for_leg(leg_ctx["trade_id"], leg_ctx["leg"]))
            coid = derive_leg_client_order_id(leg_ctx["trade_id"], leg_ctx["leg"], attempt)
        else:
            attempt = attempt if attempt is not None else self._next_attempt(did)
            coid = derive_client_order_id(did, attempt)
        quote_price = None
        if snapshot is not None:
            quote = snapshot.quotes.get(ticker)
            quote_price = quote.price if quote is not None else None
        if leg_ctx is not None:
            order_type = leg_ctx.get("order_type", "market")
            limit_price = leg_ctx.get("limit_price")
            reference_price = leg_ctx.get("reference_price") or quote_price
        else:
            proposal = self._store.latest("proposal", subject=did)
            order_type = (proposal.payload.get("order_type", "market")
                          if proposal is not None else "market")
            limit_price = proposal.payload.get("limit_price") if proposal is not None else None
            if order_type == "marketable_limit" and limit_price is None:
                limit_price = quote_price
            reference_price = quote_price
        if reference_price is None or reference_price <= 0:
            return "no_reference_price"
        intent = OrderIntent(
            intent_id=uuid.uuid4().hex, decision_id=did, ticker=ticker, side=side,
            quantity=quantity, order_type=order_type, limit_price=limit_price,
            client_order_id=coid,
            portfolio_state_version=snapshot.state_version if snapshot is not None else 0,
            reference_price=reference_price, expires_at=to_utc_iso(expires_at),
            attempt=attempt,
            trade_id=leg_ctx["trade_id"] if leg_ctx else None,
            leg=leg_ctx["leg"] if leg_ctx else None,
            trigger_price=leg_ctx.get("trigger_price") if leg_ctx else None,
            trigger_basis=leg_ctx.get("trigger_basis") if leg_ctx else None,
            protection_mode=leg_ctx.get("protection_mode") if leg_ctx else None,
            reduce_only=bool(leg_ctx.get("reduce_only", False)) if leg_ctx else False,
        )
        # write-ahead: flushed (synchronous=FULL) BEFORE any broker call (§10.1)
        intent_id = self._store.append("order_intent", intent.to_payload(),
                                       producer="execution", subject=coid,
                                       recorded_at=self._now(),
                                       links=[{"rel": "decision", "id": did}])
        if order_id is None:
            order_id = self._store.append(
                "order", {"client_order_id": coid, "decision_id": did, "ticker": ticker,
                          "side": side, "quantity": quantity, "order_type": order_type,
                          "limit_price": limit_price, "intent_id": intent_id,
                          "initial_state": "created", "queued_moo": False,
                          "priority": item.get("priority"),
                          "trade_id": intent.trade_id, "leg": intent.leg,
                          "trigger_price": intent.trigger_price,
                          "trigger_basis": intent.trigger_basis,
                          "protection_mode": intent.protection_mode,
                          "reduce_only": intent.reduce_only},
                producer="execution", subject=coid, recorded_at=self._now(),
                links=[{"rel": "decision", "id": did}, {"rel": "intent", "id": intent_id}])
        self._transition(did,"submitted", actor="execution",
                          reason=f"intent {intent_id} flushed, submitting attempt {attempt}")
        self._order_transition(order_id, "submitted", actor="execution",
                               reason="broker call starting")
        try:
            status = self._session.submit_order(OrderRequest(
                ticker=ticker, side=side, quantity=quantity, order_type=order_type,
                client_order_id=coid, limit_price=limit_price,
                trade_id=intent.trade_id, leg=intent.leg,
                trigger_price=intent.trigger_price, trigger_basis=intent.trigger_basis,
                protection_mode=intent.protection_mode,
                reduce_only=intent.reduce_only))
        except NotConnectedError as exc:
            # the call may have been accepted before the response was lost:
            # unknown is a state, not a retry (§10.1)
            self._order_transition(order_id, "unknown", actor="execution",
                                   reason=f"gateway lost mid-submit: {exc}")
            self._transition(did,"unknown", actor="execution",
                              reason="submission outcome undetermined")
            self._blocked_tickers.add(ticker)
            if self._alert:
                self._alert(f"Order for {ticker} status unclear (may or may not be "
                            f"placed) — new {ticker} buys blocked until it is checked "
                            f"({coid}).")
            if self.on_reconciliation_anomaly:
                self.on_reconciliation_anomaly(ticker, f"order {coid} unknown after gateway loss")
            return "unknown"
        except BrokerError as exc:
            if "duplicate" in str(exc).lower():
                return self._reconcile_duplicate(did, order_id, coid)
            self._order_transition(order_id, "rejected", actor="execution", reason=str(exc))
            self._transition(did,"rejected", actor="execution", reason=str(exc))
            return "rejected"
        self._apply_status(order_id, did, status, actor="execution")
        return status.state

    def _reconcile_duplicate(self, did: str, order_id: str, coid: str) -> str:
        """Broker rejected a duplicate client id: a prior attempt exists. Adopt
        its status; never submit again."""
        try:
            status = self._session.get_order_status(coid)
        except BrokerError:
            self._order_transition(order_id, "unknown", actor="execution",
                                   reason="duplicate rejected but prior order not found")
            ticker = self._store.get(order_id).payload["ticker"]
            self._blocked_tickers.add(ticker)
            if self.on_reconciliation_anomaly:
                self.on_reconciliation_anomaly(ticker, "duplicate rejected but prior order not found")
            return "unknown"
        self._apply_status(order_id, did, status, actor="reconciliation")
        return "duplicate_reconciled"

    # -- order lifecycle (§10.2) ------------------------------------------------------

    def _order_state(self, order_id: str) -> str:
        transitions = self._store.query(type="order_transition", subject=order_id, limit=10000)
        if transitions:
            return transitions[0].payload["to_state"]
        return self._store.get(order_id).payload.get("initial_state", "created")

    def _order_transition(self, order_id: str, to_state: str, *, actor: str,
                          reason: str, extra: dict | None = None) -> None:
        current = self._order_state(order_id)
        if current == to_state:
            return
        payload = {"from_state": current, "to_state": to_state, "actor": actor,
                   "reason": reason, **(extra or {})}
        self._store.append("order_transition", payload, producer=actor, subject=order_id,
                           recorded_at=self._now(),
                           links=[{"rel": "order", "id": order_id}])

    def _apply_status(self, order_id: str, did: str, status: OrderStatus, *,
                      actor: str) -> None:
        # a pending broker ack does not determine an unknown order: keep it
        # unknown/blocked (unknown→submitted is not a legal frozen transition)
        if self._order_state(order_id) == "unknown" and status.state == "submitted":
            return
        extra = {"filled_qty": status.filled_qty, "remaining_qty": status.remaining_qty,
                 "avg_fill_price": status.avg_fill_price, "fees": status.fees,
                 "broker_order_id": status.broker_order_id}
        # the frozen order machine requires submitted→accepted before fills (§10.2)
        current = self._order_state(order_id)
        if current == "created" and status.state not in ("submitted", "cancelled"):
            self._order_transition(order_id, "submitted", actor=actor,
                                   reason="reconciled with broker")
            current = "submitted"
        if current == "submitted" and status.state in ("partially_filled", "filled"):
            self._order_transition(order_id, "accepted", actor=actor, reason="broker accepted")
        self._order_transition(order_id, status.state, actor=actor,
                               reason="broker status", extra=extra)
        decision_state = current_state(self._store, did)
        mirror = {"accepted": "accepted", "partially_filled": "partially_filled",
                  "filled": "filled", "rejected": "rejected"}
        target = mirror.get(status.state)
        if target and decision_state not in ("filled", "rejected", "abandoned", "expired"):
            # the decision machine requires accepted before fill states
            if decision_state == "submitted" and target in ("partially_filled", "filled"):
                self._transition(did,"accepted", actor=actor,
                                  reason="broker accepted")
                decision_state = "accepted"
            if target == "accepted" and decision_state in ("submitted", "unknown"):
                self._transition(did,"accepted", actor=actor,
                                  reason="broker accepted")
            elif target == "partially_filled" and decision_state in ("submitted", "accepted", "unknown"):
                self._transition(did,"partially_filled", actor=actor,
                                  reason=f"filled {status.filled_qty}, remaining {status.remaining_qty}")
            elif target == "filled" and decision_state in ("submitted", "accepted", "partially_filled", "unknown"):
                self._transition(did,"filled", actor=actor,
                                  reason=f"filled {status.filled_qty} @ {status.avg_fill_price}")
            elif target == "rejected" and decision_state in ("submitted", "accepted", "unknown"):
                self._transition(did,"rejected", actor=actor, reason="broker rejected")

    def poll_orders(self) -> None:
        """Track open orders: partial-fill policy, marketable-limit expiry."""
        now = self._now()
        for rec in self._store.query(type="order", limit=10000):
            state = self._order_state(rec.id)
            # created = not yet at the broker (MOO wait or crash window);
            # recovery owns those, polling them would attempt illegal transitions
            if state in TERMINAL_ORDER_STATES or state == "created":
                continue
            coid = rec.payload["client_order_id"]
            try:
                status = self._session.get_order_status(coid)
            except NotConnectedError:
                return  # gateway down: fail closed, retry next tick
            except BrokerError:
                self._order_transition(rec.id, "unknown", actor="execution",
                                       reason="order vanished from broker")
                did = rec.payload["decision_id"]
                if current_state(self._store, did) in ("submitted", "accepted", "partially_filled"):
                    self._transition(did, "unknown", actor="execution",
                                     reason="order vanished from broker")
                self._blocked_tickers.add(rec.payload["ticker"])
                continue
            self._apply_status(rec.id, rec.payload["decision_id"], status, actor="poll")
            if self._order_state(rec.id) != "unknown":
                self._blocked_tickers.discard(rec.payload["ticker"])
            state = self._order_state(rec.id)
            transitions = self._store.query(type="order_transition", subject=rec.id, limit=10000)
            if state == "partially_filled" and self._partial_policy == "cancel_remainder":
                first_partial = min((t.recorded_at for t in transitions
                                     if t.payload["to_state"] == "partially_filled"), default=now)
                if (now - first_partial).total_seconds() >= self._partial_grace:
                    self._cancel(rec, "partial_fill_policy: cancel_remainder after grace")
            elif (state in ("submitted", "accepted")
                  and rec.payload.get("order_type") == "marketable_limit"):
                submitted_at = min((t.recorded_at for t in transitions
                                    if t.payload["to_state"] == "submitted"), default=now)
                if (now - submitted_at).total_seconds() >= self._order_timeout:
                    self._cancel(rec, "order_timeout_seconds elapsed", expired=True)

    def _cancel(self, order_rec: Record, reason: str, *, expired: bool = False) -> bool:
        coid = order_rec.payload["client_order_id"]
        did = order_rec.payload["decision_id"]
        try:
            status = self._session.cancel_order(coid)
        except BrokerError as exc:
            log.warning("cancel failed for %s: %s", coid, exc)
            return False
        if status is not None:
            # A cancel that races a partial/full fill must adopt the dealt shares
            # from the broker status before the order is marked terminal.
            self._apply_status(order_rec.id, did, status, actor="execution")
        if self._order_state(order_rec.id) not in TERMINAL_ORDER_STATES:
            self._order_transition(order_rec.id, "expired" if expired else "cancelled",
                                   actor="execution", reason=reason)
        state = current_state(self._store, did)
        if state not in ("filled", "rejected", "abandoned", "expired"):
            self._transition(did,"expired" if expired else "abandoned",
                              actor="execution", reason=reason)
        return True

    def _abandon(self, did: str, reason: str) -> None:
        state = current_state(self._store, did)
        if state == "approved":
            self._transition(did,"abandoned", actor="execution", reason=reason)
        log.info("decision %s abandoned: %s", did, reason)

    # -- startup recovery (§10.4) --------------------------------------------------------

    def recover(self) -> dict[str, list[str]]:
        """Reconcile intents vs broker open orders + positions before any new
        work. The gate stays locked until this completes."""
        report: dict[str, list[str]] = {"matched": [], "orphans": [], "ambiguous": [],
                                        "still_unknown": []}
        open_orders = self._session.get_open_orders()
        self._portfolio.refresh()  # positions reconciled from broker only
        by_coid = {o.client_order_id: o for o in open_orders}
        for rec in self._store.query(type="order", limit=10000):
            p = rec.payload
            state = self._order_state(rec.id)
            # only undetermined orders need reconciliation; known states are
            # tracked by poll_orders, terminal ones are done
            if state not in ("created", "submitted", "unknown"):
                continue
            if p.get("queued_moo") and state == "created":
                # rebuild the in-memory queue so a restart never traps an exit (§14)
                if not any(m["order_id"] == rec.id for m in self._moo_queue):
                    decision = self._store.get(p["decision_id"])
                    kind = (decision.payload.get("trigger") or {}).get("kind", "risk")
                    priority = kind if kind in PRIORITY_RANK else "risk"
                    self._moo_queue.append({
                        "decision_id": p["decision_id"], "order_id": rec.id,
                        "ticker": p["ticker"], "quantity": p["quantity"],
                        "client_order_id": p["client_order_id"], "attempt": p["attempt"],
                        "side": p.get("side") or "sell",
                        "item": {"decision_id": p["decision_id"], "priority": priority,
                                 "side": p.get("side") or "sell",
                                 "quantity": p["quantity"]}})
                continue
            coid = p["client_order_id"]
            status = by_coid.get(coid)
            if status is None:
                try:
                    status = self._session.get_order_status(coid)
                except BrokerError:
                    status = None
            if status is not None:
                self._apply_status(rec.id, p["decision_id"], status, actor="recovery")
                if self._order_state(rec.id) != "unknown":
                    self._blocked_tickers.discard(p["ticker"])
                report["matched"].append(coid)
                continue
            # gate-2 fallback: match on (ticker, side, qty, price, time window)
            candidates = [o for o in open_orders if self._matches(p, o)]
            if len(candidates) == 1:
                self._apply_status(rec.id, p["decision_id"], candidates[0], actor="recovery")
                self._blocked_tickers.discard(p["ticker"])
                report["matched"].append(coid)
            elif len(candidates) > 1:
                chosen = self._operator_confirm(p, candidates) if self._operator_confirm else None
                match = next((o for o in candidates if o.broker_order_id == chosen), None)
                if match is not None:
                    self._apply_status(rec.id, p["decision_id"], match, actor="recovery")
                    self._blocked_tickers.discard(p["ticker"])
                    report["matched"].append(coid)
                else:
                    report["ambiguous"].append(coid)
                    self._blocked_tickers.add(p["ticker"])
            else:
                # orphan: intent never reached the broker (crash between flush
                # and submit) — abandon, never blindly resubmit
                self._order_transition(rec.id, "cancelled", actor="recovery",
                                       reason="orphaned intent: no broker order found")
                self._blocked_tickers.discard(p["ticker"])
                did = p["decision_id"]
                if current_state(self._store, did) not in ("filled", "rejected", "abandoned", "expired"):
                    self._transition(did,"abandoned", actor="recovery",
                                      reason="orphaned intent at startup reconciliation")
                report["orphans"].append(coid)
        for rec in self._store.query(type="order", limit=10000):
            if self._order_state(rec.id) == "unknown":
                report["still_unknown"].append(rec.payload["client_order_id"])
                self._blocked_tickers.add(rec.payload["ticker"])
        self._ready = True
        log.info("recovery complete: %s", {k: len(v) for k, v in report.items()})
        return report

    @staticmethod
    def _matches(intent_payload: dict, status: OrderStatus) -> bool:
        # shortcut: ticker/side/qty (+limit price when present); a submission
        # time-window check upgrades this once live raw rows carry timestamps
        raw = status.raw or {}
        ticker = raw.get("ticker") or raw.get("code") or ""
        side = str(raw.get("side") or raw.get("trd_side") or "").lower()
        qty = raw.get("quantity") or raw.get("qty")
        if ticker != intent_payload["ticker"] or side != intent_payload["side"]:
            return False
        if (intent_payload.get("limit_price") is not None
                and raw.get("limit_price") is not None
                and float(raw["limit_price"]) != float(intent_payload["limit_price"])):
            return False
        try:
            return qty is not None and float(qty) == float(intent_payload["quantity"])
        except (TypeError, ValueError):
            return False