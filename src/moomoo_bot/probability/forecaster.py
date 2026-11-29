"""probability_forecaster runner: context assembly, QCA dispatch, strict
parsing with one repair, and forecast persistence (PRD §7, plan S4).

Reuses the existing QCA client, token ledger, retries, and one-repair
machinery. The role cannot size, price, or order; the application owns every
gate. A failed dispatch or an answer that stays invalid is persisted as an
auditable no-action forecast, never silently dropped.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from ..bars import Bar, regime_of
from ..clock import now_utc, to_et, to_utc_iso
from ..config import flag_value
from ..dreaming.memory import load_live_snapshot, select_live_notes
from ..interpret import AgentError, AgentTransport, BudgetLedger, QcaClient
from ..store.schemas import Forecast
from ..store.store import EvidenceStore
from .geometry import Geometry, multi_session_atr
from .parser import forecast_is_tradeable, validate_forecast

ROLE = "probability_forecaster"
QUESTION_HINTS = {
    "long_bracket": "over the fixed horizon after entry, which comes first: target, stop, or neither?",
    "direction": "probability that price is higher at the horizon end than at entry",
}
SESSION_SEMANTICS = {
    "timezone": "America/New_York",
    "regular_session": "09:30-16:00 ET",
    "half_day_close": "13:00 ET",
    "extended_hours": False,
    "overnight_positions": False,
    "labeling": "same-session, contiguous, gap-free windows only; gap fills use the bar open",
    "tie_policy": "a same-bar target/stop touch is stop-first and ambiguous",
}


class ForecastError(Exception):
    """The runner refused to dispatch (budget or concurrency), not an answer error."""


class ConcurrencyGuard:
    """Bound on simultaneous dispatches; the transport is synchronous today, so
    the bound matters once S8 fans out forecasts in parallel."""

    def __init__(self, limit: int):
        if int(limit) < 1:
            raise ForecastError(f"max_concurrent must be >= 1, got {limit!r}")
        self.limit = int(limit)
        self._active = 0

    @contextmanager
    def slot(self):
        if self._active >= self.limit:
            raise ForecastError(f"max_concurrent {self.limit} reached")
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1


@dataclass(frozen=True)
class ForecastRequest:
    """Everything one forecast is allowed to see; assembly is the caller's job."""

    ticker: str
    rank: int
    percentile: float
    basket: str
    leaderboard_row: dict[str, Any]
    geometry: Geometry
    screen_hash: str
    base_rates: dict[str, Any]
    base_rate_snapshot_id: str | None
    question_set_version: str
    forecaster_version: str
    session_date: str
    evidence_ids: list[str]
    evidence: list[dict[str, Any]]
    bar_features: dict[str, Any]
    portfolio_facts: dict[str, Any]
    config_snapshot: dict[str, Any]
    calibration_scope: dict[str, Any] = field(default_factory=dict)
    calibration_weights: dict[str, Any] = field(default_factory=dict)
    state_features_id: str | None = None


@dataclass(frozen=True)
class ForecastOutcome:
    record_id: str
    payload: dict[str, Any]
    parsed: dict[str, Any]
    issues: list[str]
    tradeable: bool


def build_context(request: ForecastRequest, config: Any, *,
                  review_notes: dict[str, Any] | None = None) -> dict[str, Any]:
    """The exact context a forecaster receives (PRD §7.2).

    ``review_notes`` is the optional preloaded, approved dream-memory block.
    When it is None the context is byte-for-byte the original prompt context.
    """
    geometry = request.geometry
    context = {
        "task": "forecast",
        "ticker": request.ticker,
        "candidate": {
            "ticker": request.ticker, "rank": request.rank,
            "percentile": request.percentile, "basket": request.basket,
            "leaderboard_row": request.leaderboard_row,
        },
        "quote_bar_features": request.bar_features,
        "portfolio": request.portfolio_facts,
        "session": dict(SESSION_SEMANTICS),
        "ground_rules": {
            "long_only": True,
            "return_only_the_schema": True,
            "never_size_or_price": True,
        },
        "geometry": {
            "bracket_mode": geometry.bracket_mode,
            "sl_bp": geometry.sl_bp, "tp_bp": geometry.tp_bp,
            "horizon_bars": geometry.horizon_bars,
            "horizon_minutes": geometry.horizon_minutes,
            "reward_risk": geometry.reward_risk,
            "geometry_hash": geometry.geometry_hash,
            "cost_snapshot": geometry.cost_snapshot,
            "adjustment_epoch": geometry.adjustment_epoch,
        },
        "base_rates": request.base_rates,
        "screen_hash": request.screen_hash,
        "questions": {"version": request.question_set_version, **QUESTION_HINTS},
        "evidence": request.evidence,
        "evidence_ids": sorted(request.evidence_ids),
        "config": request.config_snapshot,
        "probabilities": {
            "long_bracket": list(("target_first", "stop_first", "neither")),
            "direction": "binary",
        },
        "forecaster_version": request.forecaster_version,
        "prompt_version": str(config.get("probability.forecaster.prompt_version", "v1")),
    }
    if review_notes is not None:
        context["review_notes"] = review_notes
    return context


def context_fingerprint(context: dict[str, Any]) -> str:
    """Identity of one rendered prompt context (note block included if present)."""
    canonical = json.dumps(context, sort_keys=True, separators=(",", ":"), default=str)
    return "ctx-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def input_packet(request: ForecastRequest, config: Any,
                 base_context: dict[str, Any]) -> dict[str, Any]:
    """Small audit block an offline replay needs to rebuild this exact prompt.

    Only values already assembled for the live request are copied; the replay
    re-hashes its rebuilt context against ``context_hash`` before calling.
    """
    settings = config.get("agents.probability_forecaster", {}) or {}
    if not isinstance(settings, Mapping):
        settings = {}
    return {
        "schema_version": 1,
        "context_hash": context_fingerprint(base_context),
        "bar_features": dict(request.bar_features),
        "portfolio": dict(request.portfolio_facts),
        "config_snapshot": dict(request.config_snapshot),
        "forecaster_settings": dict(settings),
    }


def recent_evidence(store: EvidenceStore, ticker: str, *, limit: int = 20,
                    now: datetime | None = None,
                    max_age_hours: float = 48.0,
                    strict_before: datetime | None = None) -> list[dict[str, Any]]:
    """Interpretations for the ticker, newest first, IDs included for citation.

    `strict_before` excludes records stamped at or after the decision instant so
    evidence that landed in the same tick cannot poison the citation check."""
    now = now or now_utc()
    cutoff = now - timedelta(hours=max_age_hours)
    rows: list[dict[str, Any]] = []
    for rec in store.query(type="interpretation", limit=2000):
        payload = rec.payload
        if payload.get("ticker") != ticker or rec.recorded_at < cutoff:
            continue
        if strict_before is not None and rec.recorded_at >= strict_before:
            continue
        rows.append({
            "id": rec.id,
            "as_of": to_utc_iso(rec.effective_at),
            "source": payload.get("source", "unknown"),
            "sentiment": payload.get("sentiment"),
            "importance": payload.get("importance"),
            "summary": str(payload.get("reasoning_summary", ""))[:400],
        })
    rows.sort(key=lambda row: (row["as_of"], row["id"]), reverse=True)
    return rows[:limit]


def bar_features(bars: Iterable[Bar], config: Any, *,
                 as_of: datetime | None = None) -> dict[str, Any]:
    """Completed-bar context: last prices, short returns, ATR, regime, session.

    Returns and ATR never span adjustment epochs (PRD §5.4): they use only the
    bars of the newest completed epoch, and the session return covers only the
    ET session of the last bar.
    """
    as_of = as_of or now_utc()
    completed = sorted((bar for bar in bars if bar.completed and bar.end <= as_of),
                       key=lambda bar: bar.end)
    if not completed:
        return {"bars": 0}
    newest = completed[-1].adjustment_epoch
    same = [bar for bar in completed if bar.adjustment_epoch == newest]
    closes = [bar.close for bar in same]
    atr = multi_session_atr(
        same, sessions=int(config.get("probability.bracket.atr_sessions", 10)),
        period_minutes=int(config.get("probability.bar_minutes", 15)))
    last = completed[-1]

    def change(span: int) -> float | None:
        if len(closes) <= span or closes[-1 - span] == 0:
            return None
        return closes[-1] / closes[-1 - span] - 1.0

    session_date = to_et(last.end).date()
    session_bars = [bar for bar in same if to_et(bar.end).date() == session_date]

    return {
        "bars": len(completed),
        "epoch_bars": len(same),
        "last_close": last.close,
        "last_bar_end": to_utc_iso(last.end),
        "return_1_bar": change(1),
        "return_4_bar": change(4),
        "return_session": (session_bars[-1].close / session_bars[0].close - 1.0)
        if session_bars[0].close else None,
        "atr": atr["atr"] if atr else None,
        "atr_pct": atr["atr_pct"] if atr else None,
        "adjustment_epoch": last.adjustment_epoch,
        "regime": regime_of(last.end, config),
        "session_date": session_date.isoformat(),
    }


class ForecastRunner:
    def __init__(self, store: EvidenceStore, config: Any,
                 transport: AgentTransport | None = None,
                 ledger: BudgetLedger | None = None, *,
                 client: QcaClient | None = None, now=now_utc):
        self._store = store
        self._config = config
        self._now = now
        self._retries = int(config.get("probability.forecaster.retries", 2))
        self._timeout = float(config.get("probability.forecaster.timeout_seconds", 180))
        self._repairs = int(config.get("probability.forecaster.repairs", 1))
        self._max_requests = int(config.get("probability.forecaster.max_requests_per_hour", 40))
        if client is not None:
            # An existing client brings its own retries and shared token ledger.
            self.client = client
        elif transport is not None:
            self.client = QcaClient(transport, ledger or BudgetLedger(config, now=now),
                                    retries=self._retries)
        else:
            raise ValueError("ForecastRunner requires a transport or a QcaClient")
        self.guard = ConcurrencyGuard(
            int(config.get("probability.forecaster.max_concurrent", 2)))
        self._requests: deque[datetime] = deque()
        # Dream notes are preloaded once (construction), never fetched, joined,
        # or validated on the forecast path. Disabled means no store read.
        self._memory_snapshot = None
        if flag_value(config.get("probability.dreaming.live.enabled", False)):
            self._memory_snapshot = load_live_snapshot(store)

    # -- request budget ----------------------------------------------------------

    def _check_request_budget(self) -> None:
        now = self._now()
        while self._requests and (now - self._requests[0]).total_seconds() >= 3600:
            self._requests.popleft()
        if len(self._requests) >= self._max_requests:
            raise ForecastError(
                f"forecaster request budget exhausted ({self._max_requests}/hour)")

    def _dispatch(self, task: str, context: dict[str, Any]) -> dict[str, Any]:
        self._check_request_budget()
        with self.guard.slot():
            # Every attempt consumes the hourly budget, including failures.
            self._requests.append(self._now())
            return self.client.dispatch(ROLE, task, context, timeout=self._timeout)

    # -- run ------------------------------------------------------------------------

    def run(self, request: ForecastRequest) -> ForecastOutcome:
        review_notes = None
        if self._memory_snapshot is not None:
            review_notes = select_live_notes(
                self._memory_snapshot, now=self._now(), basket=request.basket,
                config=self._config)
        # The hash must describe the pre-notes prompt: notes are the benchmark's
        # only intentional difference between arms.
        base_context = build_context(request, self._config)
        context = (base_context if review_notes is None
                   else {**base_context, "review_notes": review_notes})
        raw: Any = {}
        issues: list[str] = []
        parsed: dict[str, Any] = {}
        repair_trace: dict[str, Any] | None = None
        agent_failed = False
        try:
            raw = self._dispatch("forecast", context)
            parsed, issues = validate_forecast(raw, evidence_ids=set(request.evidence_ids))
        except AgentError as exc:
            # Transport exhaustion is final (PRD §16): repair is for invalid
            # answers only, never for a failed dispatch.
            issues = [f"agent failed: {exc}"]
            agent_failed = True
        except ForecastError:
            raise
        if issues and not agent_failed and self._repairs > 0:
            first_issues = list(issues)
            try:
                repaired = self._dispatch("repair", {
                    **context, "task": "repair", "invalid_output": raw,
                    "validation_error": "; ".join(first_issues)})
            except AgentError as exc:
                issues = first_issues + [f"repair failed: {exc}"]
            except ForecastError as exc:
                # Budget refusal must not discard the malformed forecast's audit.
                issues = first_issues + [f"repair skipped: {exc}"]
            else:
                raw = repaired
                parsed, issues = validate_forecast(
                    raw, evidence_ids=set(request.evidence_ids))
                repair_trace = {"gate": "parser_repair", "passed": not issues,
                                "reasons": first_issues}
        cited = raw.get("cited_evidence_ids") if isinstance(raw, dict) else None
        if isinstance(cited, list):
            # the parser validates citations; keep the model's own subset for
            # the deterministic proposal instead of citing everything supplied
            parsed = {**parsed, "cited_evidence_ids": [i for i in cited
                                                       if isinstance(i, str)]}
        tradeable = forecast_is_tradeable(parsed, issues)
        gate_trace = [{"gate": "parser", "passed": not issues,
                       "reasons": list(issues)}]
        if repair_trace is not None:
            gate_trace.insert(0, repair_trace)
        payload = {
            "ticker": request.ticker,
            "as_of": to_utc_iso(self._now()),
            "rank": int(request.rank),
            "percentile": float(request.percentile),
            "basket": request.basket,
            "screen_hash": request.screen_hash,
            "state_features_id": request.state_features_id,
            "question_set_version": request.question_set_version,
            "forecaster_version": request.forecaster_version,
            "geometry_hash": request.geometry.geometry_hash,
            "cost_snapshot": dict(request.geometry.cost_snapshot),
            "base_rate_snapshot_id": request.base_rate_snapshot_id,
            "base_rates": dict(request.base_rates),
            "raw_answers": raw if isinstance(raw, dict) else {"_invalid": repr(raw)[:500]},
            "parsed_answers": parsed,
            "validation_issues": list(issues),
            "calibration_scope": dict(request.calibration_scope),
            "calibration_weights": dict(request.calibration_weights),
            "ev_raw_r": None, "ev_base_r": None, "ev_calibrated_r": None,
            "gate_trace": gate_trace,
            "action": "no-action",
            "sizing": None,
            "decision_id": None,
            "evidence_ids": list(request.evidence_ids),
            "leaderboard_row": dict(request.leaderboard_row),
            "bracket_mode": request.geometry.bracket_mode,
            "sl_bp": request.geometry.sl_bp,
            "tp_bp": request.geometry.tp_bp,
            "horizon_bars": request.geometry.horizon_bars,
            "horizon_minutes": request.geometry.horizon_minutes,
            "reward_risk": request.geometry.reward_risk,
            "adjustment_epoch": request.geometry.adjustment_epoch,
            "session_date": request.session_date,
            "input_packet": input_packet(request, self._config, base_context),
        }
        payload = Forecast(**payload).to_payload()
        record_id = self._store.append(
            "forecast", payload, producer=ROLE, subject=request.ticker,
            recorded_at=self._now())
        if review_notes is not None:
            # Audit only; the forecast schema is unchanged. The audit record is
            # not evidence: search_evidence() skips this extraction kind, and
            # the only reader is the dream-memory operator path.
            self._store.append(
                "extraction",
                {"kind": "forecast_review_notes",
                 "memory_version": review_notes["version"],
                 "memory_record_id": self._memory_snapshot.record_id,
                 "note_ids": [note["id"] for note in review_notes["notes"]],
                 "note_count": len(review_notes["notes"]), "applied": True,
                 "schema_version": 1},
                producer=ROLE, subject=record_id, recorded_at=self._now(),
                links=[{"rel": "forecast", "id": record_id}])
        return ForecastOutcome(record_id=record_id, payload=payload, parsed=parsed,
                               issues=list(issues), tradeable=tradeable)
