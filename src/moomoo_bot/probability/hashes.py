"""Frozen hash derivations for the probability engine (plan S1).

Pure functions: the same inputs always produce the same hash, and dict key
order never matters. Persisted on records, so changing an input set is a new
scope, never a silent re-pooling (PRD §4.4, §6.3, §9.2).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


def _normalize(value: Any) -> Any:
    """Numbers are normalized to float so an unchanged value written as `2` in
    one config revision and `2.0` in the next keeps the same scope hash. bool
    is checked first (it is an int subclass) and stays a JSON boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Mapping):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def _digest(prefix: str, payload: Any) -> str:
    canonical = json.dumps(_normalize(payload), sort_keys=True, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:24]}"


def geometry_hash(*, bracket_mode: str, sl_bp: float, tp_bp: float, horizon_bars: int,
                  horizon_minutes: int, reward_risk: float, geometry_version: str) -> str:
    """§6.3 fixed-geometry identity stored on every forecast and label."""
    return _digest("geom", {
        "bracket_mode": bracket_mode,
        "sl_bp": sl_bp,
        "tp_bp": tp_bp,
        "horizon_bars": horizon_bars,
        "horizon_minutes": horizon_minutes,
        "reward_risk": reward_risk,
        "geometry_version": geometry_version,
    })


def screen_hash(*, source: str, top_n: int, require_persistence: bool, include_held: bool,
                basket_priority: list[str], leaderboard_weights: Mapping[str, Any],
                eligibility: Mapping[str, Any],
                baskets: Mapping[str, Any] | None = None,
                universe_policy: Mapping[str, Any] | None = None,
                candidate_allocation: Mapping[str, Any] | None = None) -> str:
    """§4.4/§11.6 screen-conditioned calibration scope. Exactly one of `baskets`
    (legacy: definitions and order are scope inputs) or `universe_policy` (the
    stable provider/quota/whitelist fingerprint, so daily membership churn does
    not start a new scope) must be passed. `candidate_allocation` is present
    only when the overlay is active, so legacy hashes stay frozen."""
    if (baskets is None) == (universe_policy is None):
        raise TypeError("screen_hash requires exactly one of baskets or universe_policy")
    payload = {
        "source": source,
        "top_n": top_n,
        "require_persistence": require_persistence,
        "include_held": include_held,
        "basket_priority": list(basket_priority),
        "leaderboard_weights": leaderboard_weights,
        "eligibility": eligibility,
        "baskets" if baskets is not None else "universe_policy":
            baskets if baskets is not None else universe_policy,
    }
    if candidate_allocation:
        payload["candidate_allocation"] = candidate_allocation
    return _digest("screen", payload)


def fit_scope_hash(*, question: str, forecaster_version: str, horizon_bars: int,
                   geometry_hash: str, screen_hash: str) -> str:
    """§9.2 fit scope: question, forecaster version, horizon, geometry, screen."""
    return _digest("fit", {
        "question": question,
        "forecaster_version": forecaster_version,
        "horizon_bars": horizon_bars,
        "geometry_hash": geometry_hash,
        "screen_hash": screen_hash,
    })
