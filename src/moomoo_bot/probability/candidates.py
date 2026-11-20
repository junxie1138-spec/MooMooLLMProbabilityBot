"""Leaderboard candidate selection for probability mode.

The leaderboard is a resource screen. Rank never becomes a trade decision or
position size here.

`allocation_mode: legacy` keeps the held-first, basket-priority truncation.
`allocation_mode: overlay` gives every basket with candidates one forecast slot
before spending the rest on candidate score, so one full basket cannot consume
every slot.

Both modes also return the ordered candidates beyond the configured slots; the
runner backfills with them when a chosen name is skipped before a forecast
(e.g. no recent evidence), so an unforecastable name cannot waste a slot.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

from ..scoring.normalize import percentile_rank

ALLOCATION_VERSION = "overlay-v1"
ALLOCATION_WEIGHTS = {"rank": 0.40, "quality": 0.25, "liquidity": 0.15,
                      "readiness": 0.20}
UNKNOWN_SCORE = 0.5


def allocation_fingerprint(config: Any) -> dict[str, Any] | None:
    """Screen-hash input for overlay mode. Legacy selections stay out of the
    hash so existing calibration scopes keep their identity."""
    if config.get("probability.candidates.allocation_mode", "legacy") != "overlay":
        return None
    return {
        "mode": "overlay",
        "version": ALLOCATION_VERSION,
        "weights": dict(ALLOCATION_WEIGHTS),
        "unknown_score": UNKNOWN_SCORE,
        "readiness_targets": {
            "windows": int(config.get(
                "probability.calibration.min_independent_windows", 60)),
            "days": int(config.get("probability.calibration.min_effective_days", 20)),
        },
        "max_spread_bps": float(config.get(
            "leaderboard.eligibility.max_spread_bps", 25.0)),
    }


def _correlated(row: Any, chosen: list[Any]) -> bool:
    """Two names sharing a known cluster are one bet. Until P5 fills clusters
    for both rows, sector/theme is the only available proxy."""
    for other in chosen:
        cluster = getattr(row, "cluster", None)
        other_cluster = getattr(other, "cluster", None)
        if cluster and other_cluster:
            if cluster == other_cluster:
                return True
            continue
        for kind in ("sector", "theme"):
            value = getattr(row, kind, None)
            if value and value == getattr(other, kind, None):
                return True
    return False


def _overlay_score(row: Any, members: list[Any], *, top_n: int, cap_bps: float,
                   targets: tuple[int, int],
                   readiness: Mapping[str, Mapping[str, Any]]) -> float:
    rank = getattr(row, "rank", None)
    rank_score = max(0.0, 1.0 - (rank - 1) / top_n) if rank is not None else 0.0
    spread = getattr(row, "spread_bps", None)
    quality = (UNKNOWN_SCORE if spread is None
               else 1.0 - min(1.0, max(0.0, float(spread)) / cap_bps))
    addv = getattr(row, "addv_usd", None)
    liquidity = (percentile_rank(float(addv), [float(m.addv_usd) for m in members
                                               if m is not row
                                               and getattr(m, "addv_usd", None) is not None])
                 if addv is not None else UNKNOWN_SCORE)
    snapshot = readiness.get(getattr(row, "ticker", "")) or {}
    windows = max(0, int(snapshot.get("independent_windows", 0) or 0))
    days = max(0, int(snapshot.get("distinct_days", 0) or 0))
    ready = (0.5 * min(1.0, windows / targets[0])
             + 0.5 * min(1.0, days / targets[1]))
    weights = ALLOCATION_WEIGHTS
    return (weights["rank"] * rank_score + weights["quality"] * quality
            + weights["liquidity"] * liquidity + weights["readiness"] * ready)


def _overlay_order(rows: list[Any], config: Any, *,
                   readiness: Mapping[str, Mapping[str, Any]]
                   ) -> tuple[list[Any], list[Any]]:
    limit = max(0, int(config.get("probability.candidates.max_forecasts_per_bar", 5)))
    if not rows or limit == 0:
        return [], []
    top_n = max(1, int(config.get("probability.candidates.top_n",
                                  config.get("leaderboard.entry.top_n", 5))))
    cap_bps = max(1e-9, float(config.get(
        "leaderboard.eligibility.max_spread_bps", 25.0)))
    targets = (max(1, int(config.get(
                   "probability.calibration.min_independent_windows", 60))),
               max(1, int(config.get(
                   "probability.calibration.min_effective_days", 20))))
    priority = {name: i for i, name in enumerate(
        config.get("probability.candidates.basket_priority", []) or [])}
    by_basket: dict[str, list[Any]] = {}
    for row in rows:
        by_basket.setdefault(getattr(row, "basket", ""), []).append(row)
    score = {id(row): _overlay_score(row, members, top_n=top_n, cap_bps=cap_bps,
                                     targets=targets, readiness=readiness)
             for members in by_basket.values() for row in members}
    baskets = sorted(by_basket, key=lambda name: (priority.get(name, len(priority)), name))
    basket_cap = max(1, math.ceil(limit / len(baskets)))
    chosen: list[Any] = []
    chosen_ids: set[int] = set()
    counts: dict[str, int] = {}

    def best(members: list[Any]) -> list[Any]:
        return sorted(members, key=lambda r: (
            -score[id(r)], priority.get(getattr(r, "basket", ""), len(priority)),
            getattr(r, "rank", None) if getattr(r, "rank", None) is not None else 10**9,
            getattr(r, "ticker", "")))

    def take(row: Any) -> bool:
        if (len(chosen) >= limit or id(row) in chosen_ids
                or _correlated(row, chosen)):
            return False
        chosen.append(row)
        chosen_ids.add(id(row))
        counts[row.basket] = counts.get(row.basket, 0) + 1
        return True

    # One slot per basket first: a basket with candidates is never starved.
    for basket in baskets:
        for row in best(by_basket[basket]):
            if take(row):
                break
    # Remaining slots go to the best candidates under the per-basket cap.
    for row in best(rows):
        if counts.get(row.basket, 0) >= basket_cap:
            continue
        take(row)
    # Unchosen rows stay ordered for backfill: a chosen name skipped before a
    # forecast (no evidence/geometry) hands its slot to the next eligible one.
    remaining = [row for row in best(rows)
                 if id(row) not in chosen_ids and not _correlated(row, chosen)]
    return chosen, remaining


def _ordered_candidates(rows: Iterable[Any], config: Any, *,
                        held_tickers: set[str] | None = None,
                        readiness: Mapping[str, Mapping[str, Any]] | None = None
                        ) -> tuple[list[Any], list[Any]]:
    """(configured slots, ordered backfill queue) for the screen-approved rows."""
    held = held_tickers or set()
    limit = max(0, int(config.get("probability.candidates.max_forecasts_per_bar", 5)))
    source = config.get("probability.candidates.source", "leaderboard")
    include_held = bool(config.get("probability.candidates.include_held", True))
    top_n = int(config.get("probability.candidates.top_n",
                          config.get("leaderboard.entry.top_n", 5)))
    require_persistence = bool(config.get("probability.candidates.require_persistence", False))
    required_bars = int(config.get("leaderboard.entry.consecutive_bars", 1))
    priority = {name: i for i, name in enumerate(
        config.get("probability.candidates.basket_priority", []) or [])}

    valid = [row for row in rows
             if getattr(row, "eligible", False)
             and not getattr(row, "blocked", False)]
    if source == "all":
        selected = valid
    else:
        selected = [row for row in valid
                    if (getattr(row, "ticker", "") in held and include_held)
                    or (getattr(row, "rank", None) is not None
                        and getattr(row, "rank") <= top_n
                        and (not require_persistence
                             or getattr(row, "persistence", 0) >= required_bars))]
    if allocation_fingerprint(config) is not None:
        return _overlay_order(selected, config, readiness=readiness or {})

    def key(row: Any) -> tuple:
        ticker = getattr(row, "ticker", "")
        is_held = ticker in held and include_held
        return (
            0 if is_held else 1,
            priority.get(getattr(row, "basket", ""), len(priority)),
            getattr(row, "rank", 10**9) if getattr(row, "rank", None) is not None else 10**9,
            -(getattr(row, "percentile", 0.0) or 0.0),
            ticker,
        )

    ordered = sorted(selected, key=key)
    return ordered[:limit], ordered[limit:]


def select_candidates(rows: Iterable[Any], config: Any, *, held_tickers: set[str] | None = None,
                      readiness: Mapping[str, Mapping[str, Any]] | None = None) -> list[Any]:
    """Select deterministic probability candidates from leaderboard rows.

    Rows are expected to expose ticker, basket, rank, percentile, eligible,
    blocked, and optionally persistence. Held tickers are included only when
    configured; in overlay mode they compete inside their own basket.
    """
    return _ordered_candidates(rows, config, held_tickers=held_tickers,
                               readiness=readiness)[0]


def select_with_coverage(rows: Iterable[Any], config: Any, *,
                         held_tickers: set[str] | None = None,
                         readiness: Mapping[str, Mapping[str, Any]] | None = None
                         ) -> dict[str, Any]:
    """Candidate selection plus the §4.3 screen-failure contract.

    An empty screen writes a coverage warning and allows no new entries; the
    `source: all` override stays visible in the returned record. `deferred_rows`
    is the ordered backfill queue for slots freed before a forecast is made.
    """
    rows = list(rows)
    selected, deferred_rows = _ordered_candidates(rows, config,
                                                   held_tickers=held_tickers,
                                                   readiness=readiness)
    scored = [row for row in rows
              if getattr(row, "eligible", False) and not getattr(row, "blocked", False)]
    warning = None
    if not scored:
        warning = ("leaderboard screen produced no scored rows: coverage warning — "
                   "held names only for monitoring/labels, no new entries")
    selected_ids = {id(row) for row in selected}
    deferred = [getattr(row, "ticker", "") for row in scored
                if id(row) not in selected_ids]
    return {"candidates": selected, "coverage_warning": warning,
            "entries_allowed": warning is None,
            "source": config.get("probability.candidates.source", "leaderboard"),
            "scored": len(scored), "deferred": deferred,
            "deferred_rows": deferred_rows}
