"""Automatic universe discovery: one whole-market screen → the active pool.

The screener applies the competition floors itself (US market, price floor,
market-cap floor, 5-day dollar volume). This module then picks the most liquid
names for the pool that is polled intraday, splits them into low/high-vol
baskets, and rewrites only those two basket lists. Broad ETFs and leveraged
funds stay hand-maintained.

Fail closed at every step: too few usable rows, a write failure, or a reload
failure keeps the last good classification. A held name is never dropped from
the pool, so a position always keeps its bars, spread and exit path.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from .broker.types import ScreenRow

REWRITABLE = ("low_vol", "high_vol")


@dataclass(frozen=True)
class DiscoveryResult:
    screened: int
    low_vol: tuple[str, ...]
    high_vol: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def active(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.low_vol) | set(self.high_vol)))

    def summary(self, day: str) -> str:
        def names(seq: tuple[str, ...]) -> str:
            return ", ".join(seq) if seq else "none"

        return (f"Daily stock scan for {day}: screened {self.screened}, "
                f"picked {len(self.active)} ({len(self.low_vol)} calm / "
                f"{len(self.high_vol)} volatile) — added: {names(self.added)}; "
                f"removed: {names(self.removed)}")


def select(rows: Iterable[ScreenRow], *, active_names: int, high_vol_share: float,
           min_candidates: int, fixed: Iterable[str] = (), held: Iterable[str] = (),
           current: Mapping[str, str] | None = None) -> DiscoveryResult | None:
    """Rank usable rows by 5-day dollar volume and take the active pool.

    The vol split is RELATIVE: the top `high_vol_share` of the pool by
    20-session high-low range goes to high_vol, the rest to low_vol — a fixed
    percent cut does not transfer across calm and volatile regimes.

    `fixed` names belong to baskets discovery does not rewrite. `held` names are
    retained even when they fall out of the liquid cut. A held name with no
    screener range keeps the basket it is already in. Fewer than `min_candidates`
    usable rows returns None so the caller keeps the last good universe.
    """
    fixed = set(fixed)
    held = set(held)
    current = dict(current or {})
    ranked: dict[str, ScreenRow] = {}
    for row in sorted(rows, key=lambda r: (-(r.turnover_usd or 0.0), r.ticker)):
        if row.ticker in fixed or row.turnover_usd is None:
            continue
        ranked.setdefault(row.ticker, row)
    if len(ranked) < max(1, int(min_candidates)):
        return None

    picked = list(ranked)[:max(1, int(active_names))]
    ranges = sorted(((ranked[t].range_pct, t) for t in picked
                     if ranked[t].range_pct is not None), reverse=True)
    share = max(0.0, min(1.0, float(high_vol_share)))
    cut = int(len(ranges) * share + 0.5)
    boundary = ranges[cut - 1][0] if cut > 0 else None

    def basket_for(rng: float | None) -> str:
        return ("high_vol" if boundary is not None and rng is not None and rng >= boundary
                else "low_vol")

    classified: dict[str, str] = {}
    for ticker in picked:
        classified[ticker] = basket_for(ranked[ticker].range_pct)
    for ticker in sorted(held):
        if ticker in fixed or ticker in classified:
            continue
        rng = ranked[ticker].range_pct if ticker in ranked else None
        if rng is not None:
            classified[ticker] = basket_for(rng)
        else:
            classified[ticker] = ("high_vol" if current.get(ticker) == "high_vol"
                                  else "low_vol")
    low = sorted(t for t, basket in classified.items() if basket == "low_vol")
    high = sorted(t for t, basket in classified.items() if basket == "high_vol")
    before = {t for t, basket in current.items() if basket in REWRITABLE}
    after = set(low) | set(high)
    return DiscoveryResult(
        screened=len(ranked),
        low_vol=tuple(low), high_vol=tuple(high),
        added=tuple(sorted(after - before)), removed=tuple(sorted(before - after)))


def apply(values: Mapping[str, Any], result: DiscoveryResult,
          rewrite: Iterable[str] = REWRITABLE) -> dict[str, Any]:
    """New baskets document with only the rewritable ticker lists replaced.
    Labels, ETF holdings and every other basket are carried through verbatim."""
    out = dict(values)
    baskets = {name: (dict(spec) if isinstance(spec, dict) else spec)
               for name, spec in (values.get("baskets") or {}).items()}
    for name in rewrite:
        spec = dict(baskets.get(name) or {})
        spec["tickers"] = list(result.high_vol if name == "high_vol" else result.low_vol)
        baskets[name] = spec
    out["baskets"] = baskets
    return out


def write_baskets(path: str | Path, values: Mapping[str, Any], result: DiscoveryResult,
                  rewrite: Iterable[str] = REWRITABLE) -> bool:
    """Atomic rewrite that keeps the file's leading comment block. Returns
    False when membership did not change. The caller must reload the manager."""
    path = Path(path)
    new_values = apply(values, result, rewrite)
    if new_values == values:
        return False
    try:
        old_text = path.read_text(encoding="utf-8")
    except OSError:
        old_text = ""
    header: list[str] = []
    for line in old_text.splitlines():
        if line.startswith("#") or not line.strip():
            header.append(line)
        else:
            break
    text = (("\n".join(header).rstrip() + "\n\n") if header else "") + yaml.safe_dump(
        new_values, sort_keys=False, allow_unicode=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True
