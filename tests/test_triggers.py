"""S9 tests: clustering/coalescing, lanes, settle cap, concurrency (§6)."""

import logging
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.store.schemas import SchemaError
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.triggers import (TriggerEngine, is_safety_critical, news_age_seconds,
                                 priority_score)


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config():
    return ConfigSnapshot({
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL"]},
        "priority": {
            "weights": {"w_relevance": 0.20, "w_importance": 0.30, "w_category": 0.15,
                        "w_source": 0.10, "w_novelty": 0.15, "w_uncertainty": 0.10},
            "priority_immediate": 0.75, "priority_floor": 0.25,
            "category_weight": {"earnings": 0.9, "guidance": 0.9, "product": 0.6,
                                "macro": 0.7, "legal": 0.7, "personnel": 0.4,
                                "commentary": 0.2, "other": 0.3},
            "source_reliability": {"sec_filing": 1.0, "earnings_release": 0.95,
                                   "major_wire": 0.8, "news": 0.6, "macro_official": 0.9,
                                   "x": 0.3, "reddit": 0.25, "unknown": 0.4},
        },
        "triggers": {"news_settle_seconds": 900, "news_settle_max_seconds": 3600,
                     "cluster_similarity": 0.6, "cluster_window_hours": 12,
                     "max_concurrent_cycles": 2, "gap_alert_pct": 0.05},
    })


def add_story(store, clock, key, ticker="NVDA", title=None, text=None,
              event_type="news", source="news"):
    rid = store.append("feed_item", {
        "source": source, "tickers": [ticker],
        "title": title or "NVDA beats earnings expectations across the board",
        "text": text or "NVDA earnings revenue beat estimates strongly this quarter.",
        "normalized": text or "NVDA earnings revenue beat estimates strongly this quarter.",
        "event_type": event_type, "is_official": event_type == "filing", "url": ""},
        producer="test", effective_at=clock(), subject=key)
    return store.get(rid)


def add_interp(store, clock, source_rec, *, ticker="NVDA", importance=0.8,
               category="earnings", relevant=True, uncertainty=0.2, source="news",
               cycle_id=None):
    payload = {"ticker": ticker, "relevant": relevant, "sentiment": "bullish",
               "category": category, "thesis_impact": "supports",
               "importance": importance, "supporting_evidence": [],
               "uncertainty": uncertainty, "abstain": False,
               "reasoning_summary": "x", "source_item_id": source_rec.id,
               "source": source}
    if cycle_id:
        payload["cycle_id"] = cycle_id
    rid = store.append("interpretation", payload, producer="test",
                       recorded_at=clock(), subject=source_rec.id)
    return store.get(rid)


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))  # Monday, regular session
    engine = TriggerEngine(store, make_config(), MarketCalendar(), now=clock)
    yield store, clock, engine
    store.close()


def test_priority_score_components_logged():
    config = make_config()
    fields = {"relevant": 1.0, "importance": 0.8, "category": "earnings",
              "uncertainty": 0.2}
    score, comp = priority_score(fields, "news", 1.0, config)
    assert score == pytest.approx(0.2 + 0.24 + 0.135 + 0.06 + 0.15 - 0.02)
    assert set(comp) == {"relevance", "importance", "category", "source",
                         "novelty", "uncertainty"}
    # the model contributes relevance, importance, category and uncertainty;
    # source reliability and novelty are deterministic controls
    s2, _ = priority_score({**fields, "importance": 0.0}, "news", 0.0, config)
    assert s2 < score


def test_15_syndicated_copies_produce_one_cycle(env):
    store, clock, engine = env
    interps = []
    for i in range(15):
        rec = add_story(store, clock, f"copy-{i}")  # identical title+text
        engine.on_feed_item(rec)
        interp = add_interp(store, clock, rec)
        interps.append(interp)
        engine.on_interpretation(interp)
    first = engine.dequeue()
    assert first is not None and first.ticker == "NVDA"
    assert engine.dequeue() is None  # one cycle per ticker in flight
    clock.advance(900)
    engine.poll()  # slow-lane copies settle and merge into the running cycle
    assert engine.dequeue() is None
    running = engine._running["NVDA"]
    assert len(running["triggers"]) == 15
    assert {i.id for i in interps} <= running["interpretation_ids"]
    engine.cycle_done(first.cycle_id)
    assert engine.dequeue() is None  # nothing left: no second cycle ever existed


def test_settle_extension_capped(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a", text="NVDA earnings revenue beat estimates.")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec, importance=0.4))
    assert engine.dequeue() is None  # slow lane: settling
    t0 = clock.t
    for elapsed in (800, 1600, 2400, 3200):
        clock.t = t0 + timedelta(seconds=elapsed)
        linked = add_story(store, clock, f"link-{elapsed}",
                           text="NVDA earnings revenue beat estimates.")
        engine.on_feed_item(linked)
        engine.on_interpretation(add_interp(store, clock, linked, importance=0.4))
        engine.poll()
        assert engine.dequeue() is None  # keeps extending, never starves past cap
    clock.t = t0 + timedelta(seconds=3599)
    engine.poll()
    assert engine.dequeue() is None
    clock.t = t0 + timedelta(seconds=3600)
    engine.poll()
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "slow"


def test_hard_event_bypasses_settle_and_floor(env):
    store, clock, engine = env
    rec = add_story(store, clock, "filing-1", event_type="filing", source="sec_filing",
                    title="8-K filing — NVDA", text="8-K filed by NVDA.")
    engine.on_feed_item(rec)
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"
    assert cycle.triggers[0]["kind"] == "hard_event"
    # the later interpretation joins evidence, never fires a second trigger
    engine.on_interpretation(add_interp(store, clock, rec, importance=0.01))
    assert engine.dequeue() is None
    assert engine._running["NVDA"]["interpretation_ids"]


def test_below_floor_never_fires(env):
    store, clock, engine = env
    rec = add_story(store, clock, "noise", source="reddit",
                    title="NVDA commentary", text="NVDA mentioned in a comment.")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec, importance=0.0,
                                        category="commentary", relevant=False,
                                        uncertainty=0.9, source="reddit"))
    clock.advance(7200)
    engine.poll()
    assert engine.dequeue() is None


def test_concurrency_cap_and_release(env):
    store, clock, engine = env
    for ticker in ("NVDA", "AMD", "GOOGL"):
        rec = add_story(store, clock, f"f-{ticker}", ticker=ticker,
                        event_type="earnings", source="earnings_release",
                        title=f"{ticker} earnings release", text=f"{ticker} earnings revenue beat.")
        engine.on_feed_item(rec)
    c1, c2 = engine.dequeue(), engine.dequeue()
    assert c1 and c2
    assert engine.dequeue() is None  # global cap 2
    engine.cycle_done(c1.cycle_id)
    c3 = engine.dequeue()
    assert c3 is not None


def test_cycle_authored_evidence_never_triggers(env):
    store, clock, engine = env
    rec = add_story(store, clock, "critic-research")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec, cycle_id="cyc-123"))
    clock.advance(7200)
    engine.poll()
    assert engine.dequeue() is None


def test_dequeue_rereads_new_and_drops_superseded(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    engine.on_feed_item(rec)
    old = add_interp(store, clock, rec, importance=0.4)
    engine.on_interpretation(old)
    clock.advance(900)
    engine.poll()  # queued, not yet dequeued
    # correction supersedes the old interpretation while the cycle waits
    new = add_interp(store, clock, rec, importance=0.4)
    store.append("interpretation", {**new.payload}, producer="test",
                 subject=rec.id, supersedes=old.id)
    late = add_story(store, clock, "late", text="NVDA earnings revenue beat estimates.")
    engine.on_feed_item(late)
    late_interp = add_interp(store, clock, late, importance=0.4)
    engine.on_interpretation(late_interp)
    cycle = engine.dequeue()
    assert old.id not in cycle.interpretation_ids
    assert new.id in cycle.interpretation_ids or any(
        store.get(i).supersedes == old.id for i in cycle.interpretation_ids)
    assert late_interp.id in cycle.interpretation_ids


def test_fast_lane_demote_hook(env):
    store, clock, engine = env
    engine.demote_fast_lane = True
    rec = add_story(store, clock, "a")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec))  # score >= 0.75
    assert engine.dequeue() is None  # demoted to slow: must settle first
    clock.advance(900)
    engine.poll()
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "slow"


def test_unrelated_story_does_not_flush_settling_buffer(env):
    store, clock, engine = env
    a = add_story(store, clock, "a", text="NVDA earnings revenue beat estimates.")
    engine.on_feed_item(a)
    engine.on_interpretation(add_interp(store, clock, a, importance=0.4))
    assert engine.dequeue() is None
    clock.advance(10)  # only 10s into the 900s settle window
    b = add_story(store, clock, "b", title="NVDA announces new datacenter product line",
                  text="NVDA unveiled a datacenter product roadmap at a conference today.")
    engine.on_feed_item(b)
    engine.on_interpretation(add_interp(store, clock, b, importance=0.4))
    assert engine.dequeue() is None  # neither story has settled
    clock.advance(890)  # a's deadline reached, b still settling
    engine.poll()
    cycle = engine.dequeue()
    assert cycle is not None
    assert {t["source_item_id"] for t in cycle.triggers} == {a.id}
    engine.cycle_done(cycle.cycle_id)
    assert engine.dequeue() is None
    clock.advance(10)  # b's own deadline
    engine.poll()
    cycle_b = engine.dequeue()
    assert cycle_b is not None
    assert {t["source_item_id"] for t in cycle_b.triggers} == {b.id}


def test_hard_event_interpretation_after_cycle_done_fires(env):
    store, clock, engine = env
    rec = add_story(store, clock, "f1", event_type="filing", source="sec_filing",
                    title="8-K filing NVDA", text="8-K filed by NVDA today.")
    engine.on_feed_item(rec)
    c = engine.dequeue()
    assert c is not None
    engine.cycle_done(c.cycle_id)
    clock.advance(60)
    # LLM finally interprets the 8-K: fraud, priority >= immediate
    engine.on_interpretation(add_interp(store, clock, rec, importance=1.0,
                                        category="legal", uncertainty=0.0))
    follow = engine.dequeue()
    assert follow is not None and follow.lane == "fast"
    assert follow.cycle_id != c.cycle_id
    assert any(t.get("interpretation_id") for t in follow.triggers)


def test_midcycle_merge_spawns_followup_cycle(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec))  # fast cycle
    c = engine.dequeue()
    assert c is not None
    clock.advance(5)
    filing = add_story(store, clock, "f2", event_type="filing", source="sec_filing",
                       title="8-K NVDA guidance withdrawn", text="NVDA withdraws guidance in 8-K.")
    engine.on_feed_item(filing)  # merges into the RUNNING cycle
    assert filing.id not in c.source_item_ids  # runner's delivered copy is fixed
    engine.cycle_done(c.cycle_id)
    follow = engine.dequeue()
    assert follow is not None, "merged filing must reach a follow-up cycle"
    assert follow.cycle_id != c.cycle_id
    assert filing.id in follow.source_item_ids
    assert follow.lane == "fast"
    engine.cycle_done(follow.cycle_id)
    assert engine.dequeue() is None


def test_cluster_window_rolls_with_activity(env):
    store, clock, engine = env
    text = "NVDA earnings revenue beat estimates strongly this quarter."
    first = add_story(store, clock, "s0", text=text)
    engine.on_feed_item(first)
    engine.on_interpretation(add_interp(store, clock, first, importance=0.4))
    t0 = clock.t
    # linked copies every hour for 13 hours: the story never goes quiet
    for h in range(1, 14):
        clock.t = t0 + timedelta(hours=h)
        rec = add_story(store, clock, f"s{h}", text=text)
        engine.on_feed_item(rec)
        engine.on_interpretation(add_interp(store, clock, rec, importance=0.4))
        engine.poll()
        while (c := engine.dequeue()) is not None:
            engine.cycle_done(c.cycle_id)
    assert len(engine._clusters) == 1
    assert engine._clusters[0].id == first.id  # still the same story, not novel


def test_superseded_source_item_dropped_at_dequeue(env):
    store, clock, engine = env
    a = add_story(store, clock, "a", text="NVDA earnings revenue beat estimates.")
    engine.on_feed_item(a)
    engine.on_interpretation(add_interp(store, clock, a, importance=0.4))
    clock.advance(900)
    engine.poll()  # queued, not yet dequeued
    # correction supersedes the feed item itself while the cycle waits
    store.append("feed_item", {**a.payload, "text": "CORRECTED: NVDA missed estimates."},
                 producer="test", subject="a", supersedes=a.id)
    cycle = engine.dequeue()
    assert cycle is not None
    assert a.id not in cycle.source_item_ids


def test_gap_hard_event(env):
    store, clock, engine = env
    fri = datetime(2026, 11, 13, 15, 0, tzinfo=ET)
    mon_open = datetime(2026, 11, 16, 9, 35, tzinfo=ET)
    for ts, price in ((fri, 100.0), (mon_open, 106.5)):
        store.append("quote", {"source": "moomoo_quote", "tickers": ["NVDA"],
                               "event_type": "quote", "is_official": True,
                               "title": "q", "price": price, "volume": 1.0,
                               "quote_type": "synthetic", "normalized": ""},
                     producer="test", effective_at=ts, subject="NVDA")
    engine.check_gaps(["NVDA", "AMD"])
    cycle = engine.dequeue()
    assert cycle is not None and cycle.triggers[0]["kind"] == "gap"
    assert cycle.triggers[0]["gap_pct"] == pytest.approx(0.065)
    engine.cycle_done(cycle.cycle_id)
    engine.check_gaps(["NVDA"])  # already alerted today: no duplicate
    assert engine.dequeue() is None

def test_cycle_input_triggers_is_a_copy(env):
    store, clock, engine = env
    rec = add_story(store, clock, "f", event_type="filing", source="sec_filing",
                    title="8-K filing — NVDA", text="8-K filed by NVDA.")
    engine.on_feed_item(rec)
    cycle = engine.dequeue()
    cycle.triggers.append({"kind": "runner-mutation"})
    assert all(t.get("kind") != "runner-mutation"
               for t in engine._running["NVDA"]["triggers"])


def test_triggerless_cycle_is_dropped(env):
    store, clock, engine = env
    engine._queued["NVDA"] = {"cycle_id": "empty", "lane": "fast", "triggers": [],
                              "interpretation_ids": set(), "source_item_ids": set()}
    engine.request_cycle("AMD", {"kind": "scheduled_review"})
    cycle = engine.dequeue()
    assert cycle is not None and cycle.ticker == "AMD"
    assert "NVDA" not in engine._queued


def test_cycle_done_reports_activity(env):
    store, clock, engine = env
    rec = add_story(store, clock, "f", event_type="filing", source="sec_filing",
                    title="8-K filing — NVDA", text="8-K filed by NVDA.")
    engine.on_feed_item(rec)
    calls = []
    engine.on_activity = lambda: calls.append(1)
    cycle = engine.dequeue()
    engine.cycle_done(cycle.cycle_id)
    assert calls == [1]


def test_cancel_queued_reports_buffered_drops(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec, importance=0.4))
    assert engine.cancel_queued() == {"cycles": [], "buffered": 1}


# -- continuous relevance (§6.1) ------------------------------------------------


def test_priority_score_relevance_is_continuous():
    config = make_config()
    fields = {"relevant": 1.0, "importance": 0.8, "category": "earnings", "uncertainty": 0.2}
    full, comp_full = priority_score(fields, "news", 1.0, config)
    half, comp_half = priority_score({**fields, "relevant": 0.5}, "news", 1.0, config)
    zero, comp_zero = priority_score({**fields, "relevant": 0.0}, "news", 1.0, config)
    assert comp_full["relevance"] == pytest.approx(0.20)
    assert comp_half["relevance"] == pytest.approx(0.10)
    assert comp_zero["relevance"] == 0.0
    assert full - half == pytest.approx(0.10)
    assert half - zero == pytest.approx(0.10)


def test_priority_score_reads_legacy_boolean_relevance():
    config = make_config()
    legacy = {"relevant": True, "importance": 0.8, "category": "earnings", "uncertainty": 0.2}
    assert priority_score(legacy, "news", 1.0, config) == priority_score(
        {**legacy, "relevant": 1.0}, "news", 1.0, config)
    false_score = priority_score({**legacy, "relevant": False}, "news", 1.0, config)
    assert false_score[1]["relevance"] == 0.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 1.5, -0.2])
def test_priority_score_rejects_invalid_relevance(bad):
    with pytest.raises(SchemaError):
        priority_score({"relevant": bad}, "news", 1.0, make_config())


def test_model_inputs_and_deterministic_controls_both_move_score():
    """Field semantics: the model contributes relevance, importance, category
    and uncertainty; source reliability and novelty are deterministic controls."""
    config = make_config()
    fields = {"relevant": 1.0, "importance": 0.8, "category": "earnings", "uncertainty": 0.2}
    base, _ = priority_score(fields, "news", 1.0, config)
    for key, value in (("relevant", 0.0), ("importance", 0.0),
                       ("category", "commentary"), ("uncertainty", 1.0)):
        assert priority_score({**fields, key: value}, "news", 1.0, config)[0] < base
    assert priority_score(fields, "reddit", 1.0, config)[0] < base
    assert priority_score(fields, "news", 0.0, config)[0] < base


def test_stored_legacy_boolean_interpretation_still_routes_fast(env):
    store, clock, engine = env
    rec = add_story(store, clock, "legacy")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec, relevant=True))
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"


# -- safety-critical events are never demoted (§12) ------------------------------


@pytest.mark.parametrize("kind", ["gap", "risk", "risk_advisory", "kill", "flatten",
                                  "reconciliation_anomaly"])
def test_safety_critical_kinds_bypass_demotion(env, kind):
    store, clock, engine = env
    engine.demote_fast_lane = True
    assert is_safety_critical({"kind": kind}) is True
    engine.request_cycle("NVDA", {"kind": kind}, lane="fast")
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"


@pytest.mark.parametrize("event_type", ["halt", "corporate_action"])
def test_safety_critical_hard_events_bypass_demotion(env, event_type):
    store, clock, engine = env
    engine.demote_fast_lane = True
    rec = add_story(store, clock, f"hard-{event_type}", event_type=event_type)
    engine.on_feed_item(rec)
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"
    assert cycle.triggers[0]["safety_critical"] is True


@pytest.mark.parametrize("event_type", ["filing", "earnings", "guidance"])
def test_discretionary_hard_events_are_still_demoted(env, event_type):
    store, clock, engine = env
    engine.demote_fast_lane = True
    rec = add_story(store, clock, f"hard-{event_type}", event_type=event_type)
    engine.on_feed_item(rec)
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "slow"
    assert cycle.triggers[0]["safety_critical"] is False


def test_explicit_marker_honoured_and_free_text_never_confers_safety(env):
    store, clock, engine = env
    engine.demote_fast_lane = True
    engine.request_cycle("NVDA", {"kind": "scheduled_review", "safety_critical": True},
                         lane="fast")
    assert engine.dequeue().lane == "fast"
    noisy = {"kind": "scheduled_review", "reason": "halt kill flatten corporate_action emergency"}
    assert is_safety_critical(noisy) is False
    engine.request_cycle("AMD", noisy, lane="fast")
    assert engine.dequeue().lane == "slow"


# -- late-arriving news (§6.2) ---------------------------------------------------


def test_fresh_ordinary_news_still_uses_fast_lane(env):
    store, clock, engine = env
    rec = add_story(store, clock, "fresh")
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec))
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"


def test_late_ordinary_news_is_downgraded_and_logged(env, caplog):
    store, clock, engine = env
    rec = add_story(store, clock, "stale")
    engine.on_feed_item(rec)
    interp = add_interp(store, clock, rec)
    clock.advance(7200)  # 2h old against a 1h maximum freshness age
    with caplog.at_level(logging.INFO, logger="moomoo_bot.triggers"):
        engine.on_interpretation(interp)
    assert engine.dequeue() is None  # novelty 1.0 must not buy the fast lane
    messages = [r.getMessage() for r in caplog.records]
    assert any("late news downgrade" in m and "age=7200s" in m and "exceeds_max_age" in m
               for m in messages)
    clock.advance(900)
    engine.poll()
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "slow"


def test_late_safety_critical_interpretation_stays_fast(env):
    store, clock, engine = env
    rec = add_story(store, clock, "halt-late", event_type="halt")
    interp = add_interp(store, clock, rec)
    clock.advance(7200)
    engine.on_interpretation(interp)  # interpretation path only, no metadata trigger
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"
    assert cycle.triggers[0]["safety_critical"] is True


def test_late_halt_hard_event_stays_fast(env):
    store, clock, engine = env
    rec = add_story(store, clock, "halt-late", event_type="halt")
    clock.advance(7200)
    engine.on_feed_item(rec)
    cycle = engine.dequeue()
    assert cycle is not None and cycle.lane == "fast"


def test_news_max_age_is_configurable():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    values = make_config().values
    values["triggers"]["news_max_age_seconds"] = 60
    engine = TriggerEngine(store, ConfigSnapshot(values), MarketCalendar(), now=clock)
    try:
        rec = add_story(store, clock, "a")
        engine.on_feed_item(rec)
        interp = add_interp(store, clock, rec)
        clock.advance(120)  # over the configured 60s, under the 3600s default
        engine.on_interpretation(interp)
        assert engine.dequeue() is None
    finally:
        store.close()


def test_age_uses_event_time_then_falls_back_to_receipt(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    age, problem = news_age_seconds(rec, clock())
    assert problem is None and age == 0
    # recorded_at defaults to wall-clock receipt; pin it to the simulated clock
    receipt_only = replace(rec, effective_at=None, recorded_at=clock())
    assert news_age_seconds(receipt_only, clock()) == (0, None)
    clock.advance(300)
    assert news_age_seconds(receipt_only, clock()) == (300, None)


def test_future_timestamp_fails_closed(env):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    future = replace(rec, effective_at=clock() + timedelta(seconds=60))
    age, problem = news_age_seconds(future, clock())
    assert age is None and problem == "future_effective_at"


@pytest.mark.parametrize("bad", [None, "not-a-timestamp", datetime(2026, 11, 16, 10, 0)])
def test_unusable_timestamps_fail_closed(env, bad):
    store, clock, engine = env
    rec = add_story(store, clock, "a")
    broken = replace(rec, effective_at=bad, recorded_at=bad)
    age, problem = news_age_seconds(broken, clock())
    assert age is None and problem == "missing_or_invalid_timestamp"


def test_future_dated_feed_item_does_not_get_fast_lane(env):
    store, clock, engine = env
    rid = store.append("feed_item", {
        "source": "news", "tickers": ["NVDA"],
        "title": "NVDA beats earnings expectations across the board",
        "text": "NVDA earnings revenue beat estimates strongly this quarter.",
        "normalized": "NVDA earnings revenue beat estimates strongly this quarter.",
        "event_type": "news", "is_official": False, "url": ""},
        producer="test", effective_at=clock() + timedelta(days=1), subject="future")
    rec = store.get(rid)
    engine.on_feed_item(rec)
    engine.on_interpretation(add_interp(store, clock, rec))
    assert engine.dequeue() is None  # future-dated: fail closed to slow

