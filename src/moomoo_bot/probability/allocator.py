"""In-loop portfolio-manager allocation review for the directional entry path.

The runner calls this AFTER a candidate has passed every deterministic gate and
BEFORE the pending ``entry_decision`` is written. The portfolio manager is the
single allocation authority and may only:

- say ``no_trade``,
- downsize, retain or upsize the deterministic target weight inside the hard
  envelope, and
- choose a horizon that the estimator has a distribution for and that still
  fits the session close and contest cutoff.

The hard envelope already reflects the single-name, basket, total-gross, cash,
sector, cluster and competition rooms; upsizing can never exceed them. It cannot
pick the ticker/side, change probabilities or EV, set a price or quantity,
invent evidence, or bypass a gate. Any timeout, transport error,
malformed/invalid output, oversized weight, wrong ticker/side, unknown citation
or uncalibrated horizon is recorded as a rejection; there is no fallback buy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..clock import now_utc, to_utc_iso
from ..config import flag_value
from ..interpret import AgentError, estimate_tokens
from ..store.schemas import SchemaError
from ..store.store import EvidenceStore
from ..validation import validate_agent_output
from .estimator import CALIBRATED_HORIZONS
from .geometry import Geometry, GeometryError, build_directional_geometry

log = logging.getLogger(__name__)

LIVE_TRADE_STATES = ("opening", "open", "closing", "error", "unknown")
ROLE = "portfolio_manager"
DEFAULT_PROMPT_VERSION = "portfolio-manager-v2"
DEFAULT_MAX_EVIDENCE_RECORDS = 12
DEFAULT_MAX_EVIDENCE_CHARS = 8000
DEFAULT_MAX_REQUEST_TOKENS = 12000
DEFAULT_MAX_RAW_CHARS = 20000
DEFAULT_EVIDENCE_LOOKBACK_HOURS = 48.0
SUMMARY_CHARS = 600
FEED_TITLE_CHARS = 240
MAX_POSITIONS = 50
MAX_OPEN_BRACKETS = 20
MAX_CITED_IDS = 20
MAX_REASON_CHARS = 600
MAX_REASONS = 8
MAX_PRIOR_ALLOCATIONS = 200
MAX_INTERPRETATION_SCAN = 2000


class AllocationError(ValueError):
    """The allocator answer cannot be used. Never traded around."""


class AllocationPolicyError(AllocationError):
    """A terminal contract violation (identity, citations, envelope, horizon).
    Repairing it would ask the model to overwrite the deterministic decision."""


@dataclass(frozen=True)
class AllocationOutcome:
    action: str                     # allocate | no_trade | rejected | disabled
    reasons: list[str] = field(default_factory=list)
    allocation_id: str | None = None
    size_action: str | None = None  # no_trade | downsize | retain | upsize
    requested_weight: float | None = None
    max_weight: float | None = None
    target_weight: float | None = None
    horizon_bars: int | None = None
    deadline: datetime | None = None
    geometry: Geometry | None = None
    quantity: float | None = None
    notional: float | None = None
    risk_usd: float | None = None
    cited_evidence_ids: list[str] = field(default_factory=list)
    rationale: str = ""
    request_hash: str | None = None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _cap_text(value: Any, limit: int) -> str:
    try:
        text = value if isinstance(value, str) else _canonical(value)
    except Exception:  # noqa: BLE001 - audit text must never break the record
        try:
            text = str(value)
        except Exception:  # noqa: BLE001
            text = "<unserializable>"
    return text[:max(0, int(limit))]


def _finite_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _bounded_citations(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item)[:128] for item in value[:MAX_CITED_IDS]]


def _parsed_summary(raw: Any) -> dict[str, Any]:
    """A bounded copy of the answer for audit; never the whole untrusted blob."""
    if not isinstance(raw, dict):
        return {"value": _cap_text(raw, SUMMARY_CHARS)}
    summary: dict[str, Any] = {}
    for key in ("action", "size_action", "target_weight", "horizon_bars",
                "rationale", "cited_evidence_ids", "ticker", "side"):
        if key not in raw:
            continue
        value = raw.get(key)
        if key == "cited_evidence_ids":
            summary[key] = _bounded_citations(value)
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
        else:
            summary[key] = _cap_text(value, SUMMARY_CHARS)
    return summary


def _relevance(payload: dict[str, Any]) -> float:
    value = payload.get("relevant")
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    return float(value) if _finite_number(value) else 0.0


def _interpretation_summary(payload: dict[str, Any]) -> str:
    pieces: list[str] = []
    reasoning = str(payload.get("reasoning_summary") or "").strip()
    if reasoning:
        pieces.append(reasoning)
    supporting = payload.get("supporting_evidence")
    if isinstance(supporting, list):
        pieces.extend(str(item).strip() for item in supporting[:2] if str(item).strip())
    return _cap_text(" | ".join(pieces), SUMMARY_CHARS)


def _bar_summary(payload: dict[str, Any]) -> str:
    period = payload.get("period_minutes")
    return _cap_text(
        f"{payload.get('ticker')} completed {period}m bar ending "
        f"{payload.get('end')}: open={payload.get('open')} high={payload.get('high')} "
        f"low={payload.get('low')} close={payload.get('close')} "
        f"volume={payload.get('volume')}", SUMMARY_CHARS)


class PortfolioAllocator:
    """One bounded QCA review per gate-passing candidate."""

    def __init__(self, store: EvidenceStore, client: Any, *, now=now_utc):
        self._store = store
        self._client = client
        self._now = now

    # -- feature flag ----------------------------------------------------------

    @staticmethod
    def enabled(cfg: Any) -> bool:
        """One switch: the in-loop portfolio-manager review. Disabled means no
        dispatch and no record, so the deterministic path is unchanged. When it
        is enabled, a missing agent id or a transport failure rejects the entry
        rather than silently bypassing the allocation authority."""
        return flag_value(cfg.get("probability.allocator.enabled", False))

    @staticmethod
    def _short_permitted(cfg: Any) -> tuple[bool, str]:
        """The same three operator facts the runner requires. No borrow rate is
        ever assumed and no capability probe is attempted."""
        if not flag_value(cfg.get(
                "probability.directional.shorts_enabled", False)):
            return False, ("shorts are disabled "
                           "(probability.directional.shorts_enabled is false)")
        borrow = cfg.get("probability.directional.short_borrow_bp_per_day", None)
        try:
            borrow_ok = borrow is not None and float(borrow) > 0
        except (TypeError, ValueError):
            borrow_ok = False
        if not borrow_ok:
            return False, ("short borrow cost is not configured "
                           "(short_borrow_bp_per_day must be positive)")
        if not flag_value(cfg.get(
                "probability.directional.short_capability_verified", False)):
            return False, ("short capability has not been verified "
                           "(short_capability_verified is false)")
        return True, "short execution enabled by explicit operator configuration"

    # -- idempotency -----------------------------------------------------------

    def _existing_allocation(self, decision: dict[str, Any]):
        """Return this decision's prior allocation, if any. The decision is
        written after the allocation record; a crash in between must not
        dispatch a second review or create a duplicate audit trail."""
        ticker = decision.get("ticker")
        decision_id = decision.get("decision_id")
        if not isinstance(ticker, str) or not ticker or not decision_id:
            return None
        for record in self._store.query(
                type="portfolio_allocation", subject=ticker,
                limit=MAX_PRIOR_ALLOCATIONS):
            if record.payload.get("decision_id") == decision_id:
                return record
        return None

    # -- public entry point ----------------------------------------------------

    def review(self, *, cfg: Any, decision: dict[str, Any], candidate: dict[str, Any],
               snapshot, open_trades: list[dict[str, Any]], now: datetime,
               boundary: datetime, session_date, close_dt: datetime | None,
               cutoff: datetime | None, buffer_minutes: float) -> AllocationOutcome:
        if not self.enabled(cfg):
            return AllocationOutcome("disabled", ["allocator disabled"])
        try:
            return self._review(
                cfg=cfg, decision=decision, candidate=candidate, snapshot=snapshot,
                open_trades=open_trades, now=now, boundary=boundary,
                session_date=session_date, close_dt=close_dt, cutoff=cutoff,
                buffer_minutes=buffer_minutes)
        except AllocationError as exc:
            return self._reject(decision, cfg, now, [str(exc)])
        except Exception as exc:  # noqa: BLE001 - fail closed, never fall back to a buy
            log.exception("portfolio allocator failed for %s", decision.get("ticker"))
            return self._reject(
                decision, cfg, now, [f"allocator internal error: {exc}"])

    # -- review internals ------------------------------------------------------

    def _review(self, *, cfg: Any, decision: dict[str, Any],
                candidate: dict[str, Any], snapshot, open_trades: list[dict[str, Any]],
                now: datetime, boundary: datetime, session_date,
                close_dt: datetime | None, cutoff: datetime | None,
                buffer_minutes: float) -> AllocationOutcome:
        prior = self._existing_allocation(decision)
        if prior is not None:
            payload = prior.payload
            reasons = ["allocation already recorded for this decision after an "
                       "interrupted scan; no second dispatch"]
            if (payload.get("action") == "no_trade"
                    and payload.get("validation_result") == "accepted"):
                return AllocationOutcome(
                    "no_trade", reasons, allocation_id=prior.id,
                    size_action="no_trade",
                    requested_weight=payload.get("requested_weight"),
                    max_weight=payload.get("max_weight"),
                    target_weight=0.0, horizon_bars=0,
                    quantity=0.0, notional=0.0, risk_usd=0.0,
                    cited_evidence_ids=_bounded_citations(
                        payload.get("cited_evidence_ids")),
                    rationale=_cap_text(payload.get("rationale"), SUMMARY_CHARS),
                    request_hash=payload.get("request_hash"))
            return AllocationOutcome("rejected", reasons, allocation_id=prior.id)
        side = decision.get("side")
        if side not in ("long", "short"):
            return self._reject(
                decision, cfg, now, [f"unsupported decision side {side!r}"])
        if side == "short":
            permitted, reason = self._short_permitted(cfg)
            if not permitted:
                return self._reject(
                    decision, cfg, now,
                    [f"short allocation is not permitted: {reason}"])
        request, request_hash = self._build_request(
            cfg=cfg, decision=decision, candidate=candidate, snapshot=snapshot,
            open_trades=open_trades, now=now, boundary=boundary,
            session_date=session_date, close_dt=close_dt, cutoff=cutoff,
            buffer_minutes=buffer_minutes)
        timeout = float(cfg.get("budgets.agent_timeout_seconds", 180))
        spent_before = self._spent()
        try:
            raw = self._client.dispatch(
                ROLE, "allocate", request, timeout=timeout)
        except AgentError as exc:
            return self._reject(
                decision, cfg, now, [f"agent failed: {exc}"], request=request,
                request_hash=request_hash, token_usage=self._spent() - spent_before)
        token_usage = self._spent() - spent_before
        repair_attempted = False
        repair_succeeded = False
        parsed: dict[str, Any] | None = None
        try:
            parsed = self._validate_output(raw, request, cfg)
        except AllocationPolicyError as exc:
            return self._reject(
                decision, cfg, now, [str(exc)], request=request,
                request_hash=request_hash, token_usage=token_usage, raw=raw,
                parsed=raw if isinstance(raw, dict) else None,
                repair_attempted=False)
        except AllocationError as first_error:
            repair_attempted = True
            repair_context = {
                **request,
                "invalid_output": _cap_text(
                    raw, int(cfg.get("probability.allocator.max_raw_chars",
                                     DEFAULT_MAX_RAW_CHARS))),
                "validation_error": str(first_error),
            }
            try:
                repair_context = self._fit_request_budget(repair_context, cfg)
            except AllocationError as exc:
                return self._reject(
                    decision, cfg, now,
                    [f"invalid output: {first_error}",
                     f"repair context rejected: {exc}"],
                    request=request, request_hash=request_hash,
                    token_usage=token_usage, raw=raw,
                    repair_attempted=True)
            try:
                raw = self._client.dispatch(
                    ROLE, "repair", repair_context, timeout=timeout)
            except AgentError as exc:
                return self._reject(
                    decision, cfg, now,
                    [f"invalid output: {first_error}", f"repair failed: {exc}"],
                    request=request, request_hash=request_hash,
                    token_usage=self._spent() - spent_before, raw=raw,
                    repair_attempted=True)
            token_usage = self._spent() - spent_before
            try:
                parsed = self._validate_output(raw, request, cfg)
                repair_succeeded = True
            except AllocationError as second_error:
                return self._reject(
                    decision, cfg, now,
                    [f"invalid output: {first_error}",
                     f"repair still invalid: {second_error}"],
                    request=request, request_hash=request_hash,
                    token_usage=token_usage, raw=raw, parsed=parsed,
                    repair_attempted=True)

        action = str(parsed["action"])
        cited = list(parsed.get("cited_evidence_ids") or [])
        rationale = str(parsed.get("rationale") or "")
        requested_weight = float(request["envelope"]["requested_weight"])
        max_weight = float(request["envelope"]["max_weight"])
        if action == "no_trade":
            record_id = self._append(
                decision, cfg, now, request=request, request_hash=request_hash,
                action="no_trade", agent_action="no_trade",
                size_action="no_trade", requested_weight=requested_weight,
                max_weight=max_weight,
                target_weight=0.0, horizon_bars=0, deadline=None, geometry=None,
                quantity=0.0, notional=0.0, risk_usd=0.0,
                rationale=rationale, cited_evidence_ids=cited,
                token_usage=token_usage, raw=raw, parsed=parsed,
                validation_result="accepted",
                reasons=["portfolio manager chose no_trade"],
                repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
            return AllocationOutcome(
                "no_trade", ["portfolio manager chose no_trade"],
                allocation_id=record_id, size_action="no_trade",
                requested_weight=requested_weight, max_weight=max_weight,
                target_weight=0.0, horizon_bars=0, cited_evidence_ids=cited,
                rationale=rationale, request_hash=request_hash)

        weight = float(parsed["target_weight"])
        size_action = str(parsed["size_action"])
        horizon = int(parsed["horizon_bars"])
        allowed = {int(entry["horizon_bars"]): entry
                   for entry in request["allowed_horizons"]}
        entry = allowed[horizon]
        deadline = boundary + timedelta(
            minutes=horizon * int(cfg.get("probability.bar_minutes", 15)))
        if not entry.get("fits") or not self._fits(
                deadline, self._now(), close_dt, cutoff, buffer_minutes):
            return self._reject(
                decision, cfg, now,
                [f"horizon {horizon} no longer fits the session close/cutoff"],
                request=request, request_hash=request_hash,
                token_usage=token_usage, raw=raw, parsed=parsed,
                repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
        try:
            quantity, notional, risk_usd = self._executable_size(request, weight)
        except AllocationError as exc:
            return self._reject(
                decision, cfg, now, [str(exc)], request=request,
                request_hash=request_hash, token_usage=token_usage, raw=raw,
                parsed=parsed, repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
        bars = (candidate.get("summary") or {}).get("bars") or []
        try:
            geometry = build_directional_geometry(bars, cfg, horizon_bars=horizon)
        except (GeometryError, TypeError, ValueError) as exc:
            return self._reject(
                decision, cfg, now, [f"geometry unavailable for horizon {horizon}: {exc}"],
                request=request, request_hash=request_hash,
                token_usage=token_usage, raw=raw, parsed=parsed,
                repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
        if geometry is None:
            return self._reject(
                decision, cfg, now, [f"no ATR geometry for horizon {horizon}"],
                request=request, request_hash=request_hash,
                token_usage=token_usage, raw=raw, parsed=parsed,
                repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
        deterministic_stop = decision.get("stop_bp")
        if deterministic_stop is None or abs(
                geometry.sl_bp - float(deterministic_stop)) > 1e-9:
            return self._reject(
                decision, cfg, now,
                ["rebuilt ATR stop differs from the deterministic decision"],
                request=request, request_hash=request_hash,
                token_usage=token_usage, raw=raw, parsed=parsed,
                repair_attempted=repair_attempted,
                repair_succeeded=repair_succeeded)
        record_id = self._append(
            decision, cfg, now, request=request, request_hash=request_hash,
            action="allocate", agent_action="allocate",
            size_action=size_action, requested_weight=requested_weight,
            max_weight=max_weight,
            target_weight=weight, horizon_bars=horizon, deadline=deadline,
            geometry=geometry, quantity=quantity, notional=notional,
            risk_usd=risk_usd, rationale=rationale, cited_evidence_ids=cited,
            token_usage=token_usage, raw=raw, parsed=parsed,
            validation_result="accepted",
            reasons=[f"portfolio manager {size_action} inside the hard envelope"],
            repair_attempted=repair_attempted, repair_succeeded=repair_succeeded)
        return AllocationOutcome(
            "allocate", [], allocation_id=record_id, size_action=size_action,
            requested_weight=requested_weight, max_weight=max_weight,
            target_weight=weight,
            horizon_bars=horizon, deadline=deadline, geometry=geometry,
            quantity=quantity, notional=notional, risk_usd=risk_usd,
            cited_evidence_ids=cited, rationale=rationale,
            request_hash=request_hash)

    # -- request construction --------------------------------------------------

    def _build_request(self, *, cfg: Any, decision: dict[str, Any],
                       candidate: dict[str, Any], snapshot, open_trades,
                       now: datetime, boundary: datetime, session_date,
                       close_dt: datetime | None, cutoff: datetime | None,
                       buffer_minutes: float) -> tuple[dict[str, Any], str]:
        sizing = decision.get("sizing") or {}
        ticker = decision.get("ticker")
        if not isinstance(ticker, str) or not ticker:
            raise AllocationError("decision has no ticker")
        target_weight = sizing.get("target_weight")
        if not _finite_number(target_weight) or float(target_weight) <= 0:
            raise AllocationError("deterministic sizing has no positive target weight")
        target_weight = float(target_weight)
        requested_weight = sizing.get("allocation_requested_weight", target_weight)
        if not _finite_number(requested_weight) or float(requested_weight) <= 0:
            raise AllocationError("deterministic sizing has no positive requested weight")
        requested_weight = float(requested_weight)
        max_weight = sizing.get("allocation_max_weight", requested_weight)
        if not _finite_number(max_weight) or float(max_weight) <= 0:
            raise AllocationError("deterministic sizing has no hard allocation envelope")
        max_weight = float(max_weight)
        if max_weight + 1e-9 < target_weight:
            raise AllocationError(
                "hard allocation envelope is below the deterministic target weight")
        quote_price = decision.get("quote_price")
        if not _finite_number(quote_price) or float(quote_price) <= 0:
            raise AllocationError("decision has no positive quote")
        equity = snapshot.account.equity if snapshot is not None else 0.0
        if not _finite_number(equity) or float(equity) <= 0:
            raise AllocationError("portfolio equity unavailable")
        stop_bp = decision.get("stop_bp")
        if not _finite_number(stop_bp) or float(stop_bp) <= 0:
            raise AllocationError("decision has no positive ATR stop")
        if close_dt is None or cutoff is None:
            raise AllocationError("session close or contest cutoff unavailable")

        bar_minutes = int(cfg.get("probability.bar_minutes", 15))
        if bar_minutes <= 0:
            raise AllocationError("probability.bar_minutes must be positive")
        try:
            configured_horizon = int(
                cfg.get("probability.directional.horizon_bars", 4))
        except (TypeError, ValueError) as exc:
            raise AllocationError(
                "probability.directional.horizon_bars must be an integer") from exc
        calibrated = set(CALIBRATED_HORIZONS)
        if configured_horizon not in calibrated:
            raise AllocationError(
                f"configured directional horizon {configured_horizon} is not "
                f"the estimator's calibrated horizon(s) {sorted(calibrated)}")
        decision_horizon = decision.get("horizon_bars")
        try:
            decision_horizon = int(decision_horizon)
        except (TypeError, ValueError) as exc:
            raise AllocationError("decision horizon_bars must be an integer") from exc
        if decision_horizon != configured_horizon:
            raise AllocationError(
                f"decision horizon {decision_horizon} does not match the "
                f"configured directional horizon {configured_horizon}")
        raw_allowed = cfg.get("probability.allocator.allowed_horizons", None)
        if raw_allowed is None:
            requested = set(calibrated)
        elif isinstance(raw_allowed, (list, tuple)):
            requested = set()
            for value in raw_allowed:
                try:
                    horizon = int(value)
                except (TypeError, ValueError):
                    continue
                if horizon > 0:
                    requested.add(horizon)
        else:
            requested = set()
        effective = sorted(requested & calibrated)
        if not effective:
            raise AllocationError(
                "no allowed horizon has an estimator distribution and calibration: "
                f"allowed={sorted(requested)} calibrated={sorted(calibrated)}")
        horizons: list[dict[str, Any]] = []
        for horizon in effective:
            deadline = boundary + timedelta(minutes=horizon * bar_minutes)
            fits = self._fits(deadline, now, close_dt, cutoff, buffer_minutes)
            if fits:
                horizons.append({
                    "horizon_bars": horizon,
                    "horizon_minutes": horizon * bar_minutes,
                    "deadline": to_utc_iso(deadline),
                    "fits": True,
                })
        if not horizons:
            raise AllocationError(
                "no calibrated horizon fits before the session close and contest cutoff")

        estimate = decision.get("estimate") or {}
        decision_side = decision.get("side")
        if decision_side not in ("long", "short"):
            raise AllocationError(
                f"decision side {decision_side!r} is neither long nor short")
        stats = estimate.get(decision_side) or {}
        if stats.get("supported") is not True:
            raise AllocationError(
                f"{decision_side} EV is not supported by the estimator")
        costs = dict(decision.get("costs") or {})
        if decision_side == "short":
            borrow = cfg.get(
                "probability.directional.short_borrow_bp_per_day", None)
            if borrow is None or not _finite_number(borrow) or float(borrow) <= 0:
                raise AllocationError(
                    "short borrow cost is missing from the allocation request")
            costs["borrow_bp_per_day"] = float(borrow)
        evidence, evidence_meta = self._collect_evidence(
            decision=decision, cfg=cfg, now=now)
        positions_all = []
        for position in (snapshot.positions if snapshot is not None else ()):
            if position.quantity == 0:
                continue
            positions_all.append({
                "ticker": position.ticker,
                "quantity": position.quantity,
                "market_value": position.market_val,
                "weight": (position.market_val / float(equity)
                           if float(equity) > 0 else 0.0),
                "unrealized_pl": position.unrealized_pl,
            })
        positions_all.sort(key=lambda item: abs(float(item["market_value"] or 0.0)),
                           reverse=True)
        positions = positions_all[:MAX_POSITIONS]
        brackets_all = []
        for trade in open_trades or []:
            if trade.get("state") not in LIVE_TRADE_STATES:
                continue
            brackets_all.append({key: trade.get(key) for key in (
                "trade_id", "ticker", "state", "filled_quantity", "entry_price",
                "horizon_bars", "deadline", "actual_stop", "actual_risk_usd")})
        brackets = brackets_all[:MAX_OPEN_BRACKETS]
        lot_size = max(1, int(sizing.get("lot_size", 1) or 1))
        whole_shares = cfg.get("trading.fractional_shares", "auto") is not True
        quantity_at_max = max_weight * float(equity) / float(quote_price)
        if whole_shares:
            quantity_at_max = math.floor(quantity_at_max / lot_size) * lot_size

        request: dict[str, Any] = {
            "scan_id": decision.get("scan_id"),
            "decision_id": decision.get("decision_id"),
            "as_of": decision.get("as_of"),
            "session_date": session_date.isoformat() if hasattr(session_date, "isoformat")
            else str(session_date),
            "bar_end": decision.get("bar_end"),
            "strategy_version": decision.get("strategy_version"),
            "model_version": decision.get("model_version"),
            "geometry_version": decision.get("geometry_version"),
            "config_hash": decision.get("config_hash"),
            "ticker": ticker,
            "side": decision.get("side"),
            "basket": decision.get("basket"),
            "rank": decision.get("rank"),
            "tercile": decision.get("tercile"),
            "quote_price": float(quote_price),
            "probability": estimate.get("probabilities"),
            "ev": {
                "side": decision_side,
                "supported": stats.get("supported"),
                "gross_bp": stats.get("ev_gross_bp"),
                "cost_bp": stats.get("cost_bp"),
                "net_bp": stats.get("ev_net_bp"),
                "buffer_bp": float(cfg.get("probability.directional.ev_buffer_bp", 5.0)),
                "p_net_profit": stats.get("p_net_profit"),
                "windows": stats.get("windows"),
                "sessions": stats.get("sessions"),
                "stop_hit_rate": stats.get("stop_hit_rate"),
                "gap_stop_rate": stats.get("gap_stop_rate"),
                "time_exit_rate": stats.get("time_exit_rate"),
            },
            "costs": costs,
            "fit": {
                "fit_cutoff": estimate.get("fit_cutoff"),
                "training": estimate.get("training"),
                "root": estimate.get("root"),
                "cell": estimate.get("cell"),
                "weight": estimate.get("weight"),
                "fallback": estimate.get("fallback"),
                "input_ids": estimate.get("input_ids"),
                "selection_bias": estimate.get("selection_bias"),
                "probability_horizon_bars": decision.get("horizon_bars"),
                "calibration_scope": {
                    "distribution": "pooled_prior_session_four_bar",
                    "horizon_bars": sorted(calibrated),
                    "strategy_version": decision.get("strategy_version"),
                    "model_version": decision.get("model_version"),
                    "geometry_version": decision.get("geometry_version"),
                    "note": ("the estimator emits only these horizons; a horizon "
                             "outside this set has no calibration"),
                },
            },
            "portfolio": {
                "as_of": to_utc_iso(snapshot.as_of) if snapshot is not None else None,
                "equity": float(equity),
                "cash": float(snapshot.account.cash) if snapshot is not None else None,
                "buying_power": (float(snapshot.account.buying_power)
                                 if snapshot is not None else None),
                "market_value": (float(snapshot.account.market_val)
                                 if snapshot is not None else None),
                "positions": positions,
                "open_brackets": brackets,
                "counts": {
                    "positions": len(positions_all),
                    "positions_included": len(positions),
                    "open_brackets": len(brackets_all),
                    "open_brackets_included": len(brackets),
                },
            },
            "envelope": {
                "requested_weight": requested_weight,
                "max_weight": max_weight,
                "min_weight": 0.0,
                "size_action_range": ["downsize", "retain", "upsize"],
                "requested_notional_usd": (
                    requested_weight * float(equity)),
                "max_notional_usd": (
                    float(sizing["allocation_max_notional"])
                    if _finite_number(sizing.get("allocation_max_notional"))
                    else max_weight * float(equity)),
                "requested_risk_usd": (
                    float(sizing.get("actual_risk_usd"))
                    if _finite_number(sizing.get("actual_risk_usd")) else None),
                "max_risk_usd": (
                    float(sizing["allocation_max_risk_usd"])
                    if _finite_number(sizing.get("allocation_max_risk_usd"))
                    else max_weight * float(equity) * float(stop_bp) / 10_000),
                "target_risk_usd": (
                    float(sizing.get("target_risk_usd"))
                    if _finite_number(sizing.get("target_risk_usd")) else None),
                "stop_bp": float(stop_bp),
                "binding": sizing.get("binding"),
                "risk_pct": sizing.get("risk_pct"),
                "quantity_at_requested": sizing.get("quantity"),
                "quantity_at_max": quantity_at_max,
                "headroom": dict(sizing.get("headroom_weight") or {}),
                "lot_size": lot_size,
                "whole_shares_only": whole_shares,
                "min_trade_notional": float(cfg.get("risk.min_trade_notional", 50)),
                "currency": "USD",
            },
            "session": {
                "session_date": session_date.isoformat()
                if hasattr(session_date, "isoformat") else str(session_date),
                "bar_end": to_utc_iso(boundary),
                "now": to_utc_iso(now),
                "session_close": to_utc_iso(close_dt),
                "contest_cutoff": to_utc_iso(cutoff),
                "exit_buffer_minutes": max(0.0, float(buffer_minutes)),
                "bar_minutes": bar_minutes,
                "default_horizon_bars": decision.get("horizon_bars"),
                "default_deadline": decision.get("deadline"),
            },
            "allowed_horizons": horizons,
            "evidence": evidence,
            "evidence_meta": evidence_meta,
        }
        request = self._fit_request_budget(request, cfg)
        return request, hashlib.sha256(_canonical(request).encode()).hexdigest()

    @staticmethod
    def _fits(deadline: datetime, now: datetime, close_dt: datetime | None,
              cutoff: datetime | None, buffer_minutes: float) -> bool:
        if close_dt is None or cutoff is None:
            return False
        buffer = timedelta(minutes=max(0.0, float(buffer_minutes)))
        return now < deadline and deadline + buffer <= close_dt \
            and deadline + buffer <= cutoff

    @staticmethod
    def _fit_request_budget(request: dict[str, Any], cfg: Any) -> dict[str, Any]:
        limit = int(cfg.get("probability.allocator.max_request_tokens",
                            DEFAULT_MAX_REQUEST_TOKENS))
        evidence = list(request.get("evidence") or [])
        removed = 0
        while evidence and estimate_tokens(
                _canonical({**request, "evidence": evidence})) > limit:
            evidence.pop()  # oldest / least recent first
            removed += 1
        if estimate_tokens(_canonical({**request, "evidence": evidence})) > limit:
            raise AllocationError(
                f"bounded request exceeds {limit} estimated tokens even without evidence")
        if removed:
            meta = dict(request.get("evidence_meta") or {})
            meta["included"] = len(evidence)
            meta["dropped"] = int(meta.get("dropped", 0)) + removed
            request["evidence"] = evidence
            request["evidence_meta"] = meta
        return request

    def _collect_evidence(self, *, decision: dict[str, Any], cfg: Any,
                          now: datetime) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        ticker = str(decision.get("ticker") or "")
        max_records = int(cfg.get("probability.allocator.max_evidence_records",
                                  DEFAULT_MAX_EVIDENCE_RECORDS))
        max_chars = int(cfg.get("probability.allocator.max_evidence_chars",
                                DEFAULT_MAX_EVIDENCE_CHARS))
        lookback = float(cfg.get("probability.allocator.evidence_lookback_hours",
                                 DEFAULT_EVIDENCE_LOOKBACK_HOURS))
        items: list[dict[str, Any]] = []

        bar_id = decision.get("evidence_id")
        if bar_id:
            record = self._store.get(str(bar_id))
            if (record is not None and record.type == "bar"
                    and record.payload.get("ticker") == ticker
                    and record.recorded_at <= now and record.effective_at <= now):
                items.append({
                    "id": record.id,
                    "type": "bar",
                    "source_type": "bar",
                    "ticker": ticker,
                    "recorded_at": to_utc_iso(record.recorded_at),
                    "effective_at": to_utc_iso(record.effective_at),
                    "summary": _bar_summary(record.payload),
                })

        since = now - timedelta(hours=max(0.0, lookback))
        # Interpretations are stored under their source item, so the ticker
        # filter is on the payload; scan a bounded window instead of only the
        # newest handful to avoid starving a name behind busier tickers.
        interpretations = self._store.query(
            type="interpretation", since=since, until=now, as_of=now,
            limit=MAX_INTERPRETATION_SCAN)
        seen: set[str] = set()
        for record in interpretations:
            if record.id in seen:
                continue
            payload = record.payload
            if payload.get("ticker") != ticker or payload.get("abstain"):
                continue
            if _relevance(payload) <= 0:
                continue
            source_item_id = payload.get("source_item_id")
            source_title = ""
            if source_item_id:
                source = self._store.get(str(source_item_id))
                if (source is not None and source.type == "feed_item"
                        and source.recorded_at <= now
                        and source.effective_at <= now):
                    source_title = _cap_text(source.payload.get("title"), FEED_TITLE_CHARS)
            items.append({
                "id": record.id,
                "type": "interpretation",
                "source_type": payload.get("source") or "interpretation",
                "ticker": ticker,
                "recorded_at": to_utc_iso(record.recorded_at),
                "effective_at": to_utc_iso(record.effective_at),
                "event_time": payload.get("event_time"),
                "sentiment": payload.get("sentiment"),
                "category": payload.get("category"),
                "thesis_impact": payload.get("thesis_impact"),
                "importance": payload.get("importance"),
                "uncertainty": payload.get("uncertainty"),
                "relevant": _relevance(payload),
                "source_item_id": source_item_id,
                "source_title": source_title or None,
                "summary": _interpretation_summary(payload),
            })
            seen.add(record.id)

        included: list[dict[str, Any]] = []
        used = 0
        for item in items:
            if len(included) >= max(0, max_records):
                break
            cost = len(_canonical(item))
            if used + cost > max(0, max_chars):
                break
            included.append(item)
            used += cost
        meta = {
            "available": len(items),
            "included": len(included),
            "dropped": max(0, len(items) - len(included)),
            "lookback_hours": lookback,
        }
        return included, meta

    # -- output validation -----------------------------------------------------

    def _validate_output(self, raw: Any, request: dict[str, Any],
                         cfg: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise AllocationError("output must be a JSON object")
        if "ticker" in raw and raw["ticker"] != request["ticker"]:
            raise AllocationPolicyError(
                f"ticker must match {request['ticker']!r}, got {raw['ticker']!r}")
        if "side" in raw and raw["side"] != request["side"]:
            raise AllocationPolicyError(
                f"side must match {request['side']!r}, got {raw['side']!r}")
        context = {
            "ticker": request["ticker"],
            "evidence": [{"id": item["id"]} for item in request.get("evidence") or []],
        }
        try:
            validate_agent_output(ROLE, raw, context, task="allocate")
        except SchemaError as exc:
            raise AllocationError(str(exc)) from exc
        cited = raw.get("cited_evidence_ids")
        if not isinstance(cited, list):
            raise AllocationError("cited_evidence_ids must be a list")
        supplied = {item["id"] for item in request.get("evidence") or []}
        unknown = [str(item) for item in cited if str(item) not in supplied]
        if unknown:
            raise AllocationPolicyError(
                "cited_evidence_ids must reference supplied evidence; unknown: "
                + ", ".join(unknown[:3]))
        weight = raw.get("target_weight")
        if not _finite_number(weight):
            raise AllocationError("target_weight must be a finite number")
        action = raw.get("action")
        if action == "no_trade":
            return raw
        if action != "allocate":
            raise AllocationPolicyError(f"unknown action {action!r}")
        envelope_max = float(request["envelope"]["max_weight"])
        if float(weight) > envelope_max + 1e-9:
            raise AllocationPolicyError(
                f"target_weight {float(weight):.6f} exceeds the hard "
                f"allocation envelope {envelope_max:.6f}")
        requested = float(request["envelope"]["requested_weight"])
        expected_action = ("retain" if abs(float(weight) - requested) <= 1e-9
                           else "downsize" if float(weight) < requested
                           else "upsize")
        if raw.get("size_action") != expected_action:
            raise AllocationPolicyError(
                f"size_action {raw.get('size_action')!r} does not match "
                f"target_weight {float(weight):.6f} vs requested "
                f"{requested:.6f} ({expected_action})")
        horizon = raw.get("horizon_bars")
        allowed = {int(entry["horizon_bars"]) for entry in request["allowed_horizons"]}
        if not isinstance(horizon, int) or isinstance(horizon, bool) \
                or horizon not in allowed:
            raise AllocationPolicyError(
                f"horizon_bars {horizon!r} is not in the calibrated allowed set "
                f"{sorted(allowed)}")
        try:
            self._executable_size(request, float(weight))
        except AllocationError as exc:
            raise AllocationPolicyError(str(exc)) from exc
        return raw

    @staticmethod
    def _executable_size(request: dict[str, Any], weight: float
                         ) -> tuple[float, float, float]:
        equity = float(request["portfolio"]["equity"])
        price = float(request["quote_price"])
        envelope = request["envelope"]
        if equity <= 0 or price <= 0:
            raise AllocationError("equity or price unavailable for the allocation")
        quantity = weight * equity / price
        lot = max(1, int(envelope.get("lot_size", 1) or 1))
        if envelope.get("whole_shares_only", True):
            quantity = math.floor(quantity / lot) * lot
        notional = quantity * price
        minimum = float(envelope.get("min_trade_notional", 50))
        if quantity <= 0 or notional < minimum:
            raise AllocationError(
                f"allocation {weight:.6f} produces quantity {quantity:g} / notional "
                f"{notional:.2f}, below the minimum {minimum:.2f}")
        max_notional = envelope.get("max_notional_usd")
        if _finite_number(max_notional) and notional > float(max_notional) + 1e-6:
            raise AllocationError(
                f"allocation notional {notional:.2f} exceeds the hard "
                f"envelope {float(max_notional):.2f}")
        risk = notional * float(envelope["stop_bp"]) / 10_000
        max_risk = envelope.get("max_risk_usd")
        if _finite_number(max_risk) and risk > float(max_risk) + 1e-6:
            raise AllocationError(
                f"allocation risk {risk:.2f} exceeds the hard envelope "
                f"{float(max_risk):.2f}")
        return quantity, notional, risk

    # -- audit -----------------------------------------------------------------

    def _spent(self) -> int:
        ledger = getattr(self._client, "ledger", None)
        return int(getattr(ledger, "total_spent", 0)) if ledger is not None else 0

    def _reject(self, decision: dict[str, Any], cfg: Any, now: datetime,
                reasons: list[str], *, request: dict[str, Any] | None = None,
                request_hash: str | None = None, token_usage: int = 0,
                raw: Any = None, parsed: Any = None,
                repair_attempted: bool = False,
                repair_succeeded: bool = False) -> AllocationOutcome:
        reasons = [_cap_text(reason, MAX_REASON_CHARS)
                   for reason in reasons[:MAX_REASONS]]
        agent_action = None
        if isinstance(parsed, dict) and parsed.get("action") is not None:
            agent_action = _cap_text(parsed.get("action"), 80)
        record_id = self._append(
            decision, cfg, now, request=request, request_hash=request_hash,
            action="rejected", agent_action=agent_action, size_action=None,
            requested_weight=None, max_weight=None,
            target_weight=None, horizon_bars=None, deadline=None, geometry=None,
            quantity=None, notional=None, risk_usd=None, rationale="",
            cited_evidence_ids=(_bounded_citations(
                parsed.get("cited_evidence_ids"))
                if isinstance(parsed, dict) else []),
            token_usage=token_usage, raw=raw, parsed=parsed,
            validation_result="rejected", reasons=reasons,
            repair_attempted=repair_attempted, repair_succeeded=repair_succeeded)
        return AllocationOutcome(
            "rejected", reasons, allocation_id=record_id,
            request_hash=request_hash)

    def _append(self, decision: dict[str, Any], cfg: Any, now: datetime, *,
                request: dict[str, Any] | None, request_hash: str | None,
                action: str, agent_action: str | None,
                size_action: str | None,
                requested_weight: float | None, max_weight: float | None,
                target_weight: float | None, horizon_bars: int | None,
                deadline: datetime | None, geometry: Geometry | None,
                quantity: float | None, notional: float | None,
                risk_usd: float | None, rationale: str,
                cited_evidence_ids: list[str], token_usage: int, raw: Any,
                parsed: Any, validation_result: str, reasons: list[str],
                repair_attempted: bool, repair_succeeded: bool) -> str:
        sizing = decision.get("sizing") or {}
        envelope = (request or {}).get("envelope") or {}
        portfolio = (request or {}).get("portfolio") or {}
        max_raw = int(cfg.get("probability.allocator.max_raw_chars",
                              DEFAULT_MAX_RAW_CHARS))
        payload = {
            "decision_id": decision.get("decision_id"),
            "scan_id": decision.get("scan_id"),
            "ticker": decision.get("ticker"),
            "side": decision.get("side"),
            "basket": decision.get("basket"),
            "rank": decision.get("rank"),
            "action": action,
            "agent_action": agent_action,
            "size_action": size_action,
            "requested_weight": requested_weight,
            "max_weight": max_weight,
            "target_weight": target_weight,
            "horizon_bars": horizon_bars,
            "deadline": to_utc_iso(deadline) if deadline is not None else None,
            "rationale": rationale,
            "cited_evidence_ids": cited_evidence_ids,
            "deterministic": {
                "target_weight": sizing.get("target_weight"),
                "quantity": sizing.get("quantity"),
                "notional": sizing.get("actual_notional"),
                "risk_usd": sizing.get("actual_risk_usd"),
                "binding": sizing.get("binding"),
            },
            "envelope": envelope,
            "portfolio": {
                "as_of": portfolio.get("as_of"),
                "equity": portfolio.get("equity"),
                "cash": portfolio.get("cash"),
            },
            "request_hash": request_hash,
            "request": request,
            "prompt_version": cfg.get(
                f"agents.{ROLE}.prompt_version", DEFAULT_PROMPT_VERSION),
            "agent_version": cfg.get(f"agents.{ROLE}.agent_version"),
            "agent_model": cfg.get(f"agents.{ROLE}.model"),
            "token_usage": int(token_usage),
            "raw_output": _cap_text(raw, max_raw) if raw is not None else None,
            "parsed_output": _parsed_summary(parsed) if parsed is not None else None,
            "validation_result": validation_result,
            "validation_reasons": [_cap_text(reason, MAX_REASON_CHARS)
                                   for reason in reasons[:MAX_REASONS]],
            "repair_attempted": repair_attempted,
            "repair_succeeded": repair_succeeded,
            "evidence_ids": [item["id"] for item in (request or {}).get("evidence") or []],
            "geometry_hash": geometry.geometry_hash if geometry is not None else None,
            "stop_bp": geometry.sl_bp if geometry is not None else None,
            "created_at": to_utc_iso(now),
        }
        links = [
            {"rel": "entry_decision", "id": str(decision.get("decision_id"))},
            {"rel": "directional_scan", "id": str(decision.get("scan_id"))},
        ]
        return self._store.append(
            "portfolio_allocation", payload, producer=ROLE,
            subject=str(decision.get("ticker") or ""), effective_at=now,
            recorded_at=now, links=links)
