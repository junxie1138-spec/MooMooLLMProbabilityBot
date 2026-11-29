"""In-memory fake broker implementing the same transport protocol.

Used for wrapper smoke tests and later failure-injection suites. Gate flags
(rejects_duplicates, supports_fractional, reports_fees, ...) let tests exercise
both outcomes of each S1 verification gate before the live probe runs.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime

from ..calendar import MarketCalendar, SessionInfo
from ..clock import ET, now_utc
from .types import (
    AccountInfo,
    Bar,
    BrokerError,
    EconomicEvent,
    IndexSnapshot,
    InstrumentInfo,
    NotConnectedError,
    OrderBook,
    OrderRequest,
    OrderStatus,
    PlateInfo,
    Position,
    Quote,
    ScreenRow,
)


class FakeBroker:
    def __init__(
        self,
        cash: float = 10_000.0,
        prices: dict[str, float] | None = None,
        *,
        rejects_duplicates: bool = True,
        supports_fractional: bool = False,
        reports_fees: bool = True,
        fee_per_order: float = 0.0,
        supports_extended_hours: bool = False,
        supports_modify: bool = True,
        instruments: dict[str, dict] | None = None,
        spread_bps: float = 5.0,
        allow_short: bool = False,
        now=None,
    ):
        self._cash = cash
        self._prices = prices or {"NVDA": 100.0, "AMD": 120.0, "GOOGL": 170.0,
                                  "MU": 90.0, "TSLA": 240.0}
        self._positions: dict[str, dict] = {}
        self._orders: dict[str, dict] = {}
        self._connected = False
        self._seq = 0
        self.rejects_duplicates = rejects_duplicates
        self.supports_fractional = supports_fractional
        self.reports_fees = reports_fees
        self.fee_per_order = fee_per_order
        self.supports_extended_hours = supports_extended_hours
        self.supports_modify = supports_modify
        self.submit_count = 0
        self._instruments = instruments or {}
        self.instrument_info_fails = False
        self._bars: dict[str, list[Bar]] = {}
        self._books: dict[str, tuple[float | None, float | None]] = {}
        self.spread_bps = spread_bps
        # Paper shorting must be explicitly enabled; the default fake rejects
        # naked sells exactly like the current live capability.
        self.allow_short = allow_short
        self.kline_fails = False
        self.order_book_fails = False
        self.index_fails = False
        self.calendar_fails = False
        self._index_snapshots: dict[str, IndexSnapshot] = {}
        self._calendar_events: list[EconomicEvent] = []
        self._screen_rows: list[ScreenRow] = []
        self._plates: list[PlateInfo] = []
        self._plate_members: dict[str, list[str]] = {}
        self.screen_fails = False
        self._now = now or now_utc

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> None:
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def drop_connection(self) -> None:
        """Failure injection: gateway drops mid-operation."""
        self._connected = False

    def _require_up(self) -> None:
        if not self._connected:
            raise NotConnectedError("fake gateway down")

    # -- quotes ----------------------------------------------------------------

    def set_price(self, ticker: str, price: float) -> None:
        self._prices[ticker] = price

    def subscribe_quotes(self, tickers: list[str]) -> None:
        self._require_up()

    def get_quote(self, ticker: str) -> Quote:
        self._require_up()
        if ticker not in self._prices:
            raise BrokerError(f"no quote for {ticker}")
        return Quote(ticker=ticker, price=self._prices[ticker], volume=1_000_000.0,
                     timestamp=now_utc(), quote_type="synthetic")

    def get_quotes(self, tickers: list[str]) -> list[Quote]:
        self._require_up()
        return [self.get_quote(t) for t in tickers if t in self._prices]

    def set_instrument(self, ticker: str, **fields) -> None:
        """Override eligibility facts for a ticker (type, market_cap, sec_status,
        suspended, lot_size). Unset fields default to an eligible large-cap stock."""
        self._instruments.setdefault(ticker, {}).update(fields)

    def get_instrument_info(self, tickers: list[str]) -> list[InstrumentInfo]:
        self._require_up()
        if self.instrument_info_fails:
            raise BrokerError("instrument snapshot unavailable")
        out = []
        for ticker in tickers:
            if ticker not in self._prices:
                continue  # no row ⇒ eligibility fails closed
            meta = self._instruments.get(ticker, {})
            out.append(InstrumentInfo(
                ticker=ticker,
                instrument_type=meta.get("instrument_type", "stock"),
                market_cap=float(meta.get("market_cap", 10_000_000_000.0)),
                sec_status=meta.get("sec_status", "NORMAL"),
                suspended=bool(meta.get("suspended", False)),
                lot_size=int(meta.get("lot_size", 1)),
                timestamp=now_utc(),
            ))
        return out

    # -- macro backdrop ----------------------------------------------------------

    @staticmethod
    def _index_key(ticker: str) -> str:
        return ticker.split(".")[-1].upper()

    def set_index_snapshot(self, snapshot: IndexSnapshot) -> None:
        self._index_snapshots[self._index_key(snapshot.ticker)] = snapshot

    def get_index_snapshots(self, tickers: list[str]) -> list[IndexSnapshot]:
        self._require_up()
        if self.index_fails:
            raise BrokerError("index snapshot unavailable")
        out = []
        for ticker in tickers:
            snap = self._index_snapshots.get(self._index_key(ticker))
            if snap is not None:
                out.append(snap)
        return out

    def market_snapshot_batch(self, tickers: list[str]) -> list[IndexSnapshot]:
        return self.get_index_snapshots(tickers)

    # -- sensorboard --------------------------------------------------------------

    def set_screen_rows(self, rows: list[ScreenRow]) -> None:
        self._screen_rows = list(rows)

    def set_industry_plates(self, plates: list[PlateInfo],
                            members: dict[str, list[str]]) -> None:
        self._plates = list(plates)
        self._plate_members = {code: list(names) for code, names in members.items()}

    def screen_market_factors_page(self, *, min_price: float, min_market_cap: float,
                                   limit: int = 300, next_key: str = "",
                                   ) -> tuple[list[ScreenRow], str, bool]:
        self._require_up()
        if self.screen_fails:
            raise BrokerError("stock screen unavailable")
        return list(self._screen_rows), "", False

    def list_industry_plates(self, *, market: str = "US",
                             plate_class: str = "INDUSTRY") -> list[PlateInfo]:
        self._require_up()
        return list(self._plates)

    def get_plate_members(self, plate_code: str, *, limit: int = 1000,
                          max_pages: int = 20) -> list[str]:
        self._require_up()
        return list(self._plate_members.get(plate_code, []))

    def set_calendar_events(self, events: list[EconomicEvent]) -> None:
        self._calendar_events = sorted(events, key=lambda e: e.event_time)

    def search_economic_calendar(self, keyword: str, *, search_type: int = 1,
                                 limit: int = 30, next_key: str = "",
                                 ) -> tuple[list[EconomicEvent], str | None]:
        self._require_up()
        if self.calendar_fails:
            raise BrokerError("economic calendar unavailable")
        needle = keyword.lower()
        rows = [e for e in self._calendar_events if needle in e.name.lower()]
        start = int(next_key or 0)
        page = rows[start:start + max(1, int(limit))]
        nxt = start + len(page)
        return page, (str(nxt) if nxt < len(rows) else None)

    # -- intraday bars (plan P1) ---------------------------------------------------

    def set_bars(self, ticker: str, bars: list[Bar]) -> None:
        """Seed the kline history. `completed` is recomputed on read against the
        fake clock, exactly as the live transport does against the exchange."""
        self._bars[ticker] = sorted(bars, key=lambda b: b.end)

    def add_bar(self, ticker: str, bar: Bar) -> None:
        self._bars.setdefault(ticker, []).append(bar)
        self._bars[ticker].sort(key=lambda b: b.end)

    def set_order_book(self, ticker: str, bid: float | None, ask: float | None) -> None:
        self._books[ticker] = (bid, ask)

    def _completed(self, bar: Bar) -> Bar:
        return replace(bar, completed=bar.end <= self._now())

    def get_cur_bars(self, ticker: str, num: int = 30, *, autype: int = 1,
                     extended_time: int = 0) -> list[Bar]:
        self._require_up()
        if self.kline_fails:
            raise BrokerError("kline unavailable")
        bars = self._bars.get(ticker)
        if bars is None:
            raise BrokerError(f"no kline history for {ticker}")
        return [self._completed(b) for b in bars[-max(1, int(num)):]]

    def get_history_bars(self, ticker: str, *, end: date, start: date | None = None,
                         num: int = 370, autype: int = 1,
                         extended_time: int = 0) -> list[Bar]:
        self._require_up()
        if self.kline_fails:
            raise BrokerError("kline unavailable")
        bars = self._bars.get(ticker)
        if bars is None:
            raise BrokerError(f"no kline history for {ticker}")
        out = [b for b in bars
               if b.end.astimezone(ET).date() <= end
               and (start is None or b.end.astimezone(ET).date() >= start)]
        return [self._completed(b) for b in out[-max(1, int(num)):]]

    def get_order_book(self, ticker: str) -> OrderBook:
        self._require_up()
        if self.order_book_fails:
            raise BrokerError("order book unavailable")
        if ticker not in self._prices:
            raise BrokerError(f"no quote for {ticker}")
        bid, ask = self._books.get(ticker, (None, None))
        if bid is None and ask is None:
            half = self._prices[ticker] * self.spread_bps / 20_000.0
            bid, ask = self._prices[ticker] - half, self._prices[ticker] + half
        return OrderBook(ticker=ticker, bid=bid, ask=ask, timestamp=self._now())

    # -- orders ------------------------------------------------------------------

    def submit_order(self, req: OrderRequest) -> OrderStatus:
        self._require_up()
        self.submit_count += 1
        if self.rejects_duplicates and self._find_by_client(req.client_order_id) is not None:
            raise BrokerError(f"duplicate client_order_id {req.client_order_id}")
        if not self.supports_fractional and req.quantity != int(req.quantity):
            raise BrokerError("fractional shares not supported")
        if req.extended_hours and not self.supports_extended_hours:
            raise BrokerError("extended-hours orders not supported")
        if req.quantity <= 0:
            raise BrokerError("quantity must be positive")
        price = self._prices.get(req.ticker)
        if price is None:
            raise BrokerError(f"no quote for {req.ticker}")

        self._seq += 1
        broker_id = f"fake-{self._seq}"
        order = {
            "client_order_id": req.client_order_id, "broker_order_id": broker_id,
            "req": req, "state": "submitted", "filled_qty": 0.0,
            "avg_fill_price": None, "fees": None,
        }
        # Key by broker id and keep EVERY submission: in the gate-2-fail world a
        # duplicate client id must not overwrite a record whose fill already moved
        # cash/positions — S11 reconciliation needs both orders to remain visible.
        self._orders[broker_id] = order

        fill = False
        if req.order_type == "market":
            fill = True
        elif req.order_type == "marketable_limit":
            assert req.limit_price is not None
            fill = (req.side == "buy" and req.limit_price >= price) or (
                req.side == "sell" and req.limit_price <= price)
        if fill:
            exec_price = self.execution_price(req, price)
            if exec_price is None:
                order["state"] = "accepted"  # marketable at the quote, not at the book
            else:
                self._fill(order, exec_price)
        else:
            order["state"] = "accepted"
        return self._status(order)

    def execution_price(self, req: OrderRequest, price: float) -> float | None:
        """Fill price once an order is marketable; None rests it instead. The
        fake fills at the quote — the replay harness crosses the spread here."""
        return price

    def _fill(self, order: dict, price: float) -> None:
        req: OrderRequest = order["req"]
        notional = price * req.quantity
        fee = self.fee_per_order if self.reports_fees else 0.0
        if req.side == "buy":
            pos = self._positions.get(req.ticker)
            if pos is not None and pos["qty"] < 0:
                # buy-to-cover: never cross zero into a long
                if req.quantity > -pos["qty"] or notional + fee > self._cash:
                    order["state"] = "rejected"
                    return
                self._cash -= notional + fee
                pos["qty"] += req.quantity
                if pos["qty"] == 0:
                    del self._positions[req.ticker]
            else:
                if notional + fee > self._cash:
                    order["state"] = "rejected"
                    return
                self._cash -= notional + fee
                pos = self._positions.setdefault(req.ticker, {"qty": 0.0, "cost": 0.0})
                total_cost = pos["cost"] * pos["qty"] + notional
                pos["qty"] += req.quantity
                pos["cost"] = total_cost / pos["qty"]
        else:
            pos = self._positions.get(req.ticker)
            if pos is None and self.allow_short:
                pos = self._positions.setdefault(req.ticker, {"qty": 0.0, "cost": 0.0})
            if pos is None or (pos["qty"] > 0 and pos["qty"] < req.quantity) \
                    or (pos["qty"] < 0 and not self.allow_short):
                # a long position cannot be oversold; a short needs an explicit
                # paper-shorting capability, and no sell may flip a long short
                order["state"] = "rejected"
                return
            if pos["qty"] > 0:
                pos["qty"] -= req.quantity
                if pos["qty"] == 0:
                    del self._positions[req.ticker]
            else:
                # sell-to-open or add to a short: proceeds are credited, and
                # avg_cost tracks the average entry price of the short
                old_short = -pos["qty"]
                new_qty = pos["qty"] - req.quantity
                pos["cost"] = (pos["cost"] * old_short + notional) / (-new_qty)
                pos["qty"] = new_qty
            self._cash += notional - fee
        order["state"] = "filled"
        order["filled_qty"] = req.quantity
        order["avg_fill_price"] = price
        order["fees"] = fee if self.reports_fees else None

    def _status(self, order: dict) -> OrderStatus:
        req: OrderRequest = order["req"]
        return OrderStatus(
            client_order_id=order["client_order_id"],
            broker_order_id=order["broker_order_id"],
            state=order["state"],
            filled_qty=order["filled_qty"],
            remaining_qty=req.quantity - order["filled_qty"],
            avg_fill_price=order["avg_fill_price"],
            fees=order["fees"],
            # same shape as the live client's raw=row.to_dict(): S11 recovery
            # matches orphaned intents on (ticker, side, qty, price, time window)
            raw={"ticker": req.ticker, "side": req.side, "quantity": req.quantity,
                 "order_type": req.order_type, "limit_price": req.limit_price},
        )

    def inject_partial_fill(self, client_order_id: str, qty: float) -> OrderStatus:
        """Failure injection: deal part of an open order, leave the remainder."""
        order = self._get(client_order_id)
        if order["state"] not in ("submitted", "accepted", "partially_filled"):
            raise BrokerError(f"cannot partial-fill order in state {order['state']}")
        req: OrderRequest = order["req"]
        if qty <= 0 or order["filled_qty"] + qty >= req.quantity:
            raise BrokerError("partial fill must leave a remainder")
        price = self._prices[req.ticker]
        notional = price * qty
        remaining = req.quantity - order["filled_qty"]
        if req.side == "buy":
            pos = self._positions.get(req.ticker)
            if pos is not None and pos["qty"] < 0:
                # buy-to-cover: mirror _fill, the order may never exceed the
                # short (a remainder left after crossing zero would flip long)
                if remaining > -pos["qty"] or notional > self._cash:
                    raise BrokerError("cover exceeds the short position")
                self._cash -= notional
                pos["qty"] += qty
                if pos["qty"] == 0:
                    del self._positions[req.ticker]
            else:
                if notional > self._cash:
                    raise BrokerError("insufficient cash for partial fill")
                self._cash -= notional
                pos = self._positions.setdefault(
                    req.ticker, {"qty": 0.0, "cost": 0.0})
                total_cost = pos["cost"] * pos["qty"] + notional
                pos["qty"] += qty
                pos["cost"] = total_cost / pos["qty"]
        else:
            pos = self._positions.get(req.ticker)
            if pos is None and self.allow_short:
                pos = self._positions.setdefault(
                    req.ticker, {"qty": 0.0, "cost": 0.0})
            if pos is None or (pos["qty"] > 0 and remaining > pos["qty"]) \
                    or (pos["qty"] < 0 and not self.allow_short):
                # no sell may oversell a long into a short without the explicit
                # paper-shorting capability, mirroring _fill
                raise BrokerError("insufficient position for partial fill")
            if pos["qty"] > 0:
                pos["qty"] -= qty
                if pos["qty"] == 0:
                    del self._positions[req.ticker]
            else:
                # sell-to-open or add to a short: proceeds are credited, and
                # avg_cost tracks the average entry price of the short
                old_short = -pos["qty"]
                new_qty = pos["qty"] - qty
                pos["cost"] = (pos["cost"] * old_short + notional) / (-new_qty)
                pos["qty"] = new_qty
            self._cash += notional
        prev_qty = order["filled_qty"]
        order["avg_fill_price"] = ((order["avg_fill_price"] or 0.0) * prev_qty
                                   + price * qty) / (prev_qty + qty)
        order["filled_qty"] += qty
        order["state"] = "partially_filled"
        return self._status(order)

    def _find_by_client(self, client_order_id: str) -> dict | None:
        # Most recent submission wins for a client-id lookup (duplicates kept).
        for order in reversed(self._orders.values()):
            if order["client_order_id"] == client_order_id:
                return order
        return None

    def _get(self, client_order_id: str) -> dict:
        self._require_up()
        order = self._find_by_client(client_order_id)
        if order is None:
            raise BrokerError(f"order not found: {client_order_id}")
        return order

    def _get_by_broker_id(self, broker_order_id: str) -> dict:
        self._require_up()
        order = self._orders.get(broker_order_id)
        if order is None:
            raise BrokerError(f"order not found: {broker_order_id}")
        return order

    def _cancel(self, order: dict) -> OrderStatus:
        if order["state"] in ("filled", "rejected", "cancelled", "expired"):
            raise BrokerError(f"cannot cancel terminal order ({order['state']})")
        order["state"] = "cancelled"
        return self._status(order)

    def cancel_order(self, client_order_id: str) -> OrderStatus:
        return self._cancel(self._get(client_order_id))

    def cancel_order_by_broker_id(self, broker_order_id: str) -> OrderStatus:
        return self._cancel(self._get_by_broker_id(broker_order_id))

    def modify_order(self, client_order_id: str, quantity: float | None = None,
                     limit_price: float | None = None) -> OrderStatus:
        order = self._get(client_order_id)
        if not self.supports_modify:
            raise BrokerError("modify not supported")
        if order["state"] not in ("accepted", "submitted", "partially_filled"):
            raise BrokerError(f"cannot modify order in state {order['state']}")
        req: OrderRequest = order["req"]
        new_qty = quantity if quantity is not None else req.quantity
        new_limit = limit_price if limit_price is not None else req.limit_price
        if new_qty <= 0:
            raise BrokerError("quantity must be positive")
        if not self.supports_fractional and new_qty != int(new_qty):
            raise BrokerError("fractional shares not supported")
        order["req"] = OrderRequest(
            ticker=req.ticker, side=req.side, quantity=new_qty,
            order_type=req.order_type, client_order_id=req.client_order_id,
            limit_price=new_limit,
            time_in_force=req.time_in_force, extended_hours=req.extended_hours,
        )
        # A limit modified to marketable must fill now, not rest indefinitely.
        # Only re-evaluate unfilled orders; partial fills keep their dealt qty.
        if order["state"] in ("accepted", "submitted") and req.order_type == "marketable_limit":
            price = self._prices.get(req.ticker)
            if price is not None and new_limit is not None:
                marketable = (req.side == "buy" and new_limit >= price) or (
                    req.side == "sell" and new_limit <= price)
                if marketable:
                    self._fill(order, price)
        return self._status(order)

    def get_order_status(self, client_order_id: str) -> OrderStatus:
        return self._status(self._get(client_order_id))

    def get_open_orders(self) -> list[OrderStatus]:
        self._require_up()
        return [self._status(o) for o in self._orders.values()
                if o["state"] in ("submitted", "accepted", "partially_filled")]

    # -- account -------------------------------------------------------------------

    def get_account(self) -> AccountInfo:
        self._require_up()
        market_val = sum(p["qty"] * self._prices.get(t, p["cost"])
                         for t, p in self._positions.items())
        return AccountInfo(cash=self._cash, equity=self._cash + market_val,
                           buying_power=self._cash, market_val=market_val)

    def get_positions(self) -> list[Position]:
        self._require_up()
        out = []
        for ticker, pos in self._positions.items():
            price = self._prices.get(ticker, pos["cost"])
            out.append(Position(
                ticker=ticker, quantity=pos["qty"], market_val=pos["qty"] * price,
                avg_cost=pos["cost"], unrealized_pl=pos["qty"] * (price - pos["cost"]),
            ))
        return out

    def get_market_state(self, d: date) -> SessionInfo | None:
        self._require_up()
        return MarketCalendar().local_session(d)