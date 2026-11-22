"""Sensor refresh orchestration: registry sweep, screen pass, snapshot record.

Every broker failure is isolated. A refresh either produces and stores one
`board_hash`-stamped snapshot or returns None and leaves the prior snapshot as
the last valid board; nothing here raises into the trading tick.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime

from ..baskets import BasketManager
from ..broker.session import BrokerSession
from ..broker.types import IndexSnapshot, MarketScreen
from ..clock import now_utc
from ..config import ConfigSnapshot
from ..store.store import EvidenceStore
from .board import SensorBoard, build_full, build_proxy
from .registry import (build_registry, latest_board, latest_registry,
                       load_etfs, load_taxonomy, load_themes)

log = logging.getLogger(__name__)

PRODUCER = "sensorboard"


class SensorBoardService:
    def __init__(self, session: BrokerSession, store: EvidenceStore,
                 config: ConfigSnapshot, baskets: BasketManager, *,
                 stories=None, now: Callable[[], datetime] = now_utc):
        self._session = session
        self._store = store
        self._config = config
        self._baskets = baskets
        self._stories = stories
        self._now = now

    def _cfg(self, key: str, default):
        return self._config.get(f"sensorboard.{key}", default)

    # -- public -------------------------------------------------------------------

    def refresh(self, mode: str = "full", *, now: datetime | None = None,
                with_registry: bool = False) -> SensorBoard | None:
        now = now or self._now()
        registry = latest_registry(self._store)
        if mode == "full" and (with_registry or registry is None
                               or self._registry_stale(registry, now)):
            registry = self._sweep_registry(now) or registry
        if registry is None:
            log.warning("sensorboard: no plate registry — refresh skipped")
            return None
        try:
            snapshots = self._snapshots()
            if not any(s.ticker.upper() == "SPY" for s in snapshots):
                log.warning("sensorboard: SPY snapshot missing — refresh skipped")
                return None
            themes = self._themes()
            etfs = load_etfs(self._config)
            stories_digest = self._stories_digest(now)
            strength = stories_digest.get("theme_strength") or {}
            if mode == "full":
                screen = self._screen()
                if screen is None:
                    return None
                board = build_full(
                    now=now, screen=screen, registry=registry, themes_cfg=themes,
                    etfs_cfg=etfs, snapshots=snapshots,
                    prior=latest_board(self._store), config=self._config,
                    theme_strength=strength, stories_digest=stories_digest)
            else:
                prior = latest_board(self._store, mode="full")
                if prior is None:
                    log.warning("sensorboard: %s run without a full board", mode)
                    return None
                board = build_proxy(
                    now=now, mode=mode, prior=prior, snapshots=snapshots,
                    config=self._config, etfs_cfg=etfs,
                    theme_strength=strength, stories_digest=stories_digest)
            self._append("sensor_snapshot", board.payload, now)
            log.info("sensorboard %s board=%s rows=%s pages=%s",
                     mode, board.payload.get("board_hash", "")[:12],
                     board.payload["coverage"].get("screen_rows"),
                     board.payload["coverage"].get("screen_pages"))
            return board
        except Exception as exc:  # a sensor failure never reaches the trading tick
            log.warning("sensorboard %s refresh failed: %s", mode, exc)
            return None

    # -- registry -----------------------------------------------------------------

    def _registry_stale(self, registry: dict, now: datetime) -> bool:
        max_days = float(self._cfg("registry.max_age_days", 7))
        try:
            as_of = datetime.fromisoformat(str(registry.get("as_of")))
        except (TypeError, ValueError):
            return True
        return (now - as_of).total_seconds() > max_days * 86400

    def _sweep_registry(self, now: datetime) -> dict | None:
        prior_rec = self._store.latest("plate_registry", "US")
        prior = dict(prior_rec.payload) if prior_rec is not None else None
        try:
            live = self._session.list_industry_plates()
            if len(live) < int(self._cfg("registry.min_plates", 100)):
                log.warning("sensorboard: registry sweep returned %d plates — "
                            "keeping the prior registry", len(live))
                return None
            members: dict[str, list[str]] = {}
            for plate in live:
                members[plate.code] = self._session.get_plate_members(plate.code)
            empty = sum(1 for tickers in members.values() if not tickers)
            if empty * 2 > len(live):
                # a sweep that knows plate names but no memberships would erase
                # all breadth; that is a failed sweep, not a market fact
                log.warning("sensorboard: registry sweep returned empty membership "
                            "for %d/%d plates — keeping the prior registry",
                            empty, len(live))
                return None
            payload = build_registry(
                live=live, members=members, taxonomy=load_taxonomy(self._config),
                prior=prior, now=now)
            if payload["missing_live"] and prior is not None:
                log.warning("sensorboard: registry sweep incomplete (%d canonical "
                            "plates missing) — keeping the prior registry",
                            len(payload["missing_live"]))
                return None
            self._append("plate_registry", payload, now, subject="US",
                         supersedes=prior_rec.id if prior_rec is not None else None)
            log.info("sensorboard registry %d plates (%d live, %d added, %d removed)",
                     len(payload["plates"]), len(live), len(payload["added"]),
                     len(payload["removed"]))
            return payload
        except Exception as exc:
            log.warning("sensorboard registry sweep failed: %s — keeping prior", exc)
            return None

    # -- inputs -------------------------------------------------------------------

    def _snapshots(self) -> list[IndexSnapshot]:
        groups = self._config.get("sensorboard.macros", {}) or {}
        index_symbols = [str(t).lstrip(".").upper()
                         for g, names in groups.items() if g == "vol"
                         for t in names]
        etf_symbols = [str(t).lstrip(".").upper()
                       for g, names in groups.items() if g != "vol" for t in names]
        out: list[IndexSnapshot] = []
        try:
            out.extend(self._session.market_snapshot_batch(etf_symbols))
        except Exception as exc:
            log.warning("sensorboard ETF snapshot failed: %s", exc)
        try:
            out.extend(self._session.get_index_snapshots(index_symbols))
        except Exception as exc:
            log.warning("sensorboard index snapshot failed: %s", exc)
        return out

    def _screen(self) -> MarketScreen | None:
        try:
            screen = self._session.screen_market_factors(
                min_price=float(self._cfg("screen.min_price", 1.0)),
                min_market_cap=float(self._cfg("screen.min_market_cap_usd", 10_000_000)),
                limit=int(self._cfg("screen.page_limit", 300)),
                max_pages=int(self._cfg("screen.max_pages", 25)))
        except Exception as exc:
            log.warning("sensorboard screen pass failed: %s", exc)
            return None
        min_rows = int(self._cfg("screen.min_rows", 2500))
        if len(screen.rows) < min_rows:
            log.warning("sensorboard screen thin (%d < %d rows) — keeping prior board",
                        len(screen.rows), min_rows)
            return None
        return screen

    def _themes(self) -> dict[str, tuple[str, ...]]:
        themes = load_themes(self._config)
        snapshot = self._baskets.current()
        for ticker in snapshot.tickers():
            label = snapshot.theme(ticker)
            if label and label not in themes:
                members = [t for t in snapshot.tickers() if snapshot.theme(t) == label]
                themes[str(label)] = tuple(members)
        return themes

    def _stories_digest(self, now: datetime) -> dict:
        if self._stories is None:
            return {}
        try:
            return self._stories.digest(now=now)
        except Exception as exc:
            log.warning("story digest failed: %s", exc)
            return {"stories": [], "theme_strength": {},
                    "degraded": [f"stories_failed:{exc}"]}

    # -- store --------------------------------------------------------------------

    def _append(self, type: str, payload: dict, now: datetime, *,
                subject: str | None = "board", supersedes: str | None = None) -> str:
        attempts = max(1, int(self._config.get(
            "arrangement.store_lock_alert_attempts", 3)))
        for attempt in range(attempts):
            try:
                return self._store.append(
                    type, payload, producer=PRODUCER, effective_at=now,
                    subject=subject, supersedes=supersedes)
            except sqlite3.OperationalError as exc:
                if attempt == attempts - 1:
                    log.error("store locked %d times writing %s: %s", attempts, type, exc)
                    raise
                time.sleep(0.5 * (2 ** attempt))
        raise AssertionError("unreachable")
