"""S1 wrapper tests incl. the smoke boundary: place + cancel a 1-share paper
order through BrokerSession (same code path the live probe uses)."""

import importlib.util
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from moomoo_bot.broker import (
    BrokerError,
    BrokerSession,
    FakeBroker,
    MCPAuthRequired,
    MCPClient,
    MoomooMCPClient,
    NotConnectedError,
    OrderRequest,
    RateLimitError,
    RateLimiter,
)
from moomoo_bot.clock import UTC, now_et
from moomoo_bot.store.schemas import derive_client_order_id


def session(fake=None, **kw):
    fake = fake or FakeBroker()
    s = BrokerSession(fake, sleep=lambda _: None, **kw)
    s.connect()
    return s, fake


def test_smoke_place_and_cancel_one_share():
    s, fake = session()
    cid = derive_client_order_id("smoke-decision", 1)
    q = s.get_quote("NVDA")
    req = OrderRequest("NVDA", "buy", 1, "marketable_limit", cid,
                       limit_price=round(q.price * 0.5, 2))  # rests open
    st = s.submit_order(req)
    assert st.state in ("submitted", "accepted")
    assert st.client_order_id == cid
    assert s.get_order_status(cid).client_order_id == cid
    cancelled = s.cancel_order(cid)
    assert cancelled.state == "cancelled"
    assert s.get_open_orders() == []
    # account untouched by a cancelled order
    assert s.get_account().cash == 10_000.0


def test_market_order_fills_and_updates_positions():
    s, fake = session()
    cid = derive_client_order_id("d", 1)
    st = s.submit_order(OrderRequest("NVDA", "buy", 2, "market", cid))
    assert st.state == "filled" and st.filled_qty == 2
    pos = s.get_positions()
    assert len(pos) == 1 and pos[0].ticker == "NVDA" and pos[0].quantity == 2
    acct = s.get_account()
    assert acct.cash == pytest.approx(10_000 - 2 * 100.0)
    assert acct.equity == pytest.approx(10_000.0)


def test_duplicate_client_id_rejected():
    s, fake = session()
    cid = derive_client_order_id("d", 1)
    req = OrderRequest("NVDA", "buy", 1, "market", cid)
    s.submit_order(req)
    with pytest.raises(BrokerError, match="duplicate"):
        s.submit_order(req)


def test_order_request_linkage_fields_default_to_legacy_values():
    req = OrderRequest("NVDA", "buy", 1, "market", "c1")
    assert req.trade_id is None and req.leg is None
    assert req.trigger_price is None and req.trigger_basis is None
    assert req.protection_mode is None and req.reduce_only is False


def test_duplicate_gate_failure_mode_detectable():
    # gate-2 fail world: duplicates NOT rejected — S11 must reconcile instead.
    # Both submissions must survive (keyed by broker id) even though each fill
    # already moved cash/positions; overwriting the first record would hide it.
    fake = FakeBroker(rejects_duplicates=False)
    s, _ = session(fake)
    cid = derive_client_order_id("d", 1)
    req = OrderRequest("NVDA", "buy", 1, "market", cid)  # fills immediately
    st1 = s.submit_order(req)
    st2 = s.submit_order(req)  # no error: this is exactly why gate 2 matters
    assert fake.submit_count == 2
    assert st1.broker_order_id != st2.broker_order_id
    assert len(fake._orders) == 2  # both orders kept
    assert fake.get_account().cash == pytest.approx(10_000 - 2 * 100.0)
    pos = fake.get_positions()
    assert len(pos) == 1 and pos[0].quantity == 2
    # client-id lookup returns the most recent submission
    assert s.get_order_status(cid).broker_order_id == st2.broker_order_id


def test_duplicate_resting_orders_all_open():
    fake = FakeBroker(rejects_duplicates=False)
    s, _ = session(fake)
    cid = derive_client_order_id("d", 1)
    req = OrderRequest("NVDA", "buy", 1, "marketable_limit", cid, limit_price=50.0)
    st1 = s.submit_order(req)
    st2 = s.submit_order(req)
    opens = s.get_open_orders()
    assert len(opens) == 2
    assert {o.broker_order_id for o in opens} == {st1.broker_order_id, st2.broker_order_id}
    assert fake.get_account().cash == 10_000.0  # resting, not filled


def test_fractional_gate_both_outcomes():
    s, _ = session(FakeBroker(supports_fractional=False))
    with pytest.raises(BrokerError, match="fractional"):
        s.submit_order(OrderRequest("NVDA", "buy", 0.5, "market", "c1"))
    s2, _ = session(FakeBroker(supports_fractional=True))
    st = s2.submit_order(OrderRequest("NVDA", "buy", 0.5, "market", "c1"))
    assert st.state == "filled"


def test_fee_reporting_gate_both_outcomes():
    s, _ = session(FakeBroker(reports_fees=True, fee_per_order=1.0))
    st = s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))
    assert st.fees == 1.0
    s2, _ = session(FakeBroker(reports_fees=False))
    st2 = s2.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))
    assert st2.fees is None


def test_modify_order():
    s, _ = session()
    req = OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0)
    s.submit_order(req)
    st = s.modify_order("c1", limit_price=55.0)
    assert st.state in ("accepted", "submitted")
    s2, _ = session(FakeBroker(supports_modify=False))
    s2.submit_order(req)
    with pytest.raises(BrokerError, match="modify not supported"):
        s2.modify_order("c1", limit_price=55.0)


def test_gateway_drop_fails_closed_then_recovers():
    fake = FakeBroker()
    s, _ = session(fake)
    s.get_quote("NVDA")
    fake.drop_connection()
    # reconnect succeeds on first backoff step (sleep stubbed)
    q = s.get_quote("NVDA")
    assert q.ticker == "NVDA"
    assert s.connected


def test_gateway_down_exhausted_backoff_fails_closed():
    class DeadBroker(FakeBroker):
        def connect(self):
            raise NotConnectedError("still down")

    fake = DeadBroker()
    fake._connected = True  # was up, then died
    s = BrokerSession(fake, sleep=lambda _: None)
    fake.drop_connection()
    with pytest.raises(NotConnectedError):
        s.get_account()
    assert not s.connected


def test_rate_limiter_throttles():
    import time

    rl = RateLimiter({"order": (2, 0.2)})
    s = BrokerSession(FakeBroker(), rate_limiter=rl)
    s.connect()
    t0 = time.monotonic()
    for i in range(3):
        s.submit_order(OrderRequest("NVDA", "buy", 1, "market", f"c{i}"))
    assert time.monotonic() - t0 >= 0.15  # third call waited for the window


def test_market_state_via_wrapper():
    from datetime import date

    s, _ = session()
    info = s.get_market_state(date(2026, 11, 17))
    assert info is not None and info.is_open
    assert s.get_market_state(date(2026, 12, 25)).is_open is False


# -- fix 1: never retry submit/modify after a mid-call drop ----------------------

def test_submit_not_retried_after_midcall_drop():
    class AcceptThenDrop(FakeBroker):
        def submit_order(self, req):
            super().submit_order(req)  # accepts + fills, moves cash
            raise NotConnectedError("response lost after acceptance")

    fake = AcceptThenDrop()
    s = BrokerSession(fake, sleep=lambda _: None)
    s.connect()
    cid = derive_client_order_id("d", 1)
    with pytest.raises(NotConnectedError):
        s.submit_order(OrderRequest("NVDA", "buy", 1, "market", cid))
    assert fake.submit_count == 1  # never retried ⇒ no double submission
    assert fake.get_account().cash == pytest.approx(10_000 - 100.0)  # debited once
    assert not s.connected


def test_modify_not_retried_after_midcall_drop():
    class DropOnModify(FakeBroker):
        def __init__(self):
            super().__init__()
            self.modify_calls = 0

        def modify_order(self, *a, **k):
            self.modify_calls += 1
            raise NotConnectedError("lost")

    fake = DropOnModify()
    s = BrokerSession(fake, sleep=lambda _: None)
    s.connect()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    with pytest.raises(NotConnectedError):
        s.modify_order("c1", limit_price=150.0)
    assert fake.modify_calls == 1
    assert not s.connected


def test_cancel_retries_once_after_reconnect():
    class DropOnce(FakeBroker):
        def __init__(self):
            super().__init__()
            self._dropped = False

        def cancel_order(self, cid):
            if not self._dropped:
                self._dropped = True
                self.drop_connection()
                raise NotConnectedError("dropped")
            return super().cancel_order(cid)

    fake = DropOnce()
    s = BrokerSession(fake, sleep=lambda _: None)
    s.connect()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    st = s.cancel_order("c1")  # drop → reconnect → retry succeeds (cancel is safe)
    assert st.state == "cancelled"


# -- fix 14: backoff skips the trailing sleep -----------------------------------

def test_reconnect_backoff_skips_trailing_sleep():
    class DeadBroker(FakeBroker):
        def connect(self):
            raise NotConnectedError("still down")

    sleeps = []
    s = BrokerSession(DeadBroker(), backoff_seconds=[1, 2, 5], sleep=sleeps.append)
    assert s.reconnect() is False
    assert sleeps == [1, 2]  # no wasted 5s sleep after the final attempt


# -- fix 5: cancel by broker id (echo-independent cleanup fallback) -------------

def test_cancel_order_by_broker_id():
    s, _ = session()
    st = s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    cancelled = s.cancel_order_by_broker_id(st.broker_order_id)
    assert cancelled.state == "cancelled"
    assert s.get_open_orders() == []


# -- fix 13: modify validation + re-evaluate fill -------------------------------

def test_modify_fractional_rejected_when_unsupported():
    s, _ = session(FakeBroker(supports_fractional=False))
    s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    with pytest.raises(BrokerError, match="fractional"):
        s.modify_order("c1", quantity=0.5)


def test_modify_negative_qty_rejected():
    s, _ = session()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    with pytest.raises(BrokerError, match="positive"):
        s.modify_order("c1", quantity=-1)


def test_modify_to_marketable_fills():
    s, fake = session()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1", limit_price=50.0))
    st = s.modify_order("c1", limit_price=150.0)  # >= 100 market price ⇒ marketable
    assert st.state == "filled" and st.filled_qty == 1
    assert fake.get_account().cash == pytest.approx(10_000 - 100.0)


# -- missing coverage: rejection paths + limiter timeout ------------------------

def test_sell_without_position_rejected():
    s, _ = session()
    st = s.submit_order(OrderRequest("NVDA", "sell", 1, "market", "c1"))
    assert st.state == "rejected"
    assert s.get_account().cash == 10_000.0


def test_insufficient_cash_buy_rejected():
    s, _ = session(FakeBroker(cash=50.0))
    st = s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))  # 100 > 50
    assert st.state == "rejected"
    assert s.get_account().cash == 50.0


def test_cancel_terminal_rejected():
    s, _ = session()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))  # filled
    with pytest.raises(BrokerError, match="terminal"):
        s.cancel_order("c1")


def test_modify_terminal_rejected():
    s, _ = session()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))  # filled
    with pytest.raises(BrokerError, match="cannot modify"):
        s.modify_order("c1", limit_price=150.0)


def test_limiter_timeout_raises():
    rl = RateLimiter({"order": (1, 100.0)})  # one slot per 100s window
    s = BrokerSession(FakeBroker(), rate_limiter=rl)
    s.connect()
    s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c1"))  # takes the slot
    with pytest.raises(RateLimitError):  # limiter waits stay in the BrokerError contract
        s.submit_order(OrderRequest("NVDA", "buy", 1, "market", "c2"))  # wait > 60s deadline


# -- MoomooMCPClient mapping (stubbed MCP transport) ----------------------------

PIN = "5829978"         # broker.paper_acc_id: the Moomoo x Qoder challenge book
OTHER_BOOK = "5827152"  # generic US paper account on the same login; untouched


def _accounts(pin_market: int = 100):
    return {"ret_code": 0, "data": {"accounts": [
        {"account_id": OTHER_BOOK, "account_title": "US Margin Account [Paper Trading]",
         "market_id": 100},
        {"account_id": PIN, "account_title": "Moomoo x Qoder AI Paper Trading Agent Challenge",
         "market_id": pin_market},
    ]}}


class StubMCP:
    """Stands in for MCPClient: records tool calls and serves canned data."""

    def __init__(self, results):
        self.results = results
        self.calls: list[tuple[str, dict]] = []
        self._initialized = False

    def initialize(self):
        self._initialized = True

    def close(self):
        self._initialized = False

    def is_connected(self):
        return self._initialized

    def call(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        value = self.results[name]
        return value(arguments or {}) if callable(value) else value


def _client(results, *, acc_id=PIN, market_id=100):
    return MoomooMCPClient(StubMCP(results), acc_id=acc_id, market_id=market_id)


def test_connect_verifies_the_pinned_account_and_market():
    client = _client({"sim_trade_account_list": _accounts()})
    client.connect()
    assert client.is_connected()


def test_connect_refuses_an_unknown_pin():
    client = _client({"sim_trade_account_list": _accounts()}, acc_id="999")
    with pytest.raises(BrokerError, match="not among this login"):
        client.connect()


def test_connect_refuses_market_mismatch():
    client = _client({"sim_trade_account_list": _accounts(pin_market=1)})
    with pytest.raises(BrokerError, match="market 1 account"):
        client.connect()


def test_allowed_account_lock_accepts_the_allowed_book():
    client = MoomooMCPClient(StubMCP({"sim_trade_account_list": _accounts()}),
                             acc_id=PIN, allowed_acc_id=PIN)
    client.connect()
    assert client.is_connected()


def test_allowed_account_lock_refuses_any_other_book_before_any_call():
    mcp = StubMCP({"sim_trade_account_list": _accounts(),
                   "sim_trade_input_order": {"ret_code": 0, "data": {"order_id": "O1"}}})
    client = MoomooMCPClient(mcp, acc_id=OTHER_BOOK, allowed_acc_id=PIN)
    with pytest.raises(BrokerError, match="not the allowed account"):
        client.connect()
    assert not client.is_connected()
    with pytest.raises(BrokerError, match="not the allowed account"):
        client.submit_order(OrderRequest("NVDA", "buy", 1, "market", "cid"))
    assert mcp.calls == []


def test_try_acquire_never_waits_and_soft_read_reports_no_quota():
    rl = RateLimiter({"quote": (1, 100.0)})
    assert rl.try_acquire("quote") is True
    assert rl.try_acquire("quote") is False  # no sleep, no extra slot
    fake = FakeBroker()
    session = BrokerSession(fake, rate_limiter=RateLimiter({"quote": (1, 100.0)}),
                            sleep=lambda _: pytest.fail("soft read must not sleep"))
    session.connect()
    assert session.try_get_index_snapshots(["SPX"]) == []
    with pytest.raises(RateLimitError):
        session.try_get_index_snapshots(["SPX"])
    fake.drop_connection()
    with pytest.raises(NotConnectedError):
        session.try_search_economic_calendar("CPI")
    assert not fake.is_connected()  # no supervised reconnect on the soft path


def test_soft_read_penalizes_a_real_broker_rate_limit():
    class Flaky(FakeBroker):
        def search_economic_calendar(self, *a, **kw):
            raise RateLimitError("quota spent")

    rl = RateLimiter({"quote": (5, 100.0)})
    session = BrokerSession(Flaky(), rate_limiter=rl, sleep=lambda _: None)
    session.connect()
    with pytest.raises(RateLimitError):
        session.try_search_economic_calendar("CPI")
    assert rl._penalty["quote"] < 1.0  # -11 cools the shared bucket
    assert rl._cooldown_until <= time.monotonic() + 5.1  # but not the full 30s


def test_index_snapshot_mapping_uses_dotted_codes_and_fails_closed():
    snapshots = {"ret_code": 0, "data": {"snapshot_list": [
        {"code": "US..SPX", "update_time": 1763742600000, "last_price": 6800.0,
         "prev_close_price": 6750.0, "open_price": 6760.0, "high_price": 6810.0,
         "low_price": 6740.0, "volume": 123.0, "amplitude": 1.04,
         "close_price_20day": 6700.0, "close_price_60day": 6600.0,
         "highest52weeks_price": 6900.0, "lowest52weeks_price": 5100.0,
         "index_raise_count": 320, "index_fall_count": 150, "index_equal_count": 10},
        {"code": "US..VIX", "last_price": 16.0},  # no timestamp -> dropped
    ]}}
    mcp = StubMCP({**{"sim_trade_account_list": _accounts()},
                   "quote_market_snapshot": snapshots})
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    rows = client.get_index_snapshots(["SPX", "VIX"])
    assert [r.ticker for r in rows] == ["SPX"]
    spx = rows[0]
    assert mcp.calls[-1] == ("quote_market_snapshot",
                             {"code_list": ["US..SPX", "US..VIX"]})
    assert spx.change_pct == pytest.approx(0.7407, abs=1e-3)
    assert spx.ma_pct[20] == pytest.approx(1.4925, abs=1e-3)
    assert spx.raise_count == 320 and spx.fall_count == 150
    assert spx.timestamp == datetime.fromtimestamp(1763742600, tz=UTC)


def test_calendar_search_maps_rows_and_returns_pagination():
    body = {"ret_code": 0, "pagination": {"has_more": True, "next_key": "30"},
            "data": [
        {"unique_id": "evt-1", "event_text": "<em>US</em> CPI",
         "country": "United States", "star": "2", "event_time": 1763735400,
         "previous": "3.2", "predictive": "3.0", "announce": "3.1", "unit": "%"},
        {"unique_id": "evt-2", "event_text": "US CPI Core",
         "country": "United States", "star": 3, "event_time": 1763735460,
         "previous": 0, "predictive": 0.1, "announce": 0, "unit": "%"},
        {"event_text": "no timestamp", "country": "United States"},
    ]}
    mcp = StubMCP({**{"sim_trade_account_list": _accounts()},
                   "quote_economic_calendar_search": body})
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    rows, next_key = client.search_economic_calendar("CPI", next_key="page1")
    assert mcp.calls[-1] == ("quote_economic_calendar_search",
                             {"keyword": "CPI", "search_type": 1, "limit": 30,
                              "next_key": "page1"})
    assert next_key == "30"
    assert len(rows) == 2
    assert rows[0].name == "US CPI" and rows[0].actual == "3.1"
    assert rows[0].consensus == "3.0" and rows[0].importance == 2
    assert rows[0].event_time == datetime.fromtimestamp(1763735400, tz=UTC)
    # a numeric zero is a real print, not a missing one
    assert rows[1].actual == "0" and rows[1].previous == "0"


def test_calendar_search_treats_minus_one_as_last_page():
    body = {"ret_code": 0, "pagination": {"has_more": False, "next_key": "-1"},
            "data": [{"event_text": "Core PCE", "country": "United States",
                      "star": 3, "event_time": 1763735400}]}
    client = MoomooMCPClient(StubMCP({"quote_economic_calendar_search": body}),
                             acc_id=PIN, market_id=100)
    rows, next_key = client.search_economic_calendar("PCE")
    assert len(rows) == 1 and next_key is None


def test_build_transport_always_locks_to_the_allowed_account():
    from moomoo_bot.broker import build_transport
    from moomoo_bot.broker.moomoo_mcp import ALLOWED_ACCOUNT_ID
    config = {"broker.mcp_url": "https://example.invalid/mcp",
              "broker.paper_acc_id": "5828025", "broker.market_id": 100,
              "broker.allowed_acc_id": "5828025"}
    client = build_transport(config, {"qoder_cloud.api_key": "token"})
    assert ALLOWED_ACCOUNT_ID == "5830191"
    assert client.allowed_acc_id == ALLOWED_ACCOUNT_ID
    with pytest.raises(BrokerError, match="not the allowed account"):
        client.connect()


def test_unpinned_client_sends_nothing():
    mcp = StubMCP({})
    client = MoomooMCPClient(mcp)
    with pytest.raises(BrokerError, match="paper_acc_id is unset"):
        client.submit_order(OrderRequest("NVDA", "buy", 1, "market", "cid"))
    assert mcp.calls == []


def test_submit_payload_is_scoped_and_paper_only():
    mcp = StubMCP({
        "sim_trade_account_list": _accounts(),
        "sim_trade_input_order": {"ret_code": 0, "data": {"order_id": "O1"}},
    })
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client.connect()
    st = client.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "cid",
                                          limit_price=140.5))
    assert st.broker_order_id == "O1" and st.state == "submitted"
    name, args = mcp.calls[-1]
    assert name == "sim_trade_input_order"
    assert args["acc_id"] == PIN and args["market"] == 100
    assert args["symbol"] == "US.NVDA" and args["order_type"] == 1
    assert args["order_side"] == 1 and args["qty"] == "1"
    assert args["price"] == "140.5" and args["text"] == "cid"


def test_market_order_omits_price():
    mcp = StubMCP({
        "sim_trade_account_list": _accounts(),
        "sim_trade_input_order": {"ret_code": 0, "data": {"order_id": "O1"}},
    })
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client.connect()
    client.submit_order(OrderRequest("NVDA", "sell", 2, "market", "cid"))
    args = mcp.calls[-1][1]
    assert args["order_type"] == 3 and args["order_side"] == 2 and "price" not in args


def test_confirmation_required_fails_closed():
    mcp = StubMCP({
        "sim_trade_account_list": _accounts(),
        "sim_trade_input_order": {"ret_code": 0,
                                  "data": {"need_order_confirm": True, "order_id": "O1"}},
    })
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client.connect()
    with pytest.raises(BrokerError, match="manual confirmation"):
        client.submit_order(OrderRequest("NVDA", "buy", 1, "market", "cid"))


def test_quote_uses_exchange_epoch_ms():
    mcp = StubMCP({"quote_stock_quote": {"ret_code": 0, "data": {"quote_list": [
        {"code": "US.NVDA", "last_price": 156.14, "volume": 333822062,
         "data_time": 1794862800744}]}}})
    q = MoomooMCPClient(mcp).get_quote("NVDA")
    assert q.price == 156.14 and q.volume == 333822062
    assert q.timestamp == datetime.fromtimestamp(1794862800744 / 1000, tz=UTC)


def test_quote_without_timestamp_fails_closed():
    mcp = StubMCP({"quote_stock_quote": {"ret_code": 0, "data": {"quote_list": [
        {"code": "US.NVDA", "last_price": 156.14}]}}})
    with pytest.raises(BrokerError, match="no exchange timestamp"):
        MoomooMCPClient(mcp).get_quote("NVDA")


def test_batch_quote_maps_all_rows_in_one_call():
    mcp = StubMCP({"quote_stock_quote": {"ret_code": 0, "data": {"quote_list": [
        {"code": "US.NVDA", "last_price": 153.595, "volume": 247593501,
         "data_time": 1794944821779},
        {"code": "US.AMD", "last_price": 491.2105, "volume": 24171563,
         "data_time": 1794944821317}]}}})
    quotes = MoomooMCPClient(mcp).get_quotes(["NVDA", "AMD"])
    assert [q.ticker for q in quotes] == ["NVDA", "AMD"]
    assert (quotes[0].price, quotes[1].price) == (153.595, 491.2105)
    assert mcp.calls[-1][1]["code_list"] == ["US.NVDA", "US.AMD"]


def test_account_and_positions_mapping():
    mcp = StubMCP({
        "sim_trade_account_list": _accounts(),
        "sim_trade_cash_info": {"ret_code": 0, "data": {
            "balance": "100000", "total_asset": "100500",
            "max_power_long": "200000", "mv": "500"}},
        "sim_trade_position_list": {"ret_code": 0, "data": {"positions": [
            {"symbol": "US.NVDA", "qty": "2", "market_value": "312.28",
             "cost_price": "150", "unrealized_profit": "12.28"},
            {"symbol": "US.TSLA", "qty": "0"},
            # the live paper book names market value / P&L differently
            {"symbol": "NVDA", "qty": "13", "qty_avbl": "13", "mv": "1999.205",
             "cost_price": "153.63", "cur_price": "153.785", "profit": "2.015",
             "unrealized_profit": None}]}},
    })
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client.connect()
    account = client.get_account()
    assert (account.cash, account.equity) == (100000.0, 100500.0)
    assert (account.buying_power, account.market_val) == (200000.0, 500.0)
    positions = client.get_positions()
    assert len(positions) == 2
    p = positions[0]
    assert (p.ticker, p.quantity) == ("NVDA", 2.0)
    assert (p.market_val, p.avg_cost, p.unrealized_pl) == (312.28, 150.0, 12.28)
    live = positions[1]
    assert (live.market_val, live.avg_cost, live.unrealized_pl) == (1999.205, 153.63, 2.015)


@pytest.mark.parametrize("raw,expected", [
    ("SUBMITTED", "submitted"), ("WAITING_SUBMIT", "submitted"),
    ("FILLED_ALL", "filled"), ("FILLED_PART", "partially_filled"),
    ("CANCELLED_ALL", "cancelled"), ("CANCELLED_PART", "cancelled"),
    ("FAILED", "rejected"), ("DELETED", "cancelled"), ("EXPIRED", "expired"),
    (2, "submitted"), ("2", "submitted"), (5, "cancelled"), ("5", "cancelled"),
    (7, "unknown"),
    ("SOMETHING_WEIRD", "unknown"), ("", "unknown"),
])
def test_map_state(raw, expected):
    assert MoomooMCPClient(StubMCP({}))._map_state({"order_status": raw}) == expected


def test_order_row_mapping_preserves_partial_fill():
    row = {"order_id": "O1", "order_status": "CANCELLED_PART", "qty": "2",
           "dealt_qty": "1", "dealt_avg_price": "100", "fee": "0.1", "text": "cid"}
    st = MoomooMCPClient(StubMCP({}))._row_to_status(row, "cid")
    assert st.state == "cancelled"
    assert st.filled_qty == 1 and st.remaining_qty == 1
    assert (st.avg_fill_price, st.fees) == (100.0, 0.1)


def test_order_row_absent_fee_maps_to_none():
    row = {"order_id": "O1", "order_status": "FILLED_ALL", "qty": "1", "dealt_qty": "1"}
    st = MoomooMCPClient(StubMCP({}))._row_to_status(row, "cid")
    assert st.fees is None and st.avg_fill_price is None


def test_real_paper_row_working_and_cancelled():
    """Shape captured live 2026-11-17 from sim_trade_history_order_list."""
    base = {"order_id": "3068128", "qty": "1", "cum_qty": "0",
            "avg_fill_price": "0", "price": "100", "text": "smoke-1"}
    working = MoomooMCPClient(StubMCP({}))._row_to_status(base | {"status": 2}, "smoke-1")
    assert working.state == "submitted"
    assert working.filled_qty == 0 and working.remaining_qty == 1
    assert working.avg_fill_price is None and working.fees is None

    cancelled = MoomooMCPClient(StubMCP({}))._row_to_status(base | {"status": 5}, "smoke-1")
    assert cancelled.state == "cancelled"
    assert cancelled.filled_qty == 0 and cancelled.remaining_qty == 1


def test_real_paper_row_fill_derives_state_from_cum_qty():
    """Codes not seen live yet must still resolve from quantities."""
    full = MoomooMCPClient(StubMCP({}))._row_to_status(
        {"order_id": "O1", "status": 4, "qty": "1", "cum_qty": "1",
         "avg_fill_price": "150.2"}, "cid")
    assert full.state == "filled" and full.remaining_qty == 0
    assert full.avg_fill_price == 150.2

    part = MoomooMCPClient(StubMCP({}))._row_to_status(
        {"order_id": "O2", "status": 3, "qty": "2", "cum_qty": "1",
         "avg_fill_price": "100"}, "cid")
    assert part.state == "partially_filled" and part.remaining_qty == 1


def test_cancel_refetches_the_cancelled_state():
    mcp = StubMCP({
        "sim_trade_history_order_list": {"ret_code": 0, "data": {"orders": [
            {"order_id": "3068130", "status": 5, "text": "cid", "qty": "1",
             "cum_qty": "0"}], "pagination": {"has_more": False}}},
        "sim_trade_cancel_order": {"ret_code": 0, "data": {"order_id": "3068130"}},
    })
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client._market = 100
    st = client.cancel_order("cid")
    assert st.state == "cancelled" and st.broker_order_id == "3068130"


def test_open_orders_filters_terminal_rows():
    mcp = StubMCP({"sim_trade_history_order_list": {"ret_code": 0, "data": {"orders": [
        {"order_id": "O1", "order_status": "SUBMITTED", "text": "c1", "qty": "1"},
        {"order_id": "O2", "order_status": "FILLED_ALL", "text": "c2", "qty": "1"}],
        "pagination": {"has_more": False}}}})
    client = MoomooMCPClient(mcp, acc_id=PIN, market_id=100)
    client._market = 100
    opens = client.get_open_orders()
    assert [o.broker_order_id for o in opens] == ["O1"]


def test_market_state_mapping_and_other_dates():
    mcp = StubMCP({"quote_market_state": {"ret_code": 0, "data": {
        "market_state_list": [{"market_state": "TRADING"}]}}})
    client = MoomooMCPClient(mcp, acc_id=PIN)
    today = now_et().date()
    assert client.get_market_state(today + timedelta(days=1)) is None
    assert client.get_market_state(today - timedelta(days=1)) is None
    assert client.get_market_state(today).is_open is True


def test_market_state_after_hours_is_closed():
    mcp = StubMCP({"quote_market_state": {"ret_code": 0, "data": {
        "market_state_list": [{"market_state": "AFTER_HOURS_END"}]}}})
    info = MoomooMCPClient(mcp, acc_id=PIN).get_market_state(now_et().date())
    assert info is not None and info.is_open is False


# -- MCP JSON-RPC client failure modes ------------------------------------------

def test_mcp_auth_required_carries_the_consent_url():
    client = MCPClient("https://example.invalid/mcp", "token")
    with pytest.raises(MCPAuthRequired) as exc:
        client._raise_http(409, json.dumps({
            "error": "connection_authorization_required",
            "action": {"url": "https://auth.example/consent"}}))
    assert exc.value.url == "https://auth.example/consent"


def test_mcp_token_rejected_is_a_plain_broker_error():
    client = MCPClient("https://example.invalid/mcp", "token")
    with pytest.raises(BrokerError, match="401") as exc:
        client._raise_http(401, "")
    assert not isinstance(exc.value, MCPAuthRequired)


def test_mcp_call_unwraps_tool_content():
    client = MCPClient("https://example.invalid/mcp", "token")
    client._session_id, client._initialized = "session", True
    client._post = lambda payload: (None, {"jsonrpc": "2.0", "id": 1, "result": {
        "content": [{"type": "text", "text": '{"ret_code": 0, "data": {"x": 1}}'}]}})
    assert client.call("sim_trade_account_list") == {"ret_code": 0, "data": {"x": 1}}


def test_mcp_call_surfaces_tool_error_content():
    client = MCPClient("https://example.invalid/mcp", "token")
    client._session_id, client._initialized = "session", True
    client._post = lambda payload: (None, {"jsonrpc": "2.0", "id": 1, "result": {
        "isError": True, "content": [{"type": "text", "text": "boom"}]}})
    with pytest.raises(BrokerError, match="boom"):
        client.call("sim_trade_input_order")


# -- probe rewrite smoke: run_gates against FakeBroker --------------------------

def test_probe_run_gates_against_fake_broker(monkeypatch):
    import sys
    spec = importlib.util.spec_from_file_location(
        "probe_gates", Path(__file__).resolve().parents[1] / "scripts" / "probe_gates.py")
    probe = importlib.util.module_from_spec(spec)
    sys.modules["probe_gates"] = probe  # dataclasses resolves annotations via sys.modules
    spec.loader.exec_module(probe)
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)  # skip probe waits

    fake = FakeBroker(supports_fractional=True, reports_fees=True, fee_per_order=1.0)
    # generous limiter so the probe's many calls never throttle (gate 8 bursts the
    # transport directly anyway); keeps the test fast with sleep patched out.
    rl = RateLimiter({"order": (1000, 30.0), "quote": (1000, 30.0)})
    s = BrokerSession(fake, rate_limiter=rl, sleep=lambda _: None)
    s.connect()
    results, notes = probe.run_gates(s)
    assert len(results) == 9
    assert {r.gate for r in results} == set(range(1, 10))
    assert isinstance(notes, list)
    # cleanup always ran: resting probe orders cancelled, probe buys flattened
    assert s.get_open_orders() == []
    assert fake.get_positions() == []


def _load_probe():
    import sys
    spec = importlib.util.spec_from_file_location(
        "probe_gates", Path(__file__).resolve().parents[1] / "scripts" / "probe_gates.py")
    probe = importlib.util.module_from_spec(spec)
    sys.modules["probe_gates"] = probe
    spec.loader.exec_module(probe)
    return probe


def test_probe_cleanup_flattens_fill_after_check():
    # gate-4 race: order fills between the status check and the cancel attempt.
    # Both cancel paths fail (terminal), get_open_orders excludes it — cleanup
    # must still flatten the filled qty instead of leaking a paper position.
    probe = _load_probe()

    class FillBeforeCancel(FakeBroker):
        def cancel_order_by_broker_id(self, bid):
            order = self._get_by_broker_id(bid)
            if order["state"] in ("submitted", "accepted"):
                self._fill(order, self._prices[order["req"].ticker])
            return super().cancel_order_by_broker_id(bid)  # terminal ⇒ raises

    fake = FillBeforeCancel()
    fake.connect()
    st = fake.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1",
                                        limit_price=50.0))  # rests open
    bought, notes = {}, []
    probe._cleanup(fake, [{"client_id": "c1", "broker_id": st.broker_order_id,
                           "ticker": "NVDA"}], bought, "probe-test", notes)
    assert bought == {"NVDA": 1.0}
    assert fake.get_positions() == []  # filled share was sold by the flatten
    assert fake.get_account().cash == pytest.approx(10_000.0)
    assert notes == []


def test_probe_cleanup_notes_unresolvable_order():
    # cancel fails, order invisible in get_open_orders, status unqueryable:
    # nothing can be flattened safely ⇒ record it in the Cleanup findings.
    probe = _load_probe()

    class OpaqueBroker(FakeBroker):
        def cancel_order_by_broker_id(self, bid):
            raise BrokerError("cancel failed")

        def get_open_orders(self):
            return []

        def get_order_status(self, cid):
            raise BrokerError("status unavailable")

    fake = OpaqueBroker()
    fake.connect()
    st = fake.submit_order(OrderRequest("NVDA", "buy", 1, "marketable_limit", "c1",
                                        limit_price=50.0))
    notes = []
    probe._cleanup(fake, [{"client_id": "c1", "broker_id": st.broker_order_id,
                           "ticker": "NVDA"}], {}, "probe-test", notes)
    assert len(notes) == 1 and "unresolved" in notes[0]
    assert fake.get_positions() == []

def test_sensor_row_reads_the_20_session_range():
    client = _client({})
    values = [10, 190000, 3000000000, 120, -150, 220, 480,
              1234, 50000, 2600, 8300, 190000, 25000]
    row = client._sensor_row({
        "code": "US.AAPL", "stock_type": "STOCK",
        "results": [{"res": {"ival": value}} for value in values]})
    assert row.ticker == "AAPL"
    assert row.range_pct == pytest.approx(25.0)
    assert row.amplitude_1d_pct == pytest.approx(1.234)
    assert row.ma20 == pytest.approx(190.0)
    assert client._sensor_row({"code": "US.SONN", "stock_type": "BOND",
                               "results": []}) is None
    assert client._sensor_row({"code": "US.UNK", "results": []}) is None
