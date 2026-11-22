"""Broker data types shared by the SDK transport, the fake broker, and callers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class BrokerError(Exception):
    """Broker call failed. Reads fail closed while the gateway is down (§17.1)."""


class NotConnectedError(BrokerError):
    pass


class RateLimitError(BrokerError):
    """Broker quota exhausted (ret_code -11). Retrying immediately makes it worse."""


@dataclass(frozen=True)
class Quote:
    ticker: str
    price: float
    volume: float
    timestamp: datetime
    quote_type: str = "unknown"  # realtime | delayed | synthetic | unknown (gate 1/5)


@dataclass(frozen=True)
class ScreenRow:
    """One screener result. Values are the bot's own units (USD, percent), not
    the screener's pre-scaled integers."""

    ticker: str
    price: float | None = None
    market_cap: float | None = None
    turnover_usd: float | None = None       # average daily dollar volume, 5 sessions
    range_pct: float | None = None          # 20-session high-low range, percent
    # sensor pass (§8.6): cumulative window changes, not averages
    change_1d_pct: float | None = None
    change_5d_pct: float | None = None
    change_20d_pct: float | None = None
    change_60d_pct: float | None = None
    ma20: float | None = None
    turnover_rate_1d: float | None = None   # percent of shares outstanding
    turnover_rate_5d: float | None = None   # 5-session window total
    amplitude_1d_pct: float | None = None
    stock_type: str = ""                    # STOCK | ETF | "" when not reported


@dataclass(frozen=True)
class MarketScreen:
    """One paginated whole-market sensor pass, with its completeness flag."""

    rows: tuple[ScreenRow, ...]
    pages: int
    complete: bool


@dataclass(frozen=True)
class PlateInfo:
    code: str                                # US.LIST2015
    plate_id: str                            # LIST2015
    name: str


@dataclass(frozen=True)
class Bar:
    """One intraday OHLCV bar (plan P1).

    moomoo labels a kline by its END time (`time_key`), verified live against a
    full session: the first 15-min bar of a regular day is stamped 09:45 ET and
    the last 16:00 ET. `completed` is False while the bar is still forming; a
    forming bar must never reach a feature, a score, or a decision.
    """

    ticker: str
    start: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float = 0.0
    completed: bool = False
    period_minutes: int = 15
    adjustment_epoch: int = 0  # v2: corporate-action scale; windows never cross epochs


@dataclass(frozen=True)
class OrderBook:
    """Top of book, used only for the spread/execution-cost eligibility gate.

    bid/ask are None when the quote permission does not expose them; an unknown
    spread is reported as unknown, never as zero.
    """

    ticker: str
    bid: float | None
    ask: float | None
    timestamp: datetime

    @property
    def mid(self) -> float | None:
        if self.bid is None or self.ask is None:
            return None
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float | None:
        mid = self.mid
        if mid is None or mid <= 0 or self.ask < self.bid:
            return None
        return (self.ask - self.bid) / mid * 10_000.0


@dataclass(frozen=True)
class OrderRequest:
    ticker: str
    side: str                     # buy | sell
    quantity: float
    order_type: str               # market | marketable_limit
    client_order_id: str
    limit_price: float | None = None
    time_in_force: str = "DAY"
    extended_hours: bool = False
    # v2 bracket linkage (plan S1 · PRD §12.3/§13.4); legacy orders leave these unset
    trade_id: str | None = None
    leg: str | None = None
    trigger_price: float | None = None
    trigger_basis: str | None = None
    protection_mode: str | None = None
    reduce_only: bool = False


@dataclass(frozen=True)
class OrderStatus:
    client_order_id: str
    broker_order_id: str
    state: str                    # ORDER_STATES (frozen, S3)
    filled_qty: float = 0.0
    remaining_qty: float = 0.0
    avg_fill_price: float | None = None
    fees: float | None = None     # None = broker does not report fees (gate 4)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountInfo:
    cash: float
    equity: float
    buying_power: float
    market_val: float


@dataclass(frozen=True)
class Position:
    ticker: str
    quantity: float
    market_val: float
    avg_cost: float
    unrealized_pl: float


@dataclass(frozen=True)
class IndexSnapshot:
    """One US index snapshot (SPX/VIX) used as macro backdrop, never as evidence.

    `ma_pct` maps a lookback in sessions to percent above/below that close.
    Breadth counts are only present for broad indices; zero means unavailable.
    """

    ticker: str
    last_price: float
    timestamp: datetime
    prev_close: float | None = None
    open_price: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float = 0.0
    change_pct: float | None = None
    amplitude_pct: float | None = None
    ma_pct: dict[int, float] = field(default_factory=dict)
    high_52w: float | None = None
    low_52w: float | None = None
    raise_count: int = 0
    fall_count: int = 0
    equal_count: int = 0
    # sensor macro axes (§8.7); None when the snapshot does not report them
    change_5d_pct: float | None = None
    change_20d_pct: float | None = None
    change_60d_pct: float | None = None


@dataclass(frozen=True)
class EconomicEvent:
    """One US economic-calendar entry (actual/consensus/previous print).

    An event with an empty `actual` is still scheduled or awaiting a print;
    callers must not read empty as zero.
    """

    event_id: str
    name: str
    country: str
    importance: int
    event_time: datetime
    previous: str = ""
    consensus: str = ""
    actual: str = ""
    unit: str = ""


@dataclass(frozen=True)
class InstrumentInfo:
    """Static/slow-moving instrument facts used for competition eligibility.

    market_cap 0 means unknown, which fails closed. instrument_type is one of
    stock | etf | option | index | warrant | future | unknown.
    """

    ticker: str
    instrument_type: str
    market_cap: float
    sec_status: str
    suspended: bool
    lot_size: int
    timestamp: datetime