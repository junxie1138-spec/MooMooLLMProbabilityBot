"""Proposal validation + pre-trade risk checks (PRD §8.1/§9.1, plan S10).

The block-only half of risk: §9.2–9.5 monitoring/auto-actions is S13.
target_weight is a TARGET fraction of equity, never a delta — sizing is
deterministic and idempotent under re-apply. Gate findings applied: gate 3
pending ⇒ whole-share rounding; min_trade_notional prevents dust orders.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from .calendar import MarketCalendar
from .clock import now_utc, parse_utc, to_utc_iso
from .competition import CompetitionGuard, instrument_eligibility
from .config import ConfigSnapshot
from .portfolio import PortfolioState, PortfolioSnapshot
from .store.citations import validate_citations
from .store.schemas import Proposal, RiskObservation, SchemaError, provenance_key
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

KILL_PROVENANCE = provenance_key("portfolio", "price_drawdown", "kill_switch")
_PROPOSAL_FIELDS = ("action", "ticker", "target_weight", "thesis", "thesis_evidence_ids",
                    "invalidation", "horizon", "confidence", "cited_evidence_ids",
                    "reference_price", "probability_forecast_id")


@dataclass
class ValidationResult:
    approved: bool
    reasons: list[str] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    repairable: bool = False  # schema-invalid: one repair attempt is allowed


@dataclass(frozen=True)
class FactorGroup:
    """A concentration group and the cap that binds it. Static groups come from
    risk.factor_groups; dynamic ones (correlation clusters, sectors) arrive
    through an injected provider and are enforced by the SAME code path."""

    name: str
    members: tuple[str, ...]
    max_weight: float


_AGENT_CONTRACTS = {
    "news_macro_analyst": "news_macro_analysis",
    "fundamental_analyst": "fundamental_analysis",
    "technical_view": "technical_view",
    "critic": "critic_findings",
    "portfolio_manager": "portfolio_assessment",
}


@lru_cache(maxsize=None)
def _agent_validator(role: str) -> Draft202012Validator:
    path = Path(__file__).with_name("contracts") / f"{_AGENT_CONTRACTS[role]}.schema.json"
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def validate_agent_output(role: str, raw: Any, context: dict, *,
                          strict_evidence: bool = True) -> list[str]:
    """Schema + ticker + citation validation. With strict_evidence=False an
    unknown citation is stripped instead of rejected; the dropped ids are
    returned so the caller can audit them."""
    try:
        _agent_validator(role).validate(raw)
    except ValidationError as exc:
        raise SchemaError(f"{role}: {exc.message}") from exc
    if "ticker" in raw and "ticker" in context and raw["ticker"] != context["ticker"]:
        raise SchemaError(f"{role}: ticker must match {context['ticker']!r}")
    available = {e["id"] for key in ("evidence", "interpretations", "targeted_evidence")
                 for e in context.get(key, [])}
    if context.get("features_id"):
        available.add(context["features_id"])
    dropped: list[str] = []

    def check(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "evidence_ids":
                    unknown = [i for i in value if i not in available]
                    if unknown and strict_evidence:
                        shown = ", ".join(str(i) for i in unknown[:3])
                        raise SchemaError(f"{role}: evidence_ids must reference supplied "
                                          f"evidence (unknown: {shown})")
                    if unknown:
                        dropped.extend(str(i) for i in unknown)
                        node[key] = [i for i in value if i in available]
                check(node[key])
        elif isinstance(node, list):
            for value in node:
                check(value)
        elif isinstance(node, float) and not math.isfinite(node):
            raise SchemaError(f"{role}: numeric fields must be finite")

    check(raw)
    return dropped


def coerce_proposal(raw: dict[str, Any]) -> Proposal:
    kwargs = {k: raw.get(k) for k in _PROPOSAL_FIELDS}
    if kwargs["cited_evidence_ids"] is None:
        kwargs["cited_evidence_ids"] = []
    return Proposal(**kwargs)


class ProposalValidator:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 portfolio: PortfolioState, calendar: MarketCalendar, *,
                 now: Callable[[], datetime] = now_utc,
                 extra_factors: Callable[[], Iterable[FactorGroup]] | None = None,
                 entry_gate: Callable[[str], str | None] | None = None):
        self._store = store
        self._config = config
        self._portfolio = portfolio
        self._calendar = calendar
        self._now = now
        self._extra_factors = extra_factors
        self._entry_gate = entry_gate
        self._competition = CompetitionGuard(store, calendar, config, now=now)
        self._stale_seconds = config.get("state.state_stale_seconds", 60)
        self._max_position = config.get("risk.max_position_pct", 0.25)
        self._max_factor = config.get("risk.max_factor_pct", 0.40)
        self._factor_groups = config.get("risk.factor_groups", {})
        self._min_notional = config.get("risk.min_trade_notional", 50)
        self._daily_loss_stop = config.get("risk.daily_loss_stop_pct", 0.03)
        self._max_drawdown = config.get("risk.max_drawdown_pct", 0.10)
        # gate 3 pending: fractional only when explicitly enabled, never on "auto"
        self._fractional = config.get("trading.fractional_shares", "auto") is True
        self._breached = self._kill_active()  # edge-triggered kill switch
        self._resume_equity: float | None = None
        if not self._breached:
            self._reconstruct_resumed_breach()

    # -- sizing (§8.1: target weight, idempotent) ---------------------------------

    def size_order(self, ticker: str, target_weight: float,
                   snapshot: PortfolioSnapshot) -> dict[str, Any] | None:
        quote = snapshot.quotes.get(ticker)
        if quote is None or quote.price <= 0 or snapshot.account.equity <= 0:
            return None
        price = quote.price
        pos = next((p for p in snapshot.positions if p.ticker == ticker), None)
        current_qty = pos.quantity if pos else 0.0
        target_qty = target_weight * snapshot.account.equity / price
        if not self._fractional:
            target_qty = math.floor(target_qty)
        delta = target_qty - current_qty
        if delta > 0:
            qty = delta if self._fractional else math.floor(delta)
            side = "buy"
        elif delta < 0:
            qty = min(-delta if self._fractional else math.floor(-delta), current_qty)
            side = "sell"
        else:
            return None  # already at target: re-apply is a no-op
        if qty <= 0 or qty * price < self._min_notional:
            return None
        return {"ticker": ticker, "side": side, "quantity": qty,
                "price": price, "notional": qty * price}

    # -- daily loss stop + drawdown kill switch (§9.1, §15) ------------------------

    def _baseline_equity(self, snapshot: PortfolioSnapshot) -> float:
        window_start = self._calendar.daily_loss_window_start(self._now())
        subject = f"equity_baseline:{window_start.date().isoformat()}"
        rec = self._store.latest("feature_snapshot", subject=subject)
        if rec is None:
            equity = self._prior_close_equity(snapshot, window_start)
            self._store.append(
                "feature_snapshot",
                {"equity": equity, "window_start": to_utc_iso(window_start)},
                producer="proposal_validator", subject=subject)
            return equity
        return float(rec.payload["equity"])

    def _prior_close_equity(self, snapshot: PortfolioSnapshot, window_start: datetime) -> float:
        # §15: the window starts at the prior regular-session close, so the
        # baseline must value holdings at that close — otherwise an overnight
        # gap (the loss that matters most) never counts against the stop.
        # With extended hours off (default) cash/positions are unchanged
        # between close and open, so this is exact; with extended-hours fills
        # it is an approximation.
        total = snapshot.account.cash
        for pos in snapshot.positions:
            recs = [r for r in self._store.query(type="quote", subject=pos.ticker,
                                                 until=window_start, limit=10000)
                    if self._calendar.is_regular_session(r.effective_at)]
            price = (float(max(recs, key=lambda r: (r.effective_at, r.id)).payload["price"])
                     if recs else pos.avg_cost)
            total += pos.quantity * price
        return total

    def daily_loss_blocked(self, snapshot: PortfolioSnapshot) -> bool:
        baseline = self._baseline_equity(snapshot)
        if baseline <= 0:
            return False
        loss = (baseline - snapshot.account.equity) / baseline
        if loss >= self._daily_loss_stop:
            log.warning("daily loss stop: %.2f%% from prior close >= %.2f%%",
                        loss * 100, self._daily_loss_stop * 100)
            return True
        return False

    def _update_peak(self, equity: float) -> float:
        rec = self._store.latest("feature_snapshot", subject="equity_peak")
        if rec is None:
            self._store.append("feature_snapshot", {"equity": equity},
                               producer="proposal_validator", subject="equity_peak")
            return equity
        peak = float(rec.payload["equity"])
        if equity > peak:
            self._store.append("feature_snapshot", {"equity": equity},
                               producer="proposal_validator", subject="equity_peak",
                               supersedes=rec.id)
            return equity
        return peak

    def _kill_active(self) -> bool:
        kills = [r for r in self._store.query(type="risk_observation", subject="portfolio",
                                              limit=10000)
                 if r.payload.get("provenance") == KILL_PROVENANCE]
        if not kills:
            return False
        resolutions = [r for r in self._store.query(type="risk_resolution", subject="portfolio",
                                                    limit=10000)
                       if r.payload.get("provenance") == KILL_PROVENANCE]
        last_kill = max(r.recorded_at for r in kills)
        last_resume = max((r.recorded_at for r in resolutions), default=None)
        return last_resume is None or last_kill > last_resume

    def _reconstruct_resumed_breach(self) -> None:
        # a resolved kill whose drawdown never recovered must not re-fire on
        # restart; keep the resume level so further worsening still kills
        resolutions = [r for r in self._store.query(type="risk_resolution", subject="portfolio",
                                                    limit=10000)
                       if r.payload.get("provenance") == KILL_PROVENANCE]
        if not resolutions:
            return
        eq = max(resolutions, key=lambda r: r.recorded_at).payload.get("equity_at_resume")
        snapshot = self._portfolio.snapshot()
        rec = self._store.latest("feature_snapshot", subject="equity_peak")
        if eq is None or snapshot is None or rec is None:
            return
        peak = float(rec.payload["equity"])
        if peak > 0 and (peak - snapshot.account.equity) / peak >= self._max_drawdown:
            self._breached = True
            self._resume_equity = float(eq)

    def kill_switch_blocked(self, snapshot: PortfolioSnapshot) -> bool:
        equity = snapshot.account.equity
        rec = self._store.latest("feature_snapshot", subject="equity_peak")
        peak = float(rec.payload["equity"]) if rec else equity
        breached = peak > 0 and (peak - equity) / peak >= self._max_drawdown
        if breached and not self._breached:
            self._breached = True
            self._append_kill(peak, equity)
        elif (breached and self._resume_equity is not None
              and equity < self._resume_equity and not self._kill_active()):
            self._append_kill(peak, equity)  # worsening beyond what the operator resumed at
        elif not breached:
            self._breached = False  # recovered: re-arm for a future breach
            self._resume_equity = None
        return self._kill_active()

    def _append_kill(self, peak: float, equity: float) -> None:
        obs = RiskObservation(
            ticker="portfolio", scope="portfolio", risk_type="price_drawdown",
            provenance=KILL_PROVENANCE,
            severity=min(1.0, (peak - equity) / peak), evidence_ids=[],
        )
        self._store.append("risk_observation", obs.to_payload(),
                           producer="proposal_validator", subject="portfolio")
        log.error("drawdown kill switch: %.2f%% from peak — entries halted until "
                  "operator resume", (peak - equity) / peak * 100)

    def resume_kill_switch(self, operator: str) -> None:
        snapshot = self._portfolio.snapshot()
        equity = snapshot.account.equity if snapshot is not None else None
        self._resume_equity = equity
        self._store.append("risk_resolution",
                           {"provenance": KILL_PROVENANCE,
                            "reason": f"operator resume by {operator}",
                            "equity_at_resume": equity},
                           producer=operator, subject="portfolio")
        log.info("kill switch resumed by %s", operator)

    # -- validation ------------------------------------------------------------------

    def validate(self, raw: Any, decision_id: str,
                 decision_started_at: datetime, *,
                 sells_proceeds: float = 0.0,
                 expected_ticker: str | None = None) -> ValidationResult:
        if not isinstance(raw, dict):
            return ValidationResult(False, [
                f"schema: proposal output is not an object ({type(raw).__name__})"],
                repairable=True)
        try:
            proposal = coerce_proposal(raw)
            proposal.validate(self._max_position)
        except (SchemaError, TypeError) as exc:
            return ValidationResult(False, [f"schema: {exc}"], repairable=True)
        if expected_ticker is not None and proposal.ticker != expected_ticker:
            # §7/§8.1: proposal, decision, thesis and order must name one ticker
            return ValidationResult(False, [
                f"schema: proposal ticker {proposal.ticker!r} != cycle ticker "
                f"{expected_ticker!r}"], repairable=True)
        if proposal.action in ("hold", "no-action"):
            return ValidationResult(True)  # caller terminates the decision abandoned

        if (self._config.get("strategy.engine", "leaderboard") == "probability"
                and proposal.action == "buy"):
            # Probability mode has one entry path; advisory agents cannot bypass it.
            if not proposal.probability_forecast_id:
                return ValidationResult(False, [
                    "probability entry requires probability_forecast_id"])
            violations = self._probability_entry_violations(
                raw, proposal, decision_started_at)
            if violations:
                return ValidationResult(False, violations)

        cited = list(dict.fromkeys(list(proposal.cited_evidence_ids)
                                   + list(proposal.thesis_evidence_ids)))
        violations = validate_citations(self._store, cited, proposal.ticker,
                                        decision_started_at)
        if violations:
            # repairable: the agent may re-cite from the evidence it was given (§8.1)
            return ValidationResult(False, [f"citation: {v}" for v in violations],
                                    repairable=True)

        snapshot = self._portfolio.ensure_fresh()
        if snapshot is None or not snapshot.is_fresh(self._now(), self._stale_seconds):
            return ValidationResult(False, ["stale or missing portfolio snapshot"])
        age = self._portfolio.quote_age_seconds(proposal.ticker)
        if age is None or age > self._stale_seconds:
            return ValidationResult(False, [f"stale or missing quote for {proposal.ticker}"])
        self._update_peak(snapshot.account.equity)

        order = self.size_order(proposal.ticker, proposal.target_weight, snapshot)
        if order is None:
            quote = snapshot.quotes.get(proposal.ticker)
            if quote is None:
                return ValidationResult(False, [f"no quote for {proposal.ticker}"])
            return ValidationResult(True)  # at target or below min notional: no-op

        if order["side"] != proposal.action:
            return ValidationResult(False, [
                f"schema: action {proposal.action!r} sizes a {order['side']} order"],
                repairable=True)

        if order["side"] == "buy":
            # the bot's own rank gate fires before the competition wall: only a
            # confirmed top-5 name may add risk. Exits never reach this branch.
            if self._entry_gate is not None:
                blocked = self._entry_gate(proposal.ticker)
                if blocked:
                    return ValidationResult(False, [f"entry gate: {blocked}"])
            if not self._portfolio.entries_allowed():
                return ValidationResult(False, ["entries blocked: gateway down or stale state"])
            if self.daily_loss_blocked(snapshot):
                return ValidationResult(False, ["daily loss stop active"])
            if self.kill_switch_blocked(snapshot):
                return ValidationResult(False, ["drawdown kill switch active (operator resumes)"])
            # Competition guardrails. Entries only: an exit must never be trapped
            # by a cap, even for a holding that has drifted out of eligibility.
            eligible, why = instrument_eligibility(
                snapshot.instruments.get(proposal.ticker), order["price"],
                self._competition.rules, self._now())
            if not eligible:
                return ValidationResult(False, [f"competition universe: {why}"])
            if not self._competition.order_budget_available():
                return ValidationResult(False, [
                    f"competition: {self._competition.rules.max_executed_orders_per_day} "
                    f"executed orders/day reached"])
            if self._competition.position_cap_breach(proposal.ticker, snapshot):
                return ValidationResult(False, [
                    f"competition: {self._competition.rules.max_positions} position cap reached"])
            if self._competition.single_stock_breach(proposal.ticker, snapshot, order["notional"]):
                return ValidationResult(False, [
                    f"competition: single-stock exposure would exceed "
                    f"{self._competition.rules.max_single_stock_pct:.0%}"])
            breach = self.factor_breach(proposal.ticker, proposal.target_weight, snapshot)
            if breach:
                return ValidationResult(False, [f"factor concentration cap breached: {breach}"])
            reserve = self._competition.cost_reserve(order["notional"])
            needed = order["notional"] + reserve
            if needed > snapshot.account.cash + sells_proceeds:
                return ValidationResult(False, [
                    f"insufficient buying power: need {needed:.2f} "
                    f"(incl. {reserve:.2f} simulator cost reserve), "
                    f"cash {snapshot.account.cash:.2f} + sell proceeds {sells_proceeds:.2f}"])
            if sells_proceeds > 0 and needed > snapshot.account.cash:
                order["funded_by_sells"] = True  # funded pair: sells submit first
        else:
            pos = next((p for p in snapshot.positions if p.ticker == proposal.ticker), None)
            held = pos.quantity if pos else 0.0
            if order["quantity"] > held:
                return ValidationResult(False, ["long-only: sell exceeds position"])
        return ValidationResult(True, orders=[order])

    def _probability_entry_violations(self, raw: dict[str, Any], proposal: Proposal,
                                      decision_started_at: datetime) -> list[str]:
        """§11 probability-mode buy checks: the forecast is the authority, the
        weight must equal the deterministic sizing output, and the scope hashes
        on the proposal must match the stored forecast."""
        record = self._store.get(str(proposal.probability_forecast_id))
        if record is None or record.type != "forecast":
            return ["probability: forecast record not found"]
        if self._store.is_superseded(record.id):
            return ["probability: forecast is superseded"]
        payload = record.payload
        violations: list[str] = []
        if payload.get("ticker") != proposal.ticker:
            violations.append(
                f"probability: forecast ticker {payload.get('ticker')!r} != "
                f"proposal ticker {proposal.ticker!r}")
        if payload.get("action") != "buy":
            violations.append("probability: forecast action is not buy")
        trace = payload.get("gate_trace") or []
        failed = [gate.get("gate") for gate in trace if not gate.get("passed")]
        if not trace:
            violations.append("probability: forecast gate trace is empty")
        elif failed:
            violations.append(f"probability: forecast gates not passed: {failed}")
        issues = payload.get("validation_issues") or []
        if issues:
            violations.append(
                f"probability: forecast validation_issues recorded: {issues}")
        try:
            as_of = parse_utc(str(payload["as_of"]))
        except (KeyError, ValueError, TypeError):
            return violations + ["probability: forecast as_of is invalid"]
        ttl = float(self._config.get(
            "probability.forecast_ttl_seconds",
            self._config.get("execution.decision_ttl_seconds", 1800)))
        if (decision_started_at - as_of).total_seconds() > ttl:
            violations.append("probability: forecast outside its TTL")
        sizing_weight = (payload.get("sizing") or {}).get("target_weight")
        if sizing_weight is None or abs(
                float(sizing_weight) - proposal.target_weight) > 1e-9:
            violations.append(
                "probability: target_weight was not produced by deterministic sizing")
        for key in ("geometry_hash", "screen_hash"):
            if raw.get(key) != payload.get(key):
                violations.append(
                    f"probability: {key} on the proposal does not match the forecast")
        return violations

    def _factor_groups_now(self) -> list[FactorGroup]:
        groups = [FactorGroup(name, tuple(members), self._max_factor)
                  for name, members in self._factor_groups.items()]
        if self._extra_factors is not None:
            groups.extend(self._extra_factors())
        return groups

    def factor_breach(self, ticker: str, target_weight: float,
                      snapshot: PortfolioSnapshot) -> str | None:
        """Entries only: the sell branch never calls this, so no concentration
        cap can block an exit. The first binding group is the reported reason.
        Public because execution re-checks it at submission: holdings and equity
        move between validation and the broker call."""
        equity = snapshot.account.equity
        if equity <= 0:
            return "equity unavailable"
        held = {p.ticker: p.market_val / equity for p in snapshot.positions}
        for group in self._factor_groups_now():
            if ticker not in group.members:
                continue
            weight = target_weight + sum(w for t, w in held.items()
                                         if t != ticker and t in group.members)
            if weight > group.max_weight + 1e-9:
                return f"{group.name} would reach {weight:.1%} (cap {group.max_weight:.1%})"
        return None

    def validate_with_repair(self, raw: Any, decision_id: str,
                             decision_started_at: datetime,
                             repair_fn: Callable[[Any, list[str]], dict | None],
                             *, expected_ticker: str | None = None,
                             ) -> tuple[ValidationResult, Any]:
        """One repair attempt then abstain (§8.1). Returns (result, payload_used)."""
        result = self.validate(raw, decision_id, decision_started_at,
                               expected_ticker=expected_ticker)
        if not result.repairable:
            return result, raw
        repaired = repair_fn(raw, result.reasons)
        if repaired is None:
            return ValidationResult(False, result.reasons + ["abstain: no repair produced"]), raw
        result2 = self.validate(repaired, decision_id, decision_started_at,
                                expected_ticker=expected_ticker)
        if result2.repairable:
            return ValidationResult(False, result2.reasons + ["abstain: repair still invalid"]), repaired
        return result2, repaired

    def validate_batch(self, proposals: list[dict[str, Any]], decision_id: str,
                       decision_started_at: datetime) -> list[ValidationResult]:
        """Sell-first funding (§9.1): a buy funded by same-batch sells is a
        funded pair; otherwise it is rejected with a reason, never silently dropped.
        Only approved sells count as proceeds, and each approved buy deducts
        from the pool so combined buys cannot exceed cash + proceeds."""
        results: dict[int, ValidationResult] = {}
        proceeds = 0.0
        for i, raw in enumerate(proposals):
            if isinstance(raw, dict) and raw.get("action") == "sell":
                result = self.validate(raw, decision_id, decision_started_at)
                results[i] = result
                if result.approved:
                    proceeds += sum(o["notional"] for o in result.orders if o["side"] == "sell")
        committed = 0.0
        for i, raw in enumerate(proposals):
            if i in results:
                continue
            result = self.validate(
                raw, decision_id, decision_started_at,
                sells_proceeds=proceeds - committed
                if isinstance(raw, dict) and raw.get("action") == "buy" else 0.0)
            results[i] = result
            if result.approved:
                committed += sum(o["notional"] for o in result.orders if o["side"] == "buy")
        ordered = [results[i] for i in range(len(proposals))]
        # funded pairs submit sells first (S11 order gate honors the sequence)
        for result in ordered:
            if result.approved:
                for order in result.orders:
                    order["sequence"] = 0 if order["side"] == "sell" else 1
        return ordered