"""PortfolioState — single owner of broker facts (PRD §5.1, plan S4).

Only this component holds the broker client. Consumers read immutable
snapshots; the broker stays authoritative for fills/positions — snapshots are
a cache with a freshness contract, not a ledger. This story never places
orders (submission is S11).

Quotes are appended to the evidence store as 'quote' records so feed_item
evidence retrieval (search_evidence, shingle/laya indexes) stays quote-free.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Callable

from .broker.session import BrokerSession
from .broker.types import (
    AccountInfo,
    BrokerError,
    InstrumentInfo,
    NotConnectedError,
    OrderStatus,
    Position,
    Quote,
)
from .calendar import MarketCalendar, SessionInfo
from .clock import et_date, now_utc
from .store.schemas import RiskObservation, provenance_key
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

STALENESS_PROVENANCE = provenance_key("portfolio", "data_staleness", "snapshot")


@dataclass(frozen=True)
class PortfolioSnapshot:
    as_of: datetime
    state_version: int
    account: AccountInfo
    positions: tuple[Position, ...]
    open_orders: tuple[OrderStatus, ...]
    quotes: Mapping[str, Quote]
    instruments: Mapping[str, InstrumentInfo] = MappingProxyType({})

    def is_fresh(self, now: datetime, stale_seconds: float) -> bool:
        return (now - self.as_of).total_seconds() <= stale_seconds


class PortfolioState:
    def __init__(
        self,
        session: BrokerSession,
        store: EvidenceStore,
        *,
        tickers: list[str],
        stale_seconds: float = 60.0,
        calendar: MarketCalendar | None = None,
        now: Callable[[], datetime] = now_utc,
        alert: Callable[[str], None] | None = None,
    ):
        self._session = session
        self._store = store
        self._tickers = list(tickers)
        self._stale_seconds = stale_seconds
        self._now = now
        self._alert = alert
        self._snapshot: PortfolioSnapshot | None = None
        self._version = 0
        self._disconnected = False
        self._stale_reported = False
        self._subscribed = False
        self._quote_failed: set[str] = set()
        self._market_state_cache: tuple[datetime, date, SessionInfo | None] | None = None
        self._quote_batch_failed = False
        if calendar is not None:
            calendar.set_broker_provider(self._broker_market_state)

    # -- consumer surface ------------------------------------------------------

    def snapshot(self) -> PortfolioSnapshot | None:
        return self._snapshot

    def set_tickers(self, tickers: list[str]) -> None:
        """Adopt a changed universe without a restart. The next refresh
        re-subscribes; quotes for names leaving the list stop being polled."""
        tickers = list(dict.fromkeys(tickers))
        if tickers == self._tickers:
            return
        self._tickers = tickers
        self._subscribed = False
        self._quote_failed.clear()

    @property
    def connected(self) -> bool:
        return self._session.connected and not self._disconnected

    def is_fresh(self) -> bool:
        return (self._snapshot is not None
                and self._snapshot.is_fresh(self._now(), self._stale_seconds))

    def entries_allowed(self) -> bool:
        """§5.1: a stale snapshot or a down gateway blocks new entries."""
        return self.connected and self.is_fresh()

    def ensure_fresh(self) -> PortfolioSnapshot | None:
        """Refresh when the cached snapshot has aged out: a decision taken after
        minutes of agent calls must not fail on the bot's own latency (§5.1)."""
        if not self.is_fresh():
            self.refresh()
        return self._snapshot

    def quote_age_seconds(self, ticker: str) -> float | None:
        if self._snapshot is None or ticker not in self._snapshot.quotes:
            return None
        return (self._now() - self._snapshot.quotes[ticker].timestamp).total_seconds()

    def stale_tickers(self) -> list[str]:
        return [t for t in self._tickers
                if (age := self.quote_age_seconds(t)) is None or age > self._stale_seconds]

    # -- refresh ---------------------------------------------------------------

    def refresh(self) -> PortfolioSnapshot | None:
        """Poll cash/positions/open orders/equity + universe quotes. On gateway
        failure: no-new-entries + alert; reads fail closed (BrokerSession)."""
        now = self._now()
        try:
            if not self._subscribed:
                self._session.subscribe_quotes(self._tickers)
                self._subscribed = True
            account = self._session.get_account()
            positions = tuple(self._session.get_positions())
            open_orders = tuple(self._session.get_open_orders())
        except NotConnectedError as exc:
            self._enter_no_new_entries(f"broker connection lost ({exc})")
            return self._snapshot
        except BrokerError as exc:
            log.error("broker refresh failed: %s — keeping last snapshot", exc)
            self._check_staleness(now)
            return self._snapshot

        # One batch quote call: the broker's quota rejects per-symbol polling past
        # ~4 new symbols per window (observed live 2026-11-17). Rows the batch does
        # not return keep their last known quote.
        quotes: dict[str, Quote] = {}
        fresh: dict[str, Quote] = {}
        batch_failed = False
        try:
            rows = self._session.get_quotes(self._tickers)
        except NotConnectedError as exc:
            self._enter_no_new_entries(f"broker connection lost ({exc})")
            return self._snapshot
        except BrokerError as exc:
            batch_failed = True
            if not self._quote_batch_failed:
                self._quote_batch_failed = True
                log.warning("quote batch failed: %s — keeping last known quotes", exc)
            rows = []
        else:
            self._quote_batch_failed = False
        for quote in rows:
            if quote.ticker in self._tickers:
                quotes[quote.ticker] = fresh[quote.ticker] = quote
        for ticker in self._tickers:
            if ticker in fresh:
                self._quote_failed.discard(ticker)
            elif not batch_failed and ticker not in self._quote_failed:
                self._quote_failed.add(ticker)
                log.warning("quote failed for %s: missing from batch — "
                            "keeping last known quote", ticker)
        if self._snapshot is not None:
            for ticker in self._tickers:
                if ticker not in quotes and ticker in self._snapshot.quotes:
                    quotes[ticker] = self._snapshot.quotes[ticker]

        if self._disconnected:
            log.info("gateway recovered — resuming state refresh")
            self._disconnected = False

        for ticker, quote in fresh.items():
            self._store.append(
                "quote",
                {"source": "moomoo_quote", "tickers": [ticker], "event_type": "quote",
                 "is_official": True, "title": f"{ticker} quote",
                 "price": quote.price, "volume": quote.volume,
                 "quote_type": quote.quote_type, "normalized": ""},
                producer="portfolio_state", effective_at=quote.timestamp,
                recorded_at=self._now(), subject=ticker,
            )

        # Competition eligibility facts. A failed batch keeps the last known
        # rows; they age out via competition.instrument_stale_seconds, so a
        # prolonged outage blocks entries rather than trading on stale facts.
        instruments: dict[str, InstrumentInfo] = {}
        try:
            rows = self._session.get_instrument_info(self._tickers)
        except NotConnectedError as exc:
            self._enter_no_new_entries(f"broker connection lost ({exc})")
            return self._snapshot
        except BrokerError as exc:
            log.warning("instrument metadata failed: %s — keeping last known", exc)
            rows = []
        for info in rows:
            instruments[info.ticker] = info
        if self._snapshot is not None:
            for ticker, info in self._snapshot.instruments.items():
                instruments.setdefault(ticker, info)

        changed = (self._snapshot is None
                   or (account, positions, open_orders) != (
                       self._snapshot.account, self._snapshot.positions,
                       self._snapshot.open_orders))
        if changed:
            self._version += 1
        self._snapshot = PortfolioSnapshot(
            as_of=now, state_version=self._version, account=account,
            positions=positions, open_orders=open_orders,
            quotes=MappingProxyType(quotes),
            instruments=MappingProxyType(instruments),
        )
        self._check_staleness(now)
        return self._snapshot

    def _enter_no_new_entries(self, reason: str) -> None:
        if not self._disconnected:
            self._disconnected = True
            log.error("no-new-entries mode: %s", reason)
            if self._alert:
                self._alert(f"New buys blocked — {reason}. Risk-reducing sells "
                            "still work.")
        # Gateway restart loses quote subscriptions; re-subscribe on recovery.
        self._subscribed = False
        self._check_staleness(self._now())

    def _check_staleness(self, now: datetime) -> None:
        stale = not self.is_fresh()
        if stale and not self._stale_reported:
            self._stale_reported = True
            log.warning("data-staleness condition: snapshot older than %ss — entries blocked",
                        self._stale_seconds)
            obs = RiskObservation(
                ticker="portfolio", scope="portfolio", risk_type="data_staleness",
                provenance=STALENESS_PROVENANCE, severity=0.5, evidence_ids=[],
            )
            self._store.append("risk_observation", obs.to_payload(),
                               producer="portfolio_state", subject="portfolio")
        elif not stale and self._stale_reported:
            self._stale_reported = False
            self._store.append(
                "risk_resolution",
                {"provenance": STALENESS_PROVENANCE, "reason": "snapshot fresh again"},
                producer="portfolio_state", subject="portfolio",
            )

    # -- calendar wiring (gate 9: endpoint reports CURRENT state only) ---------

    def _broker_market_state(self, d: date) -> SessionInfo | None:
        # Memoized per clock second: per-window calendars hit this callback
        # dozens of times per bar close and each miss is a quote-bucket call.
        # shortcut: 1s coalescing — a broker halt reported mid-second is seen
        # on the next call after the second rolls over.
        now = self._now()
        if d != et_date(now):
            return None
        tick = now.replace(microsecond=0)
        cached = self._market_state_cache
        if cached is not None and cached[0] == tick and cached[1] == d:
            return cached[2]
        info = self._session.get_market_state(d)
        self._market_state_cache = (tick, d, info)
        return info