"""moomoo OpenAPI MCP transport — paper (SIMULATE) only, one pinned account.

Talks to the moomoo MCP connector through the Qoder MCP proxy (see mcp.py).
Every paper call is scoped to `broker.paper_acc_id` + `broker.market_id`; the
usual login also exposes a generic US paper book, so an unpinned transport
would quietly trade a book outside the competition and must fail closed.

Tool names and payloads mirror the moomoo OpenAPI MCP server (v1.0.0). This is
the replacement for the OpenD daemon transport: no local gateway, no socket.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import date, datetime, timedelta

from ..calendar import REGULAR_CLOSE, REGULAR_OPEN, SessionInfo
from ..clock import UTC, now_et, now_utc
from .mcp import MCPClient
from .types import (
    AccountInfo,
    Bar,
    BrokerError,
    EconomicEvent,
    IndexSnapshot,
    InstrumentInfo,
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

_OPEN_STATES = frozenset({"MORNING", "AFTERNOON", "TRADING"})
_CLOSED_STATES = frozenset({"CLOSED", "REST", "HOLIDAY", "AFTER_HOURS_END",
                            "PRE_MARKET_BEGIN", "NONE"})
_STATE_MAP = {
    "SUBMITTED": "submitted", "WAITING_SUBMIT": "submitted", "SUBMITTING": "submitted",
    "UNREPORTED": "submitted", "NEW": "submitted", "PENDING": "submitted",
    "FILLED_ALL": "filled", "FILLED": "filled", "COMPLETED": "filled",
    "FILLED_PART": "partially_filled", "PARTIALLY_FILLED": "partially_filled",
    "PART_FILLED": "partially_filled",
    "CANCELLED_ALL": "cancelled", "CANCELLED_PART": "cancelled", "CANCELLED": "cancelled",
    "CANCELED_ALL": "cancelled", "CANCELED_PART": "cancelled", "CANCELED": "cancelled",
    "DELETED": "cancelled",
    "FAILED": "rejected", "REJECTED": "rejected", "DISABLED": "rejected",
    "EXPIRED": "expired",
}
# The paper backend returns numeric `status`, which is NOT the OpenD proto
# enum: observed live 2026-11-17, 2 = working/queued and 5 = cancelled
# (5 appeared exactly at cancel, with no fill). Unseen codes stay "unknown"
# and are resolved from cum_qty in _row_to_status when possible.
_NUM_STATE_MAP = {2: "submitted", 5: "cancelled"}


def _us_code(ticker: str) -> str:
    return ticker if ticker.startswith("US.") else f"US.{ticker}"


def _plain_ticker(code: str) -> str:
    return code.split(".", 1)[1] if "." in code else code


def _index_code(ticker: str) -> str:
    """US indices use a leading dot (`US..SPX`); plain `US.SPX` is invalid."""
    return ticker if ticker.startswith("US.") else f"US..{ticker.lstrip('.')}"


def _index_ticker(code: str) -> str:
    return _plain_ticker(code).lstrip(".").upper()


def _text(value) -> str:
    """Calendar prints may be numeric; 0 is a print, not a missing value."""
    return "" if value is None else str(value)


def _qty_str(value: float) -> str:
    return f"{value:g}"


def _pick(row: dict, *names: str):
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def _num(value, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _opt_num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scaled(value: float | None, factor: float = 1000.0) -> float | None:
    """Screener factor values are pre-scaled integers (×1e3 unless documented)."""
    return None if value is None else value / factor


def _screen_value(result) -> float | None:
    """Each result wraps one typed node (e.g. simple_property_result) whose raw
    integer lives in `.res.ival`; the shape was verified live 2026-11-18."""
    if not isinstance(result, dict):
        return _opt_num(result)
    res = result.get("res")
    if not isinstance(res, dict):
        node = next((v for v in result.values()
                     if isinstance(v, dict) and isinstance(v.get("res"), dict)), None)
        res = node.get("res") if node else None
    return _opt_num(res.get("ival")) if isinstance(res, dict) else None


def _instrument_type(row: dict) -> str:
    """The snapshot's *_valid flags say what the symbol IS. Order matters: a
    contract row is an option before it is anything else, and a fund row is an
    ETF rather than an equity."""
    for flag, kind in (("option_valid", "option"), ("trust_valid", "etf"),
                       ("index_valid", "index"), ("wrt_valid", "warrant"),
                       ("future_valid", "future"), ("equity_valid", "stock")):
        if row.get(flag):
            return kind
    return "unknown"


def _snapshot_from_row(row: dict) -> IndexSnapshot | None:
    """Index and ETF snapshot rows share this shape (verified live for indices;
    the ETF path uses `quote_market_snapshot` with a plain US code)."""
    code = str(row.get("code") or "")
    ts_ms = _opt_num(row.get("update_time")) or _opt_num(row.get("data_time"))
    price = _opt_num(row.get("last_price"))
    if not code or not ts_ms or price is None:
        return None
    prev = _opt_num(row.get("prev_close_price"))
    ma_pct: dict[int, float] = {}
    for n in (5, 10, 20, 60, 120, 250):
        close = _opt_num(row.get(f"close_price_{n}day"))
        if close:
            ma_pct[n] = (price / close - 1.0) * 100.0

    def change_n(n: int) -> float | None:
        direct = _opt_num(_pick(row, f"change_rate_{n}day", f"change_rate_{n}d",
                                f"change_{n}day"))
        if direct is not None:
            return direct
        close = _opt_num(row.get(f"close_price_{n}day"))
        return (price / close - 1.0) * 100.0 if close and close > 0 else None

    return IndexSnapshot(
        ticker=_index_ticker(code),
        last_price=price,
        timestamp=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
        prev_close=prev,
        open_price=_opt_num(row.get("open_price")),
        high=_opt_num(row.get("high_price")),
        low=_opt_num(row.get("low_price")),
        volume=_num(row.get("volume")),
        change_pct=((price / prev - 1.0) * 100.0
                    if prev and prev > 0 else None),
        amplitude_pct=_opt_num(row.get("amplitude")),
        ma_pct=ma_pct,
        high_52w=_opt_num(row.get("highest52weeks_price")),
        low_52w=_opt_num(row.get("lowest52weeks_price")),
        raise_count=int(_num(row.get("index_raise_count"))),
        fall_count=int(_num(row.get("index_fall_count"))),
        equal_count=int(_num(row.get("index_equal_count"))),
        change_5d_pct=change_n(5),
        change_20d_pct=change_n(20),
        change_60d_pct=change_n(60),
    )


# The only account the live bot may trade, enforced in code so a config edit to
# any other account id on the login (contest book, other markets) cannot
# connect. Generic paper books share one title, so the lock is by id.
ALLOWED_ACCOUNT_ID = "5830191"  # "Moomoo x Qoder AI Paper Trading Agent Challenge"


class MoomooMCPClient:
    def __init__(self, mcp: MCPClient, *, acc_id: int | str | None = None,
                 market_id: int = 100, allowed_acc_id: str | None = None):
        self._mcp = mcp
        self.acc_id = str(acc_id) if acc_id not in (None, "", 0, "0") else None
        self.market_id = int(market_id)
        self.allowed_acc_id = allowed_acc_id
        self._market: int | None = None

    def _acc(self) -> str:
        if self.acc_id is None:
            raise BrokerError("broker.paper_acc_id is unset — refusing to trade an unpinned account")
        if self.allowed_acc_id is not None and self.acc_id != self.allowed_acc_id:
            raise BrokerError(
                f"paper_acc_id {self.acc_id} is not the allowed account "
                f"{self.allowed_acc_id} — refusing to trade")
        return self.acc_id

    def _body(self, tool: str, args: dict | None = None) -> dict:
        """Validated top-level response; pagination keys live beside `data`."""
        body = self._mcp.call(tool, args or {})
        ret = body.get("ret_code")
        if ret not in (None, 0):
            message = f"{tool}: ret_code={ret} {body.get('ret_msg', '')}".strip()
            if ret == -11:
                raise RateLimitError(message)
            raise BrokerError(message)
        if body.get("s") not in (None, "ok"):
            raise BrokerError(f"{tool}: status={body.get('s')}")
        return body

    def _call(self, tool: str, args: dict | None = None) -> dict:
        return self._body(tool, args).get("data") or {}

    # -- lifecycle ----------------------------------------------------------

    def connect(self) -> None:
        # Config faults are reported before any network call: a bad pin must not
        # be diagnosable as "endpoint down".
        self._acc()
        self._mcp.initialize()
        data = self._call("sim_trade_account_list")
        accounts = data.get("accounts") or []
        for row in accounts:
            if str(row.get("account_id")) != self.acc_id:
                continue
            market = int(row.get("market_id", -1))
            if market != self.market_id:
                raise BrokerError(
                    f"paper_acc_id {self.acc_id} is a market {market} account, "
                    f"config pins market {self.market_id}")
            self._market = market
            log.info("connected to paper account %s (%s, market %s)",
                     self.acc_id, row.get("account_title", "?"), market)
            return
        seen = [str(r.get("account_id")) for r in accounts]
        raise BrokerError(
            f"paper_acc_id {self.acc_id} is not among this login's paper accounts "
            f"{seen} — refusing to trade")

    def close(self) -> None:
        self._mcp.close()

    def is_connected(self) -> bool:
        return self._mcp.is_connected() and self._market is not None

    def _market_or_fail(self) -> int:
        if self._market is None:
            raise BrokerError("not connected — call connect() first")
        return self._market

    # -- quotes ---------------------------------------------------------------

    def subscribe_quotes(self, tickers: list[str]) -> None:
        # MCP quotes are pulled per call (no push subscription); the moomoo
        # backend handles entitlement. Keep the call so rate-limit callers and
        # the BrokerSession interface stay unchanged.
        if not tickers:
            raise BrokerError("subscribe_quotes called with no tickers")

    def get_quote(self, ticker: str) -> Quote:
        data = self._call("quote_stock_quote", {"code_list": [_us_code(ticker)]})
        quotes = data.get("quote_list") or []
        if not quotes:
            raise BrokerError(f"quote_stock_quote returned no quote for {ticker}")
        row = quotes[0]
        ts_ms = _opt_num(row.get("data_time"))
        if not ts_ms:
            raise BrokerError(f"quote for {ticker} has no exchange timestamp")
        return Quote(
            ticker=ticker,
            price=float(row["last_price"]),
            volume=_num(row.get("volume")),
            timestamp=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
            quote_type="unknown",  # gate 1/5 determine real-time vs delayed
        )

    def get_quotes(self, tickers: list[str]) -> list[Quote]:
        """One batch call (up to 400 symbols) — per-symbol calls burn the broker's
        quote quota after ~4 new symbols in a window (observed live 2026-11-17)."""
        if not tickers:
            return []
        data = self._call("quote_stock_quote",
                          {"code_list": [_us_code(t) for t in tickers]})
        out: list[Quote] = []
        for row in data.get("quote_list") or []:
            ticker = _plain_ticker(str(row.get("code") or ""))
            ts_ms = _opt_num(row.get("data_time"))
            price = _opt_num(row.get("last_price"))
            if not ticker or not ts_ms or price is None:
                continue
            out.append(Quote(
                ticker=ticker,
                price=price,
                volume=_num(row.get("volume")),
                timestamp=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
                quote_type="unknown",
            ))
        return out

    def get_instrument_info(self, tickers: list[str]) -> list[InstrumentInfo]:
        """Competition eligibility facts: market cap, security status, type.

        A row without an exchange timestamp is dropped rather than given a
        fabricated one — missing metadata must fail closed downstream.
        """
        if not tickers:
            return []
        data = self._call("quote_market_snapshot",
                          {"code_list": [_us_code(t) for t in tickers]})
        out = []
        for row in data.get("snapshot_list") or []:
            ts_ms = _opt_num(row.get("update_time"))
            if not ts_ms:
                log.warning("instrument snapshot for %s has no timestamp — skipped",
                            row.get("code"))
                continue
            out.append(InstrumentInfo(
                ticker=_plain_ticker(str(row.get("code") or "")),
                instrument_type=_instrument_type(row),
                market_cap=_num(row.get("total_market_val")),
                sec_status=str(row.get("sec_status") or "UNKNOWN"),
                suspended=bool(row.get("suspension")),
                lot_size=int(_num(row.get("lot_size"), 1.0)) or 1,
                timestamp=datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC),
            ))
        return out

    def get_index_snapshots(self, tickers: list[str]) -> list[IndexSnapshot]:
        """Macro backdrop (SPX/VIX). Rows without an exchange timestamp or a
        last price are dropped: a fabricated index level is worse than none."""
        if not tickers:
            return []
        data = self._call("quote_market_snapshot",
                          {"code_list": [_index_code(t) for t in tickers]})
        out: list[IndexSnapshot] = []
        for row in data.get("snapshot_list") or []:
            snap = _snapshot_from_row(row)
            if snap is not None:
                out.append(snap)
        return out

    def market_snapshot_batch(self, tickers: list[str]) -> list[IndexSnapshot]:
        """ETF/stock snapshots for the macro axes and sector-ETF cross-check.
        Same 400-code batch as the index path, plain US codes instead of `US..`."""
        out: list[IndexSnapshot] = []
        codes = list(dict.fromkeys(tickers))
        for start in range(0, len(codes), 400):
            data = self._call("quote_market_snapshot",
                              {"code_list": [_us_code(t) for t in codes[start:start + 400]]})
            for row in data.get("snapshot_list") or []:
                snap = _snapshot_from_row(row)
                if snap is not None:
                    out.append(snap)
        return out

    def search_economic_calendar(self, keyword: str, *, search_type: int = 1,
                                 limit: int = 30, next_key: str = "",
                                 ) -> tuple[list[EconomicEvent], str | None]:
        """Keyword search of the economic calendar, pages via pagination.next_key.

        search_type 1 is ECONOMIC_DATA: actual/consensus prints. Type 3 returns
        calendar prose events with no prints. The backend has no date-range
        parameter and returns ascending events; callers filter country/window.
        """
        args: dict = {"keyword": keyword, "search_type": int(search_type),
                      "limit": int(limit)}
        if next_key:
            args["next_key"] = next_key
        body = self._body("quote_economic_calendar_search", args)
        rows = body.get("data") or []
        if isinstance(rows, dict):
            rows = rows.get("events") or []
        out: list[EconomicEvent] = []
        for row in rows if isinstance(rows, list) else []:
            ts = _opt_num(row.get("event_time"))
            if not ts:
                continue
            if ts > 1e11:  # milliseconds
                ts /= 1000.0
            name = html.unescape(re.sub(r"<[^>]+>", "", str(row.get("event_text") or "")))
            name = re.sub(r"\s+", " ", name).strip()[:120]
            if not name:
                continue
            out.append(EconomicEvent(
                event_id=str(row.get("unique_id") or f"{name}|{int(ts)}"),
                name=name,
                country=str(row.get("country") or ""),
                importance=int(_num(row.get("star"))),
                event_time=datetime.fromtimestamp(ts, tz=UTC),
                previous=_text(row.get("previous")),
                consensus=_text(row.get("predictive")),
                actual=_text(row.get("announce")),
                unit=_text(row.get("unit")),
            ))
        pagination = body.get("pagination") or {}
        key = pagination.get("next_key")
        return out, (str(key) if key not in (None, "", "-1") else None)

    # -- universe discovery ------------------------------------------------------

    TURNOVER_DAYS = 5
    RANGE_DAYS = 20

    def screen_us_stocks(self, *, min_price: float, min_market_cap: float,
                         min_turnover_usd: float, limit: int = 300) -> list[ScreenRow]:
        """One whole-market US screen, largest caps first. The competition
        floors are enforced by the screener itself; the local per-bar gate
        still re-checks every selected name against live instrument facts.

        Cumulative fields are WINDOW TOTALS on this backend (`period_average`
        is ignored — verified live 2026-11-18): dollar volume is a 5-session
        sum, range is the 20-session high-low range. Both are converted here.
        §8.11: explicitly typed non-equity rows are dropped, but this backend
        does not report a type at all (verified live 2026-11-23), so untyped
        rows must be admitted or the screen returns nothing.
        """
        args = {
            "screen_queries": [
                {"simple_field_query": {"simple_field": 1, "screen_value_list": [2]}},
                {"simple_property_query": {
                    "property": {"name": 2201},
                    "lower": {"value": int(min_price * 1000), "includes": True}}},
                {"simple_property_query": {
                    "property": {"name": 2301},
                    "lower": {"value": int(min_market_cap * 1000), "includes": True}}},
                {"cumulative_property_query": {
                    "property": {"name": 3105, "days": self.TURNOVER_DAYS,
                                 "period_average": True},
                    "lower": {"value": int(min_turnover_usd * self.TURNOVER_DAYS * 1000),
                              "includes": True}}},
            ],
            "retrieve_queries": [
                {"basic_property": {"name": 1101}},
                {"simple_property": {"name": 2201}},
                {"simple_property": {"name": 2301}},
                {"cumulative_property": {"name": 3105, "days": self.TURNOVER_DAYS,
                                         "period_average": True}},
                {"cumulative_property": {"name": 3103, "days": self.RANGE_DAYS,
                                         "period_average": True}},
            ],
            "sort": {"direction": 2, "simple_property": {"name": 2301}},
            "limit": max(1, min(int(limit), 300)),
        }
        body = self._mcp.call("quote_stock_screen", args)
        ret = body.get("ret_code")
        if ret not in (None, 0):
            message = f"quote_stock_screen: ret_code={ret} {body.get('ret_msg', '')}".strip()
            if ret == -11:
                raise RateLimitError(message)
            raise BrokerError(message)
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        rows = data.get("items") or data.get("stock_list") or data.get("list") or []
        out: list[ScreenRow] = []
        for row in rows:
            ticker = _plain_ticker(str(_pick(row, "code", "symbol", "stock_symbol") or ""))
            if not ticker:
                continue
            stock_type = str(_pick(row, "stock_type", "security_type", "type")
                             or "").upper()
            if stock_type and stock_type not in self._EQUITY_TYPES:
                continue
            values = [_screen_value(result) for result in row.get("results") or []]
            values += [None] * (5 - len(values))
            out.append(ScreenRow(
                ticker=ticker,
                price=_scaled(values[1]),
                market_cap=_scaled(values[2]),
                turnover_usd=_scaled(values[3], 1000.0 * self.TURNOVER_DAYS),
                range_pct=_scaled(values[4]),
                stock_type=stock_type,
            ))
        return out

    # -- sensorboard (PRD Universe Arrangement §8, §11.3) -------------------------

    # §8.11: allowlist, not blocklist — a missing type must not inflate breadth
    _EQUITY_TYPES = frozenset({"STOCK", "ETF"})
    SENSOR_RETRIEVE = 13

    def screen_market_factors_page(self, *, min_price: float, min_market_cap: float,
                                   limit: int = 300, next_key: str = "",
                                   ) -> tuple[list[ScreenRow], str, bool]:
        """One page of the market-wide §8.6 sensor pass.

        Cumulative fields are window totals on this backend (verified live
        2026-11-18): `3105` is divided by 5 for average daily dollar volume and
        `3106` days 5 is a 5-session turnover-rate total. Pagination is the
        screen's own opaque cursor; BrokerSession owns the rate-limited loop.
        """
        retrieve = [
            {"basic_property": {"name": 1101}},
            {"simple_property": {"name": 2201}},
            {"simple_property": {"name": 2301}},
            {"cumulative_property": {"name": 3102, "days": 1, "period_average": True}},
            {"cumulative_property": {"name": 3102, "days": 5, "period_average": True}},
            {"cumulative_property": {"name": 3102, "days": 20, "period_average": True}},
            {"cumulative_property": {"name": 3102, "days": 60, "period_average": True}},
            {"cumulative_property": {"name": 3103, "days": 1, "period_average": True}},
            {"cumulative_property": {"name": 3105, "days": 5, "period_average": True}},
            {"cumulative_property": {"name": 3106, "days": 1, "period_average": True}},
            {"cumulative_property": {"name": 3106, "days": 5, "period_average": True}},
            {"indicator_property": {"name": 11, "period": 11, "indicator_params": [20]}},
            {"cumulative_property": {"name": 3103, "days": self.RANGE_DAYS,
                                     "period_average": True}},
        ]
        queries = [
            {"simple_field_query": {"simple_field": 1, "screen_value_list": [2]}},
            {"simple_property_query": {
                "property": {"name": 2201},
                "lower": {"value": int(min_price * 1000), "includes": True}}},
            {"simple_property_query": {
                "property": {"name": 2301},
                "lower": {"value": int(min_market_cap * 1000), "includes": True}}},
        ]
        args = {"screen_queries": queries, "retrieve_queries": retrieve,
                "limit": max(1, min(int(limit), 300))}
        if next_key:
            args["next_key"] = next_key
        body = self._body("quote_stock_screen", args)
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        rows = data.get("items") or data.get("stock_list") or data.get("list") or []
        out: list[ScreenRow] = []
        for row in rows:
            parsed = self._sensor_row(row)
            if parsed is not None:
                out.append(parsed)
        pagination = (body.get("pagination")
                      or (data.get("pagination") if isinstance(data, dict) else None)
                      or {})
        return (out, str(pagination.get("next_key") or ""),
                bool(pagination.get("has_more")))

    def _sensor_row(self, row: dict) -> ScreenRow | None:
        ticker = _plain_ticker(str(_pick(row, "code", "symbol", "stock_symbol") or ""))
        if not ticker:
            return None
        stock_type = str(_pick(row, "stock_type", "security_type", "type") or "").upper()
        if stock_type not in self._EQUITY_TYPES:
            return None
        values = [_screen_value(result) for result in row.get("results") or []]
        values += [None] * (self.SENSOR_RETRIEVE - len(values))
        return ScreenRow(
            ticker=ticker,
            price=_scaled(values[1]),
            market_cap=_scaled(values[2]),
            change_1d_pct=_scaled(values[3]),
            change_5d_pct=_scaled(values[4]),
            change_20d_pct=_scaled(values[5]),
            change_60d_pct=_scaled(values[6]),
            amplitude_1d_pct=_scaled(values[7]),
            turnover_usd=_scaled(values[8], 1000.0 * 5),
            turnover_rate_1d=_scaled(values[9]),
            turnover_rate_5d=_scaled(values[10]),
            ma20=_scaled(values[11]),
            range_pct=_scaled(values[12]),
            stock_type=stock_type,
        )

    def list_industry_plates(self, *, market: str = "US",
                             plate_class: str = "INDUSTRY") -> list[PlateInfo]:
        """Weekly registry. The backend returns string plate ids (`LIST2015`),
        never numeric ids — do not build a numeric `plate_query` on this."""
        data = self._call("quote_plate_list", {
            "market": str(market).upper(), "plate_class": str(plate_class).upper()})
        rows = data.get("plate_list") if isinstance(data, dict) else data
        if isinstance(data, dict) and isinstance(data.get("plates"), list):
            rows = data["plates"]
        out: list[PlateInfo] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            code = str(_pick(row, "code", "plate_code") or "")
            plate_id = str(_pick(row, "plate_id", "id") or "")
            name = str(_pick(row, "name", "plate_name", "display_name") or "")
            if not code and plate_id:
                code = f"{str(market).upper()}.{plate_id}"
            if not code or not name:
                continue
            out.append(PlateInfo(code=code, plate_id=plate_id, name=name))
        return out

    def get_plate_members(self, plate_code: str, *, limit: int = 1000,
                          max_pages: int = 20) -> list[str]:
        """Membership only (`code`, `stock_type`), paginated by opaque cursor.
        Metrics come from the daily screen pass, never from this call."""
        out: dict[str, None] = {}
        next_key = ""
        pages = 0
        while pages < max(1, int(max_pages)):
            args = {"plate_code": plate_code, "limit": max(1, min(int(limit), 1000))}
            if next_key:
                args["next_key"] = next_key
            body = self._body("quote_plate_stock", args)
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            rows = data.get("stock_list") or data.get("items") or data.get("list") or []
            pages += 1
            before = len(out)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ticker = _plain_ticker(str(_pick(row, "code", "stock_code") or ""))
                stock_type = str(_pick(row, "stock_type", "security_type")
                                 or "").upper()
                if not ticker or stock_type not in self._EQUITY_TYPES:
                    continue
                out.setdefault(ticker, None)
            pagination = (body.get("pagination")
                          or (data.get("pagination") if isinstance(data, dict) else None)
                          or {})
            next_key = str(pagination.get("next_key") or "")
            if not pagination.get("has_more") or not next_key or len(out) == before:
                break
        return list(out)

    # -- intraday bars (plan P1) --------------------------------------------------

    KLINE_15M = 7
    BAR_MINUTES = 15

    def _bars_from_rows(self, rows: list[dict], ticker: str) -> list[Bar]:
        """time_key is the bar END (verified live: a regular session's first
        15-min bar is stamped 09:45 ET, its last 16:00 ET). A row without an
        exchange timestamp or a usable close is dropped, never fabricated."""
        now = now_utc()
        by_end: dict[datetime, Bar] = {}
        for row in rows:
            ts_ms = _opt_num(row.get("time_key"))
            close = _num(_pick(row, "close_price", "close"), None)
            if not ts_ms or close is None or close <= 0:
                log.warning("kline row for %s missing time_key/close — skipped", ticker)
                continue
            end = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
            by_end[end] = Bar(
                ticker=ticker,
                start=end - timedelta(minutes=self.BAR_MINUTES),
                end=end,
                open=_num(_pick(row, "open_price", "open"), close),
                high=_num(_pick(row, "high_price", "high"), close),
                low=_num(_pick(row, "low_price", "low"), close),
                close=close,
                volume=_num(row.get("volume")),
                turnover=_num(row.get("turnover")),
                completed=end <= now,
                period_minutes=self.BAR_MINUTES,
            )
        return [by_end[end] for end in sorted(by_end)]

    def get_cur_bars(self, ticker: str, num: int = 30, *, autype: int = 1,
                     extended_time: int = 0) -> list[Bar]:
        data = self._call("quote_cur_kline", {
            "symbol": _us_code(ticker), "num": max(1, min(int(num), 370)),
            "ktype": self.KLINE_15M, "autype": int(autype),
            "extended_time": int(extended_time),
        })
        return self._bars_from_rows(data.get("kline_list") or [], ticker)

    def get_history_bars(self, ticker: str, *, end: date, start: date | None = None,
                         num: int = 370, autype: int = 1,
                         extended_time: int = 0) -> list[Bar]:
        args = {
            "symbol": _us_code(ticker), "end": end.isoformat(),
            "num": max(1, min(int(num), 370)), "ktype": self.KLINE_15M,
            "autype": int(autype), "extended_time": int(extended_time),
        }
        if start is not None:
            args["start"] = start.isoformat()
        data = self._call("quote_history_kline", args)
        return self._bars_from_rows(data.get("kline_list") or [], ticker)

    def get_order_book(self, ticker: str) -> OrderBook:
        """Top of book across exchanges (US LV3 returns NASDAQ/ARCA separately).
        Best bid = highest bid, best ask = lowest ask. Missing depth ⇒ None."""
        data = self._call("quote_order_book", {"code": _us_code(ticker), "num": 1})
        entries = data if isinstance(data, list) else [data]
        bid: float | None = None
        ask: float | None = None
        ts_ms = 0.0
        for entry in entries:
            if _plain_ticker(str(entry.get("code") or "")) != ticker:
                continue
            for book in entry.get("books") or []:
                bids = book.get("bid_list") or []
                asks = book.get("ask_list") or []
                if bids:
                    price = _opt_num(bids[0].get("price"))
                    if price is not None and price > 0:
                        bid = price if bid is None else max(bid, price)
                if asks:
                    price = _opt_num(asks[0].get("price"))
                    if price is not None and price > 0:
                        ask = price if ask is None else min(ask, price)
                ts_ms = max(ts_ms, _num(book.get("exchange_data_time_ms")))
        return OrderBook(
            ticker=ticker, bid=bid, ask=ask,
            timestamp=(datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
                       if ts_ms else now_utc()),
        )

    # -- orders ------------------------------------------------------------------

    def submit_order(self, req: OrderRequest) -> OrderStatus:
        market_order = req.order_type == "market"
        args = {
            "acc_id": self._acc(),
            "market": self._market_or_fail(),
            "symbol": _us_code(req.ticker),
            "order_type": 3 if market_order else 1,
            "order_side": 1 if req.side == "buy" else 2,
            "qty": _qty_str(req.quantity),
            "text": req.client_order_id,  # stored; gate 2 checks the echo
            "order_trade_time_type": 2 if req.extended_hours else 0,
        }
        if not market_order:
            args["price"] = _qty_str(float(req.limit_price or 0.0))
        data = self._call("sim_trade_input_order", args)
        if data.get("need_order_confirm"):
            # Never silently complete a confirmation-required order.
            raise BrokerError(
                f"place_order for {req.client_order_id} requires manual confirmation")
        order_id = _pick(data, "order_id", "orderId", "id")
        if order_id in (None, ""):
            raise BrokerError(f"place_order returned no order id: {data}")
        return OrderStatus(
            client_order_id=req.client_order_id,
            broker_order_id=str(order_id),
            state="submitted",
            remaining_qty=req.quantity,
            raw=data,
        )

    def _orders(self) -> list[dict]:
        end_us = int(now_utc().timestamp() * 1_000_000)
        begin_us = end_us - 30 * 24 * 3600 * 1_000_000
        rows: list[dict] = []
        next_key = ""
        for _ in range(20):  # bounded pagination; older pages are irrelevant here
            args = {"acc_id": self._acc(), "market": self._market_or_fail(),
                    "time_begin": begin_us, "time_end": end_us, "page_size": 100}
            if next_key:
                args["next_key"] = next_key
            data = self._call("sim_trade_history_order_list", args)
            rows.extend(data.get("orders") or [])
            page = data.get("pagination") or {}
            next_key = str(page.get("next_key") or "")
            if not page.get("has_more") or next_key in ("", "0"):
                break
        return rows

    def _find_order(self, client_order_id: str) -> dict:
        matches = [row for row in self._orders()
                   if str(_pick(row, "text", "remark", "client_order_id") or "")
                   == client_order_id]
        if not matches:
            raise BrokerError(f"order not found by client id {client_order_id!r} "
                              "(gate 2 fallback: intent-ledger reconciliation)")
        return matches[-1]

    def _find_by_broker_id(self, broker_order_id: str) -> dict | None:
        for row in self._orders():
            if str(_pick(row, "order_id", "orderId", "id") or "") == broker_order_id:
                return row
        return None

    def _map_state(self, row: dict) -> str:
        status = _pick(row, "order_status", "status", "order_state")
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = None
        if code is not None and code in _NUM_STATE_MAP:
            return _NUM_STATE_MAP[code]
        return _STATE_MAP.get(str(status or "").upper(), "unknown")

    def _row_to_status(self, row: dict, client_order_id: str) -> OrderStatus:
        qty = _num(_pick(row, "qty", "quantity", "order_qty"))
        filled = _num(_pick(row, "cum_qty", "dealt_qty", "filled_qty",
                            "filled_quantity", "executed_qty"))
        state = self._map_state(row)
        if qty > 0 and filled >= qty:
            state = "filled"
        elif filled > 0 and state in ("submitted", "unknown"):
            state = "partially_filled"
        return OrderStatus(
            client_order_id=client_order_id,
            broker_order_id=str(_pick(row, "order_id", "orderId", "id") or ""),
            state=state,
            filled_qty=filled,
            remaining_qty=max(qty - filled, 0.0),
            avg_fill_price=_opt_num(_pick(row, "avg_fill_price", "dealt_avg_price",
                                          "avg_price", "filled_avg_price")) or None,
            fees=_opt_num(_pick(row, "fee", "total_fee", "fees")),
            raw=row,
        )

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        return self._row_to_status(self._find_order(client_order_id), client_order_id)

    def get_open_orders(self) -> list[OrderStatus]:
        out = []
        for row in self._orders():
            status = self._row_to_status(
                row, str(_pick(row, "text", "remark", "client_order_id") or ""))
            if status.state in ("submitted", "partially_filled"):
                out.append(status)
        return out

    def cancel_order(self, client_order_id: str) -> OrderStatus:
        row = self._find_order(client_order_id)
        order_id = str(_pick(row, "order_id", "orderId", "id"))
        self._call("sim_trade_cancel_order", {
            "acc_id": self._acc(), "market": self._market_or_fail(),
            "order_id": order_id,
        })
        # The cancel response carries only order_id; the cancelled state is
        # only visible on a fresh history read.
        try:
            return self.get_order_status(client_order_id)
        except BrokerError:
            return OrderStatus(client_order_id=client_order_id,
                               broker_order_id=order_id, state="cancelled")

    def cancel_order_by_broker_id(self, broker_order_id: str) -> OrderStatus:
        self._call("sim_trade_cancel_order", {
            "acc_id": self._acc(), "market": self._market_or_fail(),
            "order_id": broker_order_id,
        })
        row = self._find_by_broker_id(broker_order_id)
        if row is None:
            return OrderStatus(client_order_id="", broker_order_id=broker_order_id,
                               state="cancelled")
        return self._row_to_status(
            row, str(_pick(row, "text", "remark", "client_order_id") or ""))

    def modify_order(self, client_order_id: str, quantity: float | None = None,
                     limit_price: float | None = None) -> OrderStatus:
        row = self._find_order(client_order_id)
        qty = quantity if quantity is not None else _num(_pick(row, "qty", "quantity"))
        price = (limit_price if limit_price is not None
                 else _num(_pick(row, "price", "order_price")))
        data = self._call("sim_trade_modify_order", {
            "acc_id": self._acc(), "market": self._market_or_fail(),
            "order_id": str(_pick(row, "order_id", "orderId", "id")),
            "new_qty": _qty_str(qty), "new_price": _qty_str(price),
        })
        if _pick(data, "order_id", "orderId", "id"):
            return self._row_to_status(data, client_order_id)
        return self.get_order_status(client_order_id)

    # -- account -----------------------------------------------------------------

    def get_account(self) -> AccountInfo:
        data = self._call("sim_trade_cash_info", {"acc_id": self._acc()})
        cash = _num(_pick(data, "balance", "cash"))
        return AccountInfo(
            cash=cash,
            equity=_num(_pick(data, "total_asset", "equity"), cash),
            buying_power=_num(_pick(data, "max_power_long", "buying_power"), cash),
            market_val=_num(_pick(data, "mv", "market_val")),
        )

    def get_positions(self) -> list[Position]:
        data = self._call("sim_trade_position_list", {
            "acc_id": self._acc(), "market": self._market_or_fail()})
        out = []
        for row in data.get("positions") or []:
            qty = _num(_pick(row, "qty", "quantity", "current_qty", "position_qty"))
            if qty == 0:
                continue
            out.append(Position(
                ticker=_plain_ticker(str(_pick(row, "symbol", "code") or "")),
                quantity=qty,
                # the live paper backend names these `mv` / `profit` (observed
                # 2026-11-17); market_val 0 would silently under-count the
                # factor concentration cap for held names
                market_val=_num(_pick(row, "market_val", "market_value", "mv")),
                avg_cost=_num(_pick(row, "cost_price", "avg_cost", "average_cost")),
                unrealized_pl=_num(_pick(row, "unrealized_profit", "pl_val",
                                         "unrealized_pl", "profit")),
            ))
        return out

    def get_market_state(self, d: date) -> SessionInfo | None:
        # The endpoint reports the CURRENT state only; other dates belong to the
        # local calendar table (S4), never to a fabricated broker answer.
        if d != now_et().date():
            return None
        data = self._call("quote_market_state", {"code_list": [_us_code("NVDA")]})
        rows = data.get("market_state_list") or []
        if not rows:
            return None
        state = str(rows[0].get("market_state", "")).upper()
        if state in _CLOSED_STATES:
            return SessionInfo(d, is_open=False, source="broker")
        if state in _OPEN_STATES:
            return SessionInfo(d, is_open=True, open_et=REGULAR_OPEN,
                               close_et=REGULAR_CLOSE, source="broker")
        return None


def build_transport(config, secrets) -> MoomooMCPClient:
    """Build the live transport from the effective config + separate secrets."""
    url = config.get("broker.mcp_url")
    if not url:
        raise BrokerError("broker.mcp_url is unset")
    token = secrets.get("qoder_cloud.api_key")
    if not token:
        raise BrokerError(
            "qoder_cloud.api_key is unset — the moomoo MCP proxy needs it as bearer token")
    return MoomooMCPClient(
        MCPClient(url, token),
        acc_id=config.get("broker.paper_acc_id"),
        market_id=config.get("broker.market_id", 100),
        allowed_acc_id=ALLOWED_ACCOUNT_ID,
    )
