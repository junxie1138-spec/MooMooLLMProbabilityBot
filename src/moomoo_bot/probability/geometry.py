"""Fixed ATR bracket geometry and the all-in cost floor (PRD §6, plan S3).

One geometry per live config: the stop derives from a multi-session
regular-session ATR (never a partial day), is clamped to [min_sl_bp, max_sl_bp],
and the target follows reward_risk. A bracket is rejected when any all-in
outcome cost exceeds max_cost_r of the stop distance — min_sl_bp may not sit
below the measured cost floor.

shortcut: ATR uses the bars' own period (15m); a 1-minute source would change
atr_pct and therefore geometry_hash, upgrade when S2 verifies 1m history.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ..bars import Bar, common_adjustment_epoch
from ..clock import to_et
from .hashes import geometry_hash as derive_geometry_hash

COST_SNAPSHOT_SOURCE = "configured"


class GeometryError(ValueError):
    """The bracket geometry is invalid for this name (no defensible stop or
    the stop cannot clear the all-in cost floor). Never traded around."""


@dataclass(frozen=True)
class Geometry:
    bracket_mode: str
    sl_bp: float
    tp_bp: float
    horizon_bars: int
    horizon_minutes: int
    reward_risk: float
    geometry_version: str
    geometry_hash: str
    cost_snapshot: dict[str, Any]
    atr: float
    atr_pct: float
    sessions_used: int
    adjustment_epoch: int


def _session_key(bar: Bar):
    return to_et(bar.end).date()


def multi_session_atr(bars: Iterable[Bar], *, sessions: int = 10,
                      period_minutes: int = 15) -> dict[str, Any] | None:
    """True-range ATR over the last `sessions` ET sessions of completed bars.

    The first bar of a session contributes high-low only: an overnight gap must
    never leak into the range that sets the stop. Non-contiguous neighbours
    (halt / missing bar) are skipped rather than bridged. Returns None when the
    input spans fewer than two sessions or mixed adjustment epochs.
    """
    ordered = sorted((bar for bar in bars if bar.completed), key=lambda bar: bar.end)
    if not ordered:
        return None
    epoch = common_adjustment_epoch(ordered)
    if epoch is None:
        return None
    groups: dict[Any, list[Bar]] = {}
    for bar in ordered:
        groups.setdefault(_session_key(bar), []).append(bar)
    if len(groups) < 2:
        return None
    used = sorted(groups)[-max(1, int(sessions)):]
    ranges: list[float] = []
    for day in used:
        group = groups[day]
        first = group[0]
        ranges.append(first.high - first.low)
        for previous, current in zip(group, group[1:]):
            if (current.start != previous.end
                    or current.period_minutes != period_minutes
                    or previous.period_minutes != period_minutes):
                continue
            ranges.append(max(current.high - current.low,
                              abs(current.high - previous.close),
                              abs(current.low - previous.close)))
    # `period_minutes` is accepted for call sites; mixed periods simply fail
    # the contiguity check above instead of being resampled.
    if not ranges:
        return None
    price = ordered[-1].close
    atr = sum(ranges) / len(ranges)
    if price <= 0 or atr <= 0:
        return None
    return {"atr": atr, "atr_pct": 100.0 * atr / price, "price": price,
            "sessions_used": len(used), "bars_used": len(ranges),
            "adjustment_epoch": epoch}


def cost_snapshot_from_config(config: Any) -> dict[str, Any]:
    """All-in cost inputs (§10.1). The source is recorded so a measured cost
    model can later be distinguished from the configured default."""
    return {
        "entry_bp": float(config.get("probability.costs.entry_bp", 5.5)),
        "target_exit_bp": float(config.get("probability.costs.target_exit_bp", 2.0)),
        "stop_exit_bp": float(config.get("probability.costs.stop_exit_bp", 10.0)),
        "time_exit_bp": float(config.get("probability.costs.time_exit_bp", 4.0)),
        "source": COST_SNAPSHOT_SOURCE,
    }


def all_in_costs(cost_snapshot: dict[str, Any]) -> dict[str, float]:
    entry = float(cost_snapshot["entry_bp"])
    return {
        "target": entry + float(cost_snapshot["target_exit_bp"]),
        "stop": entry + float(cost_snapshot["stop_exit_bp"]),
        "time": entry + float(cost_snapshot["time_exit_bp"]),
    }


def cost_floor_violation(sl_bp: float, cost_snapshot: dict[str, Any],
                         max_cost_r: float) -> str | None:
    """§6.2: max(all-in costs) / sl_bp must not exceed max_cost_r."""
    if sl_bp <= 0:
        return f"cost floor: non-positive stop {sl_bp!r}"
    costs = all_in_costs(cost_snapshot)
    worst_name = max(costs, key=lambda name: costs[name])
    worst = costs[worst_name]
    if worst / sl_bp > max_cost_r:
        return (f"cost floor: {worst:.1f}bp {worst_name} all-in cost is "
                f"{worst / sl_bp:.2f}R of a {sl_bp:.1f}bp stop (max {max_cost_r:.2f}R)")
    return None


def build_directional_geometry(bars: Iterable[Bar], config: Any, *,
                               horizon_bars: int | None = None) -> Geometry | None:
    """Stop-only geometry for the directional strategy.

    The directional trade has no target: the stop is the same ATR-derived,
    clamped distance used before, and the exit is the shared four-bar clock.
    The cost floor is not an entry gate here (EV net of costs is the gate);
    it is still reported in the cost snapshot for audit.
    """
    stats = multi_session_atr(
        bars, sessions=int(config.get("probability.bracket.atr_sessions", 10)),
        period_minutes=int(config.get("probability.bar_minutes", 15)))
    if stats is None:
        return None
    sl_atr = float(config.get("probability.bracket.sl_atr", 1.5))
    min_sl = float(config.get("probability.bracket.min_sl_bp", 100.0))
    max_sl = float(config.get("probability.bracket.max_sl_bp", 300.0))
    horizon = int(horizon_bars if horizon_bars is not None
                  else config.get("probability.directional.horizon_bars", 4))
    if horizon < 1 or min_sl <= 0 or max_sl < min_sl:
        raise GeometryError("invalid directional bracket config (horizon/sl bounds)")
    sl_bp = min(max(sl_atr * stats["atr_pct"] * 100.0, min_sl), max_sl)
    period = int(config.get("probability.bar_minutes", 15))
    version = str(config.get(
        "probability.directional.geometry_version", "directional-atr-stop-v1"))
    return Geometry(
        bracket_mode="atr_stop_only", sl_bp=sl_bp, tp_bp=0.0,
        horizon_bars=horizon, horizon_minutes=horizon * period,
        reward_risk=0.0, geometry_version=version,
        geometry_hash=derive_geometry_hash(
            bracket_mode="atr_stop_only", sl_bp=sl_bp, tp_bp=0.0,
            horizon_bars=horizon, horizon_minutes=horizon * period,
            reward_risk=0.0, geometry_version=version),
        cost_snapshot=cost_snapshot_from_config(config), atr=stats["atr"],
        atr_pct=stats["atr_pct"], sessions_used=stats["sessions_used"],
        adjustment_epoch=int(stats["adjustment_epoch"]),
    )


def build_geometry(bars: Iterable[Bar], config: Any, *,
                   bracket_mode: str | None = None,
                   horizon_bars: int | None = None) -> Geometry | None:
    """Fixed geometry from multi-session ATR. None = no measurable ATR (the
    name is not sized); GeometryError = the stop cannot clear the cost floor."""
    mode = bracket_mode or str(config.get("probability.bracket.mode", "atr"))
    if mode != "atr":
        raise GeometryError(f"unsupported bracket mode {mode!r} (atr only in v2)")
    stats = multi_session_atr(
        bars, sessions=int(config.get("probability.bracket.atr_sessions", 10)),
        period_minutes=int(config.get("probability.bar_minutes", 15)))
    if stats is None:
        return None
    sl_atr = float(config.get("probability.bracket.sl_atr", 1.5))
    min_sl = float(config.get("probability.bracket.min_sl_bp", 100.0))
    max_sl = float(config.get("probability.bracket.max_sl_bp", 300.0))
    reward_risk = float(config.get("probability.bracket.reward_risk", 1.5))
    max_cost_r = float(config.get("probability.bracket.max_cost_r", 0.20))
    horizon = int(horizon_bars if horizon_bars is not None
                  else config.get("probability.bracket.horizon_bars", 4))
    if horizon < 1 or min_sl <= 0 or max_sl < min_sl or reward_risk <= 0:
        raise GeometryError("invalid bracket config (horizon/sl bounds/reward_risk)")
    sl_bp = min(max(sl_atr * stats["atr_pct"] * 100.0, min_sl), max_sl)
    tp_bp = sl_bp * reward_risk
    cost_snapshot = cost_snapshot_from_config(config)
    violation = cost_floor_violation(sl_bp, cost_snapshot, max_cost_r)
    if violation is not None:
        raise GeometryError(violation)
    period = int(config.get("probability.bar_minutes", 15))
    version = str(config.get("probability.bracket.geometry_version", "equity-atr-v1"))
    return Geometry(
        bracket_mode=mode, sl_bp=sl_bp, tp_bp=tp_bp,
        horizon_bars=horizon, horizon_minutes=horizon * period,
        reward_risk=reward_risk, geometry_version=version,
        geometry_hash=derive_geometry_hash(
            bracket_mode=mode, sl_bp=sl_bp, tp_bp=tp_bp, horizon_bars=horizon,
            horizon_minutes=horizon * period, reward_risk=reward_risk,
            geometry_version=version),
        cost_snapshot=cost_snapshot, atr=stats["atr"], atr_pct=stats["atr_pct"],
        sessions_used=stats["sessions_used"],
        adjustment_epoch=int(stats["adjustment_epoch"]),
    )
