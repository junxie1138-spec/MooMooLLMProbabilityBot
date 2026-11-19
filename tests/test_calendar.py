from datetime import date, datetime, time

import pytest

from moomoo_bot.calendar import (
    BROKER_CACHE_SECONDS,
    HALF_DAY_CLOSE,
    REGULAR_CLOSE,
    MarketCalendar,
    SessionInfo,
    resolve_et_schedule,
)
from moomoo_bot.clock import ET, parse_utc


def cal():
    return MarketCalendar()


def test_dst_transition_week_march_2026():
    c = cal()
    # DST starts Sun Mar 8 2026. Fri Mar 6 and Mon Mar 9 are both trading days.
    assert c.is_trading_day(date(2026, 3, 6))
    assert c.is_trading_day(date(2026, 3, 9))
    assert not c.is_trading_day(date(2026, 3, 8))  # Sunday
    fri_open = c.session(date(2026, 3, 6)).open_dt()
    mon_open = c.session(date(2026, 3, 9)).open_dt()
    assert fri_open.isoformat() == "2026-03-06T09:30:00-05:00"
    assert mon_open.isoformat() == "2026-03-09T09:30:00-04:00"
    # same wall-clock open, different UTC instant
    assert parse_utc("2026-03-06T14:30:00Z") == fri_open
    assert parse_utc("2026-03-09T13:30:00Z") == mon_open


def test_dst_transition_week_nov_2026():
    c = cal()
    # DST ends Sun Nov 1 2026.
    fri = c.session(date(2026, 10, 30)).open_dt()
    mon = c.session(date(2026, 11, 2)).open_dt()
    assert fri.utcoffset().total_seconds() == -4 * 3600
    assert mon.utcoffset().total_seconds() == -5 * 3600


def test_half_day_after_thanksgiving_2026():
    c = cal()
    assert not c.is_trading_day(date(2026, 11, 26))  # Thanksgiving
    info = c.session(date(2026, 11, 27))
    assert info.is_open and info.is_half_day
    assert info.close_et == HALF_DAY_CLOSE == time(13, 0)
    assert info.close_dt().isoformat() == "2026-11-27T13:00:00-05:00"


def test_holidays_and_observed_shifts():
    c = cal()
    assert not c.is_trading_day(date(2026, 12, 25))  # Christmas (Fri)
    assert not c.is_trading_day(date(2026, 7, 3))    # Jul 4 observed (Sat -> Fri)
    assert not c.is_trading_day(date(2027, 6, 18))   # Juneteenth observed (Sat -> Fri)
    assert not c.is_trading_day(date(2027, 7, 5))    # Jul 4 observed (Sun -> Mon)
    assert not c.is_trading_day(date(2025, 1, 9))    # special closure
    assert c.is_trading_day(date(2026, 11, 17))      # ordinary Tuesday


def test_weekend_closed():
    c = cal()
    assert not c.is_trading_day(date(2026, 11, 14))
    assert not c.is_trading_day(date(2026, 11, 15))


def test_broker_mismatch_conservative_closed_wins():
    d = date(2026, 11, 17)
    # broker says closed, local says open -> closed
    c = MarketCalendar(lambda _: SessionInfo(d, is_open=False, source="broker"))
    assert not c.session(d).is_open
    # broker says open, local says closed (holiday) -> closed
    hol = date(2026, 12, 25)
    c2 = MarketCalendar(lambda _: SessionInfo(hol, True, time(9, 30), REGULAR_CLOSE, source="broker"))
    assert not c2.session(hol).is_open


def test_broker_mismatch_earlier_close_wins():
    d = date(2026, 11, 17)
    c = MarketCalendar(lambda _: SessionInfo(d, True, time(9, 30), time(13, 0), source="broker"))
    info = c.session(d)
    assert info.is_open and info.close_et == time(13, 0)


def test_broker_failure_falls_back_local():
    def broken(_):
        raise RuntimeError("gateway down")

    c = MarketCalendar(broken)
    assert c.session(date(2026, 11, 17)).is_open


def test_broker_market_state_cached_for_ttl():
    d = date(2026, 11, 17)
    now = [0.0]
    calls = []

    def provider(day):
        calls.append(day)
        return SessionInfo(day, True, time(9, 30), REGULAR_CLOSE, source="broker")

    c = MarketCalendar(provider, clock=lambda: now[0])
    assert c.session(d).is_open
    assert c.session(d).is_open
    assert calls == [d]
    now[0] += BROKER_CACHE_SECONDS - 0.1
    c.session(d)
    assert calls == [d]
    now[0] += 0.2
    c.session(d)
    assert calls == [d, d]


def test_broker_failure_cached_for_ttl():
    d = date(2026, 11, 17)
    now = [0.0]
    calls = []

    def broken(_):
        calls.append(1)
        raise RuntimeError("gateway down")

    c = MarketCalendar(broken, clock=lambda: now[0])
    assert c.session(d).is_open
    assert c.session(d).is_open
    assert len(calls) == 1


def test_pre_market_broker_closed_does_not_move_schedule():
    d = date(2026, 11, 17)
    c = MarketCalendar(lambda _: SessionInfo(d, is_open=False, source="broker"))
    assert not c.session(d).is_open  # current reading is conservatively closed
    assert c.scheduled_session(d).is_open  # the day still has a session schedule
    pre = datetime(2026, 11, 17, 8, 0, tzinfo=ET)
    assert c.next_session_open(pre).isoformat() == "2026-11-17T09:30:00-05:00"
    after = datetime(2026, 11, 17, 16, 30, tzinfo=ET)
    assert c.previous_session_close(after).isoformat() == "2026-11-17T16:00:00-05:00"


def test_daily_loss_window_includes_overnight_gap():
    c = cal()
    # Tuesday 09:31 ET: window starts Monday 16:00 ET, not Tuesday midnight.
    now = datetime(2026, 11, 17, 9, 31, tzinfo=ET)
    start = c.daily_loss_window_start(now)
    assert start.isoformat() == "2026-11-16T16:00:00-05:00"
    # Pre-open 08:00 same day: still inside Monday's window (reset is 09:30).
    pre = datetime(2026, 11, 17, 8, 0, tzinfo=ET)
    assert c.daily_loss_window_start(pre).isoformat() == "2026-11-13T16:00:00-05:00"
    assert c.trading_session_date(pre) == date(2026, 11, 16)


def test_daily_loss_window_after_half_day_close():
    c = cal()
    # Mon Nov 30 2026 after the Fri Nov 27 half-day: window starts Fri 13:00 ET.
    now = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
    start = c.daily_loss_window_start(now)
    assert start.isoformat() == "2026-11-27T13:00:00-05:00"


def test_daily_loss_window_weekend_keeps_friday():
    c = cal()
    # Friday losses persist through the weekend; no roll until Monday 09:30.
    for sat in (datetime(2026, 11, 14, 0, 0, tzinfo=ET),
                datetime(2026, 11, 14, 12, 0, tzinfo=ET)):
        assert c.trading_session_date(sat) == date(2026, 11, 13)
        assert c.daily_loss_window_start(sat).isoformat() == "2026-11-12T16:00:00-05:00"
    fri_after_close = datetime(2026, 11, 13, 17, 0, tzinfo=ET)
    assert c.trading_session_date(fri_after_close) == date(2026, 11, 13)
    assert c.daily_loss_window_start(fri_after_close).isoformat() == "2026-11-12T16:00:00-05:00"


def test_daily_loss_window_resets_at_0930_sharp():
    c = cal()
    before = datetime(2026, 11, 16, 9, 29, tzinfo=ET)  # Monday pre-open
    assert c.trading_session_date(before) == date(2026, 11, 13)
    assert c.daily_loss_window_start(before).isoformat() == "2026-11-12T16:00:00-05:00"
    at_open = datetime(2026, 11, 16, 9, 30, tzinfo=ET)
    assert c.trading_session_date(at_open) == date(2026, 11, 16)
    assert c.daily_loss_window_start(at_open).isoformat() == "2026-11-13T16:00:00-05:00"


def test_daily_loss_window_at_exact_close():
    c = cal()
    at_close = datetime(2026, 11, 17, 16, 0, tzinfo=ET)  # Tuesday
    assert c.trading_session_date(at_close) == date(2026, 11, 17)
    assert c.daily_loss_window_start(at_close).isoformat() == "2026-11-16T16:00:00-05:00"


def test_daily_loss_window_half_day_basis_preopen():
    c = cal()
    # Monday pre-open after Fri Nov 27 half-day: still Friday's window,
    # which started at Wednesday's 16:00 close.
    pre = datetime(2026, 11, 30, 8, 0, tzinfo=ET)
    assert c.trading_session_date(pre) == date(2026, 11, 27)
    assert c.daily_loss_window_start(pre).isoformat() == "2026-11-25T16:00:00-05:00"


def test_daily_loss_window_on_holiday():
    c = cal()
    thanksgiving = datetime(2026, 11, 26, 12, 0, tzinfo=ET)
    assert c.trading_session_date(thanksgiving) == date(2026, 11, 25)
    assert c.daily_loss_window_start(thanksgiving).isoformat() == "2026-11-24T16:00:00-05:00"


def test_leading_edge_2025_resolves_into_covered_2024():
    c = cal()
    # Thu Jan 2 2025 pre-open: previous trading day is Tue Dec 31 2024, which
    # must resolve (2024 covered) instead of walking into all-closed 2023.
    pre = datetime(2025, 1, 2, 8, 0, tzinfo=ET)
    assert c.trading_session_date(pre) == date(2024, 12, 31)
    assert c.daily_loss_window_start(pre).isoformat() == "2024-12-30T16:00:00-05:00"
    # after the 09:30 reset the window is Jan 2's, based on Dec 31's full close
    after_open = datetime(2025, 1, 2, 10, 0, tzinfo=ET)
    assert c.trading_session_date(after_open) == date(2025, 1, 2)
    assert c.daily_loss_window_start(after_open).isoformat() == "2024-12-31T16:00:00-05:00"
    assert c.session(date(2024, 12, 31)).close_et == REGULAR_CLOSE


def test_2024_holidays_and_half_days():
    c = cal()
    for hol in (date(2024, 1, 1), date(2024, 1, 15), date(2024, 2, 19),
                date(2024, 3, 29), date(2024, 5, 27), date(2024, 6, 19),
                date(2024, 7, 4), date(2024, 9, 2), date(2024, 11, 28),
                date(2024, 12, 25)):
        assert not c.is_trading_day(hol)
    for half in (date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)):
        info = c.session(half)
        assert info.is_open and info.is_half_day
        assert info.close_et == HALF_DAY_CLOSE == time(13, 0)
    assert c.session(date(2024, 11, 29)).close_dt().isoformat() == "2024-11-29T13:00:00-05:00"


def test_bounded_search_still_fails_closed_before_covered_range():
    c = cal()
    # 2023 remains uncovered: walking back from Jan 1 2024 must raise, not loop.
    with pytest.raises(ValueError):
        c.previous_trading_day(date(2024, 1, 1))


def test_daily_loss_window_across_dst_switch():
    c = cal()
    # Mon Mar 9 2026 is EDT; the window start is Fri Mar 6 16:00 EST (-05:00).
    now = datetime(2026, 3, 9, 10, 0, tzinfo=ET)
    start = c.daily_loss_window_start(now)
    assert start.isoformat() == "2026-03-06T16:00:00-05:00"
    assert start.utcoffset().total_seconds() == -5 * 3600
    assert now.utcoffset().total_seconds() == -4 * 3600
    pre = datetime(2026, 3, 9, 8, 0, tzinfo=ET)
    assert c.trading_session_date(pre) == date(2026, 3, 6)
    assert c.daily_loss_window_start(pre).isoformat() == "2026-03-05T16:00:00-05:00"


def test_regular_session_boundaries():
    c = cal()
    assert c.is_regular_session(datetime(2026, 11, 17, 9, 30, tzinfo=ET))
    assert c.is_regular_session(datetime(2026, 11, 17, 15, 59, tzinfo=ET))
    assert not c.is_regular_session(datetime(2026, 11, 17, 16, 0, tzinfo=ET))
    assert not c.is_regular_session(datetime(2026, 11, 17, 9, 29, tzinfo=ET))
    # half-day closes 13:00
    assert c.is_regular_session(datetime(2026, 11, 27, 12, 59, tzinfo=ET))
    assert not c.is_regular_session(datetime(2026, 11, 27, 13, 0, tzinfo=ET))


def test_next_session_open_skips_holiday_weekend():
    c = cal()
    # Wed Nov 25 2026 16:30 ET -> next open is Fri Nov 27 09:30 (Thu Thanksgiving)
    now = datetime(2026, 11, 25, 16, 30, tzinfo=ET)
    nxt = c.next_session_open(now)
    assert nxt.isoformat() == "2026-11-27T09:30:00-05:00"
    # same day pre-open
    pre = datetime(2026, 11, 27, 5, 0, tzinfo=ET)
    assert c.next_session_open(pre).isoformat() == "2026-11-27T09:30:00-05:00"


def test_previous_session_close():
    c = cal()
    now = datetime(2026, 11, 17, 10, 0, tzinfo=ET)
    assert c.previous_session_close(now).isoformat() == "2026-11-16T16:00:00-05:00"
    after = datetime(2026, 11, 17, 16, 30, tzinfo=ET)
    assert c.previous_session_close(after).isoformat() == "2026-11-17T16:00:00-05:00"


def test_schedule_resolution_dst_week():
    fri = resolve_et_schedule("08:00", date(2026, 3, 6))
    mon = resolve_et_schedule("08:00", date(2026, 3, 9))
    assert fri["et"] == "2026-03-06T08:00:00-05:00"
    assert mon["et"] == "2026-03-09T08:00:00-04:00"
    assert fri["utc"] == "2026-03-06T13:00:00.000000Z"
    assert mon["utc"] == "2026-03-09T12:00:00.000000Z"


def test_uncovered_year_closed_locally(caplog):
    c = cal()
    d = date(2028, 1, 5)  # Wednesday, but beyond the verified table
    with caplog.at_level("WARNING"):
        info = c.local_session(d)
    assert not info.is_open
    assert info.source == "local-uncovered"
    assert "does not cover 2028" in caplog.text


def test_uncovered_year_broker_open_overrides_local():
    d = date(2028, 1, 5)
    c = MarketCalendar(lambda _: SessionInfo(d, True, time(9, 30), REGULAR_CLOSE, source="broker"))
    info = c.session(d)
    assert info.is_open
    assert info.open_et == time(9, 30)


def test_uncovered_year_broker_closed_stays_closed():
    d = date(2028, 1, 5)
    c = MarketCalendar(lambda _: SessionInfo(d, is_open=False, source="broker"))
    assert not c.session(d).is_open


def test_broker_none_falls_back_local():
    c = MarketCalendar(lambda _: None)
    info = c.session(date(2026, 11, 17))
    assert info.is_open
    assert info.source == "local"


def test_broker_later_open_wins():
    d = date(2026, 11, 17)
    c = MarketCalendar(lambda _: SessionInfo(d, True, time(10, 0), REGULAR_CLOSE, source="broker"))
    info = c.session(d)
    assert info.is_open and info.open_et == time(10, 0)


def test_calendar_mismatch_logged(caplog):
    d = date(2026, 11, 17)
    c = MarketCalendar(lambda _: SessionInfo(d, True, time(9, 30), time(13, 0), source="broker"))
    with caplog.at_level("WARNING"):
        c.session(d)
    assert "calendar mismatch" in caplog.text


def test_schedule_rejects_dst_gap_time():
    with pytest.raises(ValueError):
        resolve_et_schedule("02:30", date(2026, 3, 8))


def test_schedule_rejects_ambiguous_time():
    with pytest.raises(ValueError):
        resolve_et_schedule("01:30", date(2026, 11, 1))


def test_schedule_normal_times_on_dst_dates_resolve():
    assert resolve_et_schedule("09:30", date(2026, 3, 8))["et"] == "2026-03-08T09:30:00-04:00"
    assert resolve_et_schedule("09:30", date(2026, 11, 1))["et"] == "2026-11-01T09:30:00-05:00"