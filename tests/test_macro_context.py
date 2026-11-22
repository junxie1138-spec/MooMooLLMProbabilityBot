"""Macro backdrop: cadence, failure isolation, projection, and no feed side effects."""

from __future__ import annotations

from datetime import datetime, timedelta

from helpers import config_with, fake_session, store
from moomoo_bot.broker.types import EconomicEvent, IndexSnapshot
from moomoo_bot.clock import ET
from moomoo_bot.macro_context import MacroContextService

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=ET)  # Friday, regular session


def index_snapshot(ticker: str, last: float, prev: float, **over) -> IndexSnapshot:
    values = dict(
        ticker=ticker, last_price=last, timestamp=NOW, prev_close=prev,
        change_pct=(last / prev - 1.0) * 100.0,
        ma_pct={20: 1.5, 60: 3.0},
    )
    values.update(over)
    return IndexSnapshot(**values)


def event(name: str, when: datetime, *, country: str = "United States",
          star: int = 2, actual: str = "", consensus: str = "",
          previous: str = "") -> EconomicEvent:
    return EconomicEvent(event_id=f"{name}|{when.isoformat()}", name=name,
                         country=country, importance=star, event_time=when,
                         actual=actual, consensus=consensus, previous=previous)


def seed(fake) -> None:
    fake.set_index_snapshot(index_snapshot(
        "SPX", 6800.0, 6750.0, open_price=6760.0, high=6810.0, low=6740.0,
        high_52w=6900.0, raise_count=320, fall_count=150, equal_count=10))
    fake.set_index_snapshot(index_snapshot("VIX", 16.0, 17.0))
    cpi = NOW.replace(hour=8, minute=30)
    nfp = datetime(2026, 12, 4, 8, 30, tzinfo=ET)
    fake.set_calendar_events([
        event("US CPI", cpi, actual="3.1", consensus="3.0", previous="3.2"),
        event("CN CPI", cpi, country="China", star=3, actual="0.4"),
        event("US CPI", datetime(2026, 10, 1, 8, 30, tzinfo=ET), actual="3.3"),
        event("US CPI Import Prices", cpi, star=1, actual="0.1"),
        event("US Nonfarm Payrolls", nfp, star=3, consensus="150K", previous="119K"),
    ])


def service(fake=None, **over):
    session, fake = fake_session(fake)
    st = store()
    cfg = config_with(**over)
    return MacroContextService(session, st, cfg, now=lambda: NOW), session, fake, st


def test_refresh_builds_prompt_and_persists_record():
    svc, _, fake, st = service()
    seed(fake)
    status = svc.maybe_refresh(now=NOW)
    assert status["indices"] == {"rows": 2}
    assert status["calendar"]["events"] == 5  # raw rows kept; projection filters

    ctx = svc.prompt_context()
    assert [i["ticker"] for i in ctx["indices"]] == ["SPX", "VIX"]
    assert ctx["indices"][0]["breadth"] == {"up": 320, "down": 150, "flat": 10}
    assert ctx["indices"][0]["vs_close_20d_pct"] == 1.5
    assert "not evidence" in ctx["note"]

    names = [e["name"] for e in ctx["events"]]
    assert names == ["US CPI", "US Nonfarm Payrolls"]  # CN/old/low-star filtered
    cpi, nfp = ctx["events"]
    assert cpi["actual"] == "3.1" and cpi["scheduled"] is False
    assert nfp["actual"] == "" and nfp["scheduled"] is True
    assert "SPX 6,800.00" in ctx["summary"]
    assert "actual 3.1" in ctx["summary"]

    records = st.query(type="macro_context", limit=10)
    assert len(records) == 1
    assert records[0].payload["events"] == ctx["events"]
    assert records[0].payload["summary"] == ctx["summary"]
    st.close()


def test_second_refresh_is_throttled_until_cadence():
    svc, _, fake, st = service()
    seed(fake)
    svc.maybe_refresh(now=NOW)
    again = svc.maybe_refresh(now=NOW + timedelta(minutes=5))
    assert again == {"enabled": True}  # no index/calendar calls due
    assert len(st.query(type="macro_context", limit=10)) == 1
    st.close()


def test_past_event_without_print_is_awaiting_not_scheduled():
    svc, _, fake, st = service()
    fake.set_calendar_events([
        event("US PCE", NOW - timedelta(hours=2), star=3, consensus="0.3%"),
    ])
    svc.maybe_refresh(now=NOW)
    ctx = svc.prompt_context()
    assert ctx["events"][0]["scheduled"] is False
    assert "awaiting print" in ctx["summary"]
    assert "scheduled" not in ctx["summary"]
    st.close()


def test_empty_calendar_keeps_last_good_backdrop():
    svc, _, fake, st = service()
    seed(fake)
    svc.maybe_refresh(now=NOW)
    before = svc.prompt_context()["events"]
    fake.set_calendar_events([])
    status = svc.maybe_refresh(now=NOW.replace(hour=16, minute=40))
    assert "error" in status["calendar"]
    assert svc.prompt_context()["events"] == before  # not wiped
    st.close()


def test_calendar_slot_reopens_after_print_window():
    svc, _, fake, st = service()
    seed(fake)
    svc.maybe_refresh(now=NOW)
    after_slot = svc.maybe_refresh(now=NOW.replace(hour=16, minute=40))
    assert after_slot["calendar"]["events"] == 5
    assert "indices" not in after_slot  # outside regular session
    assert len(st.query(type="macro_context", limit=10)) == 2
    st.close()


def test_failures_are_isolated_and_retried_later():
    svc, _, fake, st = service()
    seed(fake)
    fake.index_fails = True
    fake.calendar_fails = True
    status = svc.maybe_refresh(now=NOW)
    assert "error" in status["indices"] and "error" in status["calendar"]
    assert svc.prompt_context() is None
    # both retries are deferred, not retried every tick
    assert svc.maybe_refresh(now=NOW + timedelta(minutes=1)) == {"enabled": True}
    # after the retry window both are attempted again (and still fail)
    retried = svc.maybe_refresh(now=NOW + timedelta(minutes=11))
    assert "error" in retried["indices"] and "error" in retried["calendar"]
    assert st.query(type="macro_context", limit=10) == []
    st.close()


def test_calendar_sweep_stops_at_the_time_budget(monkeypatch):
    svc, session, fake, st = service()
    seed(fake)
    calls: list[str] = []
    original = session.try_search_economic_calendar

    def counted(*args, **kwargs):
        calls.append(kwargs.get("next_key", ""))
        return original(*args, **kwargs)

    session.try_search_economic_calendar = counted
    ticks = iter(range(0, 1000, 1))
    monkeypatch.setattr("moomoo_bot.macro_context.monotonic", lambda: next(ticks))
    status = svc.maybe_refresh(now=NOW)
    assert status["calendar"]["events"] == 4  # only the CPI keyword got through
    assert status["calendar"]["partial"] is True
    assert len(calls) < len(svc._keywords) * svc._pages  # rest abandoned
    st.close()


def test_budget_exhausted_before_first_page_backs_off(monkeypatch):
    svc, _, fake, st = service()
    seed(fake)
    ticks = iter([0, 1, 2, 6, 100, 100])
    monkeypatch.setattr("moomoo_bot.macro_context.monotonic", lambda: next(ticks))
    status = svc.maybe_refresh(now=NOW)
    assert "budget" in status["calendar"]["error"]
    assert svc.maybe_refresh(now=NOW + timedelta(minutes=1)) == {"enabled": True}
    st.close()


def test_weekend_slots_do_not_make_the_calendar_due():
    svc, _, fake, st = service()
    seed(fake)
    svc.maybe_refresh(now=NOW)  # Friday 15:00
    svc.maybe_refresh(now=NOW.replace(hour=16, minute=40))  # Friday 16:35 read
    monday = datetime(2026, 11, 23, 0, 5, tzinfo=ET)
    assert svc.maybe_refresh(now=monday) == {"enabled": True}
    st.close()


def test_first_load_does_not_consume_the_slot_grace_reread():
    svc, _, fake, st = service()
    seed(fake)
    at_slot = datetime(2026, 11, 20, 10, 5, 30, tzinfo=ET)
    svc.maybe_refresh(now=at_slot)  # first calendar load, inside the grace window
    status = svc.maybe_refresh(now=at_slot + timedelta(minutes=2))
    assert status["calendar"]["events"] == 5  # 10:05 slot re-read after grace
    st.close()


def test_time_based_labels_refresh_without_a_fetch():
    svc, _, fake, st = service()
    at_850 = datetime(2026, 11, 20, 8, 50, tzinfo=ET)
    fake.set_index_snapshot(index_snapshot("SPX", 6800.0, 6750.0))
    fake.set_calendar_events([
        event("US CPI", at_850.replace(minute=0).replace(hour=9), star=3),
    ])
    svc.maybe_refresh(now=at_850)
    assert svc.prompt_context()["events"][0]["scheduled"] is True
    status = svc.maybe_refresh(now=at_850.replace(hour=9, minute=5))
    assert "calendar" not in status and "indices" not in status
    ctx = svc.prompt_context()
    assert ctx["events"][0]["scheduled"] is False
    assert "awaiting print" in ctx["summary"]
    assert len(st.query(type="macro_context", limit=10)) == 1  # no fetch, no record
    st.close()


def test_gateway_down_skips_without_reconnect_or_raising():
    svc, session, fake, st = service()
    seed(fake)
    fake.drop_connection()
    status = svc.maybe_refresh(now=NOW)
    assert status == {"enabled": True, "skipped": "gateway down"}
    assert svc.prompt_context() is None
    assert not session.connected
    st.close()


def test_disabled_makes_no_calls():
    svc, _, fake, st = service(macro__enabled=False)
    seed(fake)
    assert svc.maybe_refresh(now=NOW) == {"enabled": False}
    assert svc.prompt_context() is None
    st.close()
