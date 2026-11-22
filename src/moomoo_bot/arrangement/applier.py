"""§11.8 applier: one deterministic writer for `baskets.yaml`.

Only this module writes membership. It validates the document, keeps the file
header and other baskets, writes a temp file and atomically replaces the old
one — a failed write leaves the prior roster untouched. It never runs during
the session; the caller decides cadence.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

import yaml

from ..baskets import BasketSnapshot
from ..config import ConfigError

BASKET_ORDER = ("broad_etf", "low_vol", "high_vol", "leveraged", "sector_etf")
ETF_TOTAL = 20
STOCK_TOTAL = 60


def _check_shape(universe: Mapping[str, Any]) -> None:
    if set(universe) != set(BASKET_ORDER):
        raise ConfigError(f"universe must contain exactly {BASKET_ORDER}")
    members = [t for tickers in universe.values() for t in tickers]
    if len(members) != len(set(members)):
        raise ConfigError("a ticker appears in more than one basket")
    etf_total = sum(len(universe[name]) for name in ("broad_etf", "leveraged", "sector_etf"))
    stock_total = len(universe["low_vol"]) + len(universe["high_vol"])
    if etf_total != ETF_TOTAL or stock_total != STOCK_TOTAL:
        raise ConfigError(f"universe shape is {etf_total} ETFs / {stock_total} stocks, "
                          f"expected {ETF_TOTAL}/{STOCK_TOTAL}")


def build_document(values: Mapping[str, Any], universe: Mapping[str, Any],
                   labels: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    _check_shape(universe)
    existing = values.get("baskets") or {}
    baskets: dict[str, Any] = {}
    for name in BASKET_ORDER:
        spec = dict(existing.get(name) or {})
        spec["tickers"] = list(universe[name])
        baskets[name] = spec
    for name, spec in existing.items():
        if name not in baskets:
            baskets[name] = spec
    out = dict(values)
    out["baskets"] = baskets
    merged = {ticker: dict(node) for ticker, node in (values.get("labels") or {}).items()}
    for ticker, node in labels.items():
        merged[ticker] = dict(node)
    out["labels"] = merged
    return out


def apply_universe(path: str | Path, values: Mapping[str, Any],
                   universe: Mapping[str, Any],
                   labels: Mapping[str, Mapping[str, Any]]) -> bool:
    """Returns False when nothing changed. Caller reloads the BasketManager."""
    path = Path(path)
    new_values = build_document(values, universe, labels)
    if new_values == values:
        return False
    BasketSnapshot(new_values)  # schema validation before anything touches disk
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
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return True
