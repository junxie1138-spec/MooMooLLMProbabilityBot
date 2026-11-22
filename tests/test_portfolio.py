"""S4 acceptance: snapshot consistency, staleness blocking, kill/reconnect."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from helpers import DAY
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import NotConnectedError, OrderRequest
from moomoo_bot.calendar import BROKER_CACHE_SECONDS, MarketCalendar, SessionInfo
from moomoo_bot.clock import et_date, now_utc
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.retrieval import search_evidence
from moomoo_bot.store.store import EvidenceStore

TICKERS = ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]


class FakeClock:
    def __init__(self):
        self.t = now_utc()

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def env():
    fake = FakeBroker()
    session = BrokerSession(fake, sleep=lambda s: None,
                            rate_limiter=RateLimiter({"quote": (10_000, 30.0),
                                                      "order": (10_000, 30.0)}))
    session.connect()
    store = EvidenceStore()
    clock = FakeClock()
    alerts: list[str] = []
    ps = PortfolioState(session, store, tickers=TICKERS, stale_seconds=60,
                        now=clock, alert=alerts.append)
    return fake, session, store, clock, alerts, ps


def refuse_connect(fake):
    def refuse():
        raise NotConnectedError("gateway down")
    fake.connect = refuse


def test_consumers_read_identical_snapshot(env):
    _, _, _, _, _, ps = env
    assert ps.snapshot() is None
    assert ps.entries_allowed() is False
    s1 = ps.refresh()
    s2 = ps.snapshot()
    assert s1 is s2
    assert s1.account.cash == 10_000.0
    assert s1.state_version == 1
    assert set(s1.quotes) == set(TICKERS)
    assert ps.entries_allowed() is True


def test_set_tickers_swaps_the_polled_universe(env):
    fake, _, _, _, _, ps = env
    ps.refresh()
    ps.set_tickers(["NVDA", "AAPL"])
    fake.set_price("AAPL", 150.0)
    snap = ps.refresh()
    assert set(snap.quotes) == {"NVDA", "AAPL"}


def test_state_version_monotonic_and_change_driven(env):
    fake, _, _, _, _, ps = env
    v1 = ps.refresh().state_version
    assert ps.refresh().state_version == v1  # nothing changed at the broker
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=1,
                                   order_type="market", client_order_id="t1"))
    v2 = ps.refresh().state_version
    assert v2 == v1 + 1
    assert ps.refresh().state_version == v2
    assert ps.snapshot().positions[0].ticker == "NVDA"


def test_stale_snapshot_blocks_entries_and_surfaces_condition(env):
    fake, _, store, clock, _, ps = env
    ps.refresh()
    clock.advance(61)
    assert ps.is_fresh() is False
    assert ps.entries_allowed() is False
    refuse_connect(fake)
    fake.drop_connection()
    ps.refresh()  # down + stale: surfaces the condition
    ps.refresh()  # repeated stale checks must not accumulate observations
    obs = store.query(type="risk_observation", subject="portfolio")
    assert len(obs) == 1
    assert obs[0].payload["risk_type"] == "data_staleness"
    assert obs[0].payload["provenance"] == "portfolio:data_staleness:snapshot"


def test_kill_reconnect_recovery(env):
    fake, _, store, clock, alerts, ps = env
    ps.refresh()
    original_connect = fake.connect
    subscribe_calls = []
    fake.subscribe_quotes = lambda tickers: subscribe_calls.append(tickers)

    refuse_connect(fake)
    fake.drop_connection()
    clock.advance(61)  # outage lasts past the staleness window
    assert ps.refresh() is ps.snapshot()  # last snapshot kept, reads fail closed
    assert ps.entries_allowed() is False
    assert len(alerts) == 1 and "New buys blocked" in alerts[0]
    ps.refresh()
    assert len(alerts) == 1  # alert once per outage, not per poll

    fake.connect = original_connect
    clock.advance(1)
    s = ps.refresh()
    assert ps.entries_allowed() is True
    assert ps.connected is True
    assert subscribe_calls, "must re-subscribe quotes after gateway recovery"
    assert store.query(type="risk_resolution", subject="portfolio")


def test_quotes_appended_with_per_ticker_staleness(env):
    _, _, store, clock, _, ps = env
    ps.refresh()
    recs = store.query(type="quote", subject="NVDA")
    assert len(recs) == 1
    p = recs[0].payload
    assert p["event_type"] == "quote" and p["is_official"] is True
    assert p["price"] == 100.0 and p["tickers"] == ["NVDA"]
    assert store.query(type="feed_item", subject="NVDA") == []
    assert ps.stale_tickers() == []
    clock.advance(120)
    assert ps.stale_tickers() == TICKERS
    assert ps.quote_age_seconds("NVDA") > 60
    assert ps.quote_age_seconds("UNKNOWN") is None


def test_broker_market_state_wired_into_calendar(env):
    fake, _, _, clock, _, _ = env
    # pin a known regular-session weekday: the real clock makes this test
    # fail on weekends and holidays
    clock.t = DAY.replace(hour=10)
    fake2 = FakeBroker()
    session2 = BrokerSession(fake2, sleep=lambda s: None)
    session2.connect()
    monotonic = [0.0]
    calendar = MarketCalendar(clock=lambda: monotonic[0])
    PortfolioState(session2, EvidenceStore(), tickers=TICKERS,
                   now=clock, calendar=calendar)
    today = et_date(clock())
    assert calendar.session(today).is_open is True  # broker agrees with local
    fake2.get_market_state = lambda d: SessionInfo(d, is_open=False)
    clock.advance(1)  # the per-tick memo observes a broker flip on the next tick
    monotonic[0] += BROKER_CACHE_SECONDS
    assert calendar.session(today).is_open is False  # conservative closed wins
    tomorrow = today + timedelta(days=1)
    assert calendar.session(tomorrow).source == "local"  # endpoint is current-state only


def test_single_ticker_quote_failure_isolated(env, monkeypatch):
    fake, _, store, clock, alerts, ps = env
    monkeypatch.setattr("moomoo_bot.broker.fake.now_utc", clock)
    ps.refresh()
    del fake._prices["MU"]  # permanent single-ticker gap
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=1,
                                   order_type="market", client_order_id="iso1"))
    clock.advance(61)
    s = ps.refresh()
    assert s.account.cash == 9_900.0  # fill still ingested despite the gap
    assert s.positions[0].ticker == "NVDA"
    assert s.quotes["MU"].price == 90.0  # last known quote kept
    assert ps.entries_allowed() is True  # gap must not block healthy entries
    assert ps.stale_tickers() == ["MU"]
    assert alerts == []
    assert len(store.query(type="quote", subject="NVDA")) == 2
    assert len(store.query(type="quote", subject="MU")) == 1  # no stale re-append


def test_quote_failure_warns_once_per_streak(env, caplog):
    fake, _, _, _, alerts, ps = env
    del fake._prices["MU"]
    with caplog.at_level(logging.WARNING, logger="moomoo_bot.portfolio"):
        ps.refresh()
        ps.refresh()
        ps.refresh()
        assert len([r for r in caplog.records
                    if "quote failed for MU" in r.getMessage()]) == 1
        fake.set_price("MU", 91.0)
        ps.refresh()  # recovery ends the streak
        del fake._prices["MU"]
        ps.refresh()  # new streak warns again
    assert len([r for r in caplog.records
                if "quote failed for MU" in r.getMessage()]) == 2
    assert alerts == []


def test_quotes_do_not_pollute_evidence_retrieval(env):
    _, _, store, clock, _, ps = env
    article_id = store.append(
        "feed_item",
        {"source": "test", "tickers": ["NVDA"], "event_type": "news",
         "is_official": False, "title": "NVDA beats earnings",
         "normalized": "NVDA beats earnings estimates"},
        producer="test", subject="NVDA")
    for _ in range(5):
        clock.advance(1)
        ps.refresh()
    results = search_evidence(store, ticker="NVDA", limit=10)
    assert len(results) == 1
    assert results[0]["id"] == article_id
    assert all(r["payload"].get("event_type") != "quote" for r in results)


def test_snapshot_quotes_immutable(env):
    _, _, _, _, _, ps = env
    s = ps.refresh()
    with pytest.raises(TypeError):
        s.quotes["NVDA"] = s.quotes["AMD"]


def test_quote_recorded_at_not_before_effective_at(env):
    _, _, store, clock, _, ps = env
    clock.advance(5)  # receipt time is after the quote's exchange timestamp
    ps.refresh()
    recs = store.query(type="quote")
    assert recs
    for r in recs:
        assert r.recorded_at >= r.effective_at


def test_calendar_local_fallback_when_gateway_down():
    fake = FakeBroker()
    refuse_connect(fake)
    session = BrokerSession(fake, sleep=lambda s: None)
    calendar = MarketCalendar()
    PortfolioState(session, EvidenceStore(), tickers=TICKERS, calendar=calendar)
    today = et_date(now_utc())
    info = calendar.session(today)
    assert info.source == "local"
    assert info == calendar.local_session(today)