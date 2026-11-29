"""P1 tests: completed-bars-only, staleness, the kline wrapper against both the
fake broker and the live-captured payload shape, and additive schema invariants.
"""

from dataclasses import replace
from datetime import date, datetime, timedelta
import time

import pytest

from moomoo_bot.bars import (
    BarRecorder,
    bar_from_payload,
    bar_record_id,
    bar_to_payload,
    common_adjustment_epoch,
    in_regular_session,
    is_stale,
)
from moomoo_bot.baskets import BasketManager, BasketSnapshot, resolve_baskets_path
from moomoo_bot.broker.moomoo_mcp import MoomooMCPClient
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import Bar, BrokerError, InstrumentInfo, OrderBook
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, UTC, parse_utc
from moomoo_bot.competition import CompetitionRules
from moomoo_bot.config import ConfigError
from moomoo_bot.eligibility import evaluate_eligibility, execution_cost_bps
from moomoo_bot.store.schemas import RECORD_TYPES, SchemaError
from helpers import (
    BASKETS_PATH,
    DAY,
    HALF_DAY,
    bar,
    config_with,
    fake_session,
    session_bars,
    store,
)

NOW = DAY.replace(hour=16, minute=0)  # regular close: every bar of the day is complete
LEGACY_TYPES = (
    "feed_item", "extraction", "interpretation", "feature_snapshot",
    "risk_observation", "risk_resolution", "proposal", "decision",
    "decision_transition", "order_intent", "order", "order_transition",
    "thesis", "thesis_update", "quote",
)


def recorder(st=None, cfg=None, fake=None, now=NOW):
    from moomoo_bot.broker.fake import FakeBroker

    st = st if st is not None else store()
    fake = fake if fake is not None else FakeBroker(now=lambda: now)
    session, fake = fake_session(fake)
    rec = BarRecorder(st, session, cfg or config_with(), MarketCalendar(),
                      now=lambda: now)
    return rec, st, fake


# -- completed bars only --------------------------------------------------------

def test_forming_bar_is_never_recorded():
    now = DAY.replace(hour=10, minute=0)
    rec, st, fake = recorder(now=now)
    bars = session_bars("NVDA", DAY)[:3]  # ends 09:45, 10:00, 10:15
    fake.set_bars("NVDA", bars)
    fetched = fake.get_cur_bars("NVDA", 3)
    assert [b.completed for b in fetched] == [True, True, False]
    written = rec.record("NVDA", fetched, now=now)
    assert [b.end.hour * 60 + b.end.minute for b in written] == [9 * 60 + 45, 10 * 60]
    assert all(b.end <= now for b in rec.completed("NVDA", now=now))
    assert st.query(type="bar", subject="NVDA", limit=100).__len__() == 2


def test_forming_bar_cannot_be_smuggled_in_with_completed_true():
    now = DAY.replace(hour=10, minute=0)
    rec, st, _ = recorder(now=now)
    forming = bar("NVDA", now + timedelta(minutes=15), completed=True)
    assert rec.record("NVDA", [forming], now=now) == []
    assert rec.completed("NVDA", now=now) == []


def test_completed_reads_are_bounded_by_now():
    rec, st, _ = recorder()
    rec.record("NVDA", session_bars("NVDA", DAY), now=NOW)
    midday = DAY.replace(hour=12, minute=0)
    bars = rec.completed("NVDA", now=midday)
    assert bars and bars[-1].end <= midday
    assert [b.end for b in bars] == sorted(b.end for b in bars)


def test_stale_bar_is_readable_but_not_fresh():
    rec, st, _ = recorder()
    rec.record("NVDA", session_bars("NVDA", DAY), now=NOW)
    assert rec.fresh("NVDA", now=NOW) is not None
    max_age = rec.max_age_seconds
    later = NOW + timedelta(seconds=max_age + 1)
    assert rec.latest("NVDA", now=later) is not None
    assert rec.fresh("NVDA", now=later) is None
    assert is_stale(rec.latest("NVDA", now=later), later, max_age)


def test_only_regular_session_bars_are_kept():
    rec, st, _ = recorder()
    pre = bar("NVDA", DAY.replace(hour=9, minute=15))
    post = bar("NVDA", DAY.replace(hour=16, minute=30))
    regular = bar("NVDA", DAY.replace(hour=10, minute=0))
    assert not in_regular_session(pre, MarketCalendar())
    assert not in_regular_session(post, MarketCalendar())
    written = rec.record("NVDA", [pre, regular, post], now=NOW)
    assert [b.end for b in written] == [regular.end]


def test_half_day_close_is_respected():
    rec, st, _ = recorder()
    bars = session_bars("NVDA", HALF_DAY)
    assert bars[-1].end == HALF_DAY.replace(hour=13, minute=0)
    late = bar("NVDA", HALF_DAY.replace(hour=15, minute=0))
    written = rec.record("NVDA", [*bars, late], now=HALF_DAY.replace(hour=16))
    assert late not in written
    assert len(written) == len(bars) == 14


def test_wrong_period_is_not_recorded():
    rec, _, _ = recorder()
    five = bar("NVDA", DAY.replace(hour=10, minute=0), minutes=5)
    assert rec.record("NVDA", [five], now=NOW) == []


# -- persistence: additive, idempotent, restart-safe ------------------------------

def test_rerecording_the_same_window_is_idempotent():
    rec, st, _ = recorder()
    bars = session_bars("NVDA", DAY)
    assert len(rec.record("NVDA", bars, now=NOW)) == 26
    assert rec.record("NVDA", bars, now=NOW) == []
    assert len(st.query(type="bar", subject="NVDA", limit=1000)) == 26


def test_restart_does_not_duplicate_or_lose_bars():
    rec, st, _ = recorder()
    bars = session_bars("NVDA", DAY)
    rec.record("NVDA", bars, now=NOW)
    again, _, _ = recorder(st=st)
    assert again.record("NVDA", bars, now=NOW) == []
    assert len(again.completed("NVDA", now=NOW)) == 26


# -- adjustment epochs: the read path is epoch-aware (S1.4) ----------------------

def test_completed_prefers_the_newest_adjustment_epoch():
    now0 = DAY.replace(hour=15, minute=0)
    now1 = DAY.replace(hour=15, minute=30)
    rec, _, _ = recorder(now=now1)
    ends = [DAY.replace(hour=10, minute=m) for m in (0, 15, 30)]
    epoch0 = [bar("NVDA", end, close=100.0) for end in ends]
    epoch1 = [replace(b, open=b.open / 2, high=b.high / 2, low=b.low / 2,
                      close=b.close / 2, adjustment_epoch=1) for b in epoch0]
    assert len(rec.record("NVDA", epoch0, now=now0)) == 3
    assert len(rec.record("NVDA", epoch1, now=now1)) == 3
    got = rec.completed("NVDA", now=now1)
    assert [b.end for b in got] == ends
    assert {b.adjustment_epoch for b in got} == {1}
    assert {b.close for b in got} == {50.0}
    assert common_adjustment_epoch(got) == 1
    latest = rec.latest("NVDA", now=now1)
    assert (latest.end, latest.adjustment_epoch, latest.close) == (ends[-1], 1, 50.0)
    fresh = rec.fresh("NVDA", now=ends[-1] + timedelta(minutes=5))
    assert fresh.adjustment_epoch == 1 and fresh.close == 50.0


def test_full_session_recorded_under_two_epochs_yields_one_bar_per_end():
    rec, _, _ = recorder()
    old = session_bars("NVDA", DAY)
    new = [replace(b, close=b.close / 2, adjustment_epoch=1) for b in old]
    rec.record("NVDA", old, now=DAY.replace(hour=15, minute=0))
    rec.record("NVDA", new, now=NOW)
    got = rec.completed("NVDA", now=NOW)
    assert [b.end for b in got] == [b.end for b in old]
    assert len({b.end for b in got}) == 26
    assert {b.adjustment_epoch for b in got} == {1}
    assert [b.close for b in got] == [b.close for b in new]


def test_limit_is_applied_after_epoch_dedupe():
    rec, _, _ = recorder()
    old = session_bars("NVDA", DAY)
    new = [replace(b, close=b.close / 2, adjustment_epoch=1) for b in old]
    rec.record("NVDA", old, now=DAY.replace(hour=15, minute=0))
    rec.record("NVDA", new, now=NOW)
    got = rec.completed("NVDA", limit=2, now=NOW)
    assert [b.end for b in got] == [b.end for b in old][-2:]
    assert all(b.adjustment_epoch == 1 for b in got)


def test_window_spanning_epochs_has_no_common_epoch():
    now0 = DAY.replace(hour=15, minute=0)
    now1 = DAY.replace(hour=15, minute=30)
    rec, _, _ = recorder(now=now1)
    ends = [DAY.replace(hour=10, minute=m) for m in (0, 15, 30)]
    epoch0 = [bar("NVDA", end) for end in ends]
    epoch1 = [replace(b, adjustment_epoch=1) for b in epoch0[1:]]
    rec.record("NVDA", epoch0, now=now0)
    rec.record("NVDA", epoch1, now=now1)
    got = rec.completed("NVDA", now=now1)
    assert [b.adjustment_epoch for b in got] == [0, 1, 1]
    assert common_adjustment_epoch(got) is None


def test_record_id_returns_the_newest_epoch_record():
    now0 = DAY.replace(hour=15, minute=0)
    now1 = DAY.replace(hour=15, minute=30)
    rec, st, _ = recorder(now=now1)
    end = DAY.replace(hour=10, minute=0)
    old = bar("NVDA", end, close=100.0)
    new = replace(old, close=50.0, adjustment_epoch=1)
    rec.record("NVDA", [old], now=now0)
    rec.record("NVDA", [new], now=now1)
    rid = rec.record_id("NVDA", end)
    assert rid == bar_record_id("NVDA", end, 1, 1)
    assert st.get(rid).payload["close"] == 50.0
    assert rec.record_id("NVDA", end - timedelta(minutes=15)) is None


def test_late_epoch0_backfill_cannot_override_the_newest_epoch():
    # Epoch 1 is recorded FIRST; the stale epoch-0 backfill arrives later and is
    # therefore the newest-recorded row. Both read paths must still pick epoch 1.
    now1 = DAY.replace(hour=15, minute=0)
    now0 = DAY.replace(hour=15, minute=30)
    rec, _, _ = recorder(now=now0)
    ends = [DAY.replace(hour=10, minute=m) for m in (0, 15, 30)]
    epoch1 = [replace(bar("NVDA", end, close=100.0), close=50.0, adjustment_epoch=1)
              for end in ends]
    epoch0 = [bar("NVDA", end, close=100.0) for end in ends]
    assert len(rec.record("NVDA", epoch1, now=now1)) == 3
    assert len(rec.record("NVDA", epoch0, now=now0)) == 3
    got = rec.completed("NVDA", now=now0)
    assert [b.end for b in got] == ends
    assert {b.adjustment_epoch for b in got} == {1}
    assert {b.close for b in got} == {50.0}
    assert rec.record_id("NVDA", ends[0]) == bar_record_id("NVDA", ends[0], 1, 1)
    assert rec.record_id("NVDA", ends[0]) != bar_record_id("NVDA", ends[0], 1, 0)


def test_bar_record_roundtrip_keeps_the_envelope():
    rec, st, _ = recorder()
    original = session_bars("NVDA", DAY)[0]
    rec.record("NVDA", [original], now=NOW)
    record = st.query(type="bar", subject="NVDA", limit=1)[0]
    assert record.effective_at == original.end
    assert record.recorded_at == NOW
    assert record.producer == "bar_recorder"
    assert record.id == bar_record_id("NVDA", original.end, 1)
    restored = bar_from_payload(record.payload)
    assert restored == original
    assert record.payload["session_date"] == "2026-11-16"


def test_payload_is_json_native():
    payload = bar_to_payload(session_bars("NVDA", DAY)[0], autype=1)
    assert all(isinstance(v, (str, int, float, bool)) for v in payload.values())
    assert parse_utc(payload["end"]) == parse_utc(payload["start"]) + timedelta(minutes=15)


def test_schema_addition_is_additive_only():
    assert RECORD_TYPES[:len(LEGACY_TYPES)] == LEGACY_TYPES
    assert set(RECORD_TYPES) - set(LEGACY_TYPES) == {
        "bar", "leaderboard_snapshot", "correlation_snapshot", "digest",
        # v2 probability-entry types (plan S1, PRD §13.1)
        "forecast", "forecast_label", "base_rate_snapshot", "calibration_fit",
        "trade", "trade_transition",
        "discovery_snapshot", "macro_context",
        # universe arrangement v1 (§8.7/§10)
        "plate_registry", "sensor_snapshot", "story_cluster", "story_member",
        "arrangement_run", "arrangement_snapshot", "arrangement_rejection",
        # offline dreaming: runs, proposals, staged/active memory versions
        "dream_run", "dream_proposal", "dream_memory",
        # directional strategy: per-bar scan and idempotent entry intent
        "directional_scan", "entry_decision",
        # optional QCA review of a gate-passing entry
        "portfolio_allocation"}
    st = store()
    for rtype in ("bar", "leaderboard_snapshot", "correlation_snapshot", "digest",
                  "discovery_snapshot"):
        rid = st.append(rtype, {"ticker": "NVDA"}, producer="test", subject="NVDA",
                        effective_at=NOW, recorded_at=NOW)
        rec = st.get(rid)
        assert rec.type == rtype and rec.schema_version == 1
        assert rec.supersedes is None and rec.links == []
    with pytest.raises(SchemaError):
        st.append("not_a_record_type", {}, producer="test")
    st.close()


def test_new_types_obey_the_same_supersede_rules():
    st = store()
    first = st.append("leaderboard_snapshot", {"bar_end": "a"}, producer="test",
                      subject="high_vol", effective_at=NOW)
    second = st.append("leaderboard_snapshot", {"bar_end": "b"}, producer="test",
                       subject="high_vol", effective_at=NOW, supersedes=first)
    assert st.latest("leaderboard_snapshot", "high_vol").id == second
    assert st.is_superseded(first)
    with pytest.raises(Exception):
        st.append("leaderboard_snapshot", {}, producer="test", subject="high_vol",
                  supersedes=first)
    st.close()


# -- sweep / backfill -------------------------------------------------------------

def test_sweep_isolates_a_failing_ticker():
    rec, st, fake = recorder()
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    fake.set_bars("AMD", session_bars("AMD", DAY))
    out = rec.sweep(["NVDA", "AMD", "MU"], now=NOW)
    assert len(out["NVDA"]) == 26 and len(out["AMD"]) == 26
    assert out["MU"] == []  # no kline history ⇒ BrokerError, isolated


def test_sweep_survives_a_kline_outage():
    rec, _, fake = recorder()
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    fake.kline_fails = True
    assert rec.sweep(["NVDA"], now=NOW) == {"NVDA": []}


def test_failed_ticker_is_first_in_the_next_sweep():
    rec, _, fake = recorder()
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    seen = []
    original = fake.get_cur_bars

    def spy(ticker, *a, **kw):
        seen.append(ticker)
        return original(ticker, *a, **kw)

    fake.get_cur_bars = spy
    rec.sweep(["NVDA", "MU"], now=NOW)  # MU has no history: fails
    assert seen == ["NVDA", "MU"]
    seen.clear()
    fake.set_bars("MU", session_bars("MU", DAY))
    out = rec.sweep(["NVDA", "MU"], now=NOW)
    assert seen == ["MU", "NVDA"]  # the quota-starved tail leads the retry
    assert out["MU"]


def test_failed_backfill_is_retried_without_a_restart():
    rec, _, fake = recorder()
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    fake.kline_fails = True
    assert rec.backfill(["NVDA"], end=DAY.date(), now=NOW) == {"NVDA": 0}
    fake.kline_fails = False
    assert rec.retry_backfill(now=NOW)["NVDA"] > 0
    assert rec.retry_backfill(now=NOW) == {}  # recovered names leave the queue


def test_backfill_records_history_and_counts():
    rec, st, fake = recorder()
    bars = session_bars("NVDA", DAY) + session_bars("NVDA", DAY - timedelta(days=3))
    fake.set_bars("NVDA", bars)
    counts = rec.backfill(["NVDA"], end=DAY.date(), now=NOW)
    assert counts["NVDA"] == len(bars)
    assert len(rec.completed("NVDA", now=NOW)) == len(bars)


def test_history_window_filters_by_et_date():
    _, _, fake = recorder()
    older = session_bars("NVDA", DAY - timedelta(days=3))
    today = session_bars("NVDA", DAY)
    fake.set_bars("NVDA", older + today)
    got = fake.get_history_bars("NVDA", end=DAY.date(), start=DAY.date())
    assert [b.end for b in got] == [b.end for b in today]


def test_dollar_volume_groups_by_session():
    rec, _, _ = recorder()
    bars = session_bars("NVDA", DAY, volume=1_000_000.0)
    rec.record("NVDA", bars, now=NOW)
    totals = rec.dollar_volume_by_session("NVDA", sessions=5, now=NOW)
    assert list(totals) == ["2026-11-16"]
    assert totals["2026-11-16"] == pytest.approx(sum(b.turnover for b in bars))


# -- the live kline contract ------------------------------------------------------

class StubMCP:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def initialize(self):
        pass

    def close(self):
        pass

    def is_connected(self):
        return True

    def call(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        return self.results[name]


# Captured live 2026-11-17 from quote_cur_kline(US.NVDA, ktype=7, autype=1).
LIVE_ROWS = [
    {"code": "US.NVDA", "date": 20261116, "time_key": 1794840300000,
     "open_price": 159.015, "high_price": 163.2, "low_price": 158.11,
     "close_price": 162.445, "volume": 40175234, "turnover": 6427059926.663},
    {"code": "US.NVDA", "date": 20261116, "time_key": 1794861000000,
     "open_price": 155.625, "high_price": 155.75, "low_price": 155.18,
     "close_price": 155.5198, "volume": 7766950, "turnover": 1207464138.158},
    {"code": "US.NVDA", "date": 20261116, "time_key": 1794862800000,
     "open_price": 155.435, "high_price": 156.2, "low_price": 155.35,
     "close_price": 156.14, "volume": 37513491, "turnover": 5850112295.275},
]


def test_time_key_is_the_bar_end_not_the_start():
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0, "data": {"kline_list": LIVE_ROWS}}})
    bars = MoomooMCPClient(mcp).get_cur_bars("NVDA", 3)
    first, middle, last = bars
    # A regular session's first 15-min bar covers 09:30–09:45 and is stamped 09:45.
    assert first.start.astimezone(ET).strftime("%H:%M") == "09:30"
    assert first.end.astimezone(ET).strftime("%H:%M") == "09:45"
    assert middle.end.astimezone(ET).strftime("%H:%M") == "15:30"
    assert last.end.astimezone(ET).strftime("%H:%M") == "16:00"
    assert last.close == 156.14 and last.volume == 37513491
    assert last.turnover == pytest.approx(5850112295.275)
    assert all(b.period_minutes == 15 for b in bars)


def test_kline_args_pin_15m_regular_session_forward_adjusted():
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0, "data": {"kline_list": []}}})
    MoomooMCPClient(mcp).get_cur_bars("NVDA", 30)
    name, args = mcp.calls[-1]
    assert name == "quote_cur_kline"
    assert args == {"symbol": "US.NVDA", "num": 30, "ktype": 7, "autype": 1,
                    "extended_time": 0}


def test_kline_num_is_clamped_to_the_api_range():
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0, "data": {"kline_list": []}},
                   "quote_history_kline": {"ret_code": 0, "data": {"kline_list": []}}})
    client = MoomooMCPClient(mcp)
    client.get_cur_bars("NVDA", 9999)
    assert mcp.calls[-1][1]["num"] == 370
    client.get_history_bars("NVDA", end=date(2026, 11, 16), num=0)
    name, args = mcp.calls[-1]
    assert name == "quote_history_kline" and args["num"] == 1
    assert args["end"] == "2026-11-16" and args["ktype"] == 7
    assert "start" not in args


def test_history_start_is_sent_when_given():
    mcp = StubMCP({"quote_history_kline": {"ret_code": 0, "data": {"kline_list": []}}})
    MoomooMCPClient(mcp).get_history_bars("NVDA", end=date(2026, 11, 16),
                                          start=date(2026, 11, 10))
    assert mcp.calls[-1][1]["start"] == "2026-11-10"


def test_kline_row_without_timestamp_or_close_is_dropped():
    rows = [{"code": "US.NVDA", "close_price": 100.0},
            {"code": "US.NVDA", "time_key": 1794862800000, "close_price": 0},
            LIVE_ROWS[2]]
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0, "data": {"kline_list": rows}}})
    bars = MoomooMCPClient(mcp).get_cur_bars("NVDA", 3)
    assert len(bars) == 1 and bars[0].close == 156.14


def test_live_kline_uses_short_field_names():
    # the live MCP backend returns close/open/high/low (observed 2026-11-17)
    rows = [{"code": "US.NVDA", "time_key": 1794861000000, "open": 155.625,
             "high": 155.75, "low": 155.18, "close": 155.5198,
             "volume": 7766950, "turnover": 1207464138.158}]
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0, "data": {"kline_list": rows}}})
    bars = MoomooMCPClient(mcp).get_cur_bars("NVDA", 1)
    assert len(bars) == 1
    assert (bars[0].open, bars[0].close) == (155.625, 155.5198)


def test_duplicate_kline_rows_collapse_to_one_bar():
    mcp = StubMCP({"quote_cur_kline": {"ret_code": 0,
                                       "data": {"kline_list": [LIVE_ROWS[2], LIVE_ROWS[2]]}}})
    assert len(MoomooMCPClient(mcp).get_cur_bars("NVDA", 2)) == 1


def test_kline_ret_code_failure_raises():
    mcp = StubMCP({"quote_cur_kline": {"ret_code": -1, "ret_msg": "no permission"}})
    with pytest.raises(BrokerError, match="no permission"):
        MoomooMCPClient(mcp).get_cur_bars("NVDA", 3)


# Captured live 2026-11-17 from quote_order_book(US.NVDA): data is a LIST, and
# US LV3 returns one book per exchange.
LIVE_BOOK = {"ret_code": 0, "data": [{
    "code": "US.NVDA",
    "books": [
        {"exchange": "NASDAQ", "exchange_data_time_ms": 1794911232940,
         "bid_list": [{"price": 155.33, "volume": 3}],
         "ask_list": [{"price": 155.37, "volume": 2}]},
        {"exchange": "ARCA", "exchange_data_time_ms": 1794911232811,
         "bid_list": [{"price": 155.33, "volume": 13}],
         "ask_list": [{"price": 155.40, "volume": 19}]},
    ]}]}


def test_order_book_takes_the_best_bid_and_ask_across_exchanges():
    book = MoomooMCPClient(StubMCP({"quote_order_book": LIVE_BOOK})).get_order_book("NVDA")
    assert book.bid == 155.33 and book.ask == 155.37
    assert book.spread_bps == pytest.approx(0.04 / 155.35 * 10_000)
    assert book.timestamp == datetime.fromtimestamp(1794911232940 / 1000, tz=UTC)


def test_empty_book_reports_unknown_spread_not_zero():
    mcp = StubMCP({"quote_order_book": {"ret_code": 0, "data": [
        {"code": "US.NVDA", "books": [{"bid_list": [], "ask_list": []}]}]}})
    book = MoomooMCPClient(mcp).get_order_book("NVDA")
    assert book.bid is None and book.ask is None
    assert book.spread_bps is None and book.mid is None


def test_crossed_book_has_no_spread():
    assert OrderBook("NVDA", 101.0, 100.0, NOW).spread_bps is None


def test_fake_book_is_synthetic_but_usable():
    _, fake = fake_session()
    fake.set_price("NVDA", 100.0)
    book = fake.get_order_book("NVDA")
    assert book.spread_bps == pytest.approx(fake.spread_bps)
    fake.set_order_book("NVDA", 99.0, 101.0)
    assert fake.get_order_book("NVDA").spread_bps == pytest.approx(200.0)
    fake.order_book_fails = True
    with pytest.raises(BrokerError):
        fake.get_order_book("NVDA")


# -- session rate-limit budgeting ---------------------------------------------------

def test_market_data_kinds_share_one_broker_quota():
    from moomoo_bot.broker.rate_limit import RateLimiter, rate_limiter_from_config

    class SpyLimiter:
        def __init__(self):
            self.kinds = []

        def acquire(self, kind, timeout=60.0):
            self.kinds.append(kind)

    fake = fake_session()[1]
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    spy = SpyLimiter()
    session, _ = fake_session(fake, rate_limiter=spy)
    session.get_cur_bars("NVDA", 5)
    session.get_history_bars("NVDA", end=DAY.date())
    session.get_quote("NVDA")
    session.get_order_book("NVDA")
    assert spy.kinds == ["kline", "kline", "quote", "quote"]

    # The live -11 burst proved klines and quotes share one server quota.
    limiter = RateLimiter({"quote": (1, 30.0)}, sleep=lambda _: None)
    limiter.acquire("kline")
    with pytest.raises(TimeoutError, match="quote"):
        limiter.acquire("quote", timeout=0.01)
    built = rate_limiter_from_config(config_with(
        broker__rate_limits__quote_calls_per_30s=7))
    assert built._limits["quote"] == (7, 30.0)
    assert "kline" not in built._limits


def test_rate_limited_read_is_retried_and_shrinks_the_budget():
    from moomoo_bot.broker.rate_limit import RateLimiter
    from moomoo_bot.broker.types import RateLimitError

    fake = fake_session()[1]

    class Throttled(type(fake)):
        calls = 0

        def get_quote(self, ticker):
            Throttled.calls += 1
            if Throttled.calls == 1:
                raise RateLimitError("quote_stock_quote: ret_code=-11")
            return super().get_quote(ticker)

    broker = Throttled(prices={"NVDA": 100.0})
    limiter = RateLimiter({"quote": (30, 30.0)}, sleep=lambda _: None)
    session = BrokerSession(broker, rate_limiter=limiter, sleep=lambda _: None)
    session.connect()
    assert session.get_quote("NVDA").ticker == "NVDA"
    assert Throttled.calls == 2
    assert limiter._penalty["quote"] == 0.5


def test_penalty_recovers_after_a_quiet_period():
    from moomoo_bot.broker.rate_limit import RateLimiter

    limiter = RateLimiter({"quote": (30, 30.0)})
    limiter.penalize("quote")
    assert limiter._allowance("quote")[0] == 15
    limiter._penalty_at["quote"] -= 120  # two quiet minutes: 0.5 * 1.1^2
    assert limiter._allowance("quote")[0] == 18
    limiter._penalty_at["quote"] -= 600  # ten more quiet minutes
    assert limiter._allowance("quote")[0] == 30


def test_penalty_pauses_for_the_full_server_window():
    from moomoo_bot.broker.rate_limit import RateLimiter

    limiter = RateLimiter({"quote": (30, 30.0)})
    before = time.monotonic()
    limiter.penalize("quote")
    # a short retry lands in the same exhausted -11 window and burns the budget again
    assert limiter._cooldown_until - before >= 29.0


def test_rate_limited_order_is_never_retried():
    from moomoo_bot.broker.rate_limit import RateLimiter
    from moomoo_bot.broker.types import OrderRequest, RateLimitError

    fake = fake_session()[1]
    calls = []

    def refuse(req):
        calls.append(req)
        raise RateLimitError("place_order: ret_code=-11")

    fake.submit_order = refuse
    session, _ = fake_session(fake, rate_limiter=RateLimiter(
        {"order": (10, 30.0)}, sleep=lambda _: None))
    req = OrderRequest(ticker="NVDA", side="buy", quantity=1,
                       order_type="market", client_order_id="c1")
    with pytest.raises(RateLimitError):
        session.submit_order(req)
    assert len(calls) == 1  # an accepted-but-unacknowledged order must not double


def test_ret_code_minus_11_is_a_rate_limit_error():
    from moomoo_bot.broker.types import RateLimitError

    mcp = StubMCP({"quote_stock_quote": {"ret_code": -11, "ret_msg": "quota exceeded"}})
    with pytest.raises(RateLimitError):
        MoomooMCPClient(mcp).get_quote("NVDA")
    mcp = StubMCP({"quote_stock_quote": {"ret_code": -5, "ret_msg": "backend"}})
    with pytest.raises(BrokerError):
        MoomooMCPClient(mcp).get_quote("NVDA")


def test_kline_read_fails_closed_while_disconnected():
    from moomoo_bot.broker.fake import FakeBroker
    from moomoo_bot.broker.types import NotConnectedError

    class DeadBroker(FakeBroker):
        def connect(self):
            raise NotConnectedError("still down")

    fake = DeadBroker()
    fake.set_bars("NVDA", session_bars("NVDA", DAY))
    fake._connected = True  # was up, then died
    session = BrokerSession(fake, sleep=lambda _: None, backoff_seconds=[0])
    fake.drop_connection()
    with pytest.raises(NotConnectedError):
        session.get_cur_bars("NVDA", 5)
    assert not session.connected


# -- baskets classification -----------------------------------------------------------

def test_baskets_universe_is_the_deduplicated_union():
    snap = BasketManager(BASKETS_PATH).current()
    tickers = snap.tickers()
    assert len(tickers) == len(set(tickers))
    for name in ("broad_etf", "low_vol", "high_vol", "leveraged"):
        assert name in snap.basket_names()
        assert set(snap.baskets[name]) <= set(tickers)
    assert "NVDA" in tickers and "SPY" in tickers and "TQQQ" in tickers
    assert snap.baskets_for("NVDA") == ("high_vol",)
    assert snap.sector("NVDA") == "semiconductors"
    assert snap.theme("AMD") == "ai_hardware"
    assert snap.sector("UNKNOWN") is None


def test_multi_basket_membership_is_allowed_and_listed():
    snap = BasketSnapshot({"baskets": {"a": {"tickers": ["NVDA"]},
                                       "b": {"tickers": ["NVDA", "AMD"]}}})
    assert snap.baskets_for("NVDA") == ("a", "b")
    assert snap.tickers() == ("AMD", "NVDA")


def test_etf_holdings_carry_coverage_and_as_of():
    snap = BasketManager(BASKETS_PATH).current()
    holdings = snap.holdings("SPY")
    assert holdings["NVDA"] == pytest.approx(0.075)
    assert snap.holdings_as_of("SPY") == "2026-11-17"
    assert snap.holdings("NVDA") == {}
    assert "SPY" in snap.etf_tickers()
    # coverage IS the modeled weight: the residual must never be attributed
    for etf in snap.etf_tickers():
        assert sum(snap.holdings(etf).values()) <= 1.0
        assert snap.holdings_coverage(etf) == pytest.approx(sum(snap.holdings(etf).values()))


def test_baskets_path_resolves_from_config():
    assert resolve_baskets_path(config_with()) == BASKETS_PATH
    assert resolve_baskets_path(config_with(
        leaderboard__baskets_file="config/other.yaml")).name == "other.yaml"


def test_bad_baskets_edit_keeps_the_last_good_classification(tmp_path):
    path = tmp_path / "baskets.yaml"
    path.write_text("baskets:\n  a:\n    tickers: [NVDA]\n", encoding="utf-8")
    manager = BasketManager(path)
    assert manager.current().tickers() == ("NVDA",)
    path.write_text("baskets:\n  a:\n    tickers: not_a_list\n", encoding="utf-8")
    import os
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 10))
    assert manager.current().tickers() == ("NVDA",)


def test_invalid_etf_weight_is_rejected(tmp_path):
    path = tmp_path / "baskets.yaml"
    path.write_text(
        "baskets:\n  a:\n    tickers: [SPY]\n"
        "etf_holdings:\n  SPY:\n    weights:\n      NVDA: 1.5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="weight must be in"):
        BasketManager(path)


def test_missing_baskets_file_fails_closed(tmp_path):
    with pytest.raises(ConfigError):
        BasketManager(tmp_path / "absent.yaml")


# -- eligibility gates -----------------------------------------------------------------

def instrument(ticker="NVDA", **kw):
    fields = {"ticker": ticker, "instrument_type": "stock",
              "market_cap": 10_000_000_000.0, "sec_status": "NORMAL",
              "suspended": False, "lot_size": 1, "timestamp": NOW}
    fields.update(kw)
    return InstrumentInfo(**fields)


def gate(**kw):
    args = {"info": instrument(), "price": 150.0,
            "rules": CompetitionRules(), "now": NOW,
            "bar": bar("NVDA", NOW), "max_bar_age_seconds": 1200,
            "addv_usd": 500_000_000.0, "min_addv_usd": 20_000_000.0,
            "spread_bps": 3.0, "max_spread_bps": 25.0, "slippage_bps": 5.0,
            "max_cost_bps": 60.0, "basket_ceiling": 0.15}
    args.update(kw)
    return evaluate_eligibility("NVDA", **args)


def test_eligible_name_passes_every_gate():
    result = gate()
    assert result.eligible and result.reason == ""
    assert result.cost_bps == pytest.approx(13.0)
    assert result.bar_age_seconds == 0.0


def test_disabled_basket_is_not_scored():
    result = gate(basket_ceiling=0.0)
    assert not result.eligible and "disabled" in result.reason


def test_competition_wall_is_checked_first():
    assert "market cap" in gate(info=instrument(market_cap=0.0)).reason
    assert "not eligible" in gate(info=instrument(instrument_type="option")).reason
    assert "below" in gate(price=0.5).reason
    assert "stale" in gate(info=instrument(timestamp=NOW - timedelta(hours=2))).reason


def test_missing_or_forming_bar_fails():
    assert gate(bar=None).reason == "no completed bar"
    assert gate(bar=bar("NVDA", NOW + timedelta(minutes=15))).reason == "no completed bar"


def test_stale_bar_fails_the_freshness_gate():
    result = gate(bar=bar("NVDA", NOW - timedelta(seconds=1201)))
    assert not result.eligible and "stale" in result.reason


def test_liquidity_gate():
    assert "ADDV" in gate(addv_usd=1_000_000.0).reason
    assert gate(addv_usd=None).reason == "average daily dollar volume unknown"


def test_spread_gate_only_applies_when_the_book_is_known():
    assert "spread" in gate(spread_bps=40.0).reason
    unknown = gate(spread_bps=None)
    assert unknown.eligible and unknown.spread_bps is None
    assert unknown.cost_bps == pytest.approx(10.0)  # slippage reserve still applies


def test_execution_cost_gate():
    assert "execution cost" in gate(spread_bps=55.0, max_spread_bps=100.0).reason
    assert execution_cost_bps(None, 5.0) == 10.0