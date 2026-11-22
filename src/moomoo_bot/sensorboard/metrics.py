"""§8.6 metric block. Pure functions over already-normalized screen rows.

`None` means "not reported", never zero: a missing 5d return must not become a
flat name that looks uncorrelated or unremarkable.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence

from ..broker.types import ScreenRow

WINDOWS = (1, 5, 20, 60)


def _vals(rows: Iterable[ScreenRow], attr: str) -> list[float]:
    out = []
    for row in rows:
        value = getattr(row, attr, None)
        if isinstance(value, (int, float)) and math.isfinite(value):
            out.append(float(value))
    return out


def _mean(values: Sequence[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def _pstdev(values: Sequence[float]) -> float | None:
    return statistics.pstdev(values) if len(values) > 1 else None


def zscore(value: float | None, history: Sequence[float]) -> float | None:
    series = [float(x) for x in history if isinstance(x, (int, float))]
    if value is None or len(series) < 5:
        return None
    mean = statistics.fmean(series)
    sd = statistics.pstdev(series)
    return 0.0 if sd <= 0 else (value - mean) / sd


def _cap_weight_return(rows: Sequence[ScreenRow], attr: str) -> float | None:
    pairs = [(r.market_cap, getattr(r, attr, None)) for r in rows
             if r.market_cap and r.market_cap > 0
             and getattr(r, attr, None) is not None]
    total = sum(cap for cap, _ in pairs)
    if not total:
        return None
    return sum(cap * ret for cap, ret in pairs) / total


def _top3_contribution(rows: Sequence[ScreenRow]) -> float | None:
    pairs = [(r.market_cap, r.change_5d_pct) for r in rows
             if r.market_cap and r.market_cap > 0 and r.change_5d_pct is not None]
    denom = sum(abs(cap * ret) for cap, ret in pairs)
    if not denom:
        return None
    top = sorted(pairs, key=lambda item: item[0], reverse=True)[:3]
    return sum(cap * ret for cap, ret in top) / denom


def _turnover_ratio(rows: Sequence[ScreenRow]) -> float | None:
    ratios = [r.turnover_rate_1d / (r.turnover_rate_5d / 5.0)
              for r in rows
              if r.turnover_rate_1d is not None and r.turnover_rate_5d
              and r.turnover_rate_5d > 0]
    return _median(ratios)


def _quality(rows: Sequence[ScreenRow], expected: int | None) -> tuple[str, list[str]]:
    flags: list[str] = []
    if not rows:
        return "thin", ["thin"]
    if expected and len(rows) < 0.8 * expected:
        flags.append("partial_breadth")
    if len(rows) < 3:
        flags.append("thin")
    if not any(r.market_cap and r.market_cap > 0 for r in rows):
        flags.append("missing_cap")
    if any(r.change_60d_pct is None for r in rows):
        flags.append("no_60d_history")
    # spread is checked on the selectable names by the eligibility gate, not here
    if not flags:
        flags.append("spread_unverified")
    primary = flags[0]
    return primary, flags


def group_metrics(rows: Sequence[ScreenRow], *, spy_5d: float | None = None,
                  spy_20d: float | None = None, expected: int | None = None,
                  floors: dict | None = None, stale: bool = False) -> dict:
    """One metric block for a plate, sector or theme."""
    rows = list(rows)
    floors = floors or {}
    min_price = float(floors.get("min_price", 1.0))
    min_cap = float(floors.get("min_market_cap", 0.0))
    min_addv = float(floors.get("min_addv_usd", 0.0))
    tradable = [r for r in rows
                if (r.price or 0) >= min_price and (r.market_cap or 0) >= min_cap
                and (r.turnover_usd or 0) >= min_addv]
    change_1d = _vals(rows, "change_1d_pct")
    change_5d = _vals(rows, "change_5d_pct")
    change_20d = _vals(rows, "change_20d_pct")
    change_60d = _vals(rows, "change_60d_pct")
    above_ma = [r for r in rows
                if r.ma20 and r.ma20 > 0 and r.price is not None and r.price > r.ma20]
    ma_known = [r for r in rows if r.ma20 and r.ma20 > 0 and r.price is not None]
    up = sum(1 for x in change_1d if x > 0)
    down = sum(1 for x in change_1d if x < 0)
    quality, flags = _quality(rows, expected)
    if stale:
        quality, flags = "stale", ["stale"] + flags
    ew5 = _mean(change_5d)
    ew20 = _mean(change_20d)
    return {
        "ew_return_1": _mean(change_1d),
        "ew_return_5": ew5,
        "ew_return_20": ew20,
        "ew_return_60": _mean(change_60d),
        "median_return_1": _median(change_1d),
        "median_return_5": _median(change_5d),
        "cap_weight_return_5": _cap_weight_return(rows, "change_5d_pct"),
        "breadth_up": (up / len(change_1d)) if change_1d else None,
        "pct_above_ma20": (len(above_ma) / len(ma_known)) if ma_known else None,
        "adv_decl": {"up": up, "down": down},
        "volume_ratio": _turnover_ratio(rows),
        "amplitude": _median(_vals(rows, "amplitude_1d_pct")),
        "dispersion": _pstdev(change_5d),
        "top3_contribution": _top3_contribution(rows),
        "rel_5d": (ew5 - spy_5d) if ew5 is not None and spy_5d is not None else None,
        "rel_20d": (ew20 - spy_20d) if ew20 is not None and spy_20d is not None else None,
        "rel_to_parent": None,
        "corr_parent_60d": None,
        "n_members": expected if expected is not None else len(rows),
        "n_reported": len(rows),
        "n_tradable": len(tradable),
        "median_addv": _median([r.turnover_usd for r in tradable
                                if r.turnover_usd is not None]),
        "data_quality": quality,
        "data_quality_flags": flags,
    }


def selectable_plate(metrics: dict, *, min_tradable: int, monitor_only: bool) -> bool:
    """§8.9 tracked != selectable. `no_60d_history` and `spread_unverified` are
    visible flags, not blockers: corr_parent_60d needs 60 sessions to exist and
    spread is checked by the live eligibility gate, not by the daily screen."""
    blocking = {"thin", "stale", "partial_breadth", "missing_cap"}
    return (not monitor_only
            and metrics.get("n_tradable", 0) >= min_tradable
            and metrics.get("data_quality") not in blocking)


def theme_selectability(metrics: dict, *, long_min_rel: float = 0.0,
                        long_min_rel_20: float = -1.0, long_min_breadth: float = 0.55,
                        hedge_max_rel: float = -2.0, hedge_max_breadth: float = 0.40
                        ) -> str:
    """The board's own verdict for a theme: long | hedge | watch (§10.1)."""
    quality = metrics.get("data_quality")
    if quality in ("stale", "thin"):
        return "watch"
    rel5, rel20 = metrics.get("rel_5d"), metrics.get("rel_20d")
    breadth = metrics.get("breadth_up")
    if rel5 is not None and breadth is not None:
        if rel5 < hedge_max_rel and breadth < hedge_max_breadth:
            return "hedge"
        if (rel5 > long_min_rel
                and ((rel20 is not None and rel20 > long_min_rel_20)
                     or breadth > long_min_breadth)):
            return "long"
    return "watch"
