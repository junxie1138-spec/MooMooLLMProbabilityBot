"""Plate registry: weekly membership sweep reconciled with a canonical taxonomy.

`quote_plate_stock` returns membership only, so the registry supplies the
plate -> members and ticker -> sector joins; the daily market-wide screen
supplies every metric. A partial sweep keeps the prior registry untouched
(PRD §13): a half-known market silently understates breadth.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..broker.types import PlateInfo
from ..clock import to_utc_iso
from ..config import ConfigError, _load_yaml, config_hash

REPO_ROOT = Path(__file__).resolve().parents[3]

SECTOR_ORDER = (
    "Technology", "Communication Services", "Consumer Discretionary",
    "Consumer Staples", "Health Care", "Financials", "Real Estate",
    "Industrials", "Materials", "Energy", "Utilities",
)


@dataclass(frozen=True)
class PlateSpec:
    name: str
    sector: str
    monitor_only: bool = False


def _resolve(config, key: str, default: str) -> Path:
    raw = str(config.get(key, default))
    path = Path(raw)
    return path if path.is_absolute() else REPO_ROOT / path


def normalize_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", str(name)).replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def load_taxonomy(config) -> list[PlateSpec]:
    path = _resolve(config, "sensorboard.industries_file",
                    "config/sensorboard/industries.yaml")
    try:
        values = _load_yaml(path)
    except OSError as exc:
        raise ConfigError(f"industries file unreadable: {path}") from exc
    rows = values.get("plates")
    if not isinstance(rows, list) or not rows:
        raise ConfigError(f"plates must be a non-empty list: {path}")
    out: list[PlateSpec] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("name") or not row.get("sector"):
            raise ConfigError(f"plate needs name and sector: {row!r}")
        out.append(PlateSpec(str(row["name"]), str(row["sector"]),
                             bool(row.get("monitor_only", False))))
    return out


def load_themes(config) -> dict[str, tuple[str, ...]]:
    path = _resolve(config, "sensorboard.themes_file", "config/sensorboard/themes.yaml")
    try:
        values = _load_yaml(path)
    except OSError as exc:
        raise ConfigError(f"themes file unreadable: {path}") from exc
    rows = values.get("themes")
    if not isinstance(rows, dict):
        raise ConfigError(f"themes must be a mapping: {path}")
    return {str(name): tuple(str(t).upper() for t in members or [])
            for name, members in rows.items()}


def load_share_classes(config) -> dict[str, str]:
    """Ticker -> share-class family id for duplicate-class rejection. Groups
    are seeded in the themes file as `share_classes: [[GOOG, GOOGL], ...]`;
    the validator also falls back to a class-suffix pattern for unseeded names."""
    path = _resolve(config, "sensorboard.themes_file", "config/sensorboard/themes.yaml")
    try:
        values = _load_yaml(path)
    except OSError as exc:
        raise ConfigError(f"themes file unreadable: {path}") from exc
    rows = values.get("share_classes") or []
    if not isinstance(rows, list):
        raise ConfigError(f"share_classes must be a list of lists: {path}")
    out: dict[str, str] = {}
    for group in rows:
        members = sorted({str(t).upper() for t in group or ()})
        if len(members) < 2:
            raise ConfigError(f"share class group needs 2+ tickers: {group!r}")
        family = "class:" + "/".join(members)
        for ticker in members:
            if ticker in out:
                raise ConfigError(f"ticker {ticker} appears in two share classes")
            out[ticker] = family
    return out


def load_etfs(config) -> dict[str, dict[str, Any]]:
    path = _resolve(config, "sensorboard.etfs_file", "config/sensorboard/etfs.yaml")
    try:
        values = _load_yaml(path)
    except OSError as exc:
        raise ConfigError(f"etf whitelist unreadable: {path}") from exc
    rows = values.get("etfs")
    if not isinstance(rows, dict):
        raise ConfigError(f"etfs must be a mapping: {path}")
    out: dict[str, dict[str, Any]] = {}
    for ticker, node in rows.items():
        if not isinstance(node, dict) or node.get("class") not in (
                "broad", "leveraged", "sector", "inverse"):
            raise ConfigError(f"etf {ticker!r} needs class broad|leveraged|sector|inverse")
        out[str(ticker).upper()] = dict(node)
    return out


def build_registry(*, live: list[PlateInfo], members: dict[str, list[str]],
                   taxonomy: list[PlateSpec], prior: dict[str, Any] | None,
                   now: datetime) -> dict[str, Any]:
    """One registry record. Live plates outside the taxonomy are retained with
    sector `Other` so they still count in breadth; canonical plates missing
    from the live sweep stay with zero members and a quality flag."""
    specs = {normalize_name(spec.name): spec for spec in taxonomy}
    plates: list[dict[str, Any]] = []
    matched: set[str] = set()
    for info in live:
        key = normalize_name(info.name)
        spec = specs.get(key)
        if spec is not None:
            matched.add(key)
        tickers = sorted(dict.fromkeys(members.get(info.code, [])))
        plates.append({
            "code": info.code, "plate_id": info.plate_id, "name": info.name,
            "sector": spec.sector if spec else "Other",
            "monitor_only": spec.monitor_only if spec else False,
            "members": tickers, "n_members": len(tickers),
        })
    live_names = {normalize_name(p["name"]) for p in plates}
    missing_live: list[str] = []
    for spec in taxonomy:
        if normalize_name(spec.name) in live_names:
            continue
        missing_live.append(spec.name)
        plates.append({
            "code": "", "plate_id": "", "name": spec.name, "sector": spec.sector,
            "monitor_only": spec.monitor_only, "members": [], "n_members": 0,
        })
    ticker_sector: dict[str, str] = {}
    for plate in plates:
        if plate["sector"] == "Other":
            continue
        for ticker in plate["members"]:
            ticker_sector.setdefault(ticker, plate["sector"])
    previous = set((prior or {}).get("plate_names") or [])
    names = [p["name"] for p in plates]
    payload = {
        "as_of": to_utc_iso(now),
        "source": "quote_plate_list",
        "plates": plates,
        "ticker_sector": ticker_sector,
        "plate_names": names,
        "added": sorted(set(names) - previous),
        "removed": sorted(previous - set(names)),
        "missing_live": missing_live,
        "data_quality": (["missing_live"] if missing_live else []) + (
            ["unmatched_taxonomy"] if not matched else []),
    }
    payload["registry_hash"] = config_hash(_hash_payload(payload))
    return payload


def _hash_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "plates": [{k: p.get(k) for k in ("code", "name", "sector", "monitor_only",
                                          "members")} for p in payload.get("plates", [])],
        "missing_live": payload.get("missing_live", []),
    }


def latest_registry(store) -> dict[str, Any] | None:
    rec = store.latest("plate_registry", "US")
    return dict(rec.payload) if rec is not None else None


def latest_board(store, *, mode: str | None = None) -> dict[str, Any] | None:
    """Newest sensor snapshot, optionally the newest of one mode. Snapshots are
    never superseded, so query order (recorded_at desc) is the freshness order."""
    for rec in store.query(type="sensor_snapshot", limit=200):
        if mode is None or rec.payload.get("mode") == mode:
            return dict(rec.payload)
    return None
