"""Managed long-bracket execution (PRD §12, plan S7).

Trade aggregate over the existing decision/order/intent ledger: every leg is a
write-ahead OrderIntent with `derive_leg_client_order_id(trade_id, leg, attempt)`
flushed before the broker call, and the trade cannot be `closed` until the
broker position reconciles to zero.

Managed mode only (S2 gates pending): no native stops exist, so an exit is a
deterministic market sell whose quantity is capped by the reconciled long
position — reduce-only is unavailable (gate 3). A crash leaves positions
unprotected until restart recovery re-arms or flattens them; that exposure is
surfaced in `state()` and logged once per process.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Iterable

from ..broker.session import BrokerSession
from ..broker.types import BrokerError
from ..calendar import MarketCalendar
from ..clock import now_utc, parse_utc, to_et, to_utc_iso
from ..config import ConfigSnapshot
from ..execution import ExecutionEngine
from ..portfolio import PortfolioState
from ..store.schemas import SchemaError, Trade, TradeTransition
from ..store.store import EvidenceStore
from .geometry import Geometry

log = logging.getLogger(__name__)

PROTECTION_WARNING = (
    "managed protection: a process crash leaves open positions without broker-side "
    "stops until restart recovery re-arms or flattens them (gate 2 pending; native "
    "protection disabled)")
LIVE_EXIT_STATES = ("submitted", "accepted", "partially_filled", "unknown")
_UNCHECKED = object()  # direct callers want a live read; a batched poll passes None


class BracketError(Exception):
    pass


class BracketManager:
    def __init__(self, store: EvidenceStore, session: BrokerSession,
                 execution: ExecutionEngine, portfolio: PortfolioState,
                 calendar: MarketCalendar, config: ConfigSnapshot, *,
                 now=now_utc, alert=None):
        self._store = store
        self._session = session
        self._execution = execution
        self._portfolio = portfolio
        self._calendar = calendar
        self._config = config
        self._now = now
        self._alert = alert or (lambda message: log.warning("%s", message))
        self._unresolved: set[str] = set()
        self._warned = False
        self._last_poll: datetime | None = None
        self._degraded_interval: float | None = None

    # -- trade records -----------------------------------------------------------

    def _latest(self, trade_id: str) -> dict[str, Any]:
        rec = self._store.latest("trade", trade_id)
        if rec is None:
            raise BracketError(f"unknown trade {trade_id}")
        return dict(rec.payload)

    def _save(self, trade_id: str, **changes: Any) -> dict[str, Any]:
        latest = self._store.latest("trade", trade_id)
        payload = {**latest.payload, **changes}
        payload["trade_id"] = trade_id
        # auxiliary keys (preempt_decision_id) ride the payload without being
        # part of the frozen Trade schema
        Trade(**{key: value for key, value in payload.items()
                 if key in Trade.__dataclass_fields__}).validate()
        self._store.append("trade", payload, producer="bracket_manager",
                           subject=trade_id, supersedes=latest.id,
                           recorded_at=self._now())
        return payload

    def _current_state(self, trade_id: str) -> str:
        history = self._store.query(type="trade_transition", subject=trade_id, limit=1)
        if history:
            return history[0].payload["to_state"]
        return self._latest(trade_id)["state"]

    def _transition(self, trade_id: str, to_state: str, reason: str) -> None:
        current = self._current_state(trade_id)
        payload = TradeTransition(trade_id, current, to_state,
                                  "bracket_manager", reason).to_payload()
        self._store.append("trade_transition", payload, producer="bracket_manager",
                           subject=trade_id, recorded_at=self._now())
        self._save(trade_id, state=to_state)

    def _open_trades(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for rec in self._store.query(type="trade", limit=10000):
            tid = rec.payload.get("trade_id")
            if tid and tid not in seen:
                seen[tid] = dict(rec.payload)
        return list(seen.values())

    def trades(self) -> list[dict[str, Any]]:
        return self._open_trades()

    def tracked_tickers(self) -> list[str]:
        return sorted({t["ticker"] for t in self._open_trades()})

    # -- broker reads -------------------------------------------------------------

    def _position_qty(self, ticker: str) -> float | None:
        try:
            positions = self._session.get_positions()
        except BrokerError as exc:
            log.warning("position query failed for %s: %s", ticker, exc)
            return None
        for position in positions:
            if position.ticker == ticker:
                return float(position.quantity)
        return 0.0

    def _quote_price(self, ticker: str) -> float | None:
        try:
            return float(self._session.get_quote(ticker).price)
        except BrokerError as exc:
            log.warning("quote failed for %s: %s", ticker, exc)
            return None

    def _batch_quotes(self, tickers: Iterable[str]) -> dict[str, float] | None:
        """One quote call for every managed bracket. All market-data reads share
        one broker quota, so the watcher cost must not scale with trade count."""
        try:
            return {quote.ticker: float(quote.price)
                    for quote in self._session.get_quotes(list(tickers))}
        except BrokerError as exc:
            log.warning("quote batch failed: %s", exc)
            return None

    def _batch_positions(self) -> dict[str, float] | None:
        try:
            return {position.ticker: float(position.quantity)
                    for position in self._session.get_positions()}
        except BrokerError as exc:
            log.warning("position query failed: %s", exc)
            return None

    def _session_close(self, when: datetime) -> datetime | None:
        return self._calendar.session(to_et(when).date()).close_dt()

    def _buffer(self) -> timedelta:
        return timedelta(minutes=float(
            self._config.get("probability.session_exit_buffer_minutes", 5)))

    @staticmethod
    def _exit_side(trade: dict[str, Any]) -> str:
        """The closing order side: a long sells, a short buys to cover."""
        return "buy" if trade.get("side") == "sell" else "sell"

    @staticmethod
    def _held(trade: dict[str, Any], position: float | None) -> float | None:
        """Position magnitude aligned with the trade direction: positive when
        the broker holds the trade's side, negative when it holds the opposite
        side (an ambiguous posture that must block, never flip), zero flat."""
        if position is None:
            return None
        return -position if trade.get("side") == "sell" else position

    # -- entry --------------------------------------------------------------------

    def open_trade(self, *, forecast_id: str, ticker: str, quantity: float,
                   geometry: Geometry, planned_entry_price: float | None = None,
                   session_date: str | None = None,
                   extra_trigger: dict | None = None,
                   deadline: datetime | None = None,
                   reason: str | None = None,
                   side: str = "buy") -> dict[str, Any]:
        """Create the trade aggregate and submit the leg-aware entry order.

        `side` is the ENTRY order side: "buy" opens a long, "sell" opens a
        short. A short's protective stop sits above the fill and its exit is a
        buy-to-cover. `deadline` pins the shared bar clock (fourth bar close)
        instead of recomputing it from wall-clock now; a target-less geometry
        (`tp_bp=0`) arms a protective stop and the time exit only.
        """
        now = self._now()
        if side not in ("buy", "sell"):
            return {"outcome": "no_side"}
        short = side == "sell"
        if quantity <= 0:
            return {"outcome": "no_quantity"}
        if self.entries_blocked():
            return {"outcome": "entries_blocked"}
        if not self._calendar.is_regular_session(now):
            return {"outcome": "outside_session"}
        close_dt = self._session_close(now)
        if close_dt is None:
            return {"outcome": "session_closed"}
        # §5.2: no new entry inside the final horizon + buffer before close.
        deadline_dt = deadline or (now + timedelta(minutes=int(geometry.horizon_minutes)))
        if deadline_dt + self._buffer() > close_dt:
            return {"outcome": "session_close_refused"}
        open_count = sum(1 for trade in self._open_trades()
                         if trade["state"] in ("opening", "open", "closing"))
        raw_max_open = self._config.get("probability.sizing.max_open_brackets", None)
        max_open = None if raw_max_open is None else int(raw_max_open)
        if max_open is not None and open_count >= max_open:
            return {"outcome": "max_open_brackets"}
        # One live trade per ticker: a shared broker position cannot be
        # attributed to two brackets, so a second one could clear the first's
        # block or sell the other's shares.
        if any(trade["ticker"] == ticker
               and trade["state"] in ("opening", "open", "closing", "error", "unknown")
               for trade in self._open_trades()):
            return {"outcome": "open_bracket_exists"}
        session_open = self._calendar.session(to_et(now).date()).open_dt()
        legs_today = sum(
            1 for rec in self._store.query(type="order_intent", since=session_open,
                                          limit=10000)
            if rec.payload.get("trade_id"))
        max_legs = int(self._config.get("probability.sizing.max_order_legs_per_session", 40))
        if legs_today + 1 > max_legs:
            return {"outcome": "max_order_legs_per_session"}

        reference = float(planned_entry_price or 0.0) or self._quote_price(ticker)
        if not reference or reference <= 0:
            return {"outcome": "no_quote"}
        trade_id = uuid.uuid4().hex
        has_target = geometry.tp_bp > 0
        trade = Trade(
            trade_id=trade_id, ticker=ticker, side=side, state="opening",
            forecast_id=forecast_id, entry_quantity=float(quantity),
            filled_quantity=0.0,
            planned_stop=reference * (1 + geometry.sl_bp / 10_000) if short
            else reference * (1 - geometry.sl_bp / 10_000),
            planned_target=(reference * (1 + geometry.tp_bp / 10_000)
                            if has_target and not short else
                            reference * (1 - geometry.tp_bp / 10_000)
                            if has_target else None),
            horizon_bars=geometry.horizon_bars,
            deadline=to_utc_iso(deadline_dt),
            session_date=session_date or to_et(now).date().isoformat(),
            protection_mode="managed",
            trigger_basis=str(self._config.get(
                "probability.execution.trigger_basis", "unknown")),
            sl_bp=geometry.sl_bp, tp_bp=geometry.tp_bp if has_target else None,
        )
        self._store.append("trade", trade.to_payload(), producer="bracket_manager",
                           subject=trade_id, recorded_at=now)
        if not self._warned:
            self._warned = True
            log.warning(PROTECTION_WARNING)
            self._alert(PROTECTION_WARNING)

        slip_bp = float(self._config.get("probability.execution.max_entry_slip_bp", 10))
        entry_mode = str(self._config.get(
            "probability.execution.entry_mode", "marketable_limit"))
        result = self._execution.submit_leg(
            trade_id=trade_id, leg="entry", ticker=ticker, side=side,
            quantity=float(quantity), reference_price=reference, priority="entry",
            reason=reason or f"probability {side} entry {forecast_id}",
            order_type=entry_mode,
            limit_price=(reference * (1 - slip_bp / 10_000)
                         if entry_mode == "marketable_limit" and short else
                         reference * (1 + slip_bp / 10_000)
                         if entry_mode == "marketable_limit" else None),
            protection_mode="managed",
            extra_trigger={"forecast_id": forecast_id, **(extra_trigger or {})})
        self._save(trade_id, leg_client_ids={"entry": result["client_order_id"]},
                   decision_id=result["decision_id"])
        outcome = result["outcome"]
        if outcome == "unknown":
            self._mark_unknown(trade_id, "entry leg unknown after gateway loss")
        elif outcome in ("rejected", "blocked_unknown", "paused",
                         "recovery_pending", "no_reference_price", "no_quantity"):
            self._transition(trade_id, "cancelled", f"entry not submitted: {outcome}")
        else:
            self._apply_entry(trade_id)
        return {"outcome": outcome, "trade_id": trade_id,
                "client_order_id": result["client_order_id"],
                "decision_id": result["decision_id"]}

    def _apply_entry(self, trade_id: str) -> dict[str, Any]:
        trade = self._latest(trade_id)
        leg = self._execution.leg_status(trade_id, "entry")
        if leg is None:
            return trade
        if leg["state"] == "unknown":
            self._mark_unknown(trade_id, "entry leg unknown")
            return self._latest(trade_id)
        filled = float(leg["filled_qty"] or 0.0)
        price = leg["avg_fill_price"]
        state = self._current_state(trade_id)
        if filled > 0 and price:
            sl_bp = float(trade.get("sl_bp") or 0.0)
            tp_bp = float(trade.get("tp_bp") or 0.0)
            short = trade.get("side") == "sell"
            if sl_bp <= 0:
                raise BracketError(f"trade {trade_id} has no fixed stop")
            changes = {
                "filled_quantity": filled,
                "entry_price": float(price),
                # a short's stop is above the fill; a long's is below
                "actual_stop": (float(price) * (1 + sl_bp / 10_000) if short
                                else float(price) * (1 - sl_bp / 10_000)),
                "actual_target": ((float(price) * (1 - tp_bp / 10_000) if short
                                   else float(price) * (1 + tp_bp / 10_000))
                                  if tp_bp > 0 else None),
                "actual_risk_usd": filled * float(price) * sl_bp / 10_000,
            }
            self._save(trade_id, **changes)
            if leg["state"] == "partially_filled":
                # §12.2: the bracket quantity equals the filled quantity; the
                # unfilled entry remainder is cancelled, never left to fill later.
                if not self._execution.cancel_client_order(
                        leg["client_order_id"], "partial entry: cancel remainder"):
                    log.warning("partial entry remainder cancel failed for %s", trade_id)
                    self._alert(
                        f"{trade['ticker']}: partial entry remainder cancel failed "
                        f"— the exit reconciles the broker excess before selling")
            if state == "opening":
                self._transition(trade_id, "open", "entry filled; managed levels armed")
        elif state == "opening" and leg["state"] in ("cancelled", "rejected", "expired"):
            self._transition(trade_id, "cancelled",
                             f"entry leg {leg['state']} with no fill")
        return self._latest(trade_id)

    # -- watcher ------------------------------------------------------------------

    def _live_exit_legs(self, trade_id: str) -> list[dict[str, Any]]:
        live = []
        for leg in ("stop", "target", "time_exit"):
            status = self._execution.leg_status(trade_id, leg)
            if status is not None and status["state"] in LIVE_EXIT_STATES:
                live.append({"leg": leg, **status})
        return live

    def _exit_filled(self, trade_id: str) -> float:
        total = 0.0
        for leg in ("stop", "target", "time_exit"):
            status = self._execution.leg_status(trade_id, leg)
            if status is not None and status["filled_qty"]:
                total += float(status["filled_qty"])
        return total

    def effective_quote_interval(self, open_trades: int | None = None) -> float:
        """Degrade the watcher interval to the measured quote-rate capacity
        (gate 11 pending); the crash-exposure warning stays surfaced.

        A watcher tick costs one batched quote call and one batched position
        call regardless of how many brackets are open. The runtime's full tick
        spends four market-data calls on the portfolio refresh, so that
        amortized draw is reserved before the watcher cadence is sized.
        """
        configured = float(self._config.get(
            "probability.execution.managed_exit_interval_seconds", 1))
        if open_trades is None:
            open_trades = sum(1 for trade in self._open_trades()
                              if trade["state"] in ("open", "closing"))
        capacity = float(self._config.get(
            "broker.rate_limits.quote_calls_per_30s", 30)) / 30.0
        if capacity <= 0:
            return configured
        refresh = 4.0 / max(1.0, float(self._config.get("runtime.tick_seconds", 15)))
        available = max(capacity - refresh, capacity / 4)
        per_tick = 2 if open_trades else 0
        needed = per_tick / max(configured, 1e-9)
        if needed <= available:
            return configured
        interval = round(max(configured, per_tick / available), 2)
        if self._degraded_interval != interval:
            self._degraded_interval = interval
            log.warning(
                "managed watcher degraded to %.2fs (batched quote+position reads "
                "need %.2f calls/s, %.2f/s available after the portfolio refresh): %s",
                interval, needed, available, PROTECTION_WARNING)
        return interval

    def poll(self) -> dict[str, Any]:
        """One watcher tick: reconcile entry fills, then manage open brackets."""
        now = self._now()
        if not self._calendar.is_regular_session(now):
            return {"status": "outside_session",
                    "open_trades": sum(1 for t in self._open_trades()
                                       if t["state"] in ("open", "closing"))}
        interval = self.effective_quote_interval()
        if (self._last_poll is not None
                and (now - self._last_poll).total_seconds() < interval):
            return {"status": "throttled", "interval_seconds": interval}
        self._last_poll = now
        self._execution.poll_orders()
        trades = self._open_trades()
        states = {trade["trade_id"]: self._current_state(trade["trade_id"])
                  for trade in trades}
        active = [trade for trade in trades
                  if states[trade["trade_id"]] in ("opening", "open", "closing",
                                                   "error", "unknown")]
        prices = positions = None
        if active:
            prices = self._batch_quotes(sorted({t["ticker"] for t in active}))
            positions = self._batch_positions()
        actions = []
        for trade in active:
            trade_id = trade["trade_id"]
            state = states[trade_id]
            if state == "opening":
                trade = self._apply_entry(trade_id)
                state = self._current_state(trade_id)
            ticker = trade["ticker"]
            # a ticker absent from a successful position read is flat, not unknown
            position = (positions.get(ticker, 0.0)
                        if positions is not None else None)
            if state == "open":
                actions.append(self._manage_open(
                    self._latest(trade_id), position=position,
                    price=prices.get(ticker) if prices is not None else None))
            elif state == "closing":
                actions.append(self._advance_close(self._latest(trade_id),
                                                   position=position))
            elif state in ("error", "unknown"):
                actions.append(self._recover_trade(trade_id))
        if actions and self._execution.on_activity is not None:
            self._execution.on_activity()
        return {"status": "ok", "interval_seconds": interval, "actions": actions}

    def _manage_open(self, trade: dict[str, Any],
                     position: float | None | object = _UNCHECKED,
                     price: float | None | object = _UNCHECKED) -> dict[str, Any]:
        trade_id = trade["trade_id"]
        ticker = trade["ticker"]
        if position is _UNCHECKED:
            position = self._position_qty(ticker)
        if price is _UNCHECKED:
            price = self._quote_price(ticker)
        if position is None:
            self._execution.block_ticker(ticker, "position unavailable while managing")
            return {"trade_id": trade_id, "action": "position_unavailable"}
        held = self._held(trade, position)
        if held == 0:
            return self._finish(trade_id, "position flat (external)")
        if held < 0:
            self._execution.block_ticker(ticker, "broker position is on the opposite side")
            self._alert(f"{ticker}: broker position {position:g} is opposite the "
                        f"{trade.get('side')} trade — no exit submitted; entries "
                        f"blocked until reconciled")
            return {"trade_id": trade_id, "action": "position_opposite"}
        live = self._live_exit_legs(trade_id)
        if any(leg["state"] == "unknown" for leg in live):
            self._mark_unknown(trade_id, "live exit leg unknown")
            return {"trade_id": trade_id, "action": "unknown_exit"}
        if live:
            return {"trade_id": trade_id, "action": "exit_live",
                    "legs": [leg["leg"] for leg in live]}
        if self._execution.has_pending_exit(ticker, self._exit_side(trade)):
            # a leg-less preempt exit (e.g. queued MOO) already owns the shares
            return {"trade_id": trade_id, "action": "exit_pending"}
        if trade.get("force_exit"):
            # kill/flatten whose entry cancel failed: exit the late fill
            return self._submit_exit(trade, "time_exit", str(trade["force_exit"]),
                                     position, reference=price)
        now = self._now()
        close_dt = self._session_close(now)
        leg = reason = None
        if close_dt is not None and now >= close_dt - self._buffer():
            leg, reason = "time_exit", "session close buffer"
        elif trade.get("deadline") and now >= parse_utc(trade["deadline"]):
            leg, reason = "time_exit", "time stop"
        else:
            if price is None:
                return {"trade_id": trade_id, "action": "quote_unavailable"}
            stop, target = trade.get("actual_stop"), trade.get("actual_target")
            short = trade.get("side") == "sell"
            if stop is not None and (price >= stop if short else price <= stop):
                leg, reason = "stop", "stop level"
            elif target is not None and (price <= target if short
                                         else price >= target):
                leg, reason = "target", "target level"
        if leg is None:
            return {"trade_id": trade_id, "action": "hold"}
        return self._submit_exit(trade, leg, reason, position, reference=price)

    def _submit_exit(self, trade: dict[str, Any], leg: str, reason: str,
                     position: float | None,
                     reference: float | None = None) -> dict[str, Any]:
        trade_id = trade["trade_id"]
        ticker = trade["ticker"]
        if not self._calendar.is_regular_session(self._now()):
            self._alert(f"{ticker}: {leg} exit deferred outside the regular session")
            return {"trade_id": trade_id,
                    "action": "exit_deferred_outside_session", "leg": leg}
        if position is None:
            # Unknown position: never submit an uncapped exit.
            self._execution.block_ticker(ticker, "position unavailable during exit")
            self._alert(f"{ticker}: {leg} exit skipped — position unavailable; "
                        f"entries blocked")
            return {"trade_id": trade_id, "action": "position_unavailable",
                    "leg": leg}
        held = self._held(trade, position)
        if held is None:
            self._execution.block_ticker(ticker, "position unavailable during exit")
            return {"trade_id": trade_id, "action": "position_unavailable",
                    "leg": leg}
        if held < 0:
            self._execution.block_ticker(ticker, "broker position is on the opposite side")
            self._alert(f"{ticker}: {leg} exit skipped — broker position "
                        f"{position:g} is opposite the trade; entries blocked")
            return {"trade_id": trade_id, "action": "position_opposite", "leg": leg}
        exit_filled = self._exit_filled(trade_id)
        filled = float(trade["filled_quantity"])
        if held > filled - exit_filled:
            # The partial-entry cancel race leaves the unfilled entry remainder
            # live; once it fills the broker holds more than the trade recorded.
            adopted = exit_filled + held
            if adopted > float(trade["entry_quantity"]) + 1e-9:
                self._execution.block_ticker(
                    ticker, "broker position exceeds the trade quantity")
                self._alert(f"{ticker}: {leg} exit skipped — broker position "
                            f"{held} exceeds the unexited trade quantity; "
                            f"entries blocked")
                return {"trade_id": trade_id, "action": "position_unreconciled",
                        "leg": leg}
            filled = adopted
            self._save(trade_id, filled_quantity=filled)
        remaining = filled - exit_filled
        quantity = min(remaining, held)
        if quantity <= 0:
            return self._finish(trade_id, reason)
        if self._current_state(trade_id) == "open":
            self._save(trade_id, exit_reason=reason)
            self._transition(trade_id, "closing", f"{reason} exit submitted ({leg})")
        reference = (reference or self._quote_price(ticker)
                     or trade.get("entry_price") or trade.get("planned_target"))
        if not reference:
            self._alert(f"{ticker}: no reference price for {leg} exit")
            return {"trade_id": trade_id, "action": "no_reference"}
        exit_side = self._exit_side(trade)
        result = self._execution.submit_leg(
            trade_id=trade_id, leg=leg, ticker=ticker, side=exit_side,
            quantity=quantity, reference_price=float(reference), priority="risk",
            # gate 3 pending: no reduce-only; the quantity is capped to the
            # reconciled position instead (never flip through zero).
            reason=f"{reason} ({leg})", order_type="market",
            protection_mode="managed", reduce_only=False)
        leg_ids = dict(trade.get("leg_client_ids") or {})
        leg_ids[leg] = result["client_order_id"]
        self._save(trade_id, leg_client_ids=leg_ids)
        outcome = result["outcome"]
        if outcome == "unknown":
            self._mark_unknown(trade_id, f"{leg} exit leg unknown")
            return {"trade_id": trade_id, "action": "unknown_exit", "leg": leg}
        if outcome in ("rejected", "no_quantity", "recovery_pending",
                       "blocked_unknown", "paused", "no_reference_price"):
            self._transition(trade_id, "error", f"{leg} exit not submitted: {outcome}")
            self._alert(f"{ticker}: {leg} exit submission failed ({outcome}) — "
                        f"trade marked error; recovery will reconcile/flatten")
            return {"trade_id": trade_id, "action": "exit_failed", "leg": leg,
                    "outcome": outcome}
        return self._advance_close(self._latest(trade_id))

    def _advance_close(self, trade: dict[str, Any],
                       position: float | None = None) -> dict[str, Any]:
        trade_id = trade["trade_id"]
        ticker = trade["ticker"]
        if position is None:
            position = self._position_qty(ticker)
        live = self._live_exit_legs(trade_id)
        if any(leg["state"] == "unknown" for leg in live):
            self._mark_unknown(trade_id, "live exit leg unknown during close")
            return {"trade_id": trade_id, "action": "unknown_exit"}
        held = self._held(trade, position)
        if held == 0:
            return self._finish(trade_id, trade.get("exit_reason") or "position flat")
        if held is not None and held < 0:
            self._execution.block_ticker(ticker, "broker position is on the opposite side")
            self._alert(f"{ticker}: broker position is opposite the closing trade — "
                        f"no exit submitted; entries blocked")
            return {"trade_id": trade_id, "action": "position_opposite"}
        if live:
            return {"trade_id": trade_id, "action": "closing",
                    "legs": [leg["leg"] for leg in live]}
        if self._execution.has_pending_exit(ticker, self._exit_side(trade)):
            # a leg-less preempt exit (e.g. queued MOO) already owns the shares
            return {"trade_id": trade_id, "action": "closing", "pending": True}
        # no live exit and still holding: resubmit the deterministic exit
        return self._submit_exit(trade, "time_exit",
                                 trade.get("exit_reason") or "reconcile remaining position",
                                 position)

    def _mark_unknown(self, trade_id: str, reason: str) -> None:
        trade = self._latest(trade_id)
        self._execution.block_ticker(trade["ticker"], reason)
        self._unresolved.add(trade["ticker"])
        self._alert(f"{trade['ticker']}: {reason} — entries blocked until reconciled")
        state = self._current_state(trade_id)
        if state in ("opening", "open", "closing"):
            self._transition(trade_id, "unknown", reason)

    def _finish(self, trade_id: str, reason: str) -> dict[str, Any]:
        trade = self._latest(trade_id)
        ticker = trade["ticker"]
        state = self._current_state(trade_id)
        if state == "open":
            self._save(trade_id, exit_reason=reason)
            self._transition(trade_id, "closing", f"position flat: {reason}")
        elif state in ("error", "unknown"):
            if not trade.get("exit_reason"):
                self._save(trade_id, exit_reason=reason)
            self._transition(trade_id, "closing", f"position flat: {reason}")
        if self._current_state(trade_id) != "closing":
            return {"trade_id": trade_id, "action": "not_closing"}
        # A trade may only be closed when no sell of its own is still live.
        for leg in self._live_exit_legs(trade_id):
            self._execution.cancel_client_order(
                leg["client_order_id"], f"finish: {reason}")
        if self._execution.has_pending_exit(ticker, self._exit_side(trade)):
            # a preempt exit queued as MOO would trade shares this trade no
            # longer holds once the position reconciles to zero
            self._execution.cancel_ticker_exits(ticker, f"finish: {reason}",
                                                self._exit_side(trade))
            if self._execution.has_pending_exit(ticker, self._exit_side(trade)):
                self._execution.block_ticker(ticker, "pending exits remain at finish")
                self._unresolved.add(ticker)
                self._alert(f"{ticker}: cannot finish {trade_id} — pending exits "
                            f"remain; entries stay blocked")
                return {"trade_id": trade_id, "action": "not_closing",
                        "reason": "pending exits remain"}
        live = self._live_exit_legs(trade_id)
        if live:
            self._execution.block_ticker(ticker, "live exit legs remain at finish")
            self._unresolved.add(ticker)
            self._alert(f"{ticker}: cannot finish {trade_id} — live exit legs remain "
                        f"{[leg['leg'] for leg in live]}; entries stay blocked")
            return {"trade_id": trade_id, "action": "not_closing",
                    "reason": "live exit legs remain"}
        entry = self._execution.leg_status(trade_id, "entry")
        if entry is not None and entry["state"] in ("submitted", "accepted",
                                                    "partially_filled"):
            # a cancel that failed at the kill leaves the entry remainder live:
            # its late fill would otherwise land on a closed, untracked trade
            self._execution.cancel_client_order(entry["client_order_id"],
                                                f"finish: {reason}")
            entry = self._execution.leg_status(trade_id, "entry")
            if entry is not None and entry["state"] in ("submitted", "accepted",
                                                        "partially_filled"):
                return {"trade_id": trade_id, "action": "not_closing",
                        "reason": "live entry leg remains"}
        fees = 0.0
        gross_pnl = 0.0
        exit_qty = 0.0
        exit_leg = None
        exit_leg_qty = 0.0
        entry_price = trade.get("entry_price")
        short = trade.get("side") == "sell"

        def leg_pnl(status: dict[str, Any], filled: float) -> float:
            # short: (entry - cover) * qty; long: (exit - entry) * qty
            if entry_price is None or status["avg_fill_price"] is None:
                return 0.0
            move = float(status["avg_fill_price"]) - entry_price
            return (-move if short else move) * filled

        for leg in ("stop", "target", "time_exit"):
            status = self._execution.leg_status(trade_id, leg)
            if status is None:
                continue
            if status["fees"] is not None:
                fees += float(status["fees"])
            filled = float(status["filled_qty"] or 0.0)
            if filled <= 0:
                continue
            exit_qty += filled
            gross_pnl += leg_pnl(status, filled)
            if filled > exit_leg_qty:
                exit_leg_qty, exit_leg = filled, leg
        preempt_did = trade.get("preempt_decision_id")
        if preempt_did:
            # A preempt exit is decision-scoped (no bracket leg): include its
            # closing-order fills or risk/operator exits lose their P&L.
            for order in self._store.query(type="order", limit=10000):
                if (order.payload.get("decision_id") != preempt_did
                        or order.payload.get("side") != self._exit_side(trade)):
                    continue
                transitions = self._store.query(type="order_transition",
                                                subject=order.id, limit=10000)
                filled = max((float(t.payload.get("filled_qty") or 0.0)
                              for t in transitions), default=0.0)
                if filled <= 0:
                    continue
                avg = next((t.payload.get("avg_fill_price") for t in transitions
                            if t.payload.get("avg_fill_price") is not None), None)
                order_fees = next((t.payload.get("fees") for t in transitions
                                   if t.payload.get("fees") is not None), None)
                exit_qty += filled
                gross_pnl += leg_pnl({"avg_fill_price": avg}, filled)
                if order_fees is not None:
                    fees += float(order_fees)
        entry = self._execution.leg_status(trade_id, "entry")
        if entry is not None and entry["fees"] is not None:
            fees += float(entry["fees"])
        if entry_price is not None and exit_qty > 0:
            exit_price = (entry_price - gross_pnl / exit_qty if short
                          else entry_price + gross_pnl / exit_qty)
            realized_pnl = gross_pnl - fees
        else:
            exit_price = None
            realized_pnl = None
        risk = trade.get("actual_risk_usd")
        realized_r = (realized_pnl / risk
                      if realized_pnl is not None and risk else None)
        leg_ids = dict(trade.get("leg_client_ids") or {})
        if exit_leg is not None:
            status = self._execution.leg_status(trade_id, exit_leg)
            if status is not None:
                leg_ids[exit_leg] = status["client_order_id"]
        self._save(trade_id, exit_reason=reason, exit_price=exit_price,
                   fees=fees, realized_pnl=realized_pnl, realized_r=realized_r,
                   leg_client_ids=leg_ids)
        self._transition(trade_id, "closed",
                         f"broker position reconciled to zero: {reason}")
        self._release_ticker(trade_id, ticker)
        return {"trade_id": trade_id, "action": "closed", "reason": reason,
                "exit_price": exit_price, "realized_r": realized_r}

    def _release_ticker(self, trade_id: str, ticker: str) -> None:
        """Unblock a ticker only when no other live trade shares it."""
        for other in self._open_trades():
            if other["trade_id"] == trade_id or other.get("ticker") != ticker:
                continue
            if self._current_state(other["trade_id"]) in (
                    "opening", "open", "closing", "error", "unknown"):
                return
        self._unresolved.discard(ticker)
        self._execution.unblock_ticker(ticker)

    # -- recovery -----------------------------------------------------------------

    def _recover_trade(self, trade_id: str) -> dict[str, Any]:
        """Resolve an error/unknown trade: adopt a filled entry, otherwise
        cancel; unresolved protection is alerted and flattened."""
        trade = self._latest(trade_id)
        ticker = trade["ticker"]
        if self._execution.leg_status(trade_id, "entry") is None:
            state = self._current_state(trade_id)
            if state in ("opening", "error", "unknown"):
                self._transition(trade_id, "cancelled",
                                 "no entry leg in the ledger; nothing reached the broker")
                self._release_ticker(trade_id, ticker)
                return {"trade_id": trade_id, "action": "cancelled"}
            return {"trade_id": trade_id, "action": state}
        trade = self._apply_entry(trade_id)
        state = self._current_state(trade_id)
        if state == "unknown":
            position = self._position_qty(ticker)
            if position is None:
                return {"trade_id": trade_id, "action": "unresolved"}
            held = self._held(trade, position)
            if held == 0:
                if self._exit_filled(trade_id) > 0:
                    # The exit filled but its response was lost: keep the P&L.
                    reason = (trade.get("exit_reason")
                              or "recovery: unknown exit filled")
                    if not trade.get("exit_reason"):
                        self._save(trade_id, exit_reason=reason)
                    self._transition(trade_id, "closing",
                                     "unknown trade resolved to a filled exit")
                    return self._finish(trade_id, reason)
                self._transition(trade_id, "cancelled",
                                 "unknown entry resolved to no position")
                self._release_ticker(trade_id, ticker)
                return {"trade_id": trade_id, "action": "cancelled"}
            if held < 0:
                self._execution.block_ticker(
                    ticker, "broker position is on the opposite side")
                self._alert(f"{ticker}: recovery found a position opposite the "
                            f"{trade.get('side')} trade — entries blocked until "
                            f"an operator reconciles it")
                return {"trade_id": trade_id, "action": "position_opposite"}
            return self._flatten_unresolved(trade, held)
        if state == "error":
            position = self._position_qty(ticker)
            if position is None:
                return {"trade_id": trade_id, "action": "unresolved"}
            held = self._held(trade, position)
            if held == 0:
                return self._finish(trade_id, "recovery: position flat")
            if held < 0:
                self._execution.block_ticker(
                    ticker, "broker position is on the opposite side")
                return {"trade_id": trade_id, "action": "position_opposite"}
            self._transition(trade_id, "open", "recovery re-armed the bracket")
            return self._manage_open(self._latest(trade_id))
        if state == "open":
            position = self._position_qty(ticker)
            if position is None:
                return {"trade_id": trade_id, "action": "unresolved"}
            held = self._held(trade, position)
            if held == 0:
                return self._finish(trade_id, "recovery: position flat")
            if held < 0:
                self._execution.block_ticker(
                    ticker, "broker position is on the opposite side")
                return {"trade_id": trade_id, "action": "position_opposite"}
            # Managed mode rests nothing at the broker; the stored levels make
            # the posture known, so re-arm rather than flatten a healthy trade.
            return {"trade_id": trade_id, "action": "rearmed"}
        return {"trade_id": trade_id, "action": state}

    def _flatten_unresolved(self, trade: dict[str, Any],
                            held: float) -> dict[str, Any]:
        trade_id = trade["trade_id"]
        ticker = trade["ticker"]
        live = self._live_exit_legs(trade_id)
        if any(leg["state"] == "unknown" for leg in live):
            # An exit whose response was lost may still be live at the broker;
            # a second full-size exit could fill twice and flip the position.
            self._mark_unknown(trade_id, "unresolved exit leg unknown; no duplicate exit")
            return {"trade_id": trade_id, "action": "unknown_exit"}
        if live:
            return {"trade_id": trade_id, "action": "exit_live",
                    "legs": [leg["leg"] for leg in live]}
        self._execution.block_ticker(ticker, "unresolved protection")
        self._unresolved.add(ticker)
        self._alert(f"{ticker}: unresolved protection — flattening {held:g} shares")
        if float(trade.get("filled_quantity") or 0.0) < held:
            # The entry state was unknown: adopt the broker position so the
            # capped exit below can close exactly what the account holds.
            self._save(trade_id, filled_quantity=min(held,
                                                     float(trade["entry_quantity"])))
        if self._current_state(trade_id) == "open":
            self._save(trade_id, exit_reason="recovery: unresolved protection")
            self._transition(trade_id, "closing",
                             "recovery flatten of unresolved protection")
        elif self._current_state(trade_id) == "unknown":
            self._transition(trade_id, "closing",
                             "recovery flatten of unknown trade")
        return self._submit_exit(self._latest(trade_id), "time_exit",
                                 "recovery: unresolved protection",
                                 -held if trade.get("side") == "sell" else held)

    def recover(self) -> dict[str, Any]:
        """Startup reconciliation: every open trade must reach a known exit
        posture before entries unlock; unresolved ones are flattened."""
        report: dict[str, Any] = {"trades": [], "unresolved": [], "blocked_tickers": []}
        for trade in self._open_trades():
            trade_id = trade["trade_id"]
            state = self._current_state(trade_id)
            if state in ("closed", "cancelled"):
                continue
            position = self._position_qty(trade["ticker"])
            if position is None:
                self._execution.block_ticker(trade["ticker"], "position unavailable at recovery")
                report["unresolved"].append(trade_id)
                continue
            if state == "opening":
                self._apply_entry(trade_id)
                state = self._current_state(trade_id)
            action = self._recover_trade(trade_id) if state not in ("open", "closing") \
                else self._recover_known_posture(trade_id, state, position)
            report["trades"].append({"trade_id": trade_id, "from_state": state,
                                     "action": action.get("action")})
            if self._current_state(trade_id) in ("error", "unknown"):
                report["unresolved"].append(trade_id)
        report["blocked_tickers"] = sorted(self._execution.blocked_tickers)
        return report

    def _recover_known_posture(self, trade_id: str, state: str,
                               position: float) -> dict[str, Any]:
        trade = self._latest(trade_id)
        held = self._held(trade, position)
        if held == 0:
            return self._finish(trade_id, "recovery: position flat")
        if held is not None and held < 0:
            self._execution.block_ticker(trade["ticker"],
                                         "broker position is on the opposite side")
            self._alert(f"{trade['ticker']}: recovery found a position opposite "
                        f"the trade — entries blocked until an operator reconciles it")
            return {"trade_id": trade_id, "action": "position_opposite"}
        if state == "closing":
            return self._advance_close(trade)
        live = self._live_exit_legs(trade_id)
        if any(leg["state"] == "unknown" for leg in live):
            self._mark_unknown(trade_id, "unknown exit leg at recovery")
            return {"trade_id": trade_id, "action": "unresolved"}
        if live:
            return {"trade_id": trade_id, "action": "posture_known"}
        # Managed mode rests nothing at the broker: re-arm the watcher. The
        # stored actual stop/target make the exit posture known.
        return {"trade_id": trade_id, "action": "rearmed"}

    # -- precedence ---------------------------------------------------------------

    def preempt(self, ticker: str, *, reason: str, priority: str = "risk"
                ) -> dict[str, Any]:
        """Risk/flatten/kill precedence (§12.6): cancel affected legs, record
        outcomes, submit a deterministic exit through the risk-priority gate.
        Never double-sells: a still-live exit leg, a failed cancel, or an
        unknown broker position refuses the exit with an alert instead."""
        outcomes: list[dict[str, Any]] = []
        for trade in self._open_trades():
            if trade["ticker"] != ticker:
                continue
            trade_id = trade["trade_id"]
            state = self._current_state(trade_id)
            if state in ("closed", "cancelled"):
                continue
            if state == "opening":
                # A resting entry order must die before the flatten: otherwise
                # it fills later and re-arms an unprotected position.
                entry = self._execution.leg_status(trade_id, "entry")
                entry_cancelled = False
                if entry is not None and entry["state"] in (
                        "submitted", "accepted", "partially_filled", "unknown"):
                    entry_cancelled = self._execution.cancel_client_order(
                        entry["client_order_id"], f"preempt: {reason}")
                    if not entry_cancelled:
                        self._execution.block_ticker(
                            ticker, f"preempt: resting entry cancel failed ({reason})")
                        self._alert(f"{ticker}: preempt could not cancel the resting "
                                    f"entry ({reason}) — entries blocked")
                        # the entry may still fill: flatten it the moment it opens
                        self._save(trade_id, force_exit=reason)
                self._apply_entry(trade_id)
                state = self._current_state(trade_id)
                if state in ("closed", "cancelled"):
                    outcomes.append({"trade_id": trade_id, "quantity": 0,
                                     "cancelled_legs": 1 if entry_cancelled else 0,
                                     "live_after_cancel": 0})
                    continue
                if state in ("error", "unknown"):
                    self._recover_trade(trade_id)
                    state = self._current_state(trade_id)
            elif state in ("error", "unknown", "closing"):
                self._recover_trade(trade_id)
                state = self._current_state(trade_id)
            live_before = self._live_exit_legs(trade_id)
            self._execution.cancel_ticker_exits(ticker, reason,
                                                self._exit_side(self._latest(trade_id)))
            live_after = self._live_exit_legs(trade_id)
            if live_after:
                # The still-live leg owns its unfilled remainder: submitting a
                # second sell now would oversell once that leg fills.
                self._alert(
                    f"{ticker}: cancel failed for "
                    f"{[leg['leg'] for leg in live_after]} — refusing the preempt "
                    f"exit; entries blocked")
                self._execution.block_ticker(
                    ticker, f"preempt: cancel failed for "
                            f"{[leg['leg'] for leg in live_after]} ({reason})")
                outcomes.append({"trade_id": trade_id, "quantity": 0,
                                 "cancelled_legs": len(live_before),
                                 "live_after_cancel": len(live_after),
                                 "refused": "live_exit_legs"})
                continue
            position = self._position_qty(ticker)
            if position is None:
                # Unknown position: never submit an uncapped sell.
                self._alert(f"{ticker}: preempt cannot size the exit — position "
                            f"unavailable; entries blocked")
                self._execution.block_ticker(ticker, "preempt: position unavailable")
                outcomes.append({"trade_id": trade_id, "quantity": 0,
                                 "cancelled_legs": len(live_before),
                                 "live_after_cancel": len(live_after),
                                 "refused": "position_unavailable"})
                continue
            trade = self._latest(trade_id)
            held = self._held(trade, position)
            if held < 0:
                self._execution.block_ticker(
                    ticker, "preempt: broker position is on the opposite side")
                self._alert(f"{ticker}: preempt skipped — broker position is "
                            f"opposite the trade; entries blocked")
                outcomes.append({"trade_id": trade_id, "quantity": 0,
                                 "cancelled_legs": len(live_before),
                                 "live_after_cancel": len(live_after),
                                 "refused": "position_opposite"})
                continue
            remaining = max(0.0, float(trade["filled_quantity"])
                            - self._exit_filled(trade_id))
            quantity = min(held, remaining)
            if held == 0:
                self._finish(trade_id, reason)
                outcomes.append({"trade_id": trade_id, "quantity": 0,
                                 "cancelled_legs": len(live_before),
                                 "live_after_cancel": 0})
                continue
            if quantity <= 0:
                # The ledger believes the trade exited but the broker still
                # holds shares: adopt them exactly as _submit_exit does.
                exit_filled = self._exit_filled(trade_id)
                if exit_filled + held > float(trade["entry_quantity"]) + 1e-9:
                    self._execution.block_ticker(
                        ticker, "preempt: broker position exceeds the trade quantity")
                    self._alert(f"{ticker}: preempt skipped — broker position "
                                f"{held} exceeds the unexited trade quantity; "
                                f"entries blocked")
                    outcomes.append({"trade_id": trade_id, "quantity": 0,
                                     "cancelled_legs": len(live_before),
                                     "live_after_cancel": len(live_after),
                                     "refused": "position_exceeds_trade"})
                    continue
                self._save(trade_id, filled_quantity=exit_filled + held)
                quantity = held
            decision_id = self._execution.author_exit(
                ticker, quantity, priority=priority, reason=reason,
                producer="bracket_manager", side=self._exit_side(trade))
            self._save(trade_id, preempt_decision_id=decision_id)
            if self._current_state(trade_id) == "open":
                self._save(trade_id, exit_reason=reason)
                self._transition(trade_id, "closing", f"preempted: {reason}")
            drained = self._execution.drain()
            if self._position_qty(ticker) == 0:
                self._finish(trade_id, reason)
            outcomes.append({"trade_id": trade_id, "decision_id": decision_id,
                             "quantity": quantity,
                             "cancelled_legs": len(live_before),
                             "live_after_cancel": len(live_after),
                             "drained": drained})
        return {"ticker": ticker, "reason": reason, "outcomes": outcomes}

    # -- operator/status view ------------------------------------------------------

    def entries_blocked(self) -> bool:
        return bool(self._unresolved) or bool(self._execution.blocked_tickers)

    def state(self) -> dict[str, Any]:
        open_trades = [trade for trade in self._open_trades()
                       if trade["state"] in ("opening", "open", "closing")]
        return {
            "protection_mode": "managed",
            "crash_exposure": True,
            "warning": PROTECTION_WARNING if open_trades else None,
            "open_trades": len(open_trades),
            "unresolved_tickers": sorted(self._unresolved),
            "entries_blocked": self.entries_blocked(),
            "quote_interval_seconds": self.effective_quote_interval(len(open_trades)),
        }
