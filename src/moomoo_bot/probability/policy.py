"""Deterministic after-cost long-bracket policy primitives."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..clock import now_utc, to_et
from ..sizing import SizingContext, headrooms
from ..store.schemas import Forecast
from .geometry import all_in_costs, cost_floor_violation

OUTCOMES = ("target_first", "stop_first", "neither")


def blend_probabilities(model: dict[str, float], base: dict[str, float], model_weight: float) -> dict[str, float]:
    if not 0.0 <= model_weight <= 1.0:
        raise ValueError("model_weight must be in [0,1]")
    if set(model) != set(OUTCOMES) or set(base) != set(OUTCOMES):
        raise ValueError("model and base probabilities must contain all bracket outcomes")
    values = {key: model_weight * model[key] + (1 - model_weight) * base[key]
              for key in OUTCOMES}
    total = sum(values.values())
    if total <= 0:
        raise ValueError("probability vector must have positive mass")
    return {key: value / total for key, value in values.items()}


def bracket_ev(probabilities: dict[str, float], *, sl_bp: float, tp_bp: float,
               target_cost_bp: float, stop_cost_bp: float, time_cost_bp: float) -> float:
    """Expected value in stop-risk units; outcome costs include entry cost."""
    if sl_bp <= 0 or tp_bp <= 0:
        raise ValueError("stop and target distances must be positive")
    if set(probabilities) != set(OUTCOMES):
        raise ValueError("probabilities must contain all bracket outcomes")
    if any(not 0 <= p <= 1 for p in probabilities.values()):
        raise ValueError("probabilities must be in [0,1]")
    if abs(sum(probabilities.values()) - 1) > 0.02:
        raise ValueError("probabilities must sum to 1")
    rr = tp_bp / sl_bp
    return (
        probabilities["target_first"] * (rr - target_cost_bp / sl_bp)
        - probabilities["stop_first"] * (1 + stop_cost_bp / sl_bp)
        - probabilities["neither"] * (time_cost_bp / sl_bp)
    )


def policy_metrics(model: dict[str, float], base: dict[str, float], weight: float, *,
                   sl_bp: float, tp_bp: float, target_cost_bp: float,
                   stop_cost_bp: float, time_cost_bp: float) -> dict[str, Any]:
    calibrated = blend_probabilities(model, base, weight)
    kwargs = {"sl_bp": sl_bp, "tp_bp": tp_bp, "target_cost_bp": target_cost_bp,
              "stop_cost_bp": stop_cost_bp, "time_cost_bp": time_cost_bp}
    ev_raw = bracket_ev(model, **kwargs)
    ev_base = bracket_ev(base, **kwargs)
    ev_calibrated = bracket_ev(calibrated, **kwargs)
    return {
        "probabilities_raw": dict(model),
        "probabilities_base": dict(base),
        "probabilities_calibrated": calibrated,
        "ev_raw_r": ev_raw,
        "ev_base_r": ev_base,
        "ev_calibrated_r": ev_calibrated,
        "model_contribution_r": ev_calibrated - ev_base,
        "model_weight": weight,
    }


# -- deterministic policy (plan S6 · PRD §10–§11) -------------------------------


@dataclass(frozen=True)
class PolicyDecision:
    action: str                     # buy | no-action
    gates: list[dict[str, Any]]     # auditable trace, every gate with a reason
    ev: dict[str, Any]
    reasons: list[str]


def _gate(gates: list[dict[str, Any]], name: str, passed: bool,
          reason: str = "") -> None:
    gates.append({"gate": name, "passed": bool(passed),
                  "reason": "" if passed else (reason or "failed")})


def evaluate_policy(*, forecast: Mapping[str, Any], forecast_id: str,
                    candidate: Mapping[str, Any], base_rates: Mapping[str, Any] | None,
                    calibration_fit: Mapping[str, Any] | None, config: Any,
                    quote_price: float | None, quote_fresh: bool,
                    portfolio_fresh: bool, legacy_position: bool, open_bracket: bool,
                    unknown_orders: bool, operator_blocked: bool,
                    competition_ok: bool, competition_reason: str | None,
                    session_entry_allowed: bool,
                    drift: Mapping[str, Any] | None = None) -> PolicyDecision:
    """§10.2 hard gates + §10.3 quality gates over one stored forecast.

    Every input is a fact supplied by the caller; this function is pure and
    fail-closed. A rejected forecast still returns its full gate trace so the
    no-action record is auditable.
    """
    gates: list[dict[str, Any]] = []
    parsed = forecast.get("parsed_answers") or {}
    bracket = parsed.get("long_bracket") or {}
    direction = parsed.get("direction") or {}
    model = bracket.get("probs")
    model_ok = (isinstance(model, dict) and set(model) == set(OUTCOMES)
                and all(isinstance(v, (int, float)) for v in model.values()))
    direction_ok = isinstance(direction.get("p"), (int, float))
    issues = forecast.get("validation_issues") or []

    if issues:
        _gate(gates, "forecast_valid", False,
              f"forecast has recorded validation issues: {issues}")
    else:
        _gate(gates, "forecast_valid", model_ok and direction_ok,
              "forecast lacks parsed long_bracket/direction answers")
    _gate(gates, "ticker_match", forecast.get("ticker") == candidate.get("ticker"),
          "forecast ticker does not match the candidate")
    _gate(gates, "candidate_eligible",
          bool(candidate.get("eligible")) and not bool(candidate.get("blocked")),
          "candidate is not an eligible leaderboard name")
    _gate(gates, "no_open_bracket", not open_bracket,
          "an open probability bracket already exists on the ticker")
    _gate(gates, "legacy_position_cutover", not legacy_position,
          "legacy position not adopted by the cutover policy")
    _gate(gates, "fresh_quote_and_state",
          bool(quote_fresh and portfolio_fresh and (quote_price or 0) > 0),
          "stale or missing quote/portfolio snapshot")
    _gate(gates, "no_unknown_orders", not unknown_orders,
          "unknown order or unresolved bracket leg blocks the ticker")
    _gate(gates, "operator_clear", not operator_blocked,
          "operator pause/kill blocks entries")
    _gate(gates, "competition_caps", competition_ok,
          competition_reason or "competition or daily entry cap reached")
    _gate(gates, "session_window", session_entry_allowed,
          "inside the prohibited session-boundary window")

    base = (base_rates or {}).get("probabilities")
    base_ok = (isinstance(base, dict) and set(base) == set(OUTCOMES)
               and (base_rates or {}).get("entry_blocked") is False)
    _gate(gates, "base_rates_valid", base_ok,
          "; ".join((base_rates or {}).get("gate_reasons") or [])
          or "missing or blocked base-rate snapshot")
    fit = calibration_fit or {}
    scope_fields = (("question", "long_bracket"),
                    ("forecaster_version", forecast.get("forecaster_version")),
                    ("horizon_bars", forecast.get("horizon_bars")),
                    ("geometry_hash", forecast.get("geometry_hash")),
                    ("screen_hash", forecast.get("screen_hash")))
    scope_mismatch = next((name for name, expected in scope_fields
                           if name in fit and fit.get(name) != expected), None)
    base_ticker_ok = (base_rates or {}).get("ticker") == forecast.get("ticker")
    geometry_ok = (base_ok and base_ticker_ok
                   and (base_rates or {}).get("geometry_hash")
                   == forecast.get("geometry_hash")
                   and scope_mismatch is None)
    if not base_ok:
        geometry_reason = "base rates were built for a different geometry"
    elif not base_ticker_ok:
        geometry_reason = (f"base rates ticker {(base_rates or {}).get('ticker')!r} "
                           f"does not match the forecast ticker "
                           f"{forecast.get('ticker')!r}")
    elif scope_mismatch is not None:
        geometry_reason = (f"calibration fit {scope_mismatch} does not match "
                           f"the forecast scope")
    else:
        geometry_reason = "base rates were built for a different geometry"
    _gate(gates, "geometry_match", geometry_ok, geometry_reason)

    prior_weight = float(config.get("probability.calibration.prior_w", 0.5))
    weight = (float(fit.get("w_model", prior_weight))
              if scope_mismatch is None else prior_weight)
    if (drift or {}).get("model_weight_zero"):
        weight = 0.0
    ev: dict[str, Any] = {"cost_source": (forecast.get("cost_snapshot") or {}).get("source"),
                          "model_weight": weight}
    cost_error: str | None = None
    metrics: dict[str, Any] | None = None
    floor: str | None = None
    try:
        costs = all_in_costs(forecast.get("cost_snapshot") or {})
        floor = cost_floor_violation(float(forecast.get("sl_bp") or 0.0),
                                     forecast.get("cost_snapshot") or {},
                                     float(config.get("probability.bracket.max_cost_r", 0.2)))
        if model_ok and base_ok:
            metrics = policy_metrics(
                model, base, weight, sl_bp=float(forecast["sl_bp"]),
                tp_bp=float(forecast["tp_bp"]), target_cost_bp=costs["target"],
                stop_cost_bp=costs["stop"], time_cost_bp=costs["time"])
    except Exception as exc:  # schema-valid but unusable inputs must fail closed
        cost_error = str(exc) or type(exc).__name__
    if cost_error is None:
        _gate(gates, "cost_floor", floor is None, floor or "")
    else:
        _gate(gates, "cost_floor", False, f"cost/EV inputs unusable: {cost_error}")

    drift_status = (drift or {}).get("status", "ok")
    _gate(gates, "drift_not_paused", drift_status != "pause",
          "calibration drift pause blocks new entries")

    if cost_error is not None:
        ev["error"] = cost_error
        for name in ("min_edge", "model_contribution",
                     "direction_margin", "direction_consistency"):
            _gate(gates, name, False, f"EV unavailable: {cost_error}")
    elif model_ok and base_ok:
        ev.update(metrics)
        calibrated_ev = ev["ev_calibrated_r"]
        contribution = ev["model_contribution_r"]
        _gate(gates, "min_edge",
              calibrated_ev >= float(config.get("probability.policy.min_edge_r", 0.15)),
              f"calibrated EV {calibrated_ev:.3f}R below min_edge_r")
        objective = fit.get(
            "objective", config.get("probability.calibration.objective", "llm_skill"))
        if objective == "base_rate":
            _gate(gates, "model_contribution", True)
        else:  # llm_skill and any unknown objective demand measured model skill
            _gate(gates, "model_contribution",
                  contribution >= float(config.get(
                      "probability.calibration.min_model_contribution_r", 0.02)),
                  f"model contribution {contribution:.3f}R below the llm_skill minimum")
        if direction_ok:
            probability = float(direction["p"])
            margin = float(config.get("probability.policy.direction_margin", 0.03))
            _gate(gates, "direction_margin", probability >= 0.5 + margin,
                  f"direction probability {probability:.2f} below {0.5 + margin:.2f}")
            choice = bracket.get("choice")
            contradiction = ((choice == "target_first" and probability < 0.5)
                             or (choice == "stop_first" and probability > 0.5))
            _gate(gates, "direction_consistency", not contradiction,
                  "direction probability contradicts the long-bracket choice")
        if config.get("probability.policy.require_validated_skill", False):
            brier_blended = fit.get("brier_blended")
            brier_base = fit.get("brier_base")
            min_days = int(config.get("probability.calibration.min_effective_days", 20))
            validated = (float(fit.get("w_model", 0.0)) > 0.0
                         and brier_blended is not None
                         and brier_base is not None
                         and float(brier_blended) < float(brier_base)
                         and int(fit.get("effective_days", 0)) >= min_days)
            _gate(gates, "validated_skill", validated,
                  "require_validated_skill is on but no validated fit exists")
    else:
        _gate(gates, "min_edge", False, "EV unavailable: invalid model/base probabilities")
        _gate(gates, "model_contribution", False, "EV unavailable")
        _gate(gates, "direction_margin", False, "direction probability unavailable")
        _gate(gates, "direction_consistency", False, "direction probability unavailable")

    reasons = [gate["reason"] for gate in gates if not gate["passed"]]
    return PolicyDecision(action="buy" if not reasons else "no-action",
                          gates=gates, ev=ev, reasons=reasons)


def confidence_multiplier(confidence: float, clip: Any) -> float:
    """Confidence 0.5 is neutral (1.0); the config clip bounds the multiplier."""
    low, high = (float(clip[0]), float(clip[1])) if clip else (0.5, 1.5)
    return min(max(float(confidence) / 0.5, low), high)


def risk_percent(config: Any, *, confidence: float, high_volatility: bool = False,
                 drawdown: float = 0.0, correlated: bool = False) -> dict[str, float]:
    """§10.4 multiplier stack. No rank multiplier and no leverage input exist."""
    base_pct = float(config.get("probability.sizing.risk_per_trade_pct", 0.35)) / 100.0
    multipliers = {
        "confidence": confidence_multiplier(
            confidence, config.get("probability.sizing.confidence_clip", [0.5, 1.5])),
        "volatility": float(config.get(
            "probability.sizing.high_volatility_multiplier", 0.5))
        if high_volatility else 1.0,
        "drawdown": float(config.get(
            "probability.sizing.drawdown_multiplier", 0.5))
        if drawdown >= float(config.get(
            "probability.sizing.drawdown_throttle_pct", 0.01)) else 1.0,
        # correlation_method: positive_same_side_rho halves the risk when a
        # positively correlated same-side exposure already exists.
        "correlation": 0.5 if correlated else 1.0,
    }
    risk_pct = base_pct
    for value in multipliers.values():
        risk_pct *= value
    return {"risk_pct": risk_pct, "base_pct": base_pct, **multipliers}


def competition_headroom(rules: Any, ticker: str, snapshot: Any) -> float:
    """Weight room under the competition position-count and single-stock caps.
    Exposure is absolute, so a short uses the same ceiling as a long."""
    equity = snapshot.account.equity
    if equity <= 0:
        return 0.0
    held = {position.ticker: abs(position.market_val) / equity
            for position in snapshot.positions if position.quantity != 0}
    if ticker not in held and len(held) >= rules.max_positions:
        return 0.0
    return max(0.0, rules.max_single_stock_pct - held.get(ticker, 0.0))


def size_entry(*, config: Any, ctx: SizingContext, sl_bp: float, confidence: float,
               high_volatility: bool = False, drawdown: float = 0.0,
               correlated: bool = False, competition_room: float | None = None,
               lot_size: int = 1, side: str = "long") -> dict[str, Any]:
    """§10.4 / Appendix B stop-risk sizing, recorded to the cent.

    actual_notional is the smallest of the raw notional and every cap room;
    whole-share quantity floors the order while target_weight and actual risk
    keep the PRD's actual_notional basis. `blocked` sizing stops new risk.
    A short entry consumes no cash, so the cash-floor room does not bind it;
    every other cap (single-name, sector, cluster, basket, competition) does.
    """
    if ctx.equity <= 0 or ctx.price <= 0 or sl_bp <= 0:
        return {"blocked": True, "blocked_reason": "no equity/price/stop distance",
                "binding": None}
    stack = risk_percent(config, confidence=confidence,
                         high_volatility=high_volatility, drawdown=drawdown,
                         correlated=correlated)
    target_risk = ctx.equity * stack["risk_pct"]
    raw_notional = target_risk / (sl_bp / 10_000)
    rooms = headrooms(ctx, config)
    if side == "short":
        rooms.pop("cash_floor", None)
    room_weights = {name: max(0.0, value) for name, value in rooms.items()}
    if competition_room is not None:
        room_weights["competition"] = max(0.0, competition_room)
    cap = config.get("probability.sizing.max_notional_usd")
    if cap is not None:
        room_weights["configured_notional_cap"] = float(cap) / ctx.equity
    room_notional = {name: value * ctx.equity
                     for name, value in room_weights.items()}
    breached = [name for name, value in rooms.items() if value <= 0]
    if breached:
        binding = min(breached, key=lambda name: rooms[name])
        return {"blocked": True, "binding": binding,
                "blocked_reason": f"cap room exhausted under {binding}",
                "risk_pct": stack["risk_pct"], "multipliers": {
                    key: stack[key] for key in ("confidence", "volatility",
                                                "drawdown", "correlation")},
                "target_risk_usd": target_risk, "raw_notional": raw_notional}
    binding = min(room_notional, key=lambda name: room_notional[name]) \
        if room_notional else None
    actual_notional = min([raw_notional, *room_notional.values()]) \
        if room_notional else raw_notional
    quantity = math.floor(actual_notional / ctx.price / max(1, lot_size)) * max(1, lot_size)
    minimum = float(config.get("risk.min_trade_notional", 50))
    if quantity <= 0 or actual_notional < minimum:
        return {"blocked": True, "binding": binding,
                "blocked_reason": "below whole-share or minimum notional",
                "risk_pct": stack["risk_pct"], "target_risk_usd": target_risk,
                "raw_notional": raw_notional, "actual_notional": actual_notional,
                "quantity": quantity}
    order_notional = quantity * ctx.price
    if order_notional < minimum:
        # the executor no-ops below the same minimum, so block it here instead
        return {"blocked": True, "binding": "min_notional",
                "blocked_reason": (f"order notional {order_notional:.2f} below "
                                   f"the minimum trade notional {minimum:.2f}"),
                "risk_pct": stack["risk_pct"], "target_risk_usd": target_risk,
                "raw_notional": raw_notional, "actual_notional": actual_notional,
                "quantity": quantity, "order_notional": order_notional}
    if binding is not None and actual_notional >= raw_notional - 1e-9:
        binding = "raw_risk_target"
    # Hard allocation envelope for the portfolio manager. It may restore the
    # volatility-throttled portion of the base risk budget, but never override
    # the confidence, drawdown or correlation multipliers, and never exceed a
    # single-name/basket/gross/cash/competition room.
    vol_multiplier = max(float(stack["volatility"]), 1e-9)
    hard_risk_pct = stack["risk_pct"] / vol_multiplier
    hard_risk_weight = hard_risk_pct / (sl_bp / 10_000)
    hard_cap_weight = min(room_weights.values()) if room_weights else hard_risk_weight
    allocation_max_notional = max(
        actual_notional, min(hard_cap_weight, hard_risk_weight) * ctx.equity)
    # The requested weight is what the deterministic case wants before the
    # portfolio rooms clip it; the manager sees requested vs max and grants
    # the room-limited amount (e.g. 8% single-name ask, 2% basket room left).
    allocation_requested_notional = min(raw_notional, hard_risk_weight * ctx.equity)
    return {
        "blocked": False, "binding": binding,
        "risk_pct": stack["risk_pct"],
        "multipliers": {key: stack[key] for key in ("confidence", "volatility",
                                                    "drawdown", "correlation")},
        "target_risk_usd": target_risk,
        "raw_notional": raw_notional,
        "actual_notional": actual_notional,
        "actual_risk_usd": actual_notional * sl_bp / 10_000,
        "quantity": quantity,
        "target_weight": actual_notional / ctx.equity,
        "allocation_requested_weight": allocation_requested_notional / ctx.equity,
        "allocation_requested_notional": allocation_requested_notional,
        "allocation_max_weight": allocation_max_notional / ctx.equity,
        "allocation_max_notional": allocation_max_notional,
        "allocation_max_risk_usd": allocation_max_notional * sl_bp / 10_000,
        "headroom_notional": room_notional,
        "headroom_weight": room_weights,
        "lot_size": lot_size,
    }


def build_proposal(*, forecast_id: str, ticker: str, sizing: Mapping[str, Any],
                   ev: Mapping[str, Any], evidence_ids: list[str],
                   geometry_hash: str, screen_hash: str, horizon_bars: int,
                   reference_price: float, confidence: float) -> dict[str, Any]:
    """The deterministic §11 proposal. Never agent-authored in probability mode."""
    calibrated = float(ev.get("ev_calibrated_r") or 0.0)
    return {
        "action": "buy", "ticker": ticker,
        "target_weight": float(sizing["target_weight"]),
        "thesis": (f"probability forecast {forecast_id}: calibrated EV "
                   f"{calibrated:.3f}R under all-in costs"),
        "thesis_evidence_ids": list(evidence_ids),
        "invalidation": "stop, target, or time exit at the fixed horizon",
        "horizon": f"{horizon_bars} bars",
        "confidence": float(confidence),
        "cited_evidence_ids": list(evidence_ids),
        "reference_price": float(reference_price),
        "probability_forecast_id": forecast_id,
        "geometry_hash": geometry_hash,
        "screen_hash": screen_hash,
        "sizing": dict(sizing),
        "ev_raw_r": ev.get("ev_raw_r"),
        "ev_base_r": ev.get("ev_base_r"),
        "ev_calibrated_r": ev.get("ev_calibrated_r"),
    }


def record_policy(store, *, forecast_record_id: str, decision: PolicyDecision,
                  sizing: Mapping[str, Any] | None, now: datetime | None = None,
                  sizing_inputs: Mapping[str, Any] | None = None) -> str:
    """Persist the policy outcome as a superseding forecast record: action,
    gate trace, EVs, and (for buys) the deterministic sizing output.
    ``sizing_inputs`` is replay metadata for the offline dream benchmark."""
    record = store.get(forecast_record_id)
    if record is None or record.type != "forecast":
        raise ValueError(f"unknown forecast record {forecast_record_id}")
    payload = dict(record.payload)
    if decision.action == "buy":
        if not sizing or sizing.get("blocked"):
            raise ValueError("buy policy outcome requires unblocked sizing")
        payload["sizing"] = dict(sizing)
    else:
        payload["sizing"] = None
    payload["sizing_inputs"] = dict(sizing_inputs or {})
    payload.update({
        "action": decision.action,
        # the forecaster's parser gates stay in the audit trail
        "gate_trace": list(record.payload.get("gate_trace") or [])
        + list(decision.gates),
        "ev_raw_r": decision.ev.get("ev_raw_r"),
        "ev_base_r": decision.ev.get("ev_base_r"),
        "ev_calibrated_r": decision.ev.get("ev_calibrated_r"),
    })
    Forecast(**payload).to_payload()
    return store.append("forecast", payload, producer="probability_policy",
                        subject=payload["ticker"], supersedes=record.id,
                        recorded_at=now or now_utc())


def entry_caps_report(store, config: Any, calendar: Any, now: datetime, *,
                      bar_entries: int = 0, token_remaining: int | None = None,
                      broker_requests_ok: bool = True) -> dict[str, Any]:
    """§10.5 deterministic entry caps from the append-only ledger. Every leg
    counts against the order budget (gate 13 fallback)."""
    session = calendar.session(to_et(now).date())
    open_dt = session.open_dt()
    latest: dict[str, dict[str, Any]] = {}
    opening: dict[str, Any] = {}
    for rec in store.query(type="trade", limit=10000, include_superseded=True):
        tid = rec.payload.get("trade_id")
        if not tid:
            continue
        if tid not in latest:
            latest[tid] = rec  # newest-first: current state for open brackets
        opening[tid] = rec  # newest-first: the final write is the opening record
    open_brackets = sum(1 for rec in latest.values()
                        if rec.payload.get("state") in ("opening", "open", "closing"))
    session_trades = sum(1 for rec in opening.values()
                         if open_dt is None or rec.recorded_at >= open_dt)
    session_legs = sum(1 for rec in store.query(type="order_intent", limit=10000)
                       if rec.payload.get("trade_id")
                       and (open_dt is None or rec.recorded_at >= open_dt))
    reasons: list[str] = []
    raw_open = config.get("probability.sizing.max_open_brackets", None)
    max_open = None if raw_open is None else int(raw_open)
    limits = {
        "max_entries_per_bar": int(config.get("probability.sizing.max_entries_per_bar", 1)),
        "max_entries_per_session": int(config.get(
            "probability.sizing.max_entries_per_session", 10)),
        "max_open_brackets": max_open,
        "max_order_legs_per_session": int(config.get(
            "probability.sizing.max_order_legs_per_session", 40)),
    }
    if bar_entries >= limits["max_entries_per_bar"]:
        reasons.append(f"max_entries_per_bar {limits['max_entries_per_bar']} reached")
    if session_trades >= limits["max_entries_per_session"]:
        reasons.append(f"max_entries_per_session {limits['max_entries_per_session']} reached")
    if max_open is not None and open_brackets >= max_open:
        reasons.append(f"max_open_brackets {max_open} reached")
    if session_legs >= limits["max_order_legs_per_session"]:
        reasons.append(
            f"max_order_legs_per_session {limits['max_order_legs_per_session']} reached")
    if token_remaining is not None and token_remaining <= 0:
        reasons.append("token budget exhausted")
    if not broker_requests_ok:
        reasons.append("broker request budget exhausted")
    return {"allowed": not reasons, "reasons": reasons,
            "limits": limits, "open_brackets": open_brackets,
            "session_trades": session_trades, "session_legs": session_legs}
