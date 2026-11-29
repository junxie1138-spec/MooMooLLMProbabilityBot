"""P8 tests: the asyncio entrypoint — bar-grid detection, tick ordering, restart
safety, the pinned paper account, and the gates that must still bind when every
module is wired together (invariants 1, 3, 5, 7, 9, 11).

The loop body is synchronous, so these tests drive the exact code the supervised
run and the bar-replay harness drive.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

import moomoo_bot.broker.fake as fake_mod
from helpers import (DAY, HALF_DAY, Clock, add_news, analyst_report, config_with,
                     critic_report, fake_session, pm_report, session_bars, store)
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import BrokerError, OrderRequest, ScreenRow
from moomoo_bot.calendar import MarketCalendar, SessionInfo
from moomoo_bot.clock import et_date, to_utc_iso
from moomoo_bot.config import ConfigManager
from moomoo_bot.feeds import FeedItem
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.ranking import LeaderboardRow, latest_rows
from moomoo_bot.runtime import LiveConfig, Runtime, bar_boundary
from moomoo_bot.store.decision_log import append_transition, create_decision, current_state
from moomoo_bot.triggers import is_safety_critical

PRICES = {"NVDA": 100.0, "AMD": 120.0, "SPY": 500.0}
TICKERS = sorted(PRICES)
CALENDAR = MarketCalendar()

BASKETS = {
    "baskets": {"broad_etf": {"tickers": ["SPY"]}, "high_vol": {"tickers": ["NVDA", "AMD"]}},
    "labels": {"SPY": {"sector": "broad", "theme": "index"},
               "NVDA": {"sector": "semis", "theme": "ai"},
               "AMD": {"sector": "semis", "theme": "ai"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-01", "coverage": 0.6,
                             "weights": {"NVDA": 0.06, "AMD": 0.01}}},
}


class RuntimeTransport:
    """Stub agents. The proposal cites whatever evidence the context actually
    carries, so a leaderboard entry cycle can be validated end to end."""

    def __init__(self, action="buy", target=0.5):
        self.calls: list[tuple[str, str]] = []
        self.action = action
        self.target = target

    def _proposal(self, context, ids):
        return {"action": self.action, "ticker": context.get("ticker", "NVDA"),
                "target_weight": self.target, "thesis": "datacenter demand strong",
                "thesis_evidence_ids": list(ids), "invalidation": "demand collapses",
                "horizon": "weeks", "confidence": 0.7, "cited_evidence_ids": list(ids),
                "reference_price": PRICES.get(context.get("ticker", "NVDA"), 100.0)}

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        if role == "interpretation":
            return {"relevant": True, "sentiment": "bullish", "category": "earnings",
                    "thesis_impact": "supports", "importance": 0.8,
                    "supporting_evidence": ["beat"], "uncertainty": 0.1, "abstain": False,
                    "reasoning_summary": "strong quarter"}, 50
        if task == "propose":
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 100
        if task == "critique":
            return critic_report("checked demand"), 50
        if task == "assess_threshold":
            return pm_report(), 50
        if task == "revise":
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 100
        if task == "repair":
            return self._proposal(context, context.get("available_evidence_ids") or []), 100
        return analyst_report(role, context.get("ticker", "NVDA")), 10


class StubFeed:
    def __init__(self, items):
        self.items = list(items)
        self.fetches = 0

    def fetch(self):
        self.fetches += 1
        return list(self.items)


def news_item(clock, ticker="NVDA", title="NVDA earnings beat revenue estimates"):
    return FeedItem(source="news", tickers=[ticker], title=title,
                    raw=f"{title}. NVDA datacenter revenue beat estimates.",
                    event_type="news", is_official=False, effective_at=clock())


def approved(env, ticker, *, action="buy", target=0.05, ref=None):
    """An approved decision of record, shaped exactly as the orchestrator writes
    one (execution re-sizes from the persisted proposal)."""
    did = create_decision(env.store, producer="orchestrator", trigger={"kind": "test"},
                          config_snapshot=env.config.as_dict(), evidence_ids=[],
                          ticker=ticker, recorded_at=env.clock())
    env.store.append("proposal", {
        "action": action, "ticker": ticker, "target_weight": target, "thesis": "t",
        "thesis_evidence_ids": [], "invalidation": "i", "horizon": "h", "confidence": 0.7,
        "cited_evidence_ids": [], "reference_price": ref or PRICES[ticker]},
        producer="orchestrator", subject=did, recorded_at=env.clock())
    for state in ("validated", "risk_checked", "approved"):
        append_transition(env.store, did, state, actor="orchestrator", reason="test",
                          recorded_at=env.clock())
    return did


def outage(fake):
    """A gateway that STAYS down: the fake's connect() always succeeds, so a
    dropped connection alone would be silently reconnected by BrokerSession."""
    def refuse():
        raise BrokerError("gateway down")

    fake.connect = refuse
    fake.drop_connection()


def make_runtime(env, **over):
    config = over.pop("config", env.config)
    kwargs = dict(calendar=CALENDAR, baskets=env.baskets, client=env.client,
                  connectors={}, now=env.clock, alert=env.alerts.append,
                  http_get=lambda *a, **k: b"")
    kwargs.update(over)
    return Runtime(env.store, config, env.session, **kwargs)


def leaderboard_config(**overrides):
    """The leaderboard stays constructed for ranking, but buys have one
    authority: the stored directional decision."""
    return config_with(orchestrator__research_cycle__enabled=True,
                       universe__tickers=TICKERS, **overrides)


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = Clock(DAY.replace(hour=10, minute=0))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    cfg = config_with(universe__tickers=TICKERS)
    path = tmp_path / "baskets.yaml"
    path.write_text(yaml.safe_dump(BASKETS), encoding="utf-8")
    fake = FakeBroker(cash=100_000.0, prices=dict(PRICES), now=clock)
    for ticker, price in PRICES.items():
        fake.set_bars(ticker, session_bars(ticker, DAY, start=price, wiggle=0.01))
    session, fake = fake_session(fake)
    st = store()
    transport = RuntimeTransport()
    client = QcaClient(transport, BudgetLedger(cfg, now=clock))
    alerts: list[str] = []
    baskets = BasketManager(path)
    namespace = SimpleNamespace(store=st, config=cfg, clock=clock, fake=fake, session=session,
                                baskets=baskets, client=client, transport=transport,
                                alerts=alerts, tmp_path=tmp_path)
    namespace.runtime = make_runtime(namespace)
    yield namespace
    st.close()


# -- bar grid -------------------------------------------------------------------


@pytest.mark.parametrize("hhmm,expected", [
    ((9, 0), None), ((9, 29), None), ((9, 30), None), ((9, 44), None),
    ((9, 45), (9, 45)), ((10, 7), (10, 0)), ((10, 15), (10, 15)),
    ((15, 59), (15, 45)), ((16, 0), (16, 0)), ((18, 30), (16, 0)),
])
def test_bar_boundary_floors_onto_the_session_grid(hhmm, expected):
    now = DAY.replace(hour=hhmm[0], minute=hhmm[1])
    want = DAY.replace(hour=expected[0], minute=expected[1]) if expected else None
    assert bar_boundary(now, CALENDAR, 15) == want


def test_bar_boundary_half_day_and_closed_days():
    assert bar_boundary(HALF_DAY.replace(hour=13, minute=20), CALENDAR, 15) == \
        HALF_DAY.replace(hour=13, minute=0)
    assert bar_boundary(HALF_DAY.replace(hour=12, minute=50), CALENDAR, 15) == \
        HALF_DAY.replace(hour=12, minute=45)
    sunday = DAY.replace(day=15, hour=11)          # 2026-11-15 is a Sunday
    assert bar_boundary(sunday, CALENDAR, 15) is None
    thanksgiving = DAY.replace(day=26, hour=11)    # 2026-11-26 is a holiday
    assert bar_boundary(thanksgiving, CALENDAR, 15) is None


def test_bar_boundary_utc_input_is_converted_to_et():
    now = DAY.replace(hour=10, minute=7).astimezone(timezone.utc)
    assert bar_boundary(now, CALENDAR, 15) == DAY.replace(hour=10, minute=0)


def test_bar_boundary_ignores_broker_after_hours_state():
    c = MarketCalendar(lambda d: SessionInfo(d, is_open=False, source="broker"))
    after_close = DAY.replace(hour=16, minute=30)
    assert bar_boundary(after_close, c, 15) == DAY.replace(hour=16, minute=0)


# -- lifecycle ------------------------------------------------------------------


def test_start_refuses_without_a_pinned_paper_account(env):
    rt = make_runtime(env, config=config_with(broker__paper_acc_id=None))
    with pytest.raises(BrokerError, match="paper_acc_id"):
        rt.start()
    assert rt.started is False
    assert env.fake.submit_count == 0


def test_start_connects_reconciles_and_backfills(env):
    rt = env.runtime
    out = rt.start()
    assert out["paper_acc_id"] == 5830191
    assert set(out["recovery"]) >= {"matched", "ambiguous"}
    assert rt.started and rt.execution.ready
    assert sum(out["backfill"].values()) > 0
    bars = env.store.query(type="bar", subject="NVDA", limit=1000)
    assert bars and all(b.payload["completed"] for b in bars)
    assert any("5830191" in m for m in rt.notifier.sent)


def test_restart_recovers_before_any_submission(env):
    env.runtime.start()
    did = approved(env, "NVDA")
    env.runtime.execution.queue_decision(did)
    env.runtime.execution.drain()
    assert env.fake.submit_count == 1
    # a fresh process over the same store: the gate is locked until recover()
    restarted = make_runtime(env)
    assert restarted.execution.ready is False
    assert restarted.execution.drain() == []
    restarted.start()
    assert restarted.execution.ready is True
    assert env.fake.submit_count == 1  # no blind retry of the filled order


# -- tick -----------------------------------------------------------------------


def test_tick_processes_each_boundary_once(env):
    rt = env.runtime
    rt.start()
    first = rt.tick()
    assert first["bar_close"]["bar_end"] == to_utc_iso(DAY.replace(hour=10, minute=0))
    assert first["bar_close"]["rows"] == len(TICKERS)
    env.clock.advance(minutes=5)
    assert "bar_close" not in rt.tick()
    env.clock.advance(minutes=10)
    third = rt.tick()
    assert third["bar_close"]["bar_end"] == to_utc_iso(DAY.replace(hour=10, minute=15))
    # one snapshot per ticker per bar: the same-bar refresh supersedes, not stacks
    for ticker in TICKERS:
        rows = env.store.query(type="leaderboard_snapshot", subject=ticker, limit=100)
        ends = [r.payload["bar_end"] for r in rows]
        assert len(ends) == len(set(ends)) == 2


def test_tick_skips_everything_when_no_snapshot_exists(env):
    outage(env.fake)
    report = env.runtime.tick()
    assert report["skipped"]
    assert "bar_close" not in report and "orders" not in report
    assert env.fake.submit_count == 0


def test_gateway_drop_after_a_good_refresh_marks_state_stale(env):
    rt = env.runtime
    rt.start()
    rt.tick()
    outage(env.fake)
    env.clock.advance(minutes=15)
    report = rt.tick()
    assert report["state_fresh"] is False
    assert rt.portfolio.entries_allowed() is False
    assert env.fake.submit_count == 0
    assert any("New buys blocked" in a for a in env.alerts)


def test_tick_order_runs_risk_before_cycles_and_orders(env):
    rt = env.runtime
    rt.start()
    seen: list[str] = []
    for name in ("poll_feeds", "bar_close", "run_cycles"):
        original = getattr(rt, name)

        def wrapper(*a, _name=name, _original=original, **kw):
            seen.append(_name)
            return _original(*a, **kw)

        setattr(rt, name, wrapper)
    original_evaluate = rt.risk.evaluate

    def evaluate(*a, **kw):
        seen.append("risk")
        return original_evaluate(*a, **kw)

    rt.risk.evaluate = evaluate
    original_drain = rt.execution.drain

    def drain(*a, **kw):
        seen.append("orders")
        return original_drain(*a, **kw)

    rt.execution.drain = drain
    rt.tick()
    assert seen.index("risk") < seen.index("orders")
    assert seen.index("bar_close") < seen.index("run_cycles")
    # exits and the entry scan precede feed interpretation and LLM cycles
    assert seen.index("risk") < seen.index("bar_close") < seen.index("poll_feeds")
    assert seen.index("bar_close") < seen.index("run_cycles")


def test_daily_features_written_only_at_the_closing_bar(env):
    rt = env.runtime
    rt.start()
    env.clock.now = DAY.replace(hour=15, minute=45)
    assert "daily_features" not in rt.tick()["bar_close"]
    assert env.store.query(type="feature_snapshot", subject="NVDA", limit=10) == []
    env.clock.now = DAY.replace(hour=16, minute=0)
    report = rt.tick()
    assert len(report["bar_close"]["daily_features"]) == len(TICKERS)
    snap = env.store.latest("feature_snapshot", "NVDA")
    assert snap.payload["features"]["equity"] == pytest.approx(100_000.0)
    env.clock.advance(minutes=5)
    assert "bar_close" not in rt.tick()  # the closing bar is not processed twice


def test_restart_does_not_double_count_a_bar_or_reset_a_streak(env):
    rt = env.runtime
    rt.start()
    rt.tick()
    env.clock.advance(minutes=15)
    rt.tick()
    before = {r.ticker: r.persistence for r in latest_rows(env.store, TICKERS)}
    restarted = make_runtime(env)
    restarted.start()
    restarted.tick()  # same boundary as the last processed bar
    after = {r.ticker: r.persistence for r in latest_rows(env.store, TICKERS)}
    assert after == before
    for ticker in TICKERS:
        rows = env.store.query(type="leaderboard_snapshot", subject=ticker, limit=100)
        ends = [r.payload["bar_end"] for r in rows]
        assert len(ends) == len(set(ends))


# -- feeds ----------------------------------------------------------------------


def test_feed_item_processed_once_and_not_again_after_restart(env):
    feed = StubFeed([news_item(env.clock)])
    rt = make_runtime(env, connectors={"news": feed})
    rt.start()
    first = rt.poll_feeds()
    assert first == {"appended": 1, "processed": 1, "interpreted": 1, "deferred": 0}
    item = env.store.query(type="feed_item", limit=10)[0]
    assert env.store.latest("extraction", subject=item.id) is not None
    assert env.store.latest("interpretation", subject=item.id) is not None
    env.clock.advance(minutes=5)
    assert rt.poll_feeds()["processed"] == 0
    restarted = make_runtime(env, connectors={"news": feed})
    restarted.start()
    env.clock.advance(minutes=5)
    assert restarted.poll_feeds() == {"appended": 0, "processed": 0, "interpreted": 0,
                                      "deferred": 0}
    assert len(env.store.query(type="extraction", subject=item.id, limit=100)) == 1


def test_feed_poll_cadence_is_config_driven(env):
    feed = StubFeed([news_item(env.clock)])
    rt = make_runtime(env, connectors={"news": feed})
    rt.start()
    rt.tick()
    assert feed.fetches == 1
    env.clock.advance(seconds=30)
    rt.tick()
    assert feed.fetches == 1  # feeds.poll_interval_seconds is 60
    env.clock.advance(seconds=31)
    rt.tick()
    assert feed.fetches == 2


def test_feed_interpretation_is_bounded_per_tick(env):
    feed = StubFeed([news_item(env.clock),
                     news_item(env.clock, title="NVDA raises full-year guidance")])
    rt = make_runtime(env, config=config_with(universe__tickers=TICKERS,
                                              runtime__feed_interpret_seconds=0),
                      connectors={"news": feed})
    rt.start()
    report = rt.poll_feeds()
    assert report["appended"] == 2
    assert report["processed"] == 0 and report["deferred"] == 2
    assert rt.poll_feeds()["deferred"] == 2  # still pending, drained by later ticks


def test_feed_backlog_interpreted_newest_first(env):
    old = replace(news_item(env.clock, title="NVDA old coverage"),
                  effective_at=env.clock() - timedelta(days=2))
    fresh = news_item(env.clock, title="NVDA raises full-year guidance")
    rt = make_runtime(env, connectors={"news": StubFeed([old, fresh])})
    rt.start()
    assert rt.poll_feeds()["processed"] == 2
    interps = list(reversed(env.store.query(type="interpretation", limit=10)))
    first_source = next(l["id"] for l in interps[0].links if l["rel"] == "source")
    assert env.store.get(first_source).payload["title"] == "NVDA raises full-year guidance"


def test_feed_candidate_window_keeps_the_freshest_items(env):
    # RSS feeds arrive newest-first; with 5 fresh items and a 3-item window a
    # recorded_at window would keep the three OLDEST appended items.
    items = [replace(news_item(env.clock, title=f"NVDA item {i}"),
                     effective_at=env.clock() - timedelta(hours=i))
             for i in range(5)]
    rt = make_runtime(env, config=config_with(universe__tickers=TICKERS,
                                              runtime__feed_scan_limit=3),
                      connectors={"news": StubFeed(items)})
    rt.start()
    assert rt.poll_feeds()["processed"] == 3
    interps = list(reversed(env.store.query(type="interpretation", limit=10)))
    sources = [next(l["id"] for l in r.links if l["rel"] == "source") for r in interps]
    titles = {env.store.get(s).payload["title"] for s in sources}
    assert titles == {"NVDA item 0", "NVDA item 1", "NVDA item 2"}


def test_agent_waits_keep_the_quote_snapshot_fresh(env):
    rt = env.runtime
    rt.start()
    env.clock.advance(seconds=120)  # a long agent wait: the tick's refresh ages out
    assert rt.portfolio.is_fresh() is False
    rt.client.dispatch("analyst", "analyze", {}, timeout=5)
    assert rt.portfolio.is_fresh() is True


# -- market data ----------------------------------------------------------------


def test_unknown_spread_is_none_not_zero(env):
    rt = env.runtime
    rt.start()
    env.fake.order_book_fails = True
    spreads = rt.spreads()
    assert set(spreads) == set(rt.tickers)
    assert all(v is None for v in spreads.values())
    report = rt.tick()
    rows = latest_rows(env.store, TICKERS)
    assert all(r.spread_bps is None for r in rows)
    assert report["bar_close"]["rows"] == len(TICKERS)


def test_runtime_polls_every_ranked_name_not_just_the_research_universe(env):
    rt = env.runtime
    rt.start()
    assert set(rt.tickers) == set(TICKERS)
    snap = rt.portfolio.snapshot()
    assert set(snap.quotes) == set(TICKERS)
    assert set(snap.instruments) == set(TICKERS)


# -- gates still bind in the live wiring -----------------------------------------


def test_cycle_budget_stops_after_the_first_cycle(env):
    cfg = leaderboard_config(runtime__cycles_budget_seconds=0)
    rt = make_runtime(env, config=cfg)
    rt.start()
    for ticker in ("NVDA", "AMD"):
        rt.triggers.request_cycle(ticker, {"kind": "interpretation"})
    ran = rt.run_cycles()
    assert len(ran) == 1  # the budget is spent: quotes refresh, the next tick resumes
    assert len(rt.triggers._queued) == 1


def test_pause_blocks_entries_but_never_a_risk_exit(env):
    rt = env.runtime
    rt.start()
    env.fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=50,
                                       order_type="market", client_order_id="seed-nvda"))
    rt.portfolio.refresh()
    rt.control_state.paused = True
    entry = approved(env, "AMD", action="buy", target=0.05)
    exit_ = approved(env, "NVDA", action="sell", target=0.0)
    rt.execution.queue_decision(entry, priority="entry")
    rt.execution.queue_decision(exit_, priority="risk")
    outcomes = rt.execution.drain()
    assert "paused" in outcomes and "filled" in outcomes
    assert current_state(env.store, entry) == "abandoned"
    assert current_state(env.store, exit_) == "filled"
    orders = env.store.query(type="order", limit=10)
    assert [o.payload["side"] for o in orders] == ["sell"]


def test_cluster_factors_are_wired_into_the_live_validator(env):
    rt = env.runtime
    rt.start()
    rt.tick()
    # NVDA and AMD share a sector label: the live validator must see that group
    factors = rt.validator._extra_factors()
    semis = next(f for f in factors if f.name == "sector:semis")
    assert set(semis.members) >= {"NVDA", "AMD"}
    assert semis.max_weight == pytest.approx(0.25)
    # probability entries are gated by forecast records, not the leaderboard rank gate
    assert rt.validator._entry_gate is None


# -- hot reload -----------------------------------------------------------------


def test_hot_config_edit_reaches_per_call_readers(tmp_path, env):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(env.config.values), encoding="utf-8")
    manager = ConfigManager(path)
    rt = make_runtime(env, config=manager)
    assert isinstance(rt.config, LiveConfig)
    rt.start()
    rt.tick()
    high_vol = [r for r in latest_rows(env.store, TICKERS) if r.basket == "high_vol"]
    assert sum(1 for r in high_vol if r.top_n) == 2
    values = env.config.values
    values["leaderboard"]["entry"]["top_n"] = 1
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    stat = path.stat()
    os.utime(path, (stat.st_atime + 10, stat.st_mtime + 10))
    env.clock.advance(minutes=15)
    rt.tick()
    assert rt.config.get("leaderboard.entry.top_n") == 1
    high_vol = [r for r in latest_rows(env.store, TICKERS) if r.basket == "high_vol"]
    assert sum(1 for r in high_vol if r.top_n) == 1
    assert rt.execution.ready is True  # the in-flight gate was not rebuilt


# -- supervised loop --------------------------------------------------------------


async def test_run_ticks_until_stopped(env, monkeypatch):
    rt = env.runtime
    stop = asyncio.Event()
    ticks: list[int] = []

    def tick(*a, **kw):
        ticks.append(1)
        if len(ticks) >= 3:
            stop.set()
        return {"as_of": to_utc_iso(env.clock())}

    monkeypatch.setattr(rt, "tick", tick)
    await rt.run(stop=stop, tick_seconds=0)
    assert len(ticks) == 3
    assert rt.started is True


async def test_a_failing_tick_alerts_and_does_not_end_the_run(env, monkeypatch):
    rt = env.runtime
    stop = asyncio.Event()
    calls: list[int] = []

    def tick(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("broker exploded")
        stop.set()
        return {}

    monkeypatch.setattr(rt, "tick", tick)
    await rt.run(stop=stop, tick_seconds=0)
    assert len(calls) == 2
    assert any("broker exploded" in a for a in env.alerts)


def test_reconciliation_anomaly_routes_as_safety_critical_fast_cycle(env):
    rt = env.runtime
    rt.triggers.demote_fast_lane = True  # governor armed against ordinary news
    rt.execution.on_reconciliation_anomaly("NVDA", "order abc unknown after gateway loss")
    cycle = rt.triggers.dequeue()
    assert cycle is not None and cycle.lane == "fast"
    assert cycle.triggers[0]["kind"] == "reconciliation_anomaly"
    assert is_safety_critical(cycle.triggers[0])

# -- S17: single-instance lock (§17.1) -------------------------------------------


def test_single_instance_lock_blocks_a_second_holder(tmp_path):
    from moomoo_bot.runtime import InstanceLockError, single_instance_lock
    path = tmp_path / "evidence.sqlite3"
    with single_instance_lock(path):
        with pytest.raises(InstanceLockError):
            with single_instance_lock(path):
                pass
    with single_instance_lock(path):
        pass  # released on exit — a clean shutdown never strands the lock


def test_main_refuses_a_second_instance_before_building(tmp_path, monkeypatch):
    import moomoo_bot.runtime as runtime_mod
    path = tmp_path / "evidence.sqlite3"

    def refuse_build(**kwargs):
        raise AssertionError("build_live must not run while another instance holds the lock")

    monkeypatch.setattr(runtime_mod, "build_live", refuse_build)
    with runtime_mod.single_instance_lock(path):
        assert runtime_mod.main(["--store", str(path), "--once"]) == 1


# -- S17: weekly digest delivery (§16.5) -----------------------------------------


def friday_runtime(env):
    config = config_with(universe__tickers=TICKERS,
                         measurement__digest_dir=str(env.tmp_path / "digests"))
    return make_runtime(env, config=config)


def test_digest_emitted_once_after_friday_close_and_survives_restart(env):
    rt = friday_runtime(env)
    env.clock.advance(days=4, hours=6, minutes=30)  # Mon 10:00 -> Fri 16:30 ET
    report = rt.tick()
    path = report["digest"]
    assert path is not None
    text = (env.tmp_path / "digests" / "digest-2026-11-20.txt").read_text(encoding="utf-8")
    assert "Weekly digest" in text and "upper bound on edge" in text
    assert env.store.latest("digest", subject="2026-11-20") is not None
    assert any(s.startswith("[DIGEST]") for s in rt.notifier.sent)
    assert rt.maybe_emit_digest() is None  # same process, same date
    restarted = friday_runtime(env)
    assert restarted.maybe_emit_digest() is None  # durable across restarts


def test_digest_waits_for_the_close_and_the_configured_weekday(env):
    rt = friday_runtime(env)
    assert rt.maybe_emit_digest() is None  # Monday
    env.clock.advance(days=4, hours=5)  # Fri 15:00 ET — before the close
    assert rt.maybe_emit_digest() is None
    assert not (env.tmp_path / "digests").exists()


# -- S17: exits never trapped with every agent disabled (§14/§17.1) -------------


def test_exits_never_trapped_with_all_agents_disabled(env):
    from moomoo_bot.interpret import UnconfiguredTransport
    client = QcaClient(UnconfiguredTransport(), BudgetLedger(env.config, now=env.clock))
    rt = make_runtime(env, client=client)
    rt.start()

    seeds = 0

    def seed(ticker, qty):
        nonlocal seeds
        seeds += 1
        env.fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                           order_type="market",
                                           client_order_id=f"seed-{ticker}-{seeds}"))
        rt.portfolio.refresh()

    # hard news event => confirmed close, no agent anywhere in the path
    seed("NVDA", 100)
    rt.risk.observe("NVDA", "news_severity", "cluster:fraud", 0.95, [])
    rt.risk.observe("NVDA", "news_severity", "cluster:halt", 0.95, [])
    rt.portfolio.refresh()
    results = rt.risk.evaluate()
    assert any(r["ticker"] == "NVDA" and r["action"] == "close" for r in results)
    sells = [o for o in env.store.query(type="order", limit=100)
             if o.payload["side"] == "sell" and o.payload["ticker"] == "NVDA"]
    assert sells and sells[0].payload["quantity"] == 100.0

    # operator flatten exits without agents
    seed("AMD", 50)
    rt.controls.flatten()
    rt.portfolio.refresh()
    assert not any(p.ticker == "AMD" and p.quantity > 0
                   for p in rt.portfolio.snapshot().positions)

    # kill exits everything and blocks entries, but a risk exit still drains
    seed("SPY", 40)
    rt.controls.kill()
    rt.portfolio.refresh()
    assert not any(p.quantity > 0 for p in rt.portfolio.snapshot().positions)
    entry = approved(env, "NVDA", action="buy", target=0.05)
    rt.execution.queue_decision(entry, priority="entry")
    assert rt.execution.drain() == ["paused"]
    assert current_state(env.store, entry) == "abandoned"
    seed("NVDA", 10)
    rt.execution.author_exit("NVDA", 10, priority="risk", reason="agents disabled")
    assert rt.execution.drain() == ["filled"]


# -- S17: operator commands over Telegram (§13) ----------------------------------


class StubTelegram:
    def __init__(self):
        self.pending: list[tuple[str, str]] = []
        self.drained = False

    def drain(self):
        self.drained = True
        self.pending = []

    def poll_commands(self):
        out, self.pending = self.pending, []
        return out


def test_operator_commands_drive_controls_through_telegram(env):
    stub = StubTelegram()
    stub.pending = [("kill", "")]  # queued while offline — must be discarded
    rt = make_runtime(env, telegram=stub)
    rt.start()
    assert rt.tick()["operator_commands"] == []
    assert stub.drained and not rt.control_state.killed

    env.fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=50,
                                       order_type="market", client_order_id="tg-seed"))
    rt.portfolio.refresh()
    stub.pending = [("pause", "")]
    assert rt.tick()["operator_commands"] == ["pause"]
    assert rt.control_state.paused and not rt.control_state.killed

    stub.pending = [("flatten", "")]
    assert rt.tick()["operator_commands"] == ["flatten"]
    assert not any(p.quantity > 0 for p in rt.portfolio.snapshot().positions)

    stub.pending = [("kill", ""), ("resume", "")]
    assert rt.tick()["operator_commands"] == ["kill", "resume"]
    assert not rt.control_state.killed and not rt.control_state.paused

    stub.pending = [("pause", "bogus"), ("wat", "")]
    assert rt.tick()["operator_commands"] == []
    assert not rt.control_state.paused
    assert any("Usage: /pause" in s for s in rt.notifier.sent)
    assert any("Unknown command /wat" in s for s in rt.notifier.sent)


def test_operator_kill_works_while_the_gateway_is_down(env):
    stub = StubTelegram()
    rt = make_runtime(env, telegram=stub)
    rt.start()
    rt.tick()  # prime
    outage(env.fake)
    env.clock.advance(minutes=15)
    stub.pending = [("kill", "")]
    report = rt.tick()
    assert report["operator_commands"] == ["kill"]
    assert rt.control_state.killed
    assert report["state_fresh"] is False  # broker unreachable, command still landed


# -- probability mode wiring ------------------------------------------------------

FRIDAY = DAY - timedelta(days=3)


def probability_config(**over):
    base = dict(
        strategy__engine="probability", probability__enabled=True,
        orchestrator__research_cycle__enabled=False,
        universe__tickers=TICKERS,
        probability__directional__contest_cutoff_et="15:30",
    )
    base.update(over)
    return config_with(**base)


class ProbabilityTransport:
    """Deterministic forecaster answers; any other role is a wiring failure."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        if role == "interpretation":
            return {"relevant": True, "sentiment": "bullish", "category": "news",
                    "thesis_impact": "supports", "importance": 0.5,
                    "supporting_evidence": [], "uncertainty": 0.1,
                    "abstain": False, "reasoning_summary": "ok"}, 10
        if role != "probability_forecaster":
            raise AssertionError(f"unexpected dispatch {role}/{task}")
        return {
            "long_bracket": {"type": "choice",
                             "probabilities": {"target_first": 0.41,
                                               "stop_first": 0.34, "neither": 0.25},
                             "choice": "target_first"},
            "direction": {"type": "noul", "noul": 0.57},
            "rationale": "deterministic test answer",
            "cited_evidence_ids": list(context.get("evidence_ids") or [])[:1],
        }, 40


def probability_env(tmp_path, monkeypatch, *, config=None):
    clock = Clock(DAY.replace(hour=10, minute=0))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    cfg = config or probability_config()
    path = tmp_path / "baskets.yaml"
    path.write_text(yaml.safe_dump(BASKETS), encoding="utf-8")
    fake = FakeBroker(cash=100_000.0, prices=dict(PRICES), now=clock)
    for ticker, price in PRICES.items():
        fake.set_bars(ticker, session_bars(ticker, FRIDAY, start=price, wiggle=0.01)
                      + session_bars(ticker, DAY, start=price, wiggle=0.01))
    session, fake = fake_session(fake)
    st = store()
    for seq, ticker in enumerate(TICKERS):
        add_news(st, f"{ticker} demand outlook improves", ticker=ticker,
                 age_hours=1.0, now=clock(), seq=seq)
    transport = ProbabilityTransport()
    client = QcaClient(transport, BudgetLedger(cfg, now=clock))
    env = SimpleNamespace(store=st, config=cfg, clock=clock, fake=fake, session=session,
                          baskets=BasketManager(path), client=client, transport=transport,
                          alerts=[], tmp_path=tmp_path)
    env.runtime = make_runtime(env, config=cfg, client=client)
    return env


def test_hot_engine_flip_is_rejected_and_the_entry_path_stays_closed(tmp_path, monkeypatch):
    clock = Clock(DAY.replace(hour=10, minute=0))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    values = probability_config().values
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    manager = ConfigManager(path)
    baskets_path = tmp_path / "baskets.yaml"
    baskets_path.write_text(yaml.safe_dump(BASKETS), encoding="utf-8")
    fake = FakeBroker(cash=100_000.0, prices=dict(PRICES), now=clock)
    for ticker, price in PRICES.items():
        fake.set_bars(ticker, session_bars(ticker, FRIDAY, start=price, wiggle=0.01)
                      + session_bars(ticker, DAY, start=price, wiggle=0.01))
    session, fake = fake_session(fake)
    st = store()
    for seq, ticker in enumerate(TICKERS):
        add_news(st, f"{ticker} demand outlook improves", ticker=ticker,
                 age_hours=1.0, now=clock(), seq=seq)
    client = QcaClient(ProbabilityTransport(), BudgetLedger(manager.current(), now=clock))
    rt = Runtime(st, manager, session, calendar=MarketCalendar(),
                 baskets=BasketManager(baskets_path), client=client, connectors={},
                 now=clock, alert=lambda m: None, http_get=lambda *a, **k: b"")
    rt.start()
    assert rt.validator._entry_gate is None

    # there is no second engine to hot-flip to: the retired engine is rejected
    # and the live snapshot keeps the directional authority
    values["strategy"]["engine"] = "leaderboard"
    values["probability"]["enabled"] = False
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    stat = path.stat()
    os.utime(path, (stat.st_atime + 10, stat.st_mtime + 10))
    assert rt.config.get("strategy.engine") == "probability"
    assert rt.validator._entry_gate is None

    # the agent entry path stays closed: a buy proposal with no forecast binding
    # is rejected exactly as it was before the flip
    agent_buy = {"action": "buy", "ticker": "NVDA", "target_weight": 0.02,
                 "thesis": "hot flip would reopen the agent path",
                 "thesis_evidence_ids": ["ev-1"], "invalidation": "none",
                 "horizon": "days", "confidence": 0.7, "cited_evidence_ids": ["ev-1"],
                 "reference_price": 100.0}
    verdict = rt.validator.validate(agent_buy, "hot-flip-agent-buy", clock())
    assert verdict.approved is False
    assert any("directional_decision_id" in reason for reason in verdict.reasons)

    report = rt.tick(now=clock())
    bar = report["bar_close"]
    assert "probability" in bar and "probability_candidates" in bar
    assert bar["proposals"] == []  # the legacy leaderboard pipeline never fired
    st.close()


def test_bracket_preempt_wiring_is_pinned_in_probability_mode(tmp_path, monkeypatch):
    env = probability_env(tmp_path, monkeypatch)
    rt = env.runtime
    assert getattr(rt.risk.exit_preempt, "__self__", None) is rt.brackets
    assert getattr(rt.risk.exit_preempt, "__func__", None) is type(rt.brackets).preempt
    assert getattr(rt.controls.bracket_preempt, "__self__", None) is rt.brackets
    assert getattr(rt.controls.bracket_preempt, "__func__", None) is type(rt.brackets).preempt
    env.store.close()


def test_bracket_preempt_is_always_wired(env):
    rt = make_runtime(env, config=leaderboard_config())
    assert rt.brackets is not None
    assert callable(rt.risk.exit_preempt)
    assert rt.controls.bracket_preempt == rt.risk.exit_preempt


def test_probability_tick_manages_exits_before_the_bar_close_and_never_retries_it(
        tmp_path, monkeypatch):
    env = probability_env(tmp_path, monkeypatch)
    rt = env.runtime
    rt.start()
    seen: list[str] = []
    real_evaluate = rt.risk.evaluate
    rt.risk.evaluate = lambda *a, **kw: (seen.append("risk"), real_evaluate(*a, **kw))[1]
    real_watch = rt.probability_runner.on_tick
    rt.probability_runner.on_tick = lambda *a, **kw: (seen.append("watch"),
                                                      real_watch(*a, **kw))[1]
    real_close = rt.bar_close
    rt.bar_close = lambda *a, **kw: (seen.append("bar_close"), real_close(*a, **kw))[1]
    close_calls: list[int] = []

    def boom(*a, **kw):
        close_calls.append(1)
        raise RuntimeError("boom")

    rt.probability_runner.on_bar_close = boom
    report = rt.tick(now=env.clock())  # must not raise
    assert report["bar_close"]["error"] == "boom"
    assert seen.index("risk") < seen.index("bar_close")
    assert seen.index("watch") < seen.index("bar_close")
    assert rt._last_bar == DAY.replace(hour=10, minute=0)
    assert any("bar close failed" in a for a in env.alerts)
    assert len(close_calls) == 1
    env.clock.advance(minutes=1)
    second = rt.tick(now=env.clock())
    assert "bar_close" not in second
    assert len(close_calls) == 1  # the failed bar is never retried forever
    env.store.close()


async def test_probability_run_watches_exits_between_full_ticks(tmp_path, monkeypatch):
    env = probability_env(tmp_path, monkeypatch, config=probability_config(
        probability__execution__managed_exit_interval_seconds=0.01))
    rt = env.runtime
    stop = asyncio.Event()
    full: list[int] = []
    watch: list[int] = []

    def tick(*a, **kw):
        full.append(1)
        if len(full) >= 5:  # bounded: a wrong cadence fails here, it never hangs
            stop.set()
        return {}

    def on_tick(*a, **kw):
        watch.append(1)
        if len(watch) >= 3:
            stop.set()
        return {}

    monkeypatch.setattr(rt, "tick", tick)
    monkeypatch.setattr(rt.probability_runner, "on_tick", on_tick)

    def advancing():
        env.clock.advance(seconds=1)
        return env.clock()

    monkeypatch.setattr(rt, "_now", advancing)
    await rt.run(stop=stop, tick_seconds=15)
    assert len(full) == 1
    assert len(watch) >= 3
    env.store.close()


def test_broker_market_state_is_memoized_per_clock_instant(env):
    rt = env.runtime
    day = et_date(env.clock())
    rt.portfolio._market_state_cache = None  # construction already warmed it
    calls: list = []
    real = env.fake.get_market_state
    env.fake.get_market_state = lambda d: (calls.append(d), real(d))[1]
    assert rt.portfolio._broker_market_state(day) is not None
    assert rt.portfolio._broker_market_state(day) is not None
    assert len(calls) == 1
    env.clock.advance(seconds=1)
    assert rt.portfolio._broker_market_state(day) is not None
    assert len(calls) == 2
    env.clock.advance(seconds=1)
    assert rt.portfolio._broker_market_state(day + timedelta(days=1)) is None
    assert len(calls) == 2  # another date never reaches the broker


def test_bracket_tickers_hook_is_always_wired(env):
    leaderboard = make_runtime(env, config=leaderboard_config())
    assert callable(leaderboard.controls.bracket_tickers)
    hook = env.runtime.controls.bracket_tickers
    assert callable(hook)
    env.runtime.brackets.tracked_tickers = lambda: ["NVDA"]
    assert hook() == ["NVDA"]


def test_bar_replay_report_returns_engine_probability_without_probability_mode(caplog):
    from moomoo_bot.replay import BarReplay

    cfg = probability_config(universe__tickers=["NVDA", "SPY"])
    bars = {"NVDA": session_bars("NVDA", DAY, start=100.0, wiggle=0.01),
            "SPY": session_bars("SPY", DAY, start=500.0, wiggle=0.01)}
    replay = BarReplay(bars, config=cfg)
    try:
        # The cutover deleted Runtime.probability_mode; if report() ever reads
        # it again, the run below fails with AttributeError.
        assert not hasattr(replay.runtime, "probability_mode")
        with caplog.at_level(logging.ERROR):
            report = replay.run()
    finally:
        replay.close()
    assert report["engine"] == "probability"
    probability = report["probability"]
    assert isinstance(probability, dict) and probability
    assert "forecasts" in probability and "trades" in probability
    assert "protection" in probability
    assert report["bars"] > 0


# -- universe discovery -------------------------------------------------------------


def test_discovery_rewrites_baskets_and_adopts_names(env):
    rows = [ScreenRow("AAPL", turnover_usd=9e9, range_pct=1.2),
            ScreenRow("XYZ", turnover_usd=8e9, range_pct=3.5),
            ScreenRow("NVDA", turnover_usd=7e9, range_pct=3.0),
            ScreenRow("KO", turnover_usd=6e9, range_pct=0.8)]
    for ticker in ("AAPL", "XYZ", "KO"):
        env.fake.set_price(ticker, 100.0)  # broker facts resolve these as stocks
    cfg = config_with(universe__tickers=TICKERS, discovery__active_names=3,
                      discovery__min_candidates=3)
    rt = make_runtime(env, config=cfg, screener=lambda **kw: rows)

    out = rt.tick()["discovery"]
    assert out["active"] == ["AAPL", "NVDA", "XYZ"]
    assert out["rewrote"] is True
    baskets = env.baskets.current().baskets
    assert list(baskets["low_vol"]) == ["AAPL"]
    assert list(baskets["high_vol"]) == ["NVDA", "XYZ"]
    assert list(baskets["broad_etf"]) == ["SPY"]        # fixed basket untouched
    assert {"AAPL", "XYZ"} <= set(rt.tickers)            # hot-adopted this tick
    assert {"AAPL", "XYZ"} <= set(rt.portfolio._tickers)
    assert env.store.latest("discovery_snapshot", DAY.date().isoformat()) is not None
    assert any("Daily stock scan for 2026-11-16" in m for m in rt.notifier.sent)
    assert rt.maybe_discover(now=env.clock()) is None    # once per trading day


def test_discovery_keeps_the_universe_when_the_screen_is_too_thin(env):
    before = env.baskets.current().baskets
    env.fake.set_price("AAPL", 100.0)
    cfg = config_with(universe__tickers=TICKERS, discovery__min_candidates=5)
    rt = make_runtime(env, config=cfg,
                      screener=lambda **kw: [ScreenRow("AAPL", turnover_usd=9e9)])
    out = rt.maybe_discover(now=env.clock())
    assert "error" in out
    assert env.baskets.current().baskets == before
    assert any("Daily stock scan failed" in a for a in env.alerts)


def test_discovery_admits_only_broker_fact_stock_and_etf(env):
    rows = [ScreenRow(t, turnover_usd=5e9, range_pct=1.0) for t in
            ("AAPL", "SPY", "BONDX", "OPTX", "WRTX", "MYSTX")]
    for ticker in ("AAPL", "SPY", "BONDX", "OPTX", "WRTX", "MYSTX"):
        env.fake.set_price(ticker, 100.0)
    env.fake.set_instrument("SPY", instrument_type="etf")
    env.fake.set_instrument("BONDX", instrument_type="bond")
    env.fake.set_instrument("OPTX", instrument_type="option")
    env.fake.set_instrument("WRTX", instrument_type="warrant")
    env.fake.set_instrument("MYSTX", instrument_type="unknown")
    rt = make_runtime(env)

    admitted = rt._admit_screened_equities(rows)
    assert [(r.ticker, r.stock_type) for r in admitted] == [
        ("AAPL", "STOCK"), ("SPY", "ETF")]


def test_discovery_type_lookup_failure_keeps_the_prior_universe(env):
    before = env.baskets.current().baskets
    env.fake.set_price("AAPL", 100.0)
    env.fake.instrument_info_fails = True
    cfg = config_with(universe__tickers=TICKERS, discovery__min_candidates=1)
    rt = make_runtime(env, config=cfg,
                      screener=lambda **kw: [ScreenRow("AAPL", turnover_usd=9e9,
                                                       range_pct=1.0)])
    out = rt.maybe_discover(now=env.clock())
    assert "error" in out
    assert env.baskets.current().baskets == before
    assert env.store.latest("discovery_snapshot", DAY.date().isoformat()) is None
    assert any("Daily stock scan failed" in a for a in env.alerts)


def test_discovery_keeps_a_held_name_absent_from_the_screen(env):
    env.fake.submit_order(OrderRequest(ticker="AMD", side="buy", quantity=10,
                                       order_type="market",
                                       client_order_id="held-amd"))
    rows = [ScreenRow("AAPL", turnover_usd=9e9, range_pct=1.2),
            ScreenRow("XYZ", turnover_usd=8e9, range_pct=3.5)]
    env.fake.set_price("AAPL", 100.0)
    env.fake.set_price("XYZ", 100.0)
    cfg = config_with(universe__tickers=TICKERS, discovery__active_names=2,
                      discovery__min_candidates=2)
    rt = make_runtime(env, config=cfg, screener=lambda **kw: rows)

    out = rt.maybe_discover(now=env.clock(), snapshot=rt.portfolio.refresh())
    assert "AMD" in out["active"]                        # held, not screened
    assert "AMD" in env.baskets.current().baskets["high_vol"]
    assert "AMD" in rt.tickers
    assert "AMD" in rt.portfolio._tickers


def test_build_live_wires_the_configured_rate_limits(tmp_path, monkeypatch):
    import moomoo_bot.runtime as runtime_mod

    captured = {}

    class RecordingSession:
        def __init__(self, transport, *, rate_limiter, backoff_seconds=None):
            captured["limiter"] = rate_limiter
            captured["backoff"] = backoff_seconds

    class NoSecrets:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, key, default=None):
            return default

    monkeypatch.setattr(runtime_mod, "BrokerSession", RecordingSession)
    monkeypatch.setattr(runtime_mod, "build_transport", lambda cfg, secrets: None)
    monkeypatch.setattr(runtime_mod, "Secrets", NoSecrets)

    runtime_mod.build_live(store_path=tmp_path / "live.sqlite3")
    cfg = ConfigManager().current()
    limiter = captured["limiter"]
    assert limiter._limits["quote"][0] == int(cfg.get("broker.rate_limits.quote_calls_per_30s"))
    assert limiter._limits["order"][0] == int(cfg.get("broker.rate_limits.order_calls_per_30s"))
    assert captured["backoff"] == cfg.get("broker.reconnect_backoff_seconds")


def test_arrangement_is_opt_in_and_owns_discovery_when_enabled(env):
    assert env.runtime.arrangement is None and env.runtime.sensorboard is None
    rt = make_runtime(env, config=config_with(
        universe__tickers=TICKERS, arrangement__enabled=True))
    assert rt.arrangement is not None and rt.sensorboard is not None
    assert rt.maybe_discover(now=env.clock(),
                             snapshot=rt.portfolio.snapshot()) is None
