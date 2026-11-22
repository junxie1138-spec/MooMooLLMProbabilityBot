"""§8.7 regime vector with hysteresis.

Day one has no history, so every axis z-score is 0 and the label is neutral:
that is honest, not a guess. Hysteresis needs the prior state, which is read
from the previous sensor snapshot; the LLM never computes this."""
from __future__ import annotations

import statistics

from .metrics import zscore

AXES = ("risk_appetite", "rates", "credit", "dollar", "commodities", "vol",
        "leadership", "breadth")
VOTING_AXES = ("risk_appetite", "rates", "credit", "dollar", "commodities", "vol",
               "breadth")
HISTORY = 20


def _series(prior: dict, key: str, name: str) -> list[float]:
    node = (prior or {}).get(key) or {}
    values = node.get(name) if isinstance(node, dict) else None
    return [float(v) for v in values or []
            if isinstance(v, (int, float))][-HISTORY:]


def _leg(macros: dict, ticker: str, field: str = "ret_5d") -> float | None:
    value = (macros.get(ticker) or {}).get(field)
    return float(value) if isinstance(value, (int, float)) else None


def _leg_z(macros: dict, history: dict, ticker: str) -> float | None:
    value = _leg(macros, ticker)
    return zscore(value, history.get(ticker, [])) if value is not None else None


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return statistics.fmean(present) if present else None


def _state(z: float | None, prior: str | None, enter: float, exit_: float) -> str:
    """Enter a band only beyond `enter`; leave only beyond `exit`."""
    if z is None:
        return "neutral"
    if prior == "risk_on":
        return "neutral" if z < exit_ else "risk_on"
    if prior == "risk_off":
        return "neutral" if z > -exit_ else "risk_off"
    if z >= enter:
        return "risk_on"
    if z <= -enter:
        return "risk_off"
    return "neutral"


def compute_regime(*, macros: dict, sectors: dict, breadth: float | None,
                   prior: dict | None, enter_z: float = 1.0,
                   exit_z: float = 0.5) -> dict:
    """Returns the regime block plus the histories the next refresh needs."""
    prior_states = (prior or {}).get("regime", {}).get("states", {})
    prior_regime = (prior or {}).get("regime") or {}
    macro_hist: dict[str, list[float]] = {}
    for ticker in macros:
        series = _series(prior_regime, "macro_history", ticker)
        value = _leg(macros, ticker)
        if value is not None:
            series = (series + [value])[-HISTORY:]
        macro_hist[ticker] = series

    legacy = macro_hist  # z of a leg's 5d return against its own history

    def leg_z(ticker: str) -> float | None:
        return _leg_z(macros, legacy, ticker)

    raw: dict[str, float | None] = {}
    parts = [leg_z(t) for t in ("SPY", "TLT", "HYG")]
    risk = (parts[0] - parts[1] + parts[2]
            if all(p is not None for p in parts) else None)
    if risk is not None and breadth is not None:
        risk += breadth
    raw["risk_appetite"] = risk
    rates = [_leg_z(macros, legacy, "IEF"), _leg_z(macros, legacy, "SHY")]
    raw["rates"] = -(rates[0] - rates[1]) if None not in rates else None
    credit = [leg_z("HYG"), leg_z("LQD")]
    raw["credit"] = credit[0] - credit[1] if None not in credit else None
    raw["dollar"] = leg_z("UUP")
    raw["commodities"] = _mean([leg_z(t) for t in
                                ("GLD", "USO", "CPER", "SLV", "UNG")])
    vix_z = leg_z("VIX")
    vix = (macros.get("VIX") or {}).get("last")
    vix3m = (macros.get("VIX3M") or {}).get("last")
    term = (vix3m / vix - 1.0) if vix and vix3m and vix > 0 else None
    vol_parts = [part for part in (-vix_z if vix_z is not None else None, term)
                 if part is not None]
    raw["vol"] = sum(vol_parts) if vol_parts else None
    sector_rels = [s.get("rel_5d") for s in sectors.values()
                   if isinstance(s.get("rel_5d"), (int, float))]
    raw["leadership"] = statistics.pstdev(sector_rels) if len(sector_rels) > 1 else None
    raw["breadth"] = (breadth * 2.0) if breadth is not None else None

    axis_hist: dict[str, list[float]] = {}
    zs: dict[str, float | None] = {}
    states: dict[str, str] = {}
    for axis in AXES:
        series = _series(prior_regime, "axis_history", axis)
        value = raw[axis]
        z = zscore(value, series)
        if value is not None:
            series = (series + [value])[-HISTORY:]
        axis_hist[axis] = series
        zs[axis] = z
        states[axis] = "neutral" if axis == "leadership" else _state(
            z, prior_states.get(axis), enter_z, exit_z)

    votes = [1 if states[a] == "risk_on" else -1 if states[a] == "risk_off" else 0
             for a in VOTING_AXES]
    score = sum(votes) / len(votes)
    label = "risk_on" if score >= 0.25 else "risk_off" if score <= -0.25 else "neutral"
    prior_label = (prior or {}).get("regime", {}).get("label")
    return {
        "label": label,
        "confidence": round(min(1.0, abs(score) * 2.0), 2),
        "score": round(score, 3),
        "changed": bool(prior_label and prior_label != label),
        "states": states,
        "z": {k: (round(v, 3) if v is not None else None) for k, v in zs.items()},
        "raw": {k: (round(v, 4) if v is not None else None) for k, v in raw.items()},
        "macro_history": macro_hist,
        "axis_history": axis_hist,
    }
