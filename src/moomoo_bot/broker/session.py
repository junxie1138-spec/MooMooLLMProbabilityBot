"""BrokerSession — the reusable wrapper every later story uses (plan S1).

Wraps a transport (MoomooMCPClient live, FakeBroker in tests) with:
- rate limiting per call class,
- supervised reconnect with backoff,
- fail-closed reads while disconnected (§17.1).

Order submission semantics (intent ledger, TTL) live in S11, not here.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Protocol

from ..calendar import SessionInfo
from .rate_limit import RateLimiter
from .types import (
    AccountInfo,
    Bar,
    BrokerError,
    EconomicEvent,
    IndexSnapshot,
    InstrumentInfo,
    MarketScreen,
    NotConnectedError,
    OrderBook,
    OrderRequest,
    OrderStatus,
    PlateInfo,
    Position,
    Quote,
    RateLimitError,
    ScreenRow,
)

log = logging.getLogger(__name__)


class BrokerTransport(Protocol):
    def connect(self) -> None: ...
    def close(self) -> None: ...
    def is_connected(self) -> bool: ...
    def subscribe_quotes(self, tickers: list[str]) -> None: ...
    def get_quote(self, ticker: str) -> Quote: ...
    def get_instrument_info(self, tickers: list[str]) -> list[InstrumentInfo]: ...
    def get_index_snapshots(self, tickers: list[str]) -> list[IndexSnapshot]: ...
    def search_economic_calendar(self, keyword: str, *, search_type: int = 1,
                                 limit: int = 30, next_key: str = "",
                                 ) -> tuple[list[EconomicEvent], str | None]: ...
    def get_cur_bars(self, ticker: str, num: int = 30, *, autype: int = 1,
                     extended_time: int = 0) -> list[Bar]: ...
    def get_history_bars(self, ticker: str, *, end: date, start: date | None = None,
                         num: int = 370, autype: int = 1,
                         extended_time: int = 0) -> list[Bar]: ...
    def screen_us_stocks(self, *, min_price: float, min_market_cap: float,
                         min_turnover_usd: float, limit: int = 300) -> list[ScreenRow]: ...
    def screen_market_factors_page(self, *, min_price: float, min_market_cap: float,
                                   limit: int = 300, next_key: str = "",
                                   ) -> tuple[list[ScreenRow], str, bool]: ...
    def list_industry_plates(self, *, market: str = "US",
                             plate_class: str = "INDUSTRY") -> list[PlateInfo]: ...
    def get_plate_members(self, plate_code: str, *, limit: int = 1000,
                          max_pages: int = 20) -> list[str]: ...
    def market_snapshot_batch(self, tickers: list[str]) -> list[IndexSnapshot]: ...
    def get_order_book(self, ticker: str) -> OrderBook: ...
    def submit_order(self, req: OrderRequest) -> OrderStatus: ...
    def cancel_order(self, client_order_id: str) -> OrderStatus: ...
    def cancel_order_by_broker_id(self, broker_order_id: str) -> OrderStatus: ...
    def modify_order(self, client_order_id: str, quantity: float | None = None,
                     limit_price: float | None = None) -> OrderStatus: ...
    def get_order_status(self, client_order_id: str) -> OrderStatus: ...
    def get_open_orders(self) -> list[OrderStatus]: ...
    def get_account(self) -> AccountInfo: ...
    def get_positions(self) -> list[Position]: ...
    def get_market_state(self, d: date) -> SessionInfo | None: ...


class BrokerSession:
    def __init__(
        self,
        transport: BrokerTransport,
        *,
        rate_limiter: RateLimiter | None = None,
        backoff_seconds: list[float] | None = None,
        rate_limit_retries: int = 2,
        sleep=time.sleep,
    ):
        self._t = transport
        self._rl = rate_limiter or RateLimiter()
        self._backoff = backoff_seconds or [1, 2, 5, 10, 30, 60]
        self._rate_retries = rate_limit_retries
        self._sleep = sleep
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected and self._t.is_connected()

    def connect(self) -> None:
        self._t.connect()
        self._connected = True

    def close(self) -> None:
        self._connected = False
        self._t.close()

    def reconnect(self) -> bool:
        """Supervised reconnect with backoff. Returns True when back up."""
        last = len(self._backoff) - 1
        for i, delay in enumerate(self._backoff):
            try:
                self._t.close()
            except BrokerError:
                pass
            try:
                self._t.connect()
                self._connected = True
                log.info("broker reconnected")
                return True
            except BrokerError as exc:
                if i == last:
                    log.warning("reconnect failed (%s) — backoff exhausted", exc)
                else:
                    log.warning("reconnect failed (%s) — retry in %ss", exc, delay)
                    self._sleep(delay)
        self._connected = False
        log.error("broker reconnect exhausted backoff — no-new-entries mode")
        return False

    def _try_call(self, kind: str, method: str, *args, **kwargs):
        """One best-effort read: no reconnect backoff, no limiter wait, no
        retries. A real -11 still cools the shared bucket, because that is the
        broker telling us the quota accounting is wrong for every caller."""
        if not self.connected:
            raise NotConnectedError(f"gateway down; {method} skipped")
        if not self._rl.try_acquire(kind):
            raise RateLimitError(f"no {kind} quota available; {method} deferred")
        try:
            return getattr(self._t, method)(*args, **kwargs)
        except NotConnectedError:
            self._connected = False
            raise
        except RateLimitError:
            # Cool the bucket, but not for the full broker window: a macro call
            # must never park the 1s-class managed-exit watcher behind 30s.
            self._rl.penalize(kind, cooldown=5.0)
            raise

    def _call(self, kind: str, method: str, *args, **kwargs):
        fn = getattr(self._t, method)
        reconnected = False
        rate_attempt = 0
        while True:
            if not self.connected:
                # One supervised reconnect attempt, then fail closed.
                if not self.reconnect():
                    raise NotConnectedError(f"gateway down; {method} fails closed")
            try:
                self._rl.acquire(kind)
            except TimeoutError as exc:
                # the limiter is part of the broker contract: callers already
                # handle BrokerError (bars sweep, quotes, orders), not TimeoutError
                raise RateLimitError(f"rate limiter: {exc}") from exc
            try:
                return fn(*args, **kwargs)
            except NotConnectedError:
                self._connected = False
                # A submission/modification may already have been accepted before
                # the response was lost; retrying risks a double order. Fail closed
                # and let S11's intent ledger reconcile. Reads and cancel retry once.
                if method in ("submit_order", "modify_order") or reconnected:
                    raise
                reconnected = True
            except RateLimitError:
                # -11 means the shared quota is spent; retrying at the same rate
                # extends the outage. Orders are never retried (they may be live).
                if method in ("submit_order", "modify_order") or rate_attempt >= self._rate_retries:
                    raise
                rate_attempt += 1
                self._rl.penalize(kind)
                log.warning("broker rate limit on %s — cooling down (retry %d/%d)",
                            method, rate_attempt, self._rate_retries)

    # -- quotes -----------------------------------------------------------------

    def subscribe_quotes(self, tickers: list[str]) -> None:
        self._call("quote", "subscribe_quotes", tickers)

    def get_quote(self, ticker: str) -> Quote:
        return self._call("quote", "get_quote", ticker)

    def get_quotes(self, tickers: list[str]) -> list[Quote]:
        return self._call("quote", "get_quotes", tickers)

    def get_instrument_info(self, tickers: list[str]) -> list[InstrumentInfo]:
        return self._call("quote", "get_instrument_info", tickers)

    def get_index_snapshots(self, tickers: list[str]) -> list[IndexSnapshot]:
        return self._call("quote", "get_index_snapshots", tickers)

    def search_economic_calendar(self, keyword: str, *, search_type: int = 1,
                                 limit: int = 30, next_key: str = "",
                                 ) -> tuple[list[EconomicEvent], str | None]:
        """Read-only economic calendar search. Shares the quote quota with all
        market data, so callers must deliberately throttle this."""
        return self._call("quote", "search_economic_calendar", keyword,
                          search_type=search_type, limit=limit, next_key=next_key)

    def try_get_index_snapshots(self, tickers: list[str]) -> list[IndexSnapshot]:
        return self._try_call("quote", "get_index_snapshots", tickers)

    def try_search_economic_calendar(self, keyword: str, *, search_type: int = 1,
                                     limit: int = 30, next_key: str = "",
                                     ) -> tuple[list[EconomicEvent], str | None]:
        return self._try_call("quote", "search_economic_calendar", keyword,
                              search_type=search_type, limit=limit, next_key=next_key)

    @property
    def screener_available(self) -> bool:
        """Discovery is optional: a transport without a screener simply skips it."""
        return callable(getattr(self._t, "screen_us_stocks", None))

    def screen_us_stocks(self, **kwargs) -> list[ScreenRow]:
        return self._call("quote", "screen_us_stocks", **kwargs)

    def screen_market_factors(self, *, min_price: float, min_market_cap: float,
                              limit: int = 300, max_pages: int = 25) -> MarketScreen:
        """Rate-limited pagination: one limiter acquisition per screen page,
        because every page spends the same shared quote quota."""
        by_ticker: dict[str, ScreenRow] = {}
        next_key = ""
        pages = 0
        complete = False
        while pages < max(1, int(max_pages)):
            batch, next_key, has_more = self._call(
                "quote", "screen_market_factors_page", min_price=min_price,
                min_market_cap=min_market_cap, limit=limit, next_key=next_key)
            pages += 1
            before = len(by_ticker)
            for row in batch:
                by_ticker.setdefault(row.ticker, row)
            if not has_more or not next_key:
                complete = True
                break
            if len(by_ticker) == before:
                log.warning("sensor screen cursor added no rows — stopping early")
                break
        return MarketScreen(rows=tuple(by_ticker.values()), pages=pages,
                            complete=complete)

    def list_industry_plates(self, *, market: str = "US",
                             plate_class: str = "INDUSTRY") -> list[PlateInfo]:
        return self._call("quote", "list_industry_plates",
                          market=market, plate_class=plate_class)

    def get_plate_members(self, plate_code: str, *, limit: int = 1000,
                          max_pages: int = 20) -> list[str]:
        return self._call("quote", "get_plate_members", plate_code,
                          limit=limit, max_pages=max_pages)

    def market_snapshot_batch(self, tickers: list[str]) -> list[IndexSnapshot]:
        return self._call("quote", "market_snapshot_batch", tickers)

    # -- intraday bars (plan P1) ----------------------------------------------------

    def get_cur_bars(self, ticker: str, num: int = 30, *, autype: int = 1,
                     extended_time: int = 0) -> list[Bar]:
        return self._call("kline", "get_cur_bars", ticker, num,
                          autype=autype, extended_time=extended_time)

    def get_history_bars(self, ticker: str, *, end: date, start: date | None = None,
                         num: int = 370, autype: int = 1,
                         extended_time: int = 0) -> list[Bar]:
        return self._call("kline", "get_history_bars", ticker, end=end, start=start,
                          num=num, autype=autype, extended_time=extended_time)

    def get_order_book(self, ticker: str) -> OrderBook:
        return self._call("quote", "get_order_book", ticker)

    # -- orders -------------------------------------------------------------------

    def submit_order(self, req: OrderRequest) -> OrderStatus:
        return self._call("order", "submit_order", req)

    def cancel_order(self, client_order_id: str) -> OrderStatus:
        return self._call("order", "cancel_order", client_order_id)

    def cancel_order_by_broker_id(self, broker_order_id: str) -> OrderStatus:
        return self._call("order", "cancel_order_by_broker_id", broker_order_id)

    def modify_order(self, client_order_id: str, quantity: float | None = None,
                     limit_price: float | None = None) -> OrderStatus:
        return self._call("order", "modify_order", client_order_id,
                          quantity=quantity, limit_price=limit_price)

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        return self._call("order", "get_order_status", client_order_id)

    def get_open_orders(self) -> list[OrderStatus]:
        return self._call("order", "get_open_orders")

    # -- account --------------------------------------------------------------------

    def get_account(self) -> AccountInfo:
        return self._call("quote", "get_account")

    def get_positions(self) -> list[Position]:
        return self._call("quote", "get_positions")

    def get_market_state(self, d: date) -> SessionInfo | None:
        return self._call("quote", "get_market_state", d)