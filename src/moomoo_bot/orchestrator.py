"""Orchestrator, decision agents, critic loop, decision lifecycle, thesis log,
cost governor (PRD §7/§8/§11/§12/§14, plan S12).

Implements S9's CycleRunner protocol. Agents only ever receive an application-
built context dict and return structured results — they are never handed the
execution engine or config write access, so they cannot place orders or edit
config (§7). Budgets are independent allowances enforced as legal state
transitions (§14): one critic pass, one revision, one schema repair, transport
retries — none consumes another. A failed cycle never auto-requeues.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .baskets import BasketManager, BasketSnapshot
from .calendar import MarketCalendar, resolve_et_schedule
from .clock import now_utc, parse_utc, to_et, to_utc_iso
from .config import ConfigSnapshot
from .correlation import latest_clusters, look_through_weights
from .interpret import AgentError, QcaClient
from .portfolio import PortfolioState
from .ranking import latest_rows, primary_basket
from .risk import aggregate_risk
from .sizing import (ADD_FLOOR_PERCENTILE, EXIT_REVIEW_PERCENTILE, SizingContext,
                     size_position)
from .store import retrieval
from .store.decision_log import append_transition, create_decision, current_state
from .store.schemas import TERMINAL_DECISION_STATES, SchemaError, Thesis
from .store.store import EvidenceStore
from .triggers import CycleInput, is_safety_critical
from .validation import ProposalValidator, validate_agent_output

log = logging.getLogger(__name__)


class _CycleBudgetExceeded(Exception):
    """The cycle's own token allowance (§12) is spent — abandon, don't dispatch."""


_STOP = object()  # critic loop says: do not validate this cycle


def _coerce_analyst_drift(role: str, result: Any) -> Any:
    """Live drift (soak 2026-11-19): fundamental factor lists arrive as plain
    strings. Wrap them in the contract shape instead of paying an LLM repair."""
    if role != "fundamental_analyst" or not isinstance(result, dict):
        return result
    out = dict(result)
    for key in ("positive_factors", "negative_factors"):
        items = out.get(key)
        if isinstance(items, list):
            out[key] = [{"factor": item, "evidence_ids": []} if isinstance(item, str)
                        else item for item in items]
    return out


@dataclass
class _Cycle:
    """Per-cycle state: pinned config, allowance, and per-role usage (§12)."""

    decision_id: str
    ticker: str
    cycle_id: str
    config: ConfigSnapshot
    timeout: float
    budget: int | None
    available_evidence_ids: list[str]
    tokens: int = 0
    per_role: dict[str, int] = field(default_factory=dict)
    entry_anchor: dict[str, Any] | None = None   # P7 deterministic exposure
    reference_price: float | None = None


class ContextBuilder:
    """§7/§12: evidence + interpretations + features + portfolio + prior thesis
    + current risk level, with the effective-config hash + values embedded.
    No credential or account identifier ever enters the context (§17.3)."""

    def __init__(self, store: EvidenceStore, portfolio: PortfolioState, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._portfolio = portfolio
        self._now = now

    def build(self, cycle: CycleInput, config: ConfigSnapshot) -> dict[str, Any]:
        ticker = cycle.ticker
        snap = self._portfolio.snapshot()
        features = self._store.latest("feature_snapshot", subject=ticker)
        thesis = self._store.latest("thesis", subject=ticker)
        R, scores = aggregate_risk(self._store, ticker, self._now(), config)
        # `feature_snapshot` is the DAILY record; a bar-close entry cycle must see
        # the bar it was triggered on and the quote it will be priced against.
        quote = snap.quotes.get(ticker) if snap is not None else None
        rows = latest_rows(self._store, [ticker])
        portfolio_facts = None
        if snap is not None:
            portfolio_facts = {
                "as_of": snap.as_of.isoformat(), "state_version": snap.state_version,
                "cash": snap.account.cash, "equity": snap.account.equity,
                "market_val": snap.account.market_val,
                "positions": [{"ticker": p.ticker, "quantity": p.quantity,
                               "market_val": p.market_val, "avg_cost": p.avg_cost}
                              for p in snap.positions],
                "fresh": snap.is_fresh(self._now(), config.get("state.state_stale_seconds", 60)),
            }
        return {
            "cycle_id": cycle.cycle_id, "ticker": ticker, "lane": cycle.lane,
            "config": config.as_dict(),
            "evidence": retrieval.search_evidence(self._store, ticker=ticker, limit=50),
            "interpretations": retrieval.get_evidence(self._store, cycle.interpretation_ids),
            "features": features.payload if features else None,
            "features_id": features.id if features else None,
            "quote": ({"price": quote.price, "volume": quote.volume,
                       "as_of": to_utc_iso(quote.timestamp), "quote_type": quote.quote_type}
                      if quote is not None else None),
            "leaderboard": rows[0].as_dict() if rows else None,
            "portfolio": portfolio_facts,
            "prior_thesis": thesis.payload if thesis else None,
            "risk_level": R,
            "risk_observations": {k: {"score": v["score"], "risk_type": v["risk_type"]}
                                  for k, v in scores.items()},
        }


def horizon_review_deadline(horizon: str, now: datetime,
                            config: ConfigSnapshot) -> datetime | None:
    """Map the agent's free-text horizon onto a re-check deadline. Unparseable
    text falls into the day bucket so no position escapes the check."""
    text = (horizon or "").strip().lower()
    if not text:
        return None
    if text in ("h", "hr", "hrs") or any(
            k in text for k in ("hour", "intraday", "session", "cycle")):
        return now + timedelta(hours=float(config.get("reviews.horizon_review.hours", 4)))
    if text in ("w", "wk", "wks") or "week" in text or "month" in text:
        return now + timedelta(days=float(config.get("reviews.horizon_review.weeks", 14)))
    return now + timedelta(days=float(config.get("reviews.horizon_review.days", 3)))


class ThesisLog:
    """§11: append-only active/invalidated/superseded lifecycle. Invalidation
    records which condition fired + against which evidence; an invalidated
    thesis whose position is still open is flagged, not silently inconsistent."""

    def __init__(self, store: EvidenceStore, portfolio: PortfolioState, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._portfolio = portfolio
        self._now = now

    def active(self, ticker: str):
        rec = self._store.latest("thesis", subject=ticker)
        if rec is not None and rec.payload.get("status") == "active":
            return rec
        return None

    def record(self, payload: dict[str, Any], decision_id: str,
               config: ConfigSnapshot) -> str:
        ticker = payload["ticker"]
        prior = self.active(ticker)
        deadline = horizon_review_deadline(payload.get("horizon", ""), self._now(), config)
        thesis = Thesis(
            ticker=ticker, thesis_text=payload["thesis"], assumptions=[],
            supporting_evidence_ids=list(payload.get("thesis_evidence_ids", [])),
            invalidation_conditions=[payload["invalidation"]], status="active",
            horizon=payload.get("horizon", ""),
            review_by=to_utc_iso(deadline) if deadline else None,
        )
        return self._store.append(
            "thesis", thesis.to_payload(), producer="orchestrator", subject=ticker,
            supersedes=prior.id if prior else None, recorded_at=self._now(),
            links=[{"rel": "decision", "id": decision_id}],
        )

    def invalidate(self, ticker: str, condition: str, evidence_ids: list[str]) -> str | None:
        prior = self.active(ticker)
        if prior is None:
            return None
        thesis = Thesis(
            ticker=ticker, thesis_text=prior.payload["thesis_text"],
            assumptions=list(prior.payload.get("assumptions", [])),
            supporting_evidence_ids=list(prior.payload.get("supporting_evidence_ids", [])),
            invalidation_conditions=list(prior.payload.get("invalidation_conditions", [])),
            status="invalidated", invalidated_by=condition,
            invalidation_evidence_ids=evidence_ids,
            horizon=prior.payload.get("horizon", ""),
            review_by=prior.payload.get("review_by"),
        )
        tid = self._store.append(
            "thesis", thesis.to_payload(), producer="orchestrator", subject=ticker,
            supersedes=prior.id, recorded_at=self._now(),
        )
        snap = self._portfolio.snapshot()
        open_qty = next((p.quantity for p in snap.positions if p.ticker == ticker), 0.0) if snap else 0.0
        if open_qty > 0:
            log.warning("invalidated-but-open thesis flag: %s position qty=%s still open", ticker, open_qty)
            self._store.append("thesis_update",
                               {"thesis_id": tid, "ticker": ticker, "flag": "invalidated_but_open",
                                "open_quantity": open_qty, "condition": condition},
                               producer="orchestrator", subject=ticker, recorded_at=self._now())
        return tid


class Orchestrator:
    """S9 CycleRunner implementation. Sequences analysts → research-and-decision
    → critic (one revision) → validation → approval → S11 hand-off."""

    def __init__(self, store: EvidenceStore, config: Any, client: QcaClient,
                 portfolio: PortfolioState, validator: ProposalValidator,
                 execution: Any, calendar: MarketCalendar, *,
                 trigger_engine: Any = None,
                 entry_gate: Callable[[str], str | None] | None = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._client = client
        self._portfolio = portfolio
        self._validator = validator
        self._execution = execution
        self._calendar = calendar
        self._triggers = trigger_engine
        self._entry_gate = entry_gate
        self._now = now
        self._alert = alert
        self._builder = ContextBuilder(store, portfolio, now=now)
        self._thesis = ThesisLog(store, portfolio, now=now)
        self._reviews_fired: set[tuple[str, str]] = set()
        # shortcut: cooldown memory resets on restart; one extra research pass per ticker
        self._research_seen: dict[str, tuple[datetime, frozenset[str]]] = {}

    def _current_config(self) -> ConfigSnapshot:
        # a cycle grabs the snapshot once at start and validates against it for
        # its whole lifetime (§12); hot reload is effective next cycle
        return self._config.current() if hasattr(self._config, "current") else self._config

    # -- cost governor (§12) ---------------------------------------------------------

    def governor(self) -> dict[str, Any]:
        return self._governor(self._current_config())

    def _governor(self, config: ConfigSnapshot) -> dict[str, Any]:
        fraction = self._client.ledger.fraction_used()
        demote_at = float(config.get("budgets.governor_demote_fraction", 0.8))
        demote = fraction >= demote_at
        return {"fraction": fraction, "demote": demote, "critic_large_only": demote,
                "fanout_cap": 1 if demote else None, "allow_new": fraction < 1.0}

    def fanout_cap(self) -> int | None:
        return self.governor()["fanout_cap"]

    # -- CycleRunner ------------------------------------------------------------------

    def run(self, cycle: CycleInput) -> None:
        try:
            self._run(cycle)
        finally:
            if self._triggers is not None:
                try:
                    self._triggers.cycle_done(cycle.cycle_id)
                except ValueError:
                    # run directly (not dequeued through this engine): nothing to clear
                    log.debug("cycle %s was not in flight — no cycle_done needed", cycle.cycle_id)

    def _run(self, cycle: CycleInput) -> None:
        config = self._current_config()
        started_at = self._now()
        gov = self._governor(config)
        if self._triggers is not None:
            self._triggers.demote_fast_lane = gov["demote"]
        evidence_ids = list(dict.fromkeys(cycle.interpretation_ids + cycle.source_item_ids))
        trigger = {"lane": cycle.lane, "cycle_id": cycle.cycle_id, "triggers": cycle.triggers}
        safety_critical = any(is_safety_critical(t) for t in cycle.triggers)
        budget = int(config.get("budgets.per_cycle_token_budget", 150_000))
        if safety_critical:
            # a halt, gap, breach or kill must still finish once the ordinary
            # allowance is spent: a bounded reserve, not an uncapped cycle (§12)
            budget += int(config.get("budgets.safety_cycle_token_reserve", 50_000))
        cyc = _Cycle(
            decision_id="", ticker=cycle.ticker, cycle_id=cycle.cycle_id, config=config,
            timeout=float(config.get("budgets.agent_timeout_seconds", 180)),
            budget=budget,
            available_evidence_ids=list(evidence_ids),
            entry_anchor=next((t for t in cycle.triggers
                               if t.get("kind") == "leaderboard_entry"), None),
        )
        try:
            if not gov["allow_new"] and not safety_critical:
                # an exhausted budget stops discretionary work only: a halt,
                # gap, breach or kill is still handled immediately (§12)
                cyc.decision_id = create_decision(
                    self._store, producer="orchestrator", trigger=trigger,
                    config_snapshot=config.as_dict(), evidence_ids=evidence_ids,
                    ticker=cycle.ticker, recorded_at=started_at)
                self._transition(cyc, "abandoned", actor="orchestrator",
                                 reason="cost governor: token budget exhausted — no new cycles (§12)")
                self._notify(f"Skipped {cycle.ticker}: the AI budget for new "
                             "research is used up — no trade decision made.")
                return

            cooldown = float(config.get("budgets.research_cooldown_seconds", 0))
            reason = self._cooldown_reason(cycle, started_at, cooldown, safety_critical)
            if reason is not None:
                cyc.decision_id = create_decision(
                    self._store, producer="orchestrator", trigger=trigger,
                    config_snapshot=config.as_dict(), evidence_ids=evidence_ids,
                    ticker=cycle.ticker, recorded_at=started_at)
                self._transition(cyc, "abandoned", actor="orchestrator", reason=reason)
                log.info("cycle %s skipped: %s", cycle.cycle_id, reason)
                return
            self._research_seen[cycle.ticker] = (started_at, frozenset(evidence_ids))

            self._invalidate_contradicted(cycle)
            context = self._builder.build(cycle, config)
            cyc.reference_price = context["quote"]["price"] if context["quote"] else None
            cyc.available_evidence_ids = list(dict.fromkeys(
                evidence_ids + [e["id"] for e in context.get("evidence", []) if "id" in e]))
            cyc.decision_id = create_decision(
                self._store, producer="orchestrator", trigger=trigger,
                config_snapshot=config.as_dict(), evidence_ids=evidence_ids,
                ticker=cycle.ticker, recorded_at=started_at)
            try:
                context = {**context, "analyst_outputs": self._run_analysts(cyc, context)}
                raw = self._dispatch(cyc, "research_decision", "propose", context)
            except _CycleBudgetExceeded as exc:
                self._abandon(cyc, f"cost governor: {exc} (§12)")
                return
            except AgentError as exc:
                self._abandon(cyc, f"research agent failed: {exc}")
                return
            if isinstance(raw, dict):
                # §12: the proposal is auditable even when it later fails
                self._append_proposal(cyc, raw)
            try:
                raw = self._critic_loop(cyc, raw, context, gov)
                if raw is not _STOP:
                    self._finish(cyc, raw, started_at)
            except _CycleBudgetExceeded as exc:
                self._abandon(cyc, f"cost governor: {exc} (§12)")
        finally:
            self._persist_usage(cyc)

    def _run_analysts(self, cyc: _Cycle, context: dict) -> dict[str, Any]:
        outputs: dict[str, Any] = {}
        roles = ["news_macro_analyst", "fundamental_analyst"]
        if cyc.config.get("agents.technical_view.enabled", False):
            roles.append("technical_view")
        for role in roles:
            try:
                outputs[role] = self._dispatch(cyc, role, "analyze", context)
            except AgentError as exc:
                # an analyst failure is logged and skipped; the decision agent
                # synthesizes whatever research succeeded (§14 nothing silent)
                log.warning("analyst %s failed: %s — continuing without it", role, exc)
        return outputs

    def _critic_loop(self, cyc: _Cycle, raw: Any, context: dict,
                     gov: dict) -> Any:
        """At most one critic pass + one revision (§7). The revision is a full
        extra context call, so it is dispatched only when the findings warrant
        it; a below-threshold critique leaves the proposal `proposed` and
        validation proceeds. _STOP means the cycle must stop here (decision
        terminal or revision failed) — never promote an un-revised proposal out
        of `criticized`."""
        if not isinstance(raw, dict):
            return raw  # invalid shape: validation/repair owns the one repair (§8.1)
        if not self._critic_applies(raw, cyc.config, gov):
            return raw
        if raw.get("action") == "buy":
            blocked = self._entry_block_reason(cyc)
            if blocked is not None:
                # the entry cannot execute anyway; spend no critic tokens on it
                log.info("critic skipped for %s: %s", cyc.ticker, blocked)
                return raw
        try:
            findings = self._dispatch(cyc, "critic", "critique", {**context, "proposal": raw})
        except AgentError as exc:
            log.warning("critic failed: %s — proceeding without revision", exc)
            return raw
        if not isinstance(findings, dict):
            log.warning("critic returned %s, not an object — skipping critic (§8.1)",
                        type(findings).__name__)
            return raw
        # the decision must stay `proposed` when no revision is warranted:
        # `criticized` only transitions to `revised` or `abandoned`
        if not self._revision_warranted(findings, cyc.config):
            log.info("critic: severity %s below revision threshold and no contradictory "
                     "evidence — proposal proceeds without revision", findings.get("severity"))
            self._record_agent(cyc, "orchestrator", "critic_gate",
                               {"revision_warranted": False,
                                "severity": findings.get("severity"),
                                "recommend_revision": findings.get("recommend_revision")},
                               0, None, 0, kind="critic_gate")
            return raw
        if not self._transition(cyc, "criticized", actor="critic",
                                reason=str(findings.get("summary", "critic findings"))):
            return _STOP  # operator abandoned the decision mid-cycle
        # targeted retrieval fills the gaps the critic identified (§7)
        gaps = findings.get("missing_evidence_queries", []) or []
        filled: list[dict] = []
        for q in gaps[:5]:
            filled.extend(retrieval.search_evidence(
                self._store, ticker=cyc.ticker,
                keyword=q.get("keyword") if isinstance(q, dict) else str(q), limit=10))
        self._record_agent(cyc, "orchestrator", "targeted_retrieval", filled, 0, None, 0,
                           kind="targeted_retrieval")
        try:
            revised = self._dispatch(cyc, "research_decision", "revise",
                                     {**context, "proposal": raw, "critic_findings": findings,
                                      "targeted_evidence": filled})
        except AgentError as exc:
            self._abandon(cyc, f"revision failed after critic: {exc} (§14)")
            return _STOP
        if not isinstance(revised, dict):
            self._abandon(cyc, f"revision returned invalid output ({type(revised).__name__}) (§8.1)")
            return _STOP
        if not self._transition(cyc, "revised", actor="research_decision",
                                reason="one revision after critic (§7)"):
            return _STOP
        return revised

    def _finish(self, cyc: _Cycle, raw: Any, started_at: datetime) -> None:
        if current_state(self._store, cyc.decision_id) in TERMINAL_DECISION_STATES:
            log.warning("decision %s already terminal — cycle aborts before validation",
                        cyc.decision_id)
            return
        raw = self._anchor_entry(cyc, raw, started_at)
        if raw is _STOP:
            return

        def repair_fn(invalid: Any, reasons: list[str]) -> dict | None:
            try:
                repaired = self._dispatch(cyc, "research_decision", "repair",
                                          {"invalid_output": invalid, "validation_error": reasons,
                                           "ticker": cyc.ticker, "cycle_id": cyc.cycle_id,
                                           "available_evidence_ids": cyc.available_evidence_ids})
            except AgentError as exc:
                log.warning("schema repair failed: %s", exc)
                return None
            return repaired if isinstance(repaired, dict) else None

        result, payload = self._validator.validate_with_repair(
            raw, cyc.decision_id, started_at, repair_fn, expected_ticker=cyc.ticker)
        if not result.approved:
            self._abandon(cyc, "; ".join(result.reasons) or "validation failed")
            return
        action = payload.get("action")
        if action in ("hold", "no-action"):
            if action == "hold" and self._current_weight(cyc.ticker) > 0:
                # an explicit hold renews the thesis with a fresh horizon
                self._thesis.record(payload, cyc.decision_id, cyc.config)
            self._transition(cyc, "abandoned", actor="orchestrator",
                             reason=f"{action}: no exposure change")
            return
        if isinstance(payload, dict) and payload is not raw:
            self._append_proposal(cyc, payload)  # revised/repaired proposal as approved
        if not self._transition(cyc, "validated", actor="validator",
                                reason="schema + citations + sizing valid"):
            return
        if not result.orders:
            self._transition(cyc, "abandoned", actor="orchestrator",
                             reason="already at target weight or below min notional — no trade")
            return
        if not self._transition(cyc, "risk_checked", actor="validator",
                                reason="pre-trade risk checks passed (§9.1)"):
            return
        if not self._transition(cyc, "approved", actor="orchestrator",
                                reason="approved for execution"):
            return
        self._thesis.record(payload, cyc.decision_id, cyc.config)
        # §13: risk-reducing exits must not be blocked by an entries pause
        priority = "entry" if action == "buy" else "risk"
        self._execution.queue_decision(cyc.decision_id, priority=priority)
        weight = payload.get("target_weight")
        size = (f"{float(weight):.1%} of the account"
                if isinstance(weight, (int, float)) else "size not set")
        self._notify(f"{'Buy' if action == 'buy' else 'Sell'} approved: "
                     f"{payload.get('ticker')} — {size} "
                     f"(decision {cyc.decision_id[:8]})")

    # -- decision-log helpers ---------------------------------------------------------

    def _anchor_entry(self, cyc: _Cycle, raw: Any, started_at: datetime) -> Any:
        """P7: a leaderboard-driven entry takes its exposure from sizing.py, not
        from the agent. The agent still supplies the thesis and the citations;
        the weight is deterministic so rank and caps cannot be talked past.
        Sells and reduces are never re-anchored — exits stay the agent's/risk
        engine's call (§9.4)."""
        anchor = cyc.entry_anchor
        if anchor is None or not isinstance(raw, dict):
            return raw
        bar_end = anchor.get("bar_end")
        if bar_end and parse_utc(bar_end) > started_at:
            self._abandon(cyc, f"forming-bar decision refused: anchor bar {bar_end} "
                               f"had not closed at {to_utc_iso(started_at)}")
            return _STOP
        if raw.get("action") != "buy":
            return raw
        target = anchor.get("target_weight")
        if target is None or raw.get("target_weight") == target:
            return raw
        anchored = {**raw, "target_weight": float(target)}
        self._store.append(
            "extraction",
            {"kind": "entry_anchor", "ticker": cyc.ticker, "bar_end": bar_end,
             "rank": anchor.get("rank"), "percentile": anchor.get("percentile"),
             "agent_target_weight": raw.get("target_weight"),
             "sized_target_weight": target, "sizing": anchor.get("sizing")},
            producer="orchestrator", subject=cyc.decision_id, recorded_at=self._now(),
            links=[{"rel": "decision", "id": cyc.decision_id}])
        # execution re-sizes from the persisted proposal, so the anchored weight
        # has to become the proposal of record, not just the in-memory payload
        self._append_proposal(cyc, anchored)
        return anchored

    def _transition(self, cyc: _Cycle, to_state: str, *, actor: str, reason: str) -> bool:
        """Append a legal transition; a terminal decision (operator kill/flatten
        mid-cycle) or an illegal one stops the cycle instead of escaping run()."""
        current = current_state(self._store, cyc.decision_id)
        if current in TERMINAL_DECISION_STATES:
            log.warning("decision %s already terminal (%s) — skipping %s",
                        cyc.decision_id, current, to_state)
            return False
        try:
            append_transition(self._store, cyc.decision_id, to_state, actor=actor,
                              reason=reason, recorded_at=self._now())
        except SchemaError as exc:
            log.error("decision %s: transition to %s rejected: %s",
                      cyc.decision_id, to_state, exc)
            self._notify(f"Decision on {cyc.ticker} stopped: the {to_state} step "
                         f"was rejected ({exc}).")
            return False
        return True

    def _abandon(self, cyc: _Cycle, reason: str) -> None:
        if self._transition(cyc, "abandoned", actor="orchestrator", reason=reason):
            self._notify(f"Skipped {cyc.ticker}: {reason}.")

    def _append_proposal(self, cyc: _Cycle, payload: dict) -> None:
        self._store.append("proposal", payload, producer="orchestrator",
                           subject=cyc.decision_id, recorded_at=self._now(),
                           links=[{"rel": "decision", "id": cyc.decision_id}])

    def _persist_usage(self, cyc: _Cycle) -> None:
        # §12 token usage per decision; decision records are immutable, so the
        # total is a record linked to the decision on every exit path
        if not cyc.decision_id:
            return
        self._store.append(
            "extraction",
            {"kind": "agent_usage", "token_usage": cyc.tokens, "per_role": cyc.per_role},
            producer="orchestrator", subject=cyc.decision_id, recorded_at=self._now(),
            links=[{"rel": "decision", "id": cyc.decision_id}])

    # -- helpers ---------------------------------------------------------------------

    def _dispatch(self, cyc: _Cycle, role: str, task: str, context: dict) -> Any:
        if cyc.budget is not None and cyc.tokens >= cyc.budget:
            raise _CycleBudgetExceeded(f"per-cycle token budget {cyc.budget} exhausted")
        started = time.monotonic()
        before = self._client.ledger.total_spent
        result: Any = None
        error: str | None = None
        try:
            result = self._client.dispatch(role, task, context, timeout=cyc.timeout)
            if task == "analyze":
                result = self._validated_analyst(cyc, role, result, context)
            elif task == "critique":
                try:
                    validate_agent_output(role, result, context)
                except SchemaError as exc:
                    raise AgentError(str(exc)) from exc
            if role == "research_decision" and isinstance(result, dict):
                result = {k: v for k, v in result.items() if k != "reference_price"}
                if cyc.reference_price is not None:
                    result["reference_price"] = cyc.reference_price
        except AgentError as exc:
            error = str(exc)
            raise
        finally:
            used = self._client.ledger.total_spent - before
            cyc.tokens += used
            cyc.per_role[role] = cyc.per_role.get(role, 0) + used
            self._record_agent(cyc, role, task, result, used, error,
                               int((time.monotonic() - started) * 1000))
        return result

    def _validated_analyst(self, cyc: _Cycle, role: str, result: Any,
                           context: dict) -> Any:
        """One repair attempt for a schema miss; unknown citations are stripped
        on the first pass (audited, never silent) instead of buying a repair —
        a live soak lost 6 of 40 analyst outputs to exactly these drifts."""
        repairs = int(cyc.config.get("budgets.schema_repairs", 1))
        for attempt in range(repairs + 1):
            result = _coerce_analyst_drift(role, result)
            try:
                dropped = validate_agent_output(role, result, context,
                                                strict_evidence=False)
            except SchemaError as exc:
                if attempt >= repairs:
                    raise AgentError(str(exc)) from exc
                log.warning("analyst %s output rejected (%s) — one repair", role, exc)
                self._record_agent(cyc, role, "analyze", result, 0, str(exc), 0,
                                   kind="agent_output_invalid")
                result = self._client.dispatch(
                    role, "repair",
                    {**context, "invalid_output": result, "validation_error": str(exc)},
                    timeout=cyc.timeout)
                continue
            if dropped:
                log.warning("analyst %s cited unknown evidence %s — dropped", role, dropped)
                self._record_agent(cyc, role, "analyze",
                                   {"dropped_evidence_ids": dropped}, 0, None, 0,
                                   kind="evidence_ids_dropped")
            return result
        raise AgentError(f"{role}: invalid output")

    def _record_agent(self, cyc: _Cycle, role: str, task: str, output: Any, tokens: int,
                      error: str | None, latency_ms: int, *, kind: str = "agent_output") -> None:
        # §12: agent outputs (role, model, prompt version, latency) are logged
        self._store.append(
            "extraction",
            {"kind": kind, "agent_role": role, "task": task,
             "model": cyc.config.get(f"agents.{role}.model"),
             "prompt_version": cyc.config.get(f"agents.{role}.prompt_version"),
             "agent_id": cyc.config.get(f"agents.{role}.agent_id"),
             "agent_version": cyc.config.get(f"agents.{role}.agent_version"),
             "latency_ms": latency_ms, "token_usage": tokens,
             "output": output, "error": error},
            producer="orchestrator", subject=cyc.decision_id, recorded_at=self._now(),
            links=[{"rel": "decision", "id": cyc.decision_id}])

    @staticmethod
    def _num(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _current_weight(self, ticker: str) -> float:
        snap = self._portfolio.snapshot()
        if snap is None or snap.account.equity <= 0:
            return 0.0
        pos = next((p for p in snap.positions if p.ticker == ticker), None)
        return pos.market_val / snap.account.equity if pos else 0.0

    def _is_large(self, raw: dict, config: ConfigSnapshot) -> bool:
        # "large" is the exposure CHANGE (≥ half the max position), so a full
        # de-risking sell to 0 counts, not only a large destination weight
        target = self._num(raw.get("target_weight"))
        if target is None:
            return False
        max_pos = self._num(config.get("risk.max_position_pct", 0.25)) or 0.25
        ticker = raw.get("ticker") if isinstance(raw.get("ticker"), str) else ""
        return abs(self._current_weight(ticker) - target) >= 0.5 * max_pos

    def _critic_applies(self, raw: dict, config: ConfigSnapshot, gov: dict) -> bool:
        if raw.get("action") not in ("buy", "sell"):
            return False
        scope = config.get("agents.critic.scope", "exposure_changing")
        if scope == "large":
            applies = self._is_large(raw, config)
        else:
            applies = scope in ("all", "exposure_changing")
        if applies and gov["critic_large_only"] and not self._is_large(raw, config):
            applies = False
        return applies

    def _cooldown_reason(self, cycle: CycleInput, now: datetime, cooldown: float,
                         safety_critical: bool) -> str | None:
        """Skip repeat research for a ticker unless a trigger is safety-critical,
        risk-reducing, a horizon review, an entry, or carries evidence not seen
        by the last research run."""
        if cooldown <= 0 or safety_critical:
            return None
        # an entry is the action point of the bar-close pipeline: its own
        # 2-per-bar cap bounds the cost, and a delay can miss the move
        if any(t.get("kind") in RISK_REDUCING_KINDS
               or t.get("kind") in ("horizon_review", "leaderboard_entry")
               for t in cycle.triggers):
            return None
        last = self._research_seen.get(cycle.ticker)
        if last is None:
            return None
        last_at, seen = last
        new_ids = set(cycle.interpretation_ids) | set(cycle.source_item_ids)
        if new_ids - seen:
            return None
        age = (now - last_at).total_seconds()
        if age >= cooldown:
            return None
        return (f"research cooldown: {cycle.ticker} researched {age:.0f}s ago "
                f"with no new evidence (cooldown {cooldown:.0f}s)")

    def _entry_block_reason(self, cyc: _Cycle) -> str | None:
        """Why a buy proposal cannot execute if validated now. Used only to skip
        the critic; validation remains the authority on rejection."""
        if (not cyc.config.get("market.allow_extended_hours", False)
                and not self._calendar.is_regular_session(self._now())):
            return "outside regular session"
        self._portfolio.ensure_fresh()  # agent calls outlived the snapshot window
        if not self._portfolio.entries_allowed():
            return "entries blocked: gateway down or stale state"
        stale = float(cyc.config.get("state.state_stale_seconds", 60))
        age = self._portfolio.quote_age_seconds(cyc.ticker)
        if age is None or age > stale:
            return f"stale or missing quote for {cyc.ticker}"
        if self._entry_gate is not None:
            why = self._entry_gate(cyc.ticker)
            if why:
                return f"entry gate: {why}"
        return None

    def _revision_warranted(self, findings: dict, config: ConfigSnapshot) -> bool:
        """§7: revision costs a full-context call, so it runs only for a named
        material defect. The critique is still persisted by _dispatch (§12);
        an invalid severity threshold fails closed (no revision)."""
        if findings.get("recommend_revision") is True:
            return True
        if findings.get("contradictory_evidence"):
            return True
        threshold = self._num(config.get("agents.critic.revise_min_severity", 0.6))
        severity = self._num(findings.get("severity"))
        return severity is not None and threshold is not None and severity >= threshold

    def _invalidate_contradicted(self, cycle: CycleInput) -> None:
        ticker = cycle.ticker
        if self._thesis.active(ticker) is None:
            return
        for iid in cycle.interpretation_ids:
            rec = self._store.get(iid)
            if rec is not None and rec.payload.get("thesis_impact") == "contradicts":
                self._thesis.invalidate(ticker, "contradicting interpretation",
                                        [iid])
                break  # one invalidation per cycle; review fires via S9

    # -- scheduled reviews (§11/§15) --------------------------------------------------

    def _held_tickers(self) -> list[str]:
        snap = self._portfolio.snapshot()
        if snap is None:
            return []
        return [p.ticker for p in snap.positions if p.quantity > 0]

    def _reviews_fired_today(self, date_iso: str) -> set[str]:
        """Durable 'already fired' (§15): in-memory fast path + decisions logged
        from scheduled_review triggers, so a restart never re-fires a schedule."""
        fired = {hhmm for d, hhmm in self._reviews_fired if d == date_iso}
        for rec in self._store.query(type="decision", limit=10000):
            trigger = rec.payload.get("trigger") or {}
            for t in trigger.get("triggers") or []:
                if not isinstance(t, dict) or t.get("kind") != "scheduled_review":
                    continue
                et_iso = str(t.get("schedule_et", ""))
                if et_iso.startswith(date_iso) and len(et_iso) >= 16:
                    fired.add(et_iso[11:16])
        return fired

    def _review_tickers(self) -> list[str]:
        """P7: scheduled checks cover open positions AND the current basket
        leaders, so a name that has just earned a top-5 slot is reviewed before
        it is ever bought. Held names come first and duplicates collapse."""
        held = self._held_tickers()
        config = self._current_config()
        top_n = int(config.get("leaderboard.entry.top_n", 5))
        leaders = [r.ticker for r in latest_rows(self._store, as_of=self._now())
                   if r.top_n and r.eligible and r.rank is not None and r.rank <= top_n]
        return list(dict.fromkeys(held + leaders))

    def scheduled_reviews_due(self) -> list[dict[str, Any]]:
        now = self._now()
        et = to_et(now)
        if not self._calendar.is_trading_day(et.date()):
            return []  # §15: no reviews on weekends/holidays
        tickers = self._review_tickers()
        if not tickers:
            return []  # §11: nothing held and nothing ranked — no review
        config = self._current_config()
        schedule = config.get("reviews.schedule_et", ["08:00", "12:30", "15:30"])
        fired = self._reviews_fired_today(et.date().isoformat())
        due: list[dict[str, Any]] = []
        for hhmm in schedule:
            key = (et.date().isoformat(), hhmm)
            if hhmm in fired:
                continue
            try:
                resolved = resolve_et_schedule(hhmm, et.date())
            except ValueError as exc:
                log.warning("skipping review schedule %s on %s: %s", hhmm, et.date(), exc)
                self._notify(f"Skipped the {hhmm} ET scheduled review: {exc}.")
                continue
            instant = parse_utc(resolved["utc"])
            if instant <= now:
                self._reviews_fired.add(key)
                if self._triggers is not None:
                    for ticker in tickers:
                        self._triggers.request_cycle(
                            ticker, {"kind": "scheduled_review", "schedule_et": resolved["et"],
                                     "resolved_utc": resolved["utc"]})
                due.append({"schedule_et": resolved["et"], "resolved_utc": resolved["utc"]})
        return due

    def horizon_reviews_due(self) -> list[dict[str, Any]]:
        """One review per thesis once its stated horizon has run out: the agent
        must either exit/reduce or renew the thesis with a hold and a new
        horizon — the deadline is never extended silently."""
        now = self._now()
        if not self._calendar.is_trading_day(to_et(now).date()):
            return []
        fired = {r.payload.get("thesis_id") for r in self._store.query(
            type="thesis_update", limit=10000)
            if r.payload.get("flag") == "horizon_review_requested"}
        due: list[dict[str, Any]] = []
        for ticker in self._held_tickers():
            thesis = self._thesis.active(ticker)
            if thesis is None or thesis.id in fired:
                continue
            review_by = thesis.payload.get("review_by")
            if not review_by or parse_utc(review_by) > now:
                continue
            self._store.append(
                "thesis_update",
                {"thesis_id": thesis.id, "ticker": ticker,
                 "flag": "horizon_review_requested",
                 "horizon": thesis.payload.get("horizon"), "review_by": review_by},
                producer="orchestrator", subject=ticker, recorded_at=now)
            if self._triggers is not None:
                self._triggers.request_cycle(
                    ticker, {"kind": "horizon_review", "thesis_id": thesis.id,
                             "horizon": thesis.payload.get("horizon"),
                             "review_by": review_by})
            due.append({"ticker": ticker, "thesis_id": thesis.id,
                        "horizon": thesis.payload.get("horizon"), "review_by": review_by})
        return due

    def _notify(self, message: str) -> None:
        log.info(message)
        if self._alert:
            self._alert(message)


# -- P7: internal event budget + bar-close entry pipeline ----------------------

RANK_EVENT_KINDS = frozenset({"leaderboard_entry", "leaderboard_tier_change"})
# risk-reducing events are never paced and never counted: no budget may block an
# exit or a trim (§9.4, invariant 5)
RISK_REDUCING_KINDS = frozenset({"leaderboard_exit_review", "leaderboard_reduce"})


def percentile_band(percentile: float | None) -> str:
    """The three sizing bands. A tier change is a move BETWEEN these, not a small
    percentile wiggle inside one (plan P7)."""
    if percentile is None:
        return "unscored"
    if percentile >= ADD_FLOOR_PERCENTILE:
        return "add"
    if percentile >= EXIT_REVIEW_PERCENTILE:
        return "hold_reduce"
    return "exit_review"


class EventBudget:
    """Internal ~100 events/day pacing on top of the competition's 200-order
    ledger. `rank_change_reserve` slots are ring-fenced for rank-driven entries,
    which may spend up to `rank_change_max`; everything else shares the rest.

    Counts are derived from the decision log, so a restart never refunds the
    day's spend. Deterministic exits carry no trigger list and are not counted."""

    def __init__(self, store: EvidenceStore, config: Any, calendar: MarketCalendar, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._config = config
        self._calendar = calendar
        self._now = now
        self._cache: tuple[Any, str, dict[str, int]] | None = None

    def _current_config(self) -> ConfigSnapshot:
        return self._config.current() if hasattr(self._config, "current") else self._config

    def usage(self, now: datetime | None = None) -> dict[str, int]:
        now = now if now is not None else self._now()
        day = self._calendar.trading_session_date(now)
        newest = self._store.query(type="decision", limit=1)
        marker = newest[0].id if newest else ""
        if self._cache is not None and self._cache[:2] == (day, marker):
            return self._cache[2]
        rank = other = 0
        for rec in self._store.query(type="decision", limit=100000):
            if self._calendar.trading_session_date(rec.recorded_at) != day:
                continue
            kinds = {t.get("kind") for t in (rec.payload.get("trigger") or {}).get("triggers") or []
                     if isinstance(t, dict)}
            if not kinds or kinds <= RISK_REDUCING_KINDS:
                continue
            if kinds & RANK_EVENT_KINDS:
                rank += 1
            else:
                other += 1
        out = {"rank": rank, "other": other, "total": rank + other}
        self._cache = (day, marker, out)
        return out

    def allow(self, kind: str, *, now: datetime | None = None) -> tuple[bool, str]:
        config = self._current_config()
        cap = int(config.get("leaderboard.budget.daily_events", 100))
        reserve = int(config.get("leaderboard.budget.rank_change_reserve", 50))
        rank_max = int(config.get("leaderboard.budget.rank_change_max", 75))
        used = self.usage(now)
        if used["total"] >= cap:
            return False, f"daily event budget {cap} spent"
        if kind in RANK_EVENT_KINDS:
            if used["rank"] >= rank_max:
                return False, f"rank-change budget {rank_max} spent"
            return True, ""
        other_cap = max(0, cap - reserve)
        if used["other"] >= other_cap:
            return False, (f"non-rank budget {other_cap} spent "
                           f"({reserve} ring-fenced for rank changes)")
        return True, ""


class EntryPipeline:
    """Bar-close entry pipeline (plan P7). The Leaderboard ranks at bar t; a name
    that has held a top-5 slot for `entry.consecutive_bars` completed bars is
    proposed at bar t+1 through the EXISTING trigger queue, so serialization,
    operator pause/kill and the cost governor all still apply.

    Exposure is deterministic: sizing.py supplies the target weight, the cycle's
    agents supply the thesis. Nothing here submits an order, and nothing here can
    block an exit — risk exits bypass this pipeline entirely (§9.4)."""

    def __init__(self, store: EvidenceStore, config: Any, baskets: BasketManager,
                 portfolio: PortfolioState, trigger_engine: Any, calendar: MarketCalendar, *,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._baskets = baskets
        self._portfolio = portfolio
        self._triggers = trigger_engine
        self._calendar = calendar
        self._now = now
        self._alert = alert
        self.budget = EventBudget(store, config, calendar, now=now)

    def _current_config(self) -> ConfigSnapshot:
        return self._config.current() if hasattr(self._config, "current") else self._config

    # -- the gate the validator calls (invariant 3) --------------------------------

    def entry_block_reason(self, ticker: str) -> str | None:
        """Only a confirmed, eligible, unblocked top-5 name may add risk. Read at
        validate time, so a name that fell out of the top-5 between trigger and
        validation is refused rather than bought on a stale rank."""
        config = self._current_config()
        rows = latest_rows(self._store, [ticker])
        if not rows:
            return "no leaderboard row — not a ranked basket name"
        row = rows[0]
        if not row.eligible:
            return f"ineligible: {row.eligibility_reason or 'gate failed'}"
        if row.blocked:
            return f"blocked: {row.block_reason or 'entry block'}"
        top_n = int(config.get("leaderboard.entry.top_n", 5))
        if row.rank is None or row.rank > top_n:
            return f"rank {row.rank} is outside the tradeable top {top_n}"
        if not row.entry_ready:
            bars = int(config.get("leaderboard.entry.consecutive_bars", 2))
            return f"rank {row.rank} not confirmed for {bars} consecutive completed bars"
        return None

    # -- bar close ------------------------------------------------------------------

    def on_bar_close(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now if now is not None else self._now()
        config = self._current_config()
        rows = latest_rows(self._store, as_of=now)
        if not rows:
            return []
        # timestamp safety: a row whose bar has not closed is a forming-bar
        # decision. Refuse the whole bar close rather than trade on part of it.
        for row in rows:
            if row.bar_end and parse_utc(row.bar_end) > now:
                raise AssertionError(
                    f"forming-bar decision refused: {row.ticker} bar_end {row.bar_end} "
                    f"is after now {to_utc_iso(now)}")
        snap = self._portfolio.snapshot()
        if snap is None:
            self._notify("No entries checked: portfolio data is unavailable.")
            return []
        baskets = self._baskets.current()
        clusters = latest_clusters(self._store, as_of=now)
        equity = snap.account.equity
        cash = snap.account.cash
        direct = {p.ticker: p.market_val / equity for p in snap.positions
                  if p.quantity > 0 and equity > 0}
        look_through = bool(config.get("leaderboard.caps.look_through", True))
        effective = look_through_weights(direct, baskets, enabled=look_through)
        max_new = int(config.get("leaderboard.entry.max_new_per_bar", 2))
        persist = int(config.get("leaderboard.budget.tier_change_persist_bars", 2))
        fired: list[dict[str, Any]] = []
        entries = 0
        deferred: list[str] = []
        for row in sorted(rows, key=lambda r: (r.basket, r.rank if r.rank is not None else 10**6,
                                               r.ticker)):
            context = self._context(row, config, baskets, clusters, effective, snap, cash)
            decision = size_position(context, config)
            band = percentile_band(row.percentile)
            kind = self._event_kind(decision.action, row, band, persist, now)
            if kind is None:
                continue
            if kind == "leaderboard_entry":
                if entries >= max_new:
                    deferred.append(f"{row.ticker}: max {max_new} new entries per bar")
                    continue
                allowed, why = self.budget.allow(kind, now=now)
                if not allowed:
                    deferred.append(f"{row.ticker}: {why}")
                    continue
                entries += 1
                # Committed exposure: every later name this bar sizes against what
                # this one already claimed — position weights AND cash. Without it
                # two entries in the same cluster, or two both bound by the cash
                # floor, each see the full headroom and jointly breach it
                # (invariants 5 and 6). A reduce is not credited: its proceeds do
                # not exist until it fills.
                direct[row.ticker] = direct.get(row.ticker, 0.0) + decision.delta_weight
                effective = look_through_weights(direct, baskets, enabled=look_through)
                cash -= decision.delta_weight * equity
            elif kind in RANK_EVENT_KINDS:
                allowed, why = self.budget.allow(kind, now=now)
                if not allowed:
                    deferred.append(f"{row.ticker}: {why}")
                    continue
            trigger = {"kind": kind, "ticker": row.ticker, "basket": row.basket,
                       "bar_end": row.bar_end, "rank": row.rank, "percentile": row.percentile,
                       "band": band, "action": decision.action,
                       "target_weight": decision.target_weight,
                       "sizing": decision.as_dict(), "as_of": to_utc_iso(now)}
            self._triggers.request_cycle(row.ticker, trigger, lane="slow")
            fired.append(trigger)
        self._notify(f"Bar close: {entries} new buy(s) queued for review, "
                     f"{len(fired) - entries} review/reduce, {len(deferred)} skipped"
                     + (f" — {'; '.join(deferred)}" if deferred else ""))
        return fired

    def _event_kind(self, action: str, row: Any, band: str, persist: int,
                    now: datetime) -> str | None:
        if action == "buy":
            top_n = int(self._current_config().get("leaderboard.entry.top_n", 5))
            if row.rank is None or row.rank > top_n:
                return None  # invariant 3: rank 6 is never promoted, not even here
            return "leaderboard_entry"
        if action == "reduce":
            return "leaderboard_reduce"
        if action == "exit_review":
            # a one-bar dip below the 40th percentile is noise, not a tier change
            if self._band_streak(row.ticker, band) < persist:
                return None
            if self._fired_today(row.ticker, "leaderboard_exit_review", band, now):
                return None
            return "leaderboard_exit_review"
        if action == "hold" and row.ticker in self._held():
            streak = self._band_streak(row.ticker, band)
            if streak < persist:
                return None
            # the tier it is moving FROM is the bar before the streak, not the
            # previous bar — otherwise a persistent change could never fire
            if self._band_before(row.ticker, streak) in (None, band):
                return None
            if self._fired_today(row.ticker, "leaderboard_tier_change", band, now):
                return None
            return "leaderboard_tier_change"
        return None

    def _held(self) -> set[str]:
        snap = self._portfolio.snapshot()
        return {p.ticker for p in snap.positions if p.quantity > 0} if snap else set()

    def _snapshots(self, ticker: str, limit: int) -> list[dict[str, Any]]:
        return [rec.payload for rec in self._store.query(
            type="leaderboard_snapshot", subject=ticker, limit=limit)]

    def _band_before(self, ticker: str, streak: int) -> str | None:
        rows = self._snapshots(ticker, streak + 1)
        return percentile_band(rows[streak].get("percentile")) if len(rows) > streak else None

    def _band_streak(self, ticker: str, band: str) -> int:
        """Consecutive completed bars in `band`, newest first. Superseded same-bar
        refreshes are already excluded by the store, so one record is one bar."""
        streak = 0
        for payload in self._snapshots(ticker, 64):
            if percentile_band(payload.get("percentile")) != band:
                break
            streak += 1
        return streak

    def _fired_today(self, ticker: str, kind: str, band: str, now: datetime) -> bool:
        """Durable de-dupe: the decision log, not memory, so a restart cannot
        re-fire the same tier change on the same day."""
        day = self._calendar.trading_session_date(now)
        for rec in self._store.query(type="decision", limit=10000):
            if rec.payload.get("ticker") != ticker:
                continue
            if self._calendar.trading_session_date(rec.recorded_at) != day:
                continue
            for t in (rec.payload.get("trigger") or {}).get("triggers") or []:
                if isinstance(t, dict) and t.get("kind") == kind and t.get("band") == band:
                    return True
        return False

    def _context(self, row: Any, config: ConfigSnapshot, baskets: BasketSnapshot,
                 clusters: dict[str, dict], effective: dict[str, float],
                 snap: Any, cash: float) -> SizingContext:
        ticker = row.ticker
        # the row carries the very features its rank was computed from, so sizing
        # and ranking can never disagree about which bar they used
        payload = (row.detail or {}).get("features") or {}
        quote = snap.quotes.get(ticker)
        pos = next((p for p in snap.positions if p.ticker == ticker), None)
        equity = snap.account.equity
        current = pos.market_val / equity if pos and equity > 0 else 0.0
        corr = clusters.get(ticker) or {}
        sector = row.sector or baskets.sector(ticker)
        universe = baskets.tickers()
        return SizingContext(
            ticker=ticker, basket=row.basket, equity=equity, cash=cash,
            price=quote.price if quote else float(payload.get("last_close") or 0.0),
            atr=payload.get("atr"), atr_pct=payload.get("atr_pct"),
            percentile=row.percentile, rank=row.rank, entry_ready=row.entry_ready,
            eligible=row.eligible, blocked=row.blocked, spread_bps=row.spread_bps,
            current_weight=current, effective_weights=effective,
            cluster=corr.get("cluster") or row.cluster,
            cluster_members=tuple(corr.get("cluster_members") or ()),
            sector=sector,
            sector_members=tuple(t for t in universe if sector and baskets.sector(t) == sector),
            basket_members=tuple(t for t in universe
                                 if primary_basket(t, baskets) == row.basket),
            basket_ceiling=float(config.get(f"leaderboard.ceilings.{row.basket}", 0.0)),
            eligibility_reason=row.eligibility_reason, block_reason=row.block_reason)

    def _notify(self, message: str) -> None:
        log.info(message)
        if self._alert:
            self._alert(message)
