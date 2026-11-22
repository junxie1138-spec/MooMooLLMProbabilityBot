"""Sensor snapshot builder: full pass, proxy carry-forward, board hash.

The full pass joins the market-wide screen to the weekly plate registry. Proxy
and narrow runs never compute industry metrics: they carry the last full table
with its age and overlay 11 sector ETF quotes, so a proxy can confirm or demote
a theme but cannot promote one on stale detail (§8.2).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..broker.types import IndexSnapshot, MarketScreen, ScreenRow
from ..clock import to_utc_iso
from ..config import ConfigSnapshot, config_hash
from .metrics import group_metrics, selectable_plate
from .regime import compute_regime

SECTORS = (
    "Technology", "Communication Services", "Consumer Discretionary",
    "Consumer Staples", "Health Care", "Financials", "Real Estate",
    "Industrials", "Materials", "Energy", "Utilities",
)


@dataclass(frozen=True)
class SensorBoard:
    payload: dict[str, Any]
    pool: dict[str, dict] | None = None


def _floors(config: ConfigSnapshot) -> dict:
    return {
        "min_price": float(config.get("sensorboard.screen.min_price", 1.0)),
        "min_market_cap": float(config.get("sensorboard.screen.min_market_cap_usd",
                                           10_000_000)),
        "min_addv_usd": float(config.get(
            "sensorboard.selectability.min_addv_usd",
            config.get("leaderboard.eligibility.min_addv_usd", 20_000_000))),
    }


def _macro_block(snapshots: list[IndexSnapshot], groups: dict) -> dict[str, dict]:
    by_ticker = {s.ticker.upper(): s for s in snapshots}
    out: dict[str, dict] = {}
    for group, tickers in groups.items():
        for ticker in tickers:
            ticker = str(ticker).lstrip(".").upper()
            snap = by_ticker.get(ticker)
            out[ticker] = {
                "group": group,
                "last": round(snap.last_price, 6) if snap else None,
                "ret_1d": (round(snap.change_pct, 4)
                           if snap and snap.change_pct is not None else None),
                "ret_5d": (round(snap.change_5d_pct, 4)
                           if snap and snap.change_5d_pct is not None else None),
                "ret_20d": (round(snap.change_20d_pct, 4)
                            if snap and snap.change_20d_pct is not None else None),
                "ret_60d": (round(snap.change_60d_pct, 4)
                            if snap and snap.change_60d_pct is not None else None),
                "ma20_dist": (round(snap.ma_pct[20], 4)
                              if snap and 20 in snap.ma_pct else None),
                "breadth": ({"up": snap.raise_count, "down": snap.fall_count}
                            if snap and (snap.raise_count or snap.fall_count) else None),
            }
    return out


def _ratios(macros: dict, pairs: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for pair in pairs:
        try:
            left, right = [part.strip().upper() for part in str(pair).split("/", 1)]
        except ValueError:
            continue
        a, b = macros.get(left), macros.get(right)
        if not a or not b or not a.get("last") or not b.get("last"):
            continue
        entry: dict[str, Any] = {"value": round(a["last"] / b["last"], 6),
                                 "change_5d_pct": None}
        if a.get("ret_5d") is not None and b.get("ret_5d") is not None:
            entry["change_5d_pct"] = round(
                ((1 + a["ret_5d"] / 100) / (1 + b["ret_5d"] / 100) - 1) * 100, 4)
        out[str(pair)] = entry
    return out


def _stable(payload: dict) -> dict:
    return {
        "mode": payload.get("mode"),
        "registry_hash": payload.get("registry_hash"),
        "macros": payload.get("macros"),
        "ratios": payload.get("ratios"),
        "sectors": payload.get("sectors"),
        "industries": payload.get("industries"),
        "themes": payload.get("themes"),
        "regime": {k: payload.get("regime", {}).get(k)
                   for k in ("label", "confidence", "states", "z", "raw")},
        "data_quality": payload.get("data_quality"),
    }


def board_hash(payload: dict) -> str:
    return config_hash(_stable(payload))


def build_full(*, now: datetime, screen: MarketScreen, registry: dict,
               themes_cfg: dict[str, tuple[str, ...]],
               etfs_cfg: dict[str, dict], snapshots: list[IndexSnapshot],
               prior: dict | None, config: ConfigSnapshot,
               theme_strength: dict[str, float] | None = None,
               stories_digest: dict | None = None) -> SensorBoard:
    floors = _floors(config)
    rows = {row.ticker: row for row in screen.rows}
    ticker_sector = registry.get("ticker_sector") or {}
    spy = next((s for s in snapshots if s.ticker.upper() == "SPY"), None)
    spy5 = spy.change_5d_pct if spy and spy.change_5d_pct is not None else None
    spy20 = spy.change_20d_pct if spy and spy.change_20d_pct is not None else None

    industries: dict[str, dict] = {}
    plate_of: dict[str, dict] = {}
    for plate in registry.get("plates") or []:
        members = plate.get("members") or []
        group = [rows[t] for t in members if t in rows]
        metrics = group_metrics(group, spy_5d=spy5, spy_20d=spy20,
                                expected=len(members), floors=floors)
        entry = {"name": plate["name"], "sector": plate["sector"],
                 "code": plate.get("code", ""), "monitor_only": plate.get("monitor_only",
                                                                         False),
                 **metrics}
        entry["selectable"] = selectable_plate(
            metrics, min_tradable=int(config.get(
                "sensorboard.selectability.min_tradable_members", 3)),
            monitor_only=bool(plate.get("monitor_only", False)))
        industries[plate["name"]] = entry
        for ticker in members:
            current = plate_of.get(ticker)
            if current is None or (entry["selectable"] and not current["selectable"]):
                plate_of[ticker] = {"plate": plate["name"], "sector": plate["sector"],
                                    "selectable": entry["selectable"]}

    by_sector: dict[str, list[ScreenRow]] = {sector: [] for sector in SECTORS}
    for ticker, sector in ticker_sector.items():
        row = rows.get(ticker)
        if row is not None and sector in by_sector:
            by_sector[sector].append(row)
    sectors: dict[str, dict] = {}
    for sector, group in by_sector.items():
        metrics = group_metrics(group, spy_5d=spy5, spy_20d=spy20, floors=floors)
        plate_returns = [v["ew_return_5"] for name, v in industries.items()
                         if v["sector"] == sector and v["ew_return_5"] is not None]
        sectors[sector] = {
            "name": sector,
            "n_plates": sum(1 for v in industries.values() if v["sector"] == sector),
            "median_plate_return_5": (sorted(plate_returns)[len(plate_returns) // 2]
                                      if plate_returns else None),
            **metrics,
        }
    for name, entry in industries.items():
        parent = sectors.get(entry["sector"], {})
        if entry.get("ew_return_5") is not None and parent.get("ew_return_5") is not None:
            entry["rel_to_parent"] = entry["ew_return_5"] - parent["ew_return_5"]

    themes: dict[str, dict] = {}
    for name, members in themes_cfg.items():
        group = [rows[t] for t in members if t in rows]
        metrics = group_metrics(group, spy_5d=spy5, spy_20d=spy20,
                                expected=len(members), floors=floors)
        tradable = sorted((r for r in group if (r.turnover_usd or 0) > 0),
                          key=lambda r: r.turnover_usd or 0, reverse=True)[:12]
        themes[name] = {
            "members": list(members),
            "tradable_members": [r.ticker for r in tradable],
            "no_liquid_etf": not any(
                node.get("theme") == name and node.get("class") == "sector"
                for node in etfs_cfg.values()),
            "news_strength": (theme_strength or {}).get(name),
            **metrics,
        }

    macro_groups = config.get("sensorboard.macros", {}) or {}
    macros = _macro_block(snapshots, macro_groups)
    # §8.7 breadth = share of the screened pool above its 20d MA, centered;
    # averaging sector percentages weights a 3-name sector like a 300-name one
    ma_known = [r for r in screen.rows
                if r.price is not None and r.ma20 and r.ma20 > 0]
    breadth = (sum(1 for r in ma_known if r.price > r.ma20) / len(ma_known) - 0.5
               if ma_known else None)
    regime = compute_regime(
        macros=macros, sectors=sectors, breadth=breadth, prior=prior,
        enter_z=float(config.get("sensorboard.regime.enter_z", 1.0)),
        exit_z=float(config.get("sensorboard.regime.exit_z", 0.5)))

    pool: dict[str, dict] = {}
    for ticker, row in rows.items():
        info = plate_of.get(ticker)
        if info is None:
            continue
        pool[ticker] = {
            "sector": info["sector"], "plate": info["plate"],
            "selectable": info["selectable"],
            "price": row.price, "market_cap": row.market_cap,
            "turnover_usd": row.turnover_usd, "range_pct": row.range_pct,
            "change_1d_pct": row.change_1d_pct,
            "change_5d_pct": row.change_5d_pct,
            "change_20d_pct": row.change_20d_pct,
            "change_60d_pct": row.change_60d_pct,
            "ma20": row.ma20,
            "rel_5d": (row.change_5d_pct - spy5
                       if row.change_5d_pct is not None and spy5 is not None else None),
        }

    missing_macro = [t for t, v in macros.items() if v["last"] is None]
    data_quality: list[str] = []
    if not screen.complete:
        data_quality.append("truncated_screen")
    if missing_macro:
        data_quality.append("macro_partial")
    if not any(v["selectable"] for v in industries.values()):
        data_quality.append("industries_thin")
    payload = {
        "as_of": to_utc_iso(now),
        "mode": "full",
        "registry_hash": registry.get("registry_hash"),
        "coverage": {
            "macros": sum(1 for v in macros.values() if v["last"] is not None),
            "macros_configured": len(macros),
            "sectors": len(sectors),
            "industries": len(industries),
            "themes": len(themes),
            "names": 0,
            "breadth_coverage": "full",
            "industries_stale_minutes": 0,
            "screen_rows": len(rows),
            "screen_pages": screen.pages,
            "screen_complete": screen.complete,
        },
        "macros": macros,
        "ratios": _ratios(macros, list(config.get("sensorboard.metrics.ratios", []) or [])),
        "sectors": sectors,
        "industries": industries,
        "themes": themes,
        "regime": regime,
        "degraded": ([f"missing_macro:{t}" for t in missing_macro]
                     + ([] if screen.complete else ["screen_truncated"])),
        "data_quality": data_quality,
        "story_digest": stories_digest or {},
    }
    payload["board_hash"] = board_hash(payload)
    return SensorBoard(payload=payload, pool=pool)


def build_proxy(*, now: datetime, mode: str, prior: dict,
                snapshots: list[IndexSnapshot], config: ConfigSnapshot,
                etfs_cfg: dict[str, dict],
                theme_strength: dict[str, float] | None = None,
                stories_digest: dict | None = None) -> SensorBoard:
    """Macro + 11 sector ETF quotes; industry detail carried from `prior`."""
    macro_groups = config.get("sensorboard.macros", {}) or {}
    macros = _macro_block(snapshots, macro_groups)
    by_ticker = {s.ticker.upper(): s for s in snapshots}
    sectors = copy.deepcopy(prior.get("sectors") or {})
    proxy_etf: dict[str, str] = {}
    for ticker, node in etfs_cfg.items():
        sector = node.get("primary_sector")
        if node.get("class") == "sector" and sector and sector not in proxy_etf:
            proxy_etf[sector] = ticker
    for sector, entry in sectors.items():
        snap = by_ticker.get(proxy_etf.get(sector, ""))
        entry["proxy_etf"] = proxy_etf.get(sector)
        entry["proxy_ret_1d"] = (round(snap.change_pct, 4)
                                 if snap and snap.change_pct is not None else None)
        entry["proxy_ma20_dist"] = (round(snap.ma_pct[20], 4)
                                    if snap and 20 in snap.ma_pct else None)
    industries = copy.deepcopy(prior.get("industries") or {})
    themes = copy.deepcopy(prior.get("themes") or {})
    for name, strength in (theme_strength or {}).items():
        if name in themes:
            themes[name]["news_strength"] = strength
    age_minutes = 0.0
    try:
        age_minutes = max(0.0, (now - datetime.fromisoformat(prior["as_of"])).total_seconds()
                          / 60.0)
    except (KeyError, TypeError, ValueError):
        pass
    breadth_values = [v["pct_above_ma20"] for v in sectors.values()
                      if v.get("pct_above_ma20") is not None]
    breadth = (sum(breadth_values) / len(breadth_values) - 0.5
               if breadth_values else None)
    regime = compute_regime(
        macros=macros, sectors=sectors, breadth=breadth, prior=prior,
        enter_z=float(config.get("sensorboard.regime.enter_z", 1.0)),
        exit_z=float(config.get("sensorboard.regime.exit_z", 0.5)))
    payload = {
        "as_of": to_utc_iso(now),
        "mode": mode,
        "registry_hash": prior.get("registry_hash"),
        "coverage": {
            "macros": sum(1 for v in macros.values() if v["last"] is not None),
            "macros_configured": len(macros),
            "sectors": len(sectors),
            "industries": len(industries),
            "themes": len(themes),
            "names": 0,
            "breadth_coverage": "partial",
            "industries_stale_minutes": round(age_minutes, 1),
            "full_board_as_of": prior.get("as_of"),
            "screen_rows": 0,
            "screen_pages": 0,
            "screen_complete": False,
        },
        "macros": macros,
        "ratios": _ratios(macros, list(config.get("sensorboard.metrics.ratios", []) or [])),
        "sectors": sectors,
        "industries": industries,
        "themes": themes,
        "regime": regime,
        "degraded": (["proxy_carry_forward"]
                     + [f"missing_macro:{t}" for t, v in macros.items()
                        if v["last"] is None]),
        "data_quality": ["proxy_carry_forward"],
        "story_digest": stories_digest or {},
    }
    payload["board_hash"] = board_hash(payload)
    return SensorBoard(payload=payload, pool=None)
