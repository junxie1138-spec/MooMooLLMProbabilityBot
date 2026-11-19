"""Leaderboard candidate selection for probability mode.

The leaderboard is a resource screen. Rank never becomes a trade decision or
position size here.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

def select_candidates(rows: Iterable[Any], config: Any, *, held_tickers: set[str] | None = None) -> list[Any]:
    """Select deterministic probability candidates from leaderboard rows.

    Rows are expected to expose ticker, basket, rank, percentile, eligible,
    blocked, and optionally persistence. Held tickers are included only when
    configured and are placed before new candidates for monitoring.
    """
    held = held_tickers or set()
    source = config.get("probability.candidates.source", "leaderboard")
    include_held = bool(config.get("probability.candidates.include_held", True))
    top_n = int(config.get("probability.candidates.top_n",
                          config.get("leaderboard.entry.top_n", 5)))
    require_persistence = bool(config.get("probability.candidates.require_persistence", False))
    required_bars = int(config.get("leaderboard.entry.consecutive_bars", 1))
    limit = int(config.get("probability.candidates.max_forecasts_per_bar", 5))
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

    return sorted(selected, key=key)[:max(0, limit)]


def select_with_coverage(rows: Iterable[Any], config: Any, *,
                         held_tickers: set[str] | None = None) -> dict[str, Any]:
    """Candidate selection plus the §4.3 screen-failure contract.

    An empty screen writes a coverage warning and allows no new entries; the
    `source: all` override stays visible in the returned record.
    """
    rows = list(rows)
    selected = select_candidates(rows, config, held_tickers=held_tickers)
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
            "scored": len(scored), "deferred": deferred}
