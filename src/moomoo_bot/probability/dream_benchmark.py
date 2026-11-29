"""Offline dream-note benchmark (post-session, manual, paper results only).

One live forecast is reused as one arm; at most one offline counterfactual arm
is generated from the same frozen input packet. Live with notes -> offline
control (notes removed); live without notes -> offline dreaming (the exact
session-frozen notes added). No applicable notes -> no model call.

Every case is persisted before its matured label is joined, so a pending label
is scored on a later run without regenerating either forecast. Results live in
a separate SQLite file and the markdown/JSON/SVG exports are derived from it.
This module never touches the broker, orders, execution, calibration, dream
memory, or any record in the evidence store.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..calendar import MarketCalendar
from ..clock import parse_utc, to_et, to_utc_iso
from ..competition import CompetitionGuard
from ..dreaming.memory import MemorySnapshot, select_live_notes
from ..dreaming.proposals import ProposalError, validate_note
from ..interpret import AgentError, QcaClient
from ..sizing import SizingContext
from ..store.citations import validate_citations
from ..store.schemas import provenance_key
from ..store.store import EvidenceStore
from .forecaster import ROLE, ForecastRequest, build_context, context_fingerprint
from .geometry import Geometry
from .labels import OUTCOMES
from .parser import forecast_is_tradeable, validate_forecast
from .policy import blend_probabilities, evaluate_policy, size_entry

MEMORY_SUBJECT = "memory"
MARKET_GATES = ("candidate_eligible", "fresh_quote_and_state", "no_open_bracket",
                "legacy_position_cutover", "no_unknown_orders", "operator_clear",
                "competition_caps", "session_window")
_ARM_ROLES = ("live", "offline_control", "offline_dreaming")
TRANSPORT_PREFIXES = ("agent failed:", "repair failed:", "repair skipped:")
KILL_PROVENANCE = provenance_key("portfolio", "price_drawdown", "kill_switch")
SCHEMA_VERSION = 1

log = logging.getLogger(__name__)


class BenchmarkError(RuntimeError):
    """A run-level failure (bad store, no model, result-store IO)."""


class CaseSkip(Exception):
    """One case cannot be replayed faithfully; the reason is recorded."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _hash(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


# -- frozen memory --------------------------------------------------------------

def session_open(calendar: MarketCalendar, session_date: str) -> datetime:
    day = date.fromisoformat(session_date)
    # Scheduled open, not the broker's current state: after the close every
    # session reads closed and the broker-merged view would erase the open.
    opened = calendar.scheduled_session(day).open_dt()
    return opened or datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def frozen_memory(store: EvidenceStore, *, at: datetime) -> dict[str, Any] | None:
    """The active approved version as of the session open; None when no notes
    were active (or a later disable superseded them before that instant)."""
    for rec in store.query(type="dream_memory", subject=MEMORY_SUBJECT,
                           as_of=at, limit=10000):
        payload = rec.payload
        if payload.get("status") == "disabled":
            return None
        if payload.get("status") != "active":
            continue
        try:
            version = int(payload.get("version") or 0)
            activated = parse_utc(str(payload.get("activated_at")))
            notes = [validate_note(note) for note in payload.get("notes") or []]
        except (ProposalError, TypeError, ValueError) as exc:
            raise BenchmarkError(f"frozen memory version invalid: {exc}") from exc
        return {"version": version, "record_id": rec.id,
                "activated_at": to_utc_iso(activated), "notes": notes}
    return None


def note_block(memory: Mapping[str, Any] | None, *, now: datetime, basket: str,
               config: Any) -> dict[str, Any] | None:
    if memory is None:
        return None
    snapshot = MemorySnapshot(version=int(memory["version"]),
                              activated_at=parse_utc(str(memory["activated_at"])),
                              notes=list(memory["notes"]),
                              record_id=str(memory["record_id"]))
    return select_live_notes(snapshot, now=now, basket=basket, config=config)


def _note_summary(block: Mapping[str, Any] | None, memory: Mapping[str, Any] | None,
                  live_ids: list[str] | None = None) -> dict[str, Any] | None:
    if block is None and not live_ids:
        return None
    ids = [note["id"] for note in (block or {}).get("notes", [])]
    return {"version": (block or {}).get("version", (memory or {}).get("version")),
            "note_ids": live_ids if live_ids is not None else ids}


# -- case selection and verification -------------------------------------------

def lineage_cases(store: EvidenceStore, *, session_date: str,
                  cutoff: datetime) -> list[tuple[Any, Any]]:
    """One (base forecast, lineage head) pair per forecast lineage on the session."""
    lineages: dict[tuple, Any] = {}
    for rec in store.query(type="forecast", as_of=cutoff, limit=100000):
        key = (rec.subject, rec.payload.get("as_of"), rec.payload.get("geometry_hash"))
        lineages.setdefault(key, rec)
    pairs = []
    for head in lineages.values():
        base = store.get(head.supersedes) if head.supersedes else head
        if base is None or base.type != "forecast":
            continue
        if str(base.payload.get("session_date")) != session_date:
            continue
        pairs.append((base, head))
    # chronological, then id: deterministic and matches how the session unfolded
    pairs.sort(key=lambda pair: (str(pair[1].payload.get("as_of")), pair[0].id))
    return pairs


def note_audit(store: EvidenceStore, base_forecast_id: str) -> Any:
    for rec in store.query(type="extraction", subject=base_forecast_id, limit=10):
        if rec.payload.get("kind") == "forecast_review_notes":
            return rec
    return None


def _evidence_items(store: EvidenceStore, ids: list[str]) -> tuple[list[dict], list[str]]:
    """The exact `recent_evidence` rows for stored IDs, in the same order."""
    rows, missing = [], []
    for rid in ids:
        rec = store.get(rid)
        if rec is None or rec.type != "interpretation":
            missing.append(rid)
            continue
        payload = rec.payload
        rows.append({
            "id": rec.id,
            "as_of": to_utc_iso(rec.effective_at),
            "source": payload.get("source", "unknown"),
            "sentiment": payload.get("sentiment"),
            "importance": payload.get("importance"),
            "summary": str(payload.get("reasoning_summary", ""))[:400],
        })
    rows.sort(key=lambda row: (row["as_of"], row["id"]), reverse=True)
    return rows, missing


def _request_from_records(store: EvidenceStore, payload: Mapping[str, Any],
                          packet: Mapping[str, Any]) -> ForecastRequest:
    bar_features = packet.get("bar_features")
    portfolio = packet.get("portfolio")
    context_config = packet.get("config_snapshot")
    if not isinstance(bar_features, dict) or not isinstance(portfolio, dict) \
            or not isinstance(context_config, dict):
        raise CaseSkip("no_input_packet")
    evidence_ids = [str(i) for i in payload.get("evidence_ids") or []]
    evidence, missing = _evidence_items(store, evidence_ids)
    if missing:
        raise CaseSkip("evidence_record_missing")
    try:
        geometry = Geometry(
            bracket_mode=str(payload["bracket_mode"]),
            sl_bp=float(payload["sl_bp"]), tp_bp=float(payload["tp_bp"]),
            horizon_bars=int(payload["horizon_bars"]),
            horizon_minutes=int(payload["horizon_minutes"]),
            reward_risk=float(payload["reward_risk"]), geometry_version="",
            geometry_hash=str(payload["geometry_hash"]),
            cost_snapshot=dict(payload.get("cost_snapshot") or {}),
            atr=float(bar_features.get("atr") or 0.0),
            atr_pct=float(bar_features.get("atr_pct") or 0.0),
            sessions_used=0, adjustment_epoch=int(payload["adjustment_epoch"]))
        return ForecastRequest(
            ticker=str(payload["ticker"]), rank=int(payload["rank"]),
            percentile=float(payload["percentile"]), basket=str(payload["basket"]),
            leaderboard_row=dict(payload.get("leaderboard_row") or {}),
            geometry=geometry, screen_hash=str(payload["screen_hash"]),
            base_rates=dict(payload.get("base_rates") or {}),
            base_rate_snapshot_id=payload.get("base_rate_snapshot_id"),
            question_set_version=str(payload["question_set_version"]),
            forecaster_version=str(payload["forecaster_version"]),
            session_date=str(payload["session_date"]), evidence_ids=evidence_ids,
            evidence=evidence, bar_features=bar_features,
            portfolio_facts=portfolio, config_snapshot=context_config,
            calibration_scope=dict(payload.get("calibration_scope") or {}),
            calibration_weights=dict(payload.get("calibration_weights") or {}),
            state_features_id=payload.get("state_features_id"))
    except (KeyError, TypeError, ValueError) as exc:
        raise CaseSkip("forecast_record_incomplete") from exc


def _parser_issues(issues: list[Any]) -> list[str]:
    return [str(i) for i in issues
            if not str(i).startswith(TRANSPORT_PREFIXES)]


def matched_request(store: EvidenceStore, config: Any, payload: Mapping[str, Any],
                    packet: Mapping[str, Any]) -> ForecastRequest:
    """Rebuild the live prompt and prove every verifiable input still matches."""
    if not packet or not packet.get("context_hash"):
        raise CaseSkip("no_input_packet")
    if str(payload.get("forecaster_version")) != str(
            config.get("probability.forecaster.prompt_version", "v1")):
        raise CaseSkip("prompt_version_changed")
    if dict(packet.get("forecaster_settings") or {}) != dict(
            config.get("agents.probability_forecaster", {}) or {}):
        raise CaseSkip("forecaster_settings_changed")
    request = _request_from_records(store, payload, packet)
    issues = list(payload.get("validation_issues") or [])
    if not any(str(i).startswith("agent failed:") for i in issues):
        saved = dict(payload.get("parsed_answers") or {})
        saved.pop("cited_evidence_ids", None)
        reparsed, reissues = validate_forecast(
            payload.get("raw_answers") or {}, evidence_ids=set(request.evidence_ids))
        if reparsed != saved or _parser_issues(issues) != reissues:
            raise CaseSkip("parser_or_contract_changed")
    try:
        current = context_fingerprint(build_context(request, config))
    except (KeyError, TypeError, ValueError) as exc:
        raise CaseSkip("context_rebuild_failed") from exc
    if current != packet.get("context_hash"):
        raise CaseSkip("context_hash_mismatch")
    return request


# -- offline forecast -----------------------------------------------------------

def run_offline_forecast(client: QcaClient, config: Any, request: ForecastRequest,
                         notes: Mapping[str, Any] | None, *,
                         now: Callable[[], datetime]) -> dict[str, Any]:
    """One offline forecast, mirroring the live one-call + one-repair policy."""
    context = build_context(request, config, review_notes=notes)
    timeout = float(config.get("probability.forecaster.timeout_seconds", 180))
    repairs = int(config.get("probability.forecaster.repairs", 1))
    ledger = client.ledger
    tokens_before = ledger.total_spent
    raw: Any = {}
    parsed: dict[str, Any] = {}
    issues: list[str] = []
    repair = None
    dispatches = 0
    try:
        raw = client.dispatch(ROLE, "forecast", context, timeout=timeout)
        dispatches += 1
        parsed, issues = validate_forecast(raw, evidence_ids=set(request.evidence_ids))
    except AgentError as exc:
        issues = [f"agent failed: {exc}"]
    if issues and not any(str(i).startswith("agent failed:") for i in issues) \
            and repairs > 0:
        first = list(issues)
        try:
            raw = client.dispatch(ROLE, "repair", {
                **context, "task": "repair", "invalid_output": raw,
                "validation_error": "; ".join(first)}, timeout=timeout)
            dispatches += 1
        except AgentError as exc:
            issues = first + [f"repair failed: {exc}"]
        else:
            parsed, issues = validate_forecast(
                raw, evidence_ids=set(request.evidence_ids))
            repair = {"attempted": True, "passed": not issues, "reasons": first}
    cited = raw.get("cited_evidence_ids") if isinstance(raw, dict) else None
    if isinstance(cited, list):
        parsed = {**parsed, "cited_evidence_ids": [i for i in cited
                                                   if isinstance(i, str)]}
    return {"source": "offline", "status": "done", "parsed": parsed,
            "issues": issues, "raw": raw if isinstance(raw, dict) else {},
            "valid": forecast_is_tradeable(parsed, issues), "repair": repair,
            "dispatches": dispatches,
            "tokens": max(0, ledger.total_spent - tokens_before),
            "context_hash": context_fingerprint(context),
            "recorded_at": to_utc_iso(now())}


def live_rejection(store: EvidenceStore, forecast_id: str,
                   ticker: str) -> dict[str, Any] | None:
    """The recorded post-validation refusal for this decision, if any."""
    for rec in store.query(type="extraction", subject=ticker, limit=10000):
        payload = rec.payload
        if (payload.get("kind") == "probability_entry_rejected"
                and payload.get("forecast_id") == forecast_id):
            return {"reasons": list(payload.get("reasons") or [])}
    return None


def live_arm(payload: Mapping[str, Any], notes: Mapping[str, Any] | None,
             rejection: Mapping[str, Any] | None = None) -> dict[str, Any]:
    parsed = dict(payload.get("parsed_answers") or {})
    issues = [str(i) for i in payload.get("validation_issues") or []]
    return {"source": "live_record", "status": "done", "parsed": parsed,
            "issues": issues, "raw": dict(payload.get("raw_answers") or {}),
            "valid": forecast_is_tradeable(parsed, issues), "repair": None,
            "dispatches": 0, "tokens": 0,
            "context_hash": ((payload.get("input_packet") or {}).get("context_hash")),
            "notes": dict(notes) if notes else None,
            "entry_rejected": dict(rejection) if rejection else None}


# -- scoring --------------------------------------------------------------------

def _probabilities(parsed: Mapping[str, Any] | None) -> dict[str, float] | None:
    probs = ((parsed or {}).get("long_bracket") or {}).get("probs")
    if not isinstance(probs, dict) or set(probs) != set(OUTCOMES):
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in probs.values()):
        return None
    return {k: float(v) for k, v in probs.items()}


def _brier(probs: Mapping[str, float], outcome: str) -> float:
    return sum((float(probs[k]) - (1.0 if k == outcome else 0.0)) ** 2 for k in OUTCOMES)


def _fit_as_of(store: EvidenceStore, payload: Mapping[str, Any],
               as_of: datetime) -> dict[str, Any] | None:
    scope = payload.get("calibration_scope") or {}
    scope_hash = scope.get("scope_hash") if isinstance(scope, dict) else None
    if scope_hash:
        rec = store.latest("calibration_fit", subject=str(scope_hash), as_of=as_of)
        if rec is not None:
            return dict(rec.payload)
    weight = (payload.get("calibration_weights") or {}).get("w_model")
    if isinstance(weight, (int, float)) and not isinstance(weight, bool) \
            and 0.0 <= float(weight) <= 1.0:
        return {"w_model": float(weight)}
    return None


def _drift_as_of(store: EvidenceStore, payload: Mapping[str, Any],
                 as_of: datetime) -> dict[str, Any] | None:
    scope_hash = (payload.get("calibration_scope") or {}).get("scope_hash")
    if not scope_hash:
        return None
    for rec in store.query(type="extraction", subject=str(scope_hash),
                           as_of=as_of, limit=50):
        if rec.payload.get("kind") == "probability_drift":
            return {"status": rec.payload.get("status"),
                    "model_weight_zero": bool(rec.payload.get("model_weight_zero"))}
    return None


def score_pair(payload: Mapping[str, Any], control: Mapping[str, Any],
               dreaming: Mapping[str, Any],
               label: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    if label is None:
        return None, "pending_label"
    if label.get("unlabelable"):
        return None, f"unlabelable:{label.get('reason') or 'unknown'}"
    outcome = label.get("outcome")
    if outcome not in OUTCOMES:
        return None, "label_outcome_missing"
    c = _probabilities(control.get("parsed"))
    d = _probabilities(dreaming.get("parsed"))
    if c is None or d is None:
        return None, "arm_probabilities_missing"
    out: dict[str, Any] = {"outcome": outcome, "pair_count": 1,
                           "brier_control": _brier(c, outcome),
                           "brier_dreaming": _brier(d, outcome)}
    out["lift"] = out["brier_control"] - out["brier_dreaming"]
    base = (payload.get("base_rates") or {}).get("probabilities")
    weight = (payload.get("calibration_weights") or {}).get("w_model")
    if isinstance(base, dict) and set(base) == set(OUTCOMES):
        out["brier_base"] = _brier({k: float(v) for k, v in base.items()}, outcome)
        if isinstance(weight, (int, float)) and not isinstance(weight, bool) \
                and 0.0 <= float(weight) <= 1.0:
            try:
                bc = blend_probabilities(c, base, float(weight))
                bd = blend_probabilities(d, base, float(weight))
            except ValueError:
                bc = bd = None
            if bc is not None and bd is not None:
                out["brier_blended_control"] = _brier(bc, outcome)
                out["brier_blended_dreaming"] = _brier(bd, outcome)
                out["blended_lift"] = (out["brier_blended_control"]
                                       - out["brier_blended_dreaming"])
    return out, None


# -- decision replay ------------------------------------------------------------

def _gate_map(payload: Mapping[str, Any]) -> dict[str, bool]:
    gates: dict[str, bool] = {}
    for gate in payload.get("gate_trace") or []:
        if isinstance(gate, dict) and gate.get("gate"):
            gates[str(gate["gate"])] = bool(gate.get("passed"))
    return gates


def _sizing_ctx(payload: Mapping[str, Any]) -> SizingContext | None:
    data = (payload.get("sizing_inputs") or {}).get("ctx")
    if not isinstance(data, dict):
        return None
    try:
        values = dict(data)
        for key in ("cluster_members", "sector_members", "basket_members"):
            values[key] = tuple(values.get(key) or ())
        return SizingContext(**values)
    except (TypeError, ValueError):
        return None


def _risk_gates(store: EvidenceStore, config: Any, calendar: MarketCalendar, *,
                equity: float, as_of: datetime) -> dict[str, bool | None]:
    kill_active = False
    resume_equity: float | None = None
    for rec in store.query(subject="portfolio", as_of=as_of, limit=10000):
        if rec.type in ("risk_observation", "risk_resolution") \
                and rec.payload.get("provenance") == KILL_PROVENANCE:
            if rec.type == "risk_observation":
                kill_active = True
            else:
                resumed = rec.payload.get("equity_at_resume")
                resume_equity = float(resumed) if resumed is not None else None
            break
    peak_rec = store.latest("feature_snapshot", subject="equity_peak", as_of=as_of)
    peak = float(peak_rec.payload.get("equity") or 0.0) if peak_rec else equity
    max_dd = float(config.get("risk.max_drawdown_pct", 0.10))
    breached = peak > 0 and (peak - equity) / peak >= max_dd
    # Mirror ProposalValidator.kill_switch_blocked: after an operator resume the
    # kill re-fires only when equity is back below the resume level.
    refired = breached and resume_equity is not None and equity < resume_equity
    try:
        window = calendar.daily_loss_window_start(as_of)
        baseline_rec = store.latest(
            "feature_snapshot",
            subject=f"equity_baseline:{window.date().isoformat()}", as_of=as_of)
    except (AssertionError, ValueError):
        baseline_rec = None
    daily: bool | None = None
    if baseline_rec is not None:
        baseline = float(baseline_rec.payload.get("equity") or 0.0)
        stop = float(config.get("risk.daily_loss_stop_pct", 0.03))
        daily = not (baseline > 0 and (baseline - equity) / baseline >= stop)
    return {"kill_switch_clear": not (kill_active or refired),
            "daily_loss_clear": daily}


def _factor_clear(config: Any, ticker: str) -> bool | None:
    groups = config.get("risk.factor_groups", {}) or {}
    if not isinstance(groups, dict):
        return True
    for members in groups.values():
        if ticker in (members or ()):
            return None  # current holdings per name are not recorded
    return True


def replay_validation(store: EvidenceStore, config: Any, calendar: MarketCalendar,
                      *, payload: Mapping[str, Any], arm: Mapping[str, Any],
                      sizing: Mapping[str, Any] | None, as_of: datetime,
                      cash: float | None) -> dict[str, Any]:
    """The side-effect-free part of ProposalValidator's entry checks."""
    checks: dict[str, bool | None] = {}
    cited = [i for i in ((arm.get("parsed") or {}).get("cited_evidence_ids") or [])
             if i in set(payload.get("evidence_ids") or [])]
    checks["citations"] = not validate_citations(
        store, [str(i) for i in cited], str(payload.get("ticker")), as_of)
    equity = float((sizing or {}).get("equity") or 0.0)
    checks.update(_risk_gates(store, config, calendar, equity=equity, as_of=as_of))
    checks["factor_concentration"] = _factor_clear(config, str(payload.get("ticker")))
    notional = float((sizing or {}).get("quantity") or 0.0) * float(
        (sizing or {}).get("price") or 0.0)
    reserve = float(config.get("execution.cost_model.fee_per_order", 0.0)) \
        + notional * float(config.get("execution.cost_model.slippage_bps", 0.0)) / 10_000.0
    checks["buying_power"] = None if cash is None else notional + reserve <= cash
    guard = CompetitionGuard(store, calendar, config, now=lambda: as_of)
    checks["order_budget"] = guard.order_budget_available(as_of)
    unverified = [name for name, ok in checks.items() if ok is None]
    status = ("unverified" if unverified
              else "passed" if all(checks.values()) else "failed")
    return {"status": status, "checks": checks, "unverified": unverified}


def replay_decision(store: EvidenceStore, config: Any, calendar: MarketCalendar,
                    payload: Mapping[str, Any], *, arm: Mapping[str, Any],
                    as_of: datetime) -> dict[str, Any]:
    gates = _gate_map(payload)
    missing = [name for name in MARKET_GATES if name not in gates]
    if missing:
        return {"status": "unavailable", "reason": "market_gate_facts_missing",
                "missing": missing}
    fit = _fit_as_of(store, payload, as_of)
    decision = evaluate_policy(
        forecast={**dict(payload), "parsed_answers": dict(arm.get("parsed") or {}),
                  "validation_issues": list(arm.get("issues") or [])},
        forecast_id="benchmark", candidate={
            "ticker": payload.get("ticker"),
            "eligible": gates["candidate_eligible"], "blocked": False},
        base_rates=payload.get("base_rates") or {}, calibration_fit=fit,
        config=config, quote_price=1.0 if gates["fresh_quote_and_state"] else 0.0,
        quote_fresh=gates["fresh_quote_and_state"],
        portfolio_fresh=gates["fresh_quote_and_state"],
        legacy_position=not gates["legacy_position_cutover"],
        open_bracket=not gates["no_open_bracket"],
        unknown_orders=not gates["no_unknown_orders"],
        operator_blocked=not gates["operator_clear"],
        competition_ok=gates["competition_caps"], competition_reason=None,
        session_entry_allowed=gates["session_window"],
        drift=_drift_as_of(store, payload, as_of))
    return {"status": "ok", "action": decision.action, "gates": decision.gates,
            "ev": decision.ev, "reasons": decision.reasons}


def _replayed_size(config: Any, payload: Mapping[str, Any],
                   parsed: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    inputs = payload.get("sizing_inputs") or {}
    ctx = _sizing_ctx(payload)
    if ctx is None:
        return None, "sizing_inputs_missing"
    confidence = float(((parsed.get("direction") or {}).get("p")) or 0.5)
    try:
        sizing = size_entry(config=config, ctx=ctx, sl_bp=float(inputs["sl_bp"]),
                            confidence=confidence,
                            correlated=bool(inputs.get("correlated")),
                            high_volatility=bool(inputs.get("high_volatility")),
                            drawdown=float(inputs.get("drawdown") or 0.0),
                            competition_room=inputs.get("competition_room"))
    except (KeyError, TypeError, ValueError) as exc:
        return None, f"sizing_replay_failed:{exc}"
    sizing["price"] = ctx.price
    sizing["equity"] = ctx.equity
    sizing["config_hash"] = inputs.get("config_hash")
    return sizing, None


def _arm_pnl(sizing: Mapping[str, Any] | None,
             label: Mapping[str, Any] | None) -> tuple[float | None, str | None]:
    if label is None:
        return None, "pending_label"
    if label.get("unlabelable"):
        return None, f"unlabelable:{label.get('reason') or 'unknown'}"
    realized = label.get("realized_r")
    risk = float((sizing or {}).get("actual_risk_usd") or 0.0)
    if realized is None:
        return None, "label_realized_r_missing"
    if risk <= 0:
        return None, "sizing_risk_missing"
    return float(realized) * risk, None


def _replay_arm(store: EvidenceStore, config: Any, calendar: MarketCalendar,
                payload: Mapping[str, Any], arm: Mapping[str, Any],
                label: Mapping[str, Any] | None, *, as_of: datetime,
                live_recorded: bool) -> dict[str, Any]:
    """Policy + sizing + validation subset for one arm, then its bracket P&L.

    The live arm is never re-decided: its recorded action and sizing are the
    arm. The replay is kept beside it as an audit consistency check.
    """
    audit = None
    if live_recorded:
        recorded = str(payload.get("action") or "no-action")
        replay = replay_decision(store, config, calendar, payload, arm=arm,
                                 as_of=as_of)
        audit = ({"replayed_action": replay.get("action"),
                  "matches_live": replay.get("action") == recorded,
                  "status": replay["status"]}
                 if replay["status"] == "ok" else
                 {"status": replay["status"], "reason": replay.get("reason"),
                  "matches_live": None})
        if recorded != "buy":
            return {"action": "no-action", "source": "live_record", "audit": audit,
                    "validation": None, "pnl_usd": 0.0, "pnl_reason": "no_entry"}
        if arm.get("entry_rejected"):
            return {"action": "no-action", "source": "live_record",
                    "reason": "entry_rejected_after_validation", "audit": audit,
                    "rejection": arm["entry_rejected"],
                    "validation": {"status": "failed", "source": "live_record",
                                   "reasons": list((arm["entry_rejected"] or {})
                                                   .get("reasons") or [])},
                    "pnl_usd": 0.0, "pnl_reason": "no_entry"}
        sizing = payload.get("sizing") or {}
        if not sizing.get("quantity"):
            return {"action": "unavailable", "source": "live_record",
                    "reason": "live_sizing_missing", "audit": audit,
                    "validation": None, "pnl_usd": None,
                    "pnl_reason": "live_sizing_missing"}
        pnl, reason = _arm_pnl(sizing, label)
        return {"action": "buy", "source": "live_record", "audit": audit,
                "validation": {"status": "recorded", "source": "live_record",
                               "unverified": ["validation_not_replayed"]},
                "sizing": sizing, "pnl_usd": pnl, "pnl_reason": reason}

    if not arm.get("valid"):
        return {"action": "no-action", "reason": "forecast_invalid",
                "validation": None, "pnl_usd": 0.0, "pnl_reason": "no_entry"}
    decision = replay_decision(store, config, calendar, payload, arm=arm, as_of=as_of)
    if decision["status"] != "ok":
        return {"action": "unavailable", "reason": decision["reason"],
                "missing": decision.get("missing"), "validation": None,
                "pnl_usd": None, "pnl_reason": "decision_unavailable"}
    if decision["action"] != "buy":
        return {"action": "no-action", "reasons": decision["reasons"],
                "gates": decision["gates"], "validation": None,
                "pnl_usd": 0.0, "pnl_reason": "no_entry"}
    sizing, sizing_error = _replayed_size(config, payload, arm.get("parsed") or {})
    if sizing_error is not None:
        return {"action": "unavailable", "reason": sizing_error,
                "validation": None, "pnl_usd": None, "pnl_reason": sizing_error}
    ctx = _sizing_ctx(payload)
    validation = replay_validation(
        store, config, calendar, payload=payload, arm=arm, sizing=sizing,
        as_of=as_of, cash=ctx.cash if ctx is not None else None)
    if sizing.get("blocked"):
        return {"action": "no-action", "reason": "sizing_blocked",
                "sizing_reason": sizing.get("blocked_reason"), "sizing": sizing,
                "validation": None, "pnl_usd": 0.0, "pnl_reason": "no_entry"}
    if validation["status"] == "failed":
        return {"action": "no-action", "reason": "validation_failed",
                "validation": validation, "sizing": sizing,
                "pnl_usd": 0.0, "pnl_reason": "no_entry"}
    if validation["status"] == "unverified":
        return {"action": "unavailable", "reason": "shared_gate_state_unverified",
                "validation": validation, "sizing": sizing,
                "pnl_usd": None, "pnl_reason": "shared_gate_state_unverified"}
    pnl, reason = _arm_pnl(sizing, label)
    return {"action": "buy", "validation": validation, "sizing": sizing,
            "pnl_usd": pnl, "pnl_reason": reason}


# -- results store --------------------------------------------------------------

class ResultStore:
    """Separate SQLite file: cases rows plus one manifest row per session run."""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS cases (
                variant TEXT NOT NULL, case_id TEXT NOT NULL, session_date TEXT NOT NULL,
                payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (variant, case_id));
            CREATE TABLE IF NOT EXISTS runs (
                variant TEXT NOT NULL, session_date TEXT NOT NULL,
                payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (variant, session_date));
        """)

    def close(self) -> None:
        self._db.close()

    def get_case(self, variant: str, case_id: str) -> dict | None:
        row = self._db.execute(
            "SELECT payload FROM cases WHERE variant = ? AND case_id = ?",
            (variant, case_id)).fetchone()
        return json.loads(row["payload"]) if row else None

    def put_case(self, variant: str, record: Mapping[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO cases (variant, case_id, session_date, payload, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(variant, case_id) DO UPDATE SET "
            "payload = excluded.payload, updated_at = excluded.updated_at",
            (variant, record["case_id"], record["session_date"],
             json.dumps(record, sort_keys=True, default=str), to_utc_iso(datetime.now(timezone.utc))))
        self._db.commit()

    def put_run(self, variant: str, session_date: str, manifest: Mapping[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO runs (variant, session_date, payload, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(variant, session_date) DO UPDATE SET "
            "payload = excluded.payload, updated_at = excluded.updated_at",
            (variant, session_date, json.dumps(manifest, sort_keys=True, default=str),
             to_utc_iso(datetime.now(timezone.utc))))
        self._db.commit()

    def run(self, variant: str, session_date: str) -> dict | None:
        row = self._db.execute(
            "SELECT payload FROM runs WHERE variant = ? AND session_date = ?",
            (variant, session_date)).fetchone()
        return json.loads(row["payload"]) if row else None

    def variants(self) -> list[str]:
        rows = self._db.execute(
            "SELECT variant, MAX(updated_at) AS newest FROM cases GROUP BY variant "
            "ORDER BY newest DESC").fetchall()
        return [row["variant"] for row in rows]

    def sessions(self, variant: str) -> list[str]:
        rows = self._db.execute(
            "SELECT DISTINCT session_date FROM cases WHERE variant = ? "
            "ORDER BY session_date", (variant,)).fetchall()
        return [row["session_date"] for row in rows]

    def cases(self, variant: str, session_date: str) -> list[dict]:
        rows = self._db.execute(
            "SELECT payload FROM cases WHERE variant = ? AND session_date = ? "
            "ORDER BY case_id", (variant, session_date)).fetchall()
        return [json.loads(row["payload"]) for row in rows]


# -- one case -------------------------------------------------------------------

def _variant(config: Any, mode: str) -> str:
    # Memory version is per-case metadata, not part of the variant: notes change
    # between sessions and the charts must still accumulate across them.
    fingerprint = {
        "mode": mode, "config": getattr(config, "hash", ""),
        "prompt": config.get("probability.forecaster.prompt_version", "v1"),
        "agent": dict(config.get("agents.probability_forecaster", {}) or {}),
    }
    return f"{mode}-{_hash(fingerprint)}"


def _excluded(record: dict[str, Any], reason: str) -> dict[str, Any]:
    record.update({"status": "excluded", "exclusion": reason})
    return record


def build_case(store: EvidenceStore, config: Any, calendar: MarketCalendar,
               base: Any, head: Any, *, memory: Mapping[str, Any] | None,
               clients: Callable[[], QcaClient | None], mode: str,
               now: Callable[[], datetime]) -> dict[str, Any]:
    payload = dict(head.payload)
    packet = dict(payload.get("input_packet") or {})
    as_of = parse_utc(str(payload["as_of"]))
    audit = note_audit(store, base.id)
    live_ids = list(audit.payload.get("note_ids") or []) if audit is not None else []
    live_is_dreaming = bool(live_ids)
    block = note_block(memory, now=as_of, basket=str(payload.get("basket") or ""),
                       config=config)
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "case_id": base.id, "forecast_id": head.id,
        "session_date": str(payload.get("session_date")), "ticker": payload.get("ticker"),
        "as_of": payload.get("as_of"), "bar_end": (
            payload.get("input_packet") or {}).get("bar_features", {}).get("last_bar_end"),
        "geometry_hash": payload.get("geometry_hash"),
        "evidence_ids": list(payload.get("evidence_ids") or []),
        "input_hash": packet.get("context_hash"),
        "memory": ({"version": memory["version"], "record_id": memory["record_id"],
                    "activated_at": memory["activated_at"]} if memory else None),
        "live_arm": "dreaming" if live_is_dreaming else "control",
        "live_notes": ({"version": audit.payload.get("memory_version"),
                        "note_ids": live_ids} if live_is_dreaming else None),
        "mode": mode, "status": "arms_pending", "exclusion": None, "label": None,
        "scores": None, "decision": None, "limitations": [], "arms": {},
    }
    # A note created from a graded case must never grade that same case.
    source_cases = set()
    for note in (memory or {}).get("notes", []):
        if note["note_id"] in {n["id"] for n in (block or {}).get("notes", [])} \
                or note["note_id"] in live_ids:
            source_cases.update(note.get("source_forecast_ids") or [])
    if base.id in source_cases or head.id in source_cases:
        return _excluded(record, "note_source_case")
    try:
        if mode == "full_replay":
            request = _request_from_records(store, payload, packet)
        else:
            request = matched_request(store, config, payload, packet)
    except CaseSkip as exc:
        return _excluded(record, exc.reason)

    if mode == "paired":
        record["treatment"] = "control" if live_is_dreaming else (
            "dreaming" if block is not None else "none")
        rejection = (live_rejection(store, head.id, str(payload.get("ticker")))
                     if payload.get("action") == "buy" else None)
        record["arms"]["live"] = live_arm(payload, record["live_notes"], rejection)
        if payload.get("action") == "buy" and rejection is None:
            # Bracket-open refusals (max brackets, session edge) are not stored.
            record["limitations"].append("bracket_open_outcome_not_recorded")
        offline_role = "control" if live_is_dreaming else (
            "dreaming" if block is not None else None)
        online_control, online_dreaming = (
            ("offline_control", "live") if live_is_dreaming
            else ("live", "offline_dreaming"))
    else:
        record["treatment"] = "dreaming" if block is not None else "none"
        offline_role = None
        online_control, online_dreaming = "offline_control", "offline_dreaming"
    record["control_arm"], record["dreaming_arm"] = online_control, online_dreaming
    record["offline_arm"] = ("both" if mode == "full_replay" and block is not None
                             else offline_role)

    needed = []
    if mode == "full_replay":
        needed = ["control", "dreaming"] if block is not None else []
    elif offline_role is not None:
        needed = [offline_role]
    if needed:
        try:
            client = clients()
        except BenchmarkError as exc:
            record["status"] = "offline_not_run"
            record["offline_error"] = str(exc)
            return record
    for role in needed:
        notes = block if role == "dreaming" else None
        result = run_offline_forecast(client, config, request, notes, now=now)
        result["notes"] = _note_summary(notes, memory)
        record["arms"][f"offline_{role}"] = result
    if not needed:
        record["limitations"].append("no_treatment_no_model_call")
    record["status"] = "arms_done"
    return record


def score_case(store: EvidenceStore, config: Any, calendar: MarketCalendar,
               record: dict[str, Any], head: Any, *, now: datetime) -> dict[str, Any]:
    """Join the matured label and both arm scores/decisions to a done case."""
    if record["status"] in ("excluded", "offline_not_run"):
        return record
    payload = dict(head.payload)
    as_of = parse_utc(str(payload["as_of"]))
    label_rec = store.latest("forecast_label", subject=head.id, as_of=now)
    label = dict(label_rec.payload) if label_rec is not None else None
    record["label"] = label
    control = record["arms"].get(record["control_arm"])
    dreaming = record["arms"].get(record["dreaming_arm"])
    if record["treatment"] == "none":
        record["status"] = "no_treatment"
        return record
    if control is None or dreaming is None:
        record["status"] = "arms_pending"
        return record
    record["control_notes"] = control.get("notes")
    record["dreaming_notes"] = dreaming.get("notes")
    scores, reason = score_pair(payload, control, dreaming, label)
    record["scores"] = scores
    record["score_skip"] = reason
    decisions = {}
    for name, role in (("control", record["control_arm"]),
                       ("dreaming", record["dreaming_arm"])):
        live_recorded = role == "live"
        decisions[name] = _replay_arm(store, config, calendar, payload,
                                      record["arms"][role], label,
                                      as_of=as_of, live_recorded=live_recorded)
    decision = {"control": decisions["control"], "dreaming": decisions["dreaming"]}
    both = [decisions["control"]["pnl_usd"], decisions["dreaming"]["pnl_usd"]]
    if None in both:
        decision["impact_usd"] = None
        decision["impact_reason"] = ("; ".join(sorted({
            decisions["control"]["pnl_reason"] or "",
            decisions["dreaming"]["pnl_reason"] or ""} - {""})) or "unavailable")
    else:
        decision["impact_usd"] = both[1] - both[0]
        decision["impact_reason"] = None
    added = decisions["control"]["action"] != "buy" \
        and decisions["dreaming"]["action"] == "buy"
    removed = decisions["control"]["action"] == "buy" \
        and decisions["dreaming"]["action"] != "buy"
    decision["entry_added"] = added
    decision["entry_skipped"] = removed
    if decisions["control"]["action"] == "buy" and decisions["dreaming"]["action"] == "buy":
        qc = (decisions["control"].get("sizing") or {}).get("quantity")
        qd = (decisions["dreaming"].get("sizing") or {}).get("quantity")
        decision["size_changed"] = qc != qd
    else:
        decision["size_changed"] = False
    record["decision"] = decision
    if scores is not None:
        record["status"] = "scored"
    elif (reason or "").startswith("unlabelable") or reason == "label_outcome_missing":
        record["status"] = "unscorable"
    elif reason == "arm_probabilities_missing":
        record["status"] = "unscorable"
    else:
        record["status"] = "pending_label"
    return record


# -- summaries ------------------------------------------------------------------

def summarize(cases: list[dict[str, Any]], *, session_date: str, variant: str,
              mode: str, manifest: Mapping[str, Any]) -> dict[str, Any]:
    counts = {"selected": len(cases), "excluded": 0, "replayable": 0,
              "note_applied": 0, "no_treatment": 0, "offline_not_run": 0,
              "pending_label": 0, "unscorable": 0, "valid_pairs": 0}
    exclusions: dict[str, int] = {}
    arms = {"invalid": {"control": 0, "dreaming": 0},
            "refusals": {"control": 0, "dreaming": 0},
            "pending": {"control": 0, "dreaming": 0}}
    offline = {"attempts": 0, "repair_calls": 0, "tokens": 0, "calls": 0}
    sums = {"control": 0.0, "dreaming": 0.0, "base": 0.0, "n_base": 0,
            "blended_control": 0.0, "blended_dreaming": 0.0, "n_blended": 0}
    coverage = {"n_control": 0, "n_dreaming": 0, "sum_control": 0.0,
                "sum_dreaming": 0.0}
    decision = {"quantified": 0, "unavailable": 0, "impact_usd": 0.0,
                "entries_added": 0, "entries_skipped": 0, "size_changed": 0,
                "unavailable_reasons": {}}
    for case in cases:
        if case["status"] == "excluded":
            counts["excluded"] += 1
            key = case.get("exclusion") or "unknown"
            exclusions[key] = exclusions.get(key, 0) + 1
            continue
        counts["replayable"] += 1
        if case["status"] == "no_treatment":
            counts["no_treatment"] += 1
        if case["status"] == "offline_not_run":
            counts["offline_not_run"] += 1
        for role in _ARM_ROLES:
            arm = (case.get("arms") or {}).get(role)
            if arm is None or arm.get("alias_of"):
                continue
            if arm.get("dispatches", 0) > 0:
                offline["calls"] += int(arm["dispatches"])
                offline["attempts"] += 1
                offline["tokens"] += int(arm.get("tokens") or 0)
                if arm.get("repair"):
                    offline["repair_calls"] += 1
        control = (case.get("arms") or {}).get(case.get("control_arm") or "")
        dreaming = (case.get("arms") or {}).get(case.get("dreaming_arm") or "")
        for name, arm in (("control", control), ("dreaming", dreaming)):
            if arm is None:
                continue
            if any(str(i).startswith("agent failed:") for i in arm.get("issues") or []):
                arms["refusals"][name] += 1
            elif not arm.get("valid"):
                arms["invalid"][name] += 1
        scores = case.get("scores")
        if scores:
            counts["valid_pairs"] += 1
            sums["control"] += scores["brier_control"]
            sums["dreaming"] += scores["brier_dreaming"]
            if "brier_base" in scores:
                sums["base"] += scores["brier_base"]
                sums["n_base"] += 1
            if "blended_lift" in scores:
                sums["blended_control"] += scores["brier_blended_control"]
                sums["blended_dreaming"] += scores["brier_blended_dreaming"]
                sums["n_blended"] += 1
            coverage["n_control"] += 1
            coverage["n_dreaming"] += 1
            coverage["sum_control"] += scores["brier_control"]
            coverage["sum_dreaming"] += scores["brier_dreaming"]
        elif case["status"] == "pending_label":
            counts["pending_label"] += 1
        elif case["status"] == "unscorable":
            counts["unscorable"] += 1
        if case["treatment"] in ("control", "dreaming") \
                and case["status"] != "offline_not_run":
            counts["note_applied"] += 1
        dec = case.get("decision")
        if dec:
            if dec.get("impact_usd") is None:
                decision["unavailable"] += 1
                reason = dec.get("impact_reason") or "unavailable"
                decision["unavailable_reasons"][reason] = (
                    decision["unavailable_reasons"].get(reason, 0) + 1)
            else:
                decision["quantified"] += 1
                decision["impact_usd"] += float(dec["impact_usd"])
            decision["entries_added"] += int(bool(dec.get("entry_added")))
            decision["entries_skipped"] += int(bool(dec.get("entry_skipped")))
            decision["size_changed"] += int(bool(dec.get("size_changed")))
    n = counts["valid_pairs"]
    brier = {
        "pair_count": n,
        "brier_control": sums["control"] / n if n else None,
        "brier_dreaming": sums["dreaming"] / n if n else None,
        "lift": (sums["control"] - sums["dreaming"]) / n if n else None,
        "sum_control": sums["control"], "sum_dreaming": sums["dreaming"],
        "base_rate": ({"pair_count": sums["n_base"],
                       "brier": sums["base"] / sums["n_base"]}
                      if sums["n_base"] else None),
        "blended": ({"pair_count": sums["n_blended"],
                     "brier_control": sums["blended_control"] / sums["n_blended"],
                     "brier_dreaming": sums["blended_dreaming"] / sums["n_blended"],
                     "lift": (sums["blended_control"] - sums["blended_dreaming"])
                     / sums["n_blended"]} if sums["n_blended"] else None),
    }
    return {
        "schema_version": SCHEMA_VERSION, "session_date": session_date,
        "variant": variant, "mode": mode, "pair_mode": mode,
        "generated_at": to_utc_iso(datetime.now(timezone.utc)),
        "manifest": dict(manifest),
        "counts": counts, "exclusions": exclusions, "arms": arms,
        "note_coverage": (counts["note_applied"] / counts["replayable"]
                          if counts["replayable"] else None),
        "offline": {**offline,
                    "cost_usd": _token_cost(offline["tokens"], manifest)},
        "brier": brier,
        "coverage_view": {
            "label": "coverage-adjusted (no-treatment cases enter as zero lift)",
            "cases": n + counts["no_treatment"], "tested_pairs": n,
            "lift": ((sums["control"] - sums["dreaming"])
                     / (n + counts["no_treatment"]))
            if n + counts["no_treatment"] else None,
        },
        "decision": decision,
        "full_replay": mode == "full_replay",
    }


def _token_cost(tokens: int, manifest: Mapping[str, Any]) -> float | None:
    rate = (manifest.get("simulation") or {}).get("token_cost_usd_per_million")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        return round(tokens / 1_000_000 * float(rate), 6)
    return None


def render_summary(summary: Mapping[str, Any]) -> str:
    c = summary["counts"]
    b = summary["brier"]
    d = summary["decision"]
    o = summary["offline"]
    lines = [
        f"# Dream benchmark — {summary['session_date']} ({summary['mode']})",
        "",
        f"variant `{summary['variant']}` · generated {summary['generated_at']}",
        "",
        "## Coverage",
        "",
        "| selected | excluded | replayable | note-applied | no treatment | "
        "offline not run | pending label | valid pairs |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {c['selected']} | {c['excluded']} | {c['replayable']} | "
        f"{c['note_applied']} | {c['no_treatment']} | {c['offline_not_run']} | "
        f"{c['pending_label']} | {c['valid_pairs']} |",
        "",
        f"note coverage: {_pct(summary['note_coverage'])} · "
        f"invalid arms (control/dreaming): {summary['arms']['invalid']['control']}/"
        f"{summary['arms']['invalid']['dreaming']} · refusals: "
        f"{summary['arms']['refusals']['control']}/"
        f"{summary['arms']['refusals']['dreaming']}",
        "",
        "## Forecast score (multiclass Brier, same matured label pairs)",
        "",
        "| pairs | control | dreaming | lift | base-rate | blended lift |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {b['pair_count']} | {_f(b['brier_control'])} | {_f(b['brier_dreaming'])} | "
        f"{_f(b['lift'])} | {_f((b['base_rate'] or {}).get('brier'))} | "
        f"{_f((b['blended'] or {}).get('lift'))} |",
        "",
        "## Simulated decision impact (not portfolio P&L)",
        "",
        f"quantified cases: {d['quantified']} · unavailable: {d['unavailable']} · "
        f"entries added: {d['entries_added']} · entries skipped: "
        f"{d['entries_skipped']} · size changed: {d['size_changed']}",
        "",
        f"after-cost cumulative impact: **{_money(d['impact_usd'])}**",
    ]
    if d["unavailable_reasons"]:
        lines += ["", "unavailable reasons: " + ", ".join(
            f"{k} ({v})" for k, v in sorted(d["unavailable_reasons"].items()))]
    if summary["exclusions"]:
        lines += ["", "## Exclusions", "",
                  "| reason | cases |", "| --- | ---: |"]
        lines += [f"| {k} | {v} |" for k, v in sorted(summary["exclusions"].items())]
    lines += ["", "## Offline model use", "",
              f"attempts {o['attempts']} · dispatches {o['calls']} · repair calls "
              f"{o['repair_calls']} · tokens {o['tokens']} · cost "
              f"{_money(o['cost_usd']) if o['cost_usd'] is not None else 'unpriced'}",
              "", "## Manifest", "", "```json",
              json.dumps(summary["manifest"], indent=2, sort_keys=True, default=str),
              "```", "",
              "Full replay arms are reported under their own variant and are never "
              "mixed into the paired totals above." if summary["full_replay"] else
              "Paired mode reuses the saved live arm; only the counterfactual arm "
              "is dispatched offline.", ""]
    return "\n".join(lines)


def _f(value: Any) -> str:
    return "—" if value is None else f"{float(value):.4f}"


def _pct(value: Any) -> str:
    return "—" if value is None else f"{float(value):.0%}"


def _money(value: Any) -> str:
    return "—" if value is None else f"${float(value):,.2f}"


# -- exports and charts ---------------------------------------------------------

def _svg(width: int, height: int, body: list[str], title: str) -> str:
    head = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}" viewBox="0 0 {width} {height}">'
            f'<title>{title}</title><style>text{{font-family:Segoe UI,Arial,sans-serif}}'
            '</style><rect width="100%" height="100%" fill="#ffffff"/>')
    return head + "".join(body) + "</svg>"


def _frame(width: int, height: int, left: int, top: int, right: int, bottom: int,
           title: str) -> tuple[list[str], int, int]:
    return ([f'<text x="{left}" y="22" font-size="15" fill="#1f2937">{title}</text>',
             f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height - bottom}" '
             f'stroke="#9ca3af"/>',
             f'<line x1="{left}" y1="{height - bottom}" x2="{width - right}" '
             f'y2="{height - bottom}" stroke="#9ca3af"/>'],
            width - left - right, height - top - bottom)


def _xpos(index: int, count: int, width: int, left: int) -> float:
    return left + (width * (index + 0.5) / count if count else width / 2)


def _ypos(value: float, low: float, high: float, height: int, top: int,
          bottom: int) -> float:
    span = high - low or 1.0
    return top + (1 - (value - low) / span) * height


def render_decision_chart(summaries: list[Mapping[str, Any]]) -> str:
    width, height, left, top, right, bottom = 900, 380, 82, 36, 30, 74
    body, plot_w, plot_h = _frame(width, height, left, top, right, bottom,
                                  "Cumulative after-cost simulated decision impact (USD)")
    sessions = sorted(summaries, key=lambda s: s["session_date"])
    points: list[tuple[str, float, bool, Any, bool]] = []
    cumulative = 0.0
    previous_version = object()
    for summary in sessions:
        impact = (summary["decision"]["impact_usd"]
                  if summary["decision"]["quantified"] > 0 else None)
        gap = impact is None
        if impact is not None:
            cumulative += float(impact)
        version = (summary.get("manifest") or {}).get("memory_version")
        changed = version != previous_version
        previous_version = version
        points.append((summary["session_date"], cumulative, gap, version, changed))
    values = [p[1] for p in points] + [0.0]
    high, low = max(values), min(values)
    pad = (high - low) * 0.1 or 1.0
    high, low = high + pad, low - pad
    zero_y = _ypos(0.0, low, high, plot_h, top, height - bottom)
    body.append(f'<line x1="{left}" y1="{zero_y:.1f}" x2="{width - right}" '
                f'y2="{zero_y:.1f}" stroke="#374151" stroke-dasharray="4 3"/>')
    body.append(f'<text x="{left - 8}" y="{zero_y + 4:.1f}" font-size="10" '
                f'text-anchor="end" fill="#374151">$0</text>')
    n = len(points)
    last_y = None
    last_x = None
    for index, (day, value, gap, version, changed) in enumerate(points):
        x = _xpos(index, n, plot_w, left)
        y = _ypos(value, low, high, plot_h, top, height - bottom)
        if changed:
            body.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" '
                        f'y2="{height - bottom}" stroke="#f59e0b" stroke-dasharray="2 4"/>')
            body.append(f'<text x="{x + 3:.1f}" y="{top + 12}" font-size="9" '
                        f'fill="#b45309">v{version}</text>')
        if last_y is not None and n <= 60:
            dash = ' stroke-dasharray="4 3"' if gap else ""
            body.append(f'<line x1="{last_x:.1f}" y1="{last_y:.1f}" x2="{x:.1f}" '
                        f'y2="{y:.1f}" stroke="#2563eb" stroke-width="2"{dash}/>')
        if gap:
            body.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="none" '
                        f'stroke="#9ca3af"/>')
        else:
            body.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="#2563eb"/>')
        last_x, last_y = x, y
        if index % max(1, n // 8) == 0 or index == n - 1:
            body.append(f'<text x="{x:.1f}" y="{height - bottom + 16}" font-size="9" '
                        f'text-anchor="middle" fill="#374151">{day[5:]}</text>')
    body.append(f'<text x="{left}" y="{height - 18}" font-size="9" fill="#6b7280">'
                f'hollow/dashed = session had no quantified impact (not zero) · '
                f'orange = memory version change · {n} sessions</text>')
    return _svg(width, height, body,
                "Cumulative simulated decision impact")


def render_forecast_chart(summaries: list[Mapping[str, Any]]) -> str:
    width, height, left, top, right, bottom = 900, 400, 82, 36, 30, 96
    body, plot_w, plot_h = _frame(width, height, left, top, right, bottom,
                                  "Daily paired Brier lift (control − dreaming)")
    sessions = sorted(summaries, key=lambda s: s["session_date"])
    lifts = [s["brier"]["lift"] if s["brier"]["pair_count"] else None for s in sessions]
    known = [v for v in lifts if v is not None]
    high = max(known + [0.0])
    low = min(known + [0.0])
    pad = (high - low) * 0.12 or 0.01
    high, low = high + pad, low - pad
    zero_y = _ypos(0.0, low, high, plot_h, top, height - bottom)
    body.append(f'<line x1="{left}" y1="{zero_y:.1f}" x2="{width - right}" '
                f'y2="{zero_y:.1f}" stroke="#374151"/>')
    n = len(sessions)
    bar_w = max(2.0, plot_w / max(1, n) * 0.55)
    for index, (summary, lift) in enumerate(zip(sessions, lifts)):
        x = _xpos(index, n, plot_w, left)
        if lift is not None:
            y = _ypos(lift, low, high, plot_h, top, height - bottom)
            color = "#2563eb" if lift >= 0 else "#dc2626"
            body.append(f'<rect x="{x - bar_w / 2:.1f}" y="{min(y, zero_y):.1f}" '
                        f'width="{bar_w:.1f}" height="{abs(zero_y - y):.1f}" '
                        f'fill="{color}" opacity="0.8"/>')
            coverage = summary.get("note_coverage")
            body.append(f'<text x="{x:.1f}" y="{height - bottom + 12}" font-size="8" '
                        f'text-anchor="end" fill="#374151" '
                        f'transform="rotate(-45 {x:.1f} {height - bottom + 12})">'
                        f'{summary["session_date"][5:]} n={summary["brier"]["pair_count"]} '
                        f'c={_pct(coverage)}</text>')
    rolling = []
    for index in range(n):
        window = [s for s in sessions[max(0, index - 19):index + 1]
                  if s["brier"]["pair_count"]]
        if not window:
            rolling.append(None)
            continue
        pairs = sum(s["brier"]["pair_count"] for s in window)
        pooled = (sum(s["brier"]["sum_control"] for s in window)
                  - sum(s["brier"]["sum_dreaming"] for s in window)) / pairs
        rolling.append(pooled)
    path = [(index, value) for index, value in enumerate(rolling) if value is not None]
    if path:
        points = [(f"{_xpos(i, n, plot_w, left):.1f}",
                   f"{_ypos(v, low, high, plot_h, top, height - bottom):.1f}")
                  for i, v in path]
        if len(points) >= 2:
            coords = " ".join(f"{x},{y}" for x, y in points)
            body.append(f'<polyline points="{coords}" fill="none" stroke="#111827" '
                        f'stroke-width="2"/>')
        for x, y in points:
            body.append(f'<circle cx="{x}" cy="{y}" r="3" fill="#111827"/>')
        body.append(f'<text x="{width - right}" y="{top + 12}" font-size="9" '
                    f'text-anchor="end" fill="#111827">black = pooled lift, '
                    f'last 20 sessions</text>')
    body.append(f'<text x="{left}" y="{height - 16}" font-size="9" fill="#6b7280">'
                f'n = valid pairs · c = note coverage · sessions with no valid '
                f'pair are omitted, not zero</text>')
    return _svg(width, height, body, "Daily paired Brier lift")


def write_exports(results: ResultStore, out_dir: str | Path, *,
                  session_date: str, variant: str) -> dict[str, Any]:
    out = Path(out_dir)
    (out / "summaries").mkdir(parents=True, exist_ok=True)
    (out / "cases").mkdir(parents=True, exist_ok=True)
    cases = results.cases(variant, session_date)
    manifest = results.run(variant, session_date) or {}
    summary = summarize(cases, session_date=session_date, variant=variant,
                        mode=manifest.get("mode", "paired"), manifest=manifest)
    summary_path = out / "summaries" / f"{session_date}-{variant}.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True, default=str),
                            encoding="utf-8")
    report_path = out / "summaries" / f"{session_date}-{variant}.md"
    report_path.write_text(render_summary(summary), encoding="utf-8")
    case_path = out / "cases" / f"{session_date}-{variant}.jsonl"
    case_path.write_text("".join(json.dumps(c, sort_keys=True, default=str) + "\n"
                                 for c in cases), encoding="utf-8")
    daily = []
    for other in results.sessions(variant):
        rows = results.cases(variant, other)
        run_manifest = results.run(variant, other) or manifest
        daily.append(summarize(rows, session_date=other, variant=variant,
                               mode=run_manifest.get("mode", "paired"),
                               manifest=run_manifest))
    daily_path = out / "daily.jsonl"
    daily_path.write_text("".join(json.dumps(row, sort_keys=True, default=str) + "\n"
                                  for row in daily), encoding="utf-8")
    decision_svg = out / "decision-impact.svg"
    forecast_svg = out / "forecast-brier-lift.svg"
    decision_svg.write_text(render_decision_chart(daily), encoding="utf-8")
    forecast_svg.write_text(render_forecast_chart(daily), encoding="utf-8")
    return {"summary": summary, "summary_path": str(summary_path),
            "report_path": str(report_path), "cases_path": str(case_path),
            "daily_path": str(daily_path), "decision_chart": str(decision_svg),
            "forecast_chart": str(forecast_svg), "chart_variant": variant}


# -- orchestration --------------------------------------------------------------

def run_session(store: EvidenceStore, config: Any, results: ResultStore, *,
                session_date: str, cutoff: datetime | None = None,
                max_cases: int | None = None, full_replay: bool = False,
                client_factory: Callable[[], QcaClient | None] | None = None,
                calendar: MarketCalendar | None = None,
                now: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """Run or resume one session. Existing offline arms are reused; labels and
    scores are always re-joined so a matured label needs no new model call."""
    calendar = calendar or MarketCalendar()
    clock = now or (lambda: datetime.now(timezone.utc))
    cutoff = cutoff or clock()
    mode = "full_replay" if full_replay else "paired"
    try:
        memory = frozen_memory(store, at=session_open(calendar, session_date))
        memory_error = None
    except BenchmarkError as exc:
        # Degrade to "no frozen notes" instead of aborting every other case.
        memory = None
        memory_error = str(exc)
    variant = _variant(config, mode)
    pairs = lineage_cases(store, session_date=session_date, cutoff=cutoff)
    sampling = "all lineage heads on the session"
    if max_cases is not None and 0 <= max_cases < len(pairs):
        pairs = sorted(pairs, key=lambda p: hashlib.sha256(p[0].id.encode()).hexdigest())
        pairs = sorted(pairs[:max_cases], key=lambda p: p[0].id)
        sampling = f"first {max_cases} by sha256(forecast id), before any outcome"
    client_holder: dict[str, Any] = {"client": None, "error": None}

    def clients() -> QcaClient | None:
        if client_holder["client"] is not None:
            return client_holder["client"]
        if client_holder["error"] is not None:
            raise BenchmarkError(str(client_holder["error"]))
        if client_factory is None:
            raise BenchmarkError("no model client configured")
        try:
            client_holder["client"] = client_factory()
        except Exception as exc:
            client_holder["error"] = str(exc)
            raise BenchmarkError(str(exc)) from exc
        if client_holder["client"] is None:
            client_holder["error"] = "model client factory returned None"
            raise BenchmarkError(client_holder["error"])
        return client_holder["client"]

    manifest = {
        "session_date": session_date, "variant": variant, "mode": mode,
        "sampling": sampling, "cutoff": to_utc_iso(cutoff),
        "config_hash": getattr(config, "hash", "") or "",
        "prompt_version": config.get("probability.forecaster.prompt_version", "v1"),
        "agent": dict(config.get("agents.probability_forecaster", {}) or {}),
        "memory_version": (memory or {}).get("version"),
        "memory_record_id": (memory or {}).get("record_id"),
        "memory_frozen_at": (session_open(calendar, session_date).isoformat()),
        "simulation": {
            "arms": "live record + one offline counterfactual" if mode == "paired"
                    else "both arms offline under one shared config",
            "fills": "none; labels are the completed long bracket",
            "pnl": "label realized_r x arm actual_risk_usd, after costs",
            "carryover_positions": False,
            "unavailable": "reported as null, never zero",
            "token_cost_usd_per_million": config.get(
                "probability.benchmark.token_cost_usd_per_million"),
        },
        "reproducibility_limits": [
            "QCA transport exposes no seed or temperature; model sampling is not pinned",
            "same model identifier and agent version are required, not proven identical",
        ],
    }
    if memory_error:
        manifest["memory_error"] = memory_error
    results.put_run(variant, session_date, manifest)
    stats = {"reused": 0, "ran": 0, "cases": 0}
    for base, head in pairs:
        try:
            cached = results.get_case(variant, base.id)
            if cached is not None and _arms_complete(cached):
                record = cached
                stats["reused"] += 1
            else:
                record = build_case(store, config, calendar, base, head, memory=memory,
                                    clients=clients, mode=mode, now=clock)
                results.put_case(variant, record)
                stats["ran"] += 1
            record = score_case(store, config, calendar, record, head, now=clock())
        except Exception as exc:  # one bad case must never abort the session
            log.exception("benchmark case %s failed", base.id)
            record = {"case_id": base.id, "session_date": session_date,
                      "ticker": base.payload.get("ticker"),
                      "status": "offline_not_run", "offline_error": str(exc),
                      "treatment": None, "arms": {}, "limitations": []}
        results.put_case(variant, record)
        stats["cases"] += 1
    return {"variant": variant, "mode": mode, "manifest": manifest,
            "stats": stats, "status": "complete"}


def _arms_complete(record: Mapping[str, Any]) -> bool:
    if record.get("status") in ("excluded", "offline_not_run"):
        return False
    if record.get("treatment") == "none":
        return True  # no applicable notes: no arm will ever be built
    arms = record.get("arms") or {}
    control = arms.get(record.get("control_arm") or "")
    dreaming = arms.get(record.get("dreaming_arm") or "")
    return bool(control and dreaming and control.get("status") == "done"
                and dreaming.get("status") == "done")
