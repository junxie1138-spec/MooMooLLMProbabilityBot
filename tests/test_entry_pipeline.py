"""P7 tests: the bar-close entry pipeline, the internal event budget, the rank
gate inside the EXISTING validator, and the deterministic exposure anchor.

Hand-computable numbers with the shipped config (see test_sizing):

    price 100, ATR 4, p95 -> target 0.0546875  (54 whole shares of a $100k book)
    price 100, ATR 2, p95 -> 0.0875 x 1.25 clipped to max_target 0.08
    high_vol ceiling 0.15, single_name 0.08, cluster 0.10, cash floor 0.15

Rows are written by hand so rank/percentile/persistence are exact; one test runs
the real Leaderboard end to end to prove the hand-written shape is the real one.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

import moomoo_bot.broker.fake as fake_mod
from helpers import (BASKETS_PATH, DAY, Clock, config_with, fake_session, store)
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.correlation import cluster_factors
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.orchestrator import (EntryPipeline, EventBudget, Orchestrator,
                                     percentile_band)
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.ranking import LeaderboardRow
from moomoo_bot.store.decision_log import create_decision, current_state
from moomoo_bot.triggers import CycleInput, TriggerEngine
from moomoo_bot.validation import ProposalValidator
from test_correlation import evidence_item, proposal
from test_orchestrator import CycleTransport

NOW = DAY.replace(hour=11, minute=15)          # a completed 11:15 ET bar
PRICES = {"NVDA": 100.0, "AMD": 120.0, "TSLA": 240.0, "MU": 90.0,
          "GOOGL": 170.0, "SPY": 500.0, "QQQ": 450.0}
UNIVERSE = list(PRICES)
TARGET = 0.0546875


def make_env(monkeypatch, *, cfg=None, now=NOW, cash=100_000.0, tickers=None, prices=None):
    st = store()
    values = (cfg if cfg is not None else config_with()).values
    # this suite pins the leaderboard entry path; the shipped config is probability mode
    values.setdefault("strategy", {})["engine"] = "leaderboard"
    values.setdefault("probability", {})["enabled"] = False
    values.setdefault("orchestrator", {}).setdefault("research_cycle", {})["enabled"] = True
    cfg = ConfigSnapshot(values)
    clock = Clock(now)
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    book = {**PRICES, **(prices or {})}
    session, fake = fake_session(FakeBroker(cash=cash, prices=dict(book), now=clock))
    portfolio = PortfolioState(session, st, tickers=list(tickers or book),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    cal = MarketCalendar()
    triggers = TriggerEngine(st, cfg, cal, now=clock)
    baskets = BasketManager(BASKETS_PATH)
    alerts: list[str] = []
    pipeline = EntryPipeline(st, cfg, baskets, portfolio, triggers, cal,
                             now=clock, alert=alerts.append)
    return SimpleNamespace(store=st, config=cfg, clock=clock, fake=fake, session=session,
                           portfolio=portfolio, triggers=triggers, pipeline=pipeline,
                           calendar=cal, alerts=alerts, baskets=baskets)


def write_row(env, ticker, *, rank=1, percentile=95.0, basket="high_vol",
              entry_ready=True, eligible=True, blocked=False, top_n=True,
              bar_end=None, at=None, atr=4.0, atr_pct=0.04, spread_bps=5.0,
              cluster=None, sector=None, reason="", block_reason="", score=80.0):
    """One persisted leaderboard snapshot, shaped exactly as ranking.py writes it."""
    at = at if at is not None else env.clock()
    end = env.clock() if bar_end is None else bar_end
    row = LeaderboardRow(
        ticker=ticker, basket=basket, as_of=to_utc_iso(at), regime="midday",
        bar_end=to_utc_iso(end) if end is not None else None,
        raw_score=score, score=score, percentile=percentile, rank=rank, top_n=top_n,
        persistence=2, entry_ready=entry_ready, eligible=eligible,
        eligibility_reason=reason, blocked=blocked, block_reason=block_reason,
        sector=sector, cluster=cluster, spread_bps=spread_bps,
        detail={"features": {"atr": atr, "atr_pct": atr_pct, "last_close": 100.0}})
    env.store.append("leaderboard_snapshot", row.as_dict(), producer="leaderboard",
                     subject=ticker, recorded_at=at, effective_at=at)
    return row


def log_decision(env, kinds, *, ticker="NVDA", at=None, band=None):
    """A decision-log entry. kinds=[] means a deterministic exit: no trigger list."""
    triggers = [{"kind": k, **({"band": band} if band else {})} for k in kinds]
    trigger = {"lane": "slow", "cycle_id": "c1"}
    if kinds:
        trigger["triggers"] = triggers
    return create_decision(env.store, producer="orchestrator", trigger=trigger,
                           config_snapshot=env.config.as_dict(), evidence_ids=[],
                           ticker=ticker, recorded_at=at if at is not None else env.clock())


def seed(env, ticker, qty):
    env.fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                       order_type="market", client_order_id=f"seed-{ticker}"))
    env.portfolio.refresh()


def next_bar(env, minutes=15):
    env.clock.advance(minutes=minutes)
    env.portfolio.refresh()


def queued(env):
    """Drain the trigger queue through the public API, one cycle per ticker."""
    out = []
    while True:
        cyc = env.triggers.dequeue()
        if cyc is None:
            break
        out.append(cyc)
        env.triggers.cycle_done(cyc.cycle_id)
    return out


def weight(env, ticker):
    snap = env.portfolio.snapshot()
    pos = next((p for p in snap.positions if p.ticker == ticker), None)
    return pos.market_val / snap.account.equity if pos else 0.0


def cycle_env(env, *, target=0.20, action="buy", ticker="NVDA", gate=True):
    """The full existing cycle: agents → validator → execution, on the same store."""
    eid = evidence_item(env.store, env.clock, ticker)
    validator = ProposalValidator(
        env.store, env.config, env.portfolio, env.calendar, now=env.clock,
        extra_factors=lambda: cluster_factors(env.store, env.config, env.baskets),
        entry_gate=env.pipeline.entry_block_reason if gate else None)
    engine = ExecutionEngine(env.store, env.session, env.portfolio, validator,
                             env.calendar, env.config, now=env.clock,
                             alert=env.alerts.append)
    engine.recover()
    transport = CycleTransport(proposal(ticker, target, eid, action=action))
    client = QcaClient(transport, BudgetLedger(env.config, now=env.clock))
    orch = Orchestrator(env.store, env.config, client, env.portfolio, validator, engine,
                        env.calendar, trigger_engine=env.triggers, now=env.clock,
                        alert=env.alerts.append)
    return SimpleNamespace(eid=eid, orch=orch, engine=engine, validator=validator,
                           transport=transport)


def only_decision(env):
    recs = env.store.query(type="decision", limit=10)
    assert len(recs) == 1
    return recs[0].id


def reasons(env, did):
    return [t.payload.get("reason", "") for t in
            env.store.query(type="decision_transition", subject=did, limit=50)]


def anchors(env, did):
    return [r.payload for r in env.store.query(type="extraction", subject=did, limit=50)
            if r.payload.get("kind") == "entry_anchor"]


# -- percentile bands ---------------------------------------------------------


@pytest.mark.parametrize("percentile,band", [
    (None, "unscored"), (0.0, "exit_review"), (39.9, "exit_review"),
    (40.0, "hold_reduce"), (69.9, "hold_reduce"), (70.0, "add"), (100.0, "add")])
def test_percentile_band_edges(percentile, band):
    assert percentile_band(percentile) == band


def test_bands_are_the_sizing_bands():
    from moomoo_bot.sizing import ADD_FLOOR_PERCENTILE, EXIT_REVIEW_PERCENTILE
    assert percentile_band(EXIT_REVIEW_PERCENTILE) == "hold_reduce"
    assert percentile_band(EXIT_REVIEW_PERCENTILE - 0.1) == "exit_review"
    assert percentile_band(ADD_FLOOR_PERCENTILE) == "add"
    assert percentile_band(ADD_FLOOR_PERCENTILE - 0.1) == "hold_reduce"


# -- event budget -------------------------------------------------------------


def test_empty_log_spends_nothing(monkeypatch):
    env = make_env(monkeypatch)
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage() == {"rank": 0, "other": 0, "total": 0}
    assert budget.allow("leaderboard_entry") == (True, "")
    assert budget.allow("interpretation") == (True, "")


def test_rank_and_other_events_are_counted_separately(monkeypatch):
    env = make_env(monkeypatch)
    log_decision(env, ["leaderboard_entry"])
    log_decision(env, ["leaderboard_tier_change"])
    log_decision(env, ["interpretation"])
    log_decision(env, ["scheduled_review"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage() == {"rank": 2, "other": 2, "total": 4}


def test_a_mixed_trigger_list_counts_as_one_rank_event(monkeypatch):
    env = make_env(monkeypatch)
    log_decision(env, ["interpretation", "leaderboard_entry"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage() == {"rank": 1, "other": 0, "total": 1}


def test_deterministic_exits_are_never_counted(monkeypatch):
    env = make_env(monkeypatch)
    log_decision(env, [])                              # risk engine: no trigger list
    log_decision(env, ["leaderboard_exit_review"])
    log_decision(env, ["leaderboard_reduce"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage() == {"rank": 0, "other": 0, "total": 0}


def test_non_rank_budget_is_the_cap_minus_the_ring_fence(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(
        leaderboard__budget__daily_events=10, leaderboard__budget__rank_change_reserve=4,
        leaderboard__budget__rank_change_max=7))
    for _ in range(6):
        log_decision(env, ["interpretation"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    allowed, why = budget.allow("interpretation")
    assert not allowed and "non-rank budget 6 spent" in why and "4 ring-fenced" in why
    # the ring-fenced slots are still there for rank changes
    assert budget.allow("leaderboard_entry") == (True, "")


def test_rank_changes_have_their_own_ceiling(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(
        leaderboard__budget__daily_events=10, leaderboard__budget__rank_change_reserve=4,
        leaderboard__budget__rank_change_max=7))
    for _ in range(7):
        log_decision(env, ["leaderboard_entry"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    allowed, why = budget.allow("leaderboard_entry")
    assert not allowed and "rank-change budget 7 spent" in why
    assert budget.allow("interpretation") == (True, "")   # 7 < 10 total, 0 < 6 other


def test_the_daily_cap_stops_everything(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__budget__daily_events=3))
    for _ in range(3):
        log_decision(env, ["leaderboard_entry"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    for kind in ("leaderboard_entry", "interpretation", "scheduled_review"):
        allowed, why = budget.allow(kind)
        assert not allowed and "daily event budget 3 spent" in why


def test_a_restart_never_refunds_the_day(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__budget__daily_events=2))
    log_decision(env, ["leaderboard_entry"])
    log_decision(env, ["interpretation"])
    first = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert first.usage()["total"] == 2
    restarted = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert restarted.usage() == first.usage()
    assert not restarted.allow("leaderboard_entry")[0]


def test_the_cache_sees_a_new_decision(monkeypatch):
    env = make_env(monkeypatch)
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage()["total"] == 0
    log_decision(env, ["leaderboard_entry"])
    assert budget.usage()["total"] == 1


def test_yesterdays_spend_does_not_count_today(monkeypatch):
    env = make_env(monkeypatch)
    log_decision(env, ["leaderboard_entry"], at=env.clock() - timedelta(days=1))
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage()["total"] == 0
    env.clock.advance(days=1)
    log_decision(env, ["leaderboard_entry"], at=env.clock() - timedelta(days=1))
    assert budget.usage()["total"] == 0


def test_the_budget_is_derived_from_the_log_not_from_memory(monkeypatch):
    """The competition ledger counts broker-accepted orders; this counts events.
    A decision that never became an order still spends an internal slot."""
    env = make_env(monkeypatch)
    did = log_decision(env, ["leaderboard_entry"])
    assert env.store.get(did).payload["ticker"] == "NVDA"
    assert env.fake.submit_count == 0
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage()["rank"] == 1


# -- bar close: entries -------------------------------------------------------


def test_no_rows_means_no_events(monkeypatch):
    env = make_env(monkeypatch)
    assert env.pipeline.on_bar_close() == []
    assert queued(env) == []


def test_a_confirmed_leader_is_proposed_at_the_sized_weight(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1, percentile=95.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 1
    trigger = fired[0]
    assert trigger["kind"] == "leaderboard_entry"
    assert trigger["ticker"] == "NVDA"
    assert trigger["action"] == "buy"
    assert trigger["target_weight"] == pytest.approx(TARGET)
    assert trigger["rank"] == 1 and trigger["percentile"] == 95.0
    assert trigger["band"] == "add"
    assert trigger["bar_end"] == to_utc_iso(NOW)
    assert trigger["sizing"]["base_weight"] == pytest.approx(0.04375)
    cycles = queued(env)
    assert [c.ticker for c in cycles] == ["NVDA"]
    assert cycles[0].lane == "slow"
    assert cycles[0].triggers[0]["target_weight"] == pytest.approx(TARGET)


def test_the_notification_summarises_the_bar(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    env.pipeline.on_bar_close()
    assert any("1 new buy(s)" in a and "0 skipped" in a for a in env.alerts)


def test_an_unconfirmed_leader_is_not_proposed(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1, entry_ready=False)
    assert env.pipeline.on_bar_close() == []


def test_rank_six_is_never_proposed_even_on_an_inconsistent_row(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=True)
    assert env.pipeline.on_bar_close() == []
    assert env.pipeline.entry_block_reason("NVDA") is not None


def test_a_blocked_leader_stays_cash_and_is_not_replaced(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1, blocked=True, block_reason="negative news block")
    write_row(env, "AMD", rank=2)
    write_row(env, "AVGO", rank=6, top_n=False, entry_ready=False)
    fired = env.pipeline.on_bar_close()
    assert [t["ticker"] for t in fired] == ["AMD"]      # the hole stays in cash


def test_an_ineligible_name_is_not_proposed(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", eligible=False, reason="spread 40bps > 25bps")
    assert env.pipeline.on_bar_close() == []


def test_an_unscored_name_is_not_proposed(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", percentile=None, score=None)
    assert env.pipeline.on_bar_close() == []


def test_a_forming_bar_refuses_the_whole_close(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    write_row(env, "AMD", bar_end=NOW + timedelta(minutes=15))
    with pytest.raises(AssertionError, match="forming-bar decision refused"):
        env.pipeline.on_bar_close()
    assert queued(env) == []                            # not even the closed name


def test_a_bar_exactly_at_now_is_completed(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", bar_end=NOW)
    assert len(env.pipeline.on_bar_close()) == 1


def test_rows_recorded_after_now_are_not_read(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", at=NOW + timedelta(minutes=15),
              bar_end=NOW + timedelta(minutes=15))
    assert env.pipeline.on_bar_close() == []


def test_no_portfolio_snapshot_proposes_nothing(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    cold = PortfolioState(env.session, env.store, tickers=UNIVERSE,
                          stale_seconds=60, now=env.clock)
    pipeline = EntryPipeline(env.store, env.config, env.baskets, cold, env.triggers,
                             env.calendar, now=env.clock, alert=env.alerts.append)
    assert pipeline.on_bar_close() == []
    assert any("portfolio data is unavailable" in a for a in env.alerts)


def test_entries_are_paced_per_bar_in_rank_order(monkeypatch):
    # isolate the per-bar pacing: at the shipped 10% high_vol ceiling the
    # basket cap binds before the third name is reached
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.35))
    write_row(env, "TSLA", rank=3)
    write_row(env, "AMD", rank=2)
    write_row(env, "NVDA", rank=1)
    fired = env.pipeline.on_bar_close()
    assert [t["ticker"] for t in fired] == ["NVDA", "AMD"]
    assert any("TSLA: max 2 new entries per bar" in a for a in env.alerts)


def test_the_per_bar_pace_is_configurable(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__entry__max_new_per_bar=1))
    write_row(env, "NVDA", rank=1)
    write_row(env, "AMD", rank=2)
    assert [t["ticker"] for t in env.pipeline.on_bar_close()] == ["NVDA"]


def test_an_exhausted_budget_defers_the_entry(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(
        leaderboard__budget__daily_events=5, leaderboard__budget__rank_change_reserve=1,
        leaderboard__budget__rank_change_max=1))
    log_decision(env, ["leaderboard_entry"])
    write_row(env, "NVDA")
    assert env.pipeline.on_bar_close() == []
    assert any("rank-change budget 1 spent" in a for a in env.alerts)
    assert queued(env) == []


def test_the_per_bar_pace_resets_and_the_slot_goes_to_the_next_name(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__entry__max_new_per_bar=1))
    write_row(env, "NVDA", rank=1)
    write_row(env, "AMD", rank=2)
    assert [t["ticker"] for t in env.pipeline.on_bar_close()] == ["NVDA"]
    seed(env, "NVDA", 60)                               # the entry filled, now over target
    next_bar(env)
    write_row(env, "NVDA", rank=1)
    write_row(env, "AMD", rank=2)
    fired = env.pipeline.on_bar_close()
    assert [t["ticker"] for t in fired if t["kind"] == "leaderboard_entry"] == ["AMD"]
    assert [t["kind"] for t in fired if t["ticker"] == "NVDA"] == ["leaderboard_reduce"]


# -- bar close: risk-reducing events are never paced ---------------------------


def test_a_reduce_is_proposed_even_with_the_budget_spent(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__budget__daily_events=0))
    seed(env, "NVDA", 100)                              # 10% of the book
    write_row(env, "NVDA", rank=1, percentile=50.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 1
    assert fired[0]["kind"] == "leaderboard_reduce"
    assert fired[0]["action"] == "reduce"
    assert fired[0]["target_weight"] == pytest.approx(0.0328125)
    assert fired[0]["target_weight"] < weight(env, "NVDA")


def test_an_exit_review_waits_for_a_persistent_band(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 100)
    write_row(env, "NVDA", percentile=30.0)
    assert env.pipeline.on_bar_close() == []            # one bar is noise
    next_bar(env)
    write_row(env, "NVDA", percentile=30.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 1
    assert fired[0]["kind"] == "leaderboard_exit_review"
    assert fired[0]["action"] == "exit_review"
    # a review is not a forced sell: the target stays at the current weight
    assert fired[0]["target_weight"] == pytest.approx(weight(env, "NVDA"))


def test_an_exit_review_is_not_re_fired_the_same_day_after_a_restart(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 100)
    write_row(env, "NVDA", percentile=30.0)
    next_bar(env)
    write_row(env, "NVDA", percentile=30.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 1
    log_decision(env, ["leaderboard_exit_review"], band="exit_review")
    next_bar(env)
    write_row(env, "NVDA", percentile=30.0)
    restarted = EntryPipeline(env.store, env.config, env.baskets, env.portfolio,
                              env.triggers, env.calendar, now=env.clock,
                              alert=env.alerts.append)
    assert restarted.on_bar_close() == []


def test_an_exit_review_fires_again_the_next_trading_day(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 100)
    write_row(env, "NVDA", percentile=30.0)
    next_bar(env)
    write_row(env, "NVDA", percentile=30.0)
    assert len(env.pipeline.on_bar_close()) == 1
    log_decision(env, ["leaderboard_exit_review"], band="exit_review")
    env.clock.advance(days=1)
    env.portfolio.refresh()
    write_row(env, "NVDA", percentile=30.0)
    assert len(env.pipeline.on_bar_close()) == 1


def test_a_one_bar_dip_that_recovers_never_fires_an_exit_review(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 20)
    write_row(env, "NVDA", percentile=95.0)
    next_bar(env)
    write_row(env, "NVDA", percentile=30.0)
    assert env.pipeline.on_bar_close() == []            # the dip alone is noise
    next_bar(env)
    write_row(env, "NVDA", percentile=95.0)
    fired = env.pipeline.on_bar_close()
    assert [t["kind"] for t in fired] == ["leaderboard_entry"]   # straight back to adding


def test_a_tier_change_needs_two_bars_in_the_new_band(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 20)                               # 2%: hold, not reduce
    write_row(env, "NVDA", percentile=95.0)             # bar 1: add band
    next_bar(env)
    write_row(env, "NVDA", percentile=50.0)             # bar 2: hold_reduce
    assert env.pipeline.on_bar_close() == []
    next_bar(env)
    write_row(env, "NVDA", percentile=50.0)             # bar 3: still hold_reduce
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 1
    assert fired[0]["kind"] == "leaderboard_tier_change"
    assert fired[0]["band"] == "hold_reduce"
    assert fired[0]["action"] == "hold"


def test_a_small_percentile_wiggle_inside_a_band_is_not_a_tier_change(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 20)                               # already at the hold-band target
    for percentile in (50.0, 60.0, 69.0, 55.0, 65.0):
        write_row(env, "NVDA", percentile=percentile)
        assert env.pipeline.on_bar_close() == []
        next_bar(env)


def test_an_unheld_name_never_fires_a_tier_change(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", percentile=95.0)
    next_bar(env)
    write_row(env, "NVDA", percentile=50.0, entry_ready=False)
    next_bar(env)
    write_row(env, "NVDA", percentile=50.0, entry_ready=False)
    assert env.pipeline.on_bar_close() == []


def test_risk_reducing_events_do_not_spend_the_budget(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__budget__daily_events=1))
    seed(env, "NVDA", 100)
    write_row(env, "NVDA", percentile=50.0)
    assert len(env.pipeline.on_bar_close()) == 1        # reduce
    log_decision(env, ["leaderboard_reduce"])
    log_decision(env, ["leaderboard_exit_review"])
    budget = EventBudget(env.store, env.config, env.calendar, now=env.clock)
    assert budget.usage()["total"] == 0
    assert budget.allow("leaderboard_entry") == (True, "")


# -- sizing inputs come from the row, the book and the clusters ----------------


def test_the_rows_own_features_drive_the_stop_distance(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", atr=2.0, atr_pct=0.02)
    fired = env.pipeline.on_bar_close()
    assert fired[0]["target_weight"] == pytest.approx(0.08)   # clipped at max_target
    assert fired[0]["sizing"]["base_weight"] == pytest.approx(0.0875)


def test_a_missing_atr_never_invents_a_position_size(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", atr=None, atr_pct=None)
    assert env.pipeline.on_bar_close() == []


def test_the_live_price_is_used_when_the_book_has_a_quote(monkeypatch):
    env = make_env(monkeypatch)
    env.fake.set_price("NVDA", 200.0)
    env.portfolio.refresh()
    write_row(env, "NVDA", atr=8.0, atr_pct=0.04)       # same 4% stop at $200
    fired = env.pipeline.on_bar_close()
    assert fired[0]["target_weight"] == pytest.approx(TARGET)
    assert fired[0]["sizing"]["headrooms"]["single_name"] == pytest.approx(0.08)


def test_etf_look_through_reduces_the_entry(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "SPY", 70)                                # 35% of the book
    write_row(env, "NVDA")
    fired = env.pipeline.on_bar_close()
    # SPY 0.35 x NVDA holding 0.075 = 0.02625 already owned through the ETF
    assert fired[0]["target_weight"] == pytest.approx(0.08 - 0.35 * 0.075)
    assert fired[0]["sizing"]["binding"] == "single_name"


def test_look_through_can_be_disabled_without_touching_the_score(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__caps__look_through=False))
    seed(env, "SPY", 70)
    write_row(env, "NVDA")
    fired = env.pipeline.on_bar_close()
    assert fired[0]["target_weight"] == pytest.approx(TARGET)
    assert fired[0]["percentile"] == 95.0 and fired[0]["rank"] == 1


def test_a_persisted_cluster_binds_the_entry(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.35))
    seed(env, "AMD", 50)                                # 6% of the book
    for ticker in ("NVDA", "AMD"):
        env.store.append("correlation_snapshot",
                         {"ticker": ticker, "cluster": "c1",
                          "cluster_members": ["NVDA", "AMD"], "sector": "semiconductors",
                          "pairs": [], "degraded": [],
                          "inputs": {"window_bars": 60, "min_obs": 40, "bar_count": 60}},
                         producer="correlation", subject=ticker,
                         recorded_at=env.clock(), effective_at=env.clock())
    write_row(env, "NVDA")
    fired = env.pipeline.on_bar_close()
    assert fired[0]["sizing"]["binding"] == "cluster"
    assert fired[0]["target_weight"] == pytest.approx(0.10 - 0.06)
    # invariant 4: the cluster changed the size, never the rank or the percentile
    assert fired[0]["rank"] == 1 and fired[0]["percentile"] == 95.0


def test_an_exhausted_cluster_leaves_the_entry_in_cash(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.35))
    seed(env, "AMD", 100)                               # 12% > the 10% cluster cap
    for ticker in ("NVDA", "AMD"):
        env.store.append("correlation_snapshot",
                         {"ticker": ticker, "cluster": "c1",
                          "cluster_members": ["NVDA", "AMD"], "pairs": [], "degraded": [],
                          "inputs": {"window_bars": 60, "min_obs": 40, "bar_count": 60}},
                         producer="correlation", subject=ticker,
                         recorded_at=env.clock(), effective_at=env.clock())
    write_row(env, "NVDA")
    assert env.pipeline.on_bar_close() == []


def test_the_cash_floor_binds_before_the_position_cap(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__cash__hard_floor_pct=0.97))
    write_row(env, "NVDA")
    fired = env.pipeline.on_bar_close()
    assert fired[0]["sizing"]["binding"] == "cash_floor"
    assert fired[0]["target_weight"] == pytest.approx(0.03)


def test_a_disabled_basket_never_buys(monkeypatch):
    env = make_env(monkeypatch,
                   cfg=config_with(leaderboard__ceilings__leveraged=0.0))
    write_row(env, "TQQQ", basket="leveraged", rank=1)
    assert env.pipeline.on_bar_close() == []


def test_the_basket_ceiling_binds_across_members(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.07))
    seed(env, "AMD", 50)                                # 6% of the 7% ceiling
    write_row(env, "NVDA")
    fired = env.pipeline.on_bar_close()
    assert fired[0]["sizing"]["binding"] == "basket"
    assert fired[0]["target_weight"] == pytest.approx(0.01)


# -- committed exposure across TWO LIVE entries in one bar ---------------------
# A seeded position proves the cap arithmetic; only a second live entry proves
# the pipeline subtracts what the first one already claimed this bar.


def run_entries(env, fired):
    """Every fired trigger through the real cycle: agents -> anchor -> validator
    -> execution -> fill, refreshing the book between entries."""
    cycles = {}
    while True:
        cyc = env.triggers.dequeue()
        if cyc is None:
            break
        cycles[cyc.ticker] = cyc
    for trigger in fired:
        cyc = cycles[trigger["ticker"]]
        c = cycle_env(env, target=0.20, ticker=cyc.ticker)   # the agent asks for 20%
        c.orch.run(cyc)
        c.engine.drain()
        env.portfolio.refresh()


def test_two_cash_bound_entries_cannot_jointly_breach_the_floor(monkeypatch):
    """Invariant 6 at DEFAULT config: cash headroom exists once. The seed is a
    low_vol name so it consumes no high_vol basket room — 18.1% cash leaves
    3.1% above the floor, enough for one entry, not two."""
    env = make_env(monkeypatch, prices={"JNJ": 150.0})
    seed(env, "JNJ", 546)                               # $81,900 -> cash $18,100
    write_row(env, "NVDA", rank=1, percentile=95.0)
    write_row(env, "AMD", rank=2, percentile=85.0)
    fired = env.pipeline.on_bar_close()
    assert [t["ticker"] for t in fired] == ["NVDA"]     # AMD sees no cash room
    assert fired[0]["sizing"]["binding"] == "cash_floor"
    assert fired[0]["target_weight"] == pytest.approx(0.031)
    run_entries(env, fired)
    snap = env.portfolio.snapshot()
    assert snap.account.cash / snap.account.equity >= 0.15
    assert snap.account.cash == pytest.approx(15_000.0)   # 31 shares, floor exactly met


def test_the_second_entry_sizes_against_the_cash_the_first_claimed(monkeypatch):
    env = make_env(monkeypatch, prices={"JNJ": 150.0})
    seed(env, "JNJ", 512)                               # cash $23,200 -> 8.2% room
    write_row(env, "NVDA", rank=1, percentile=95.0)
    write_row(env, "AMD", rank=2, percentile=85.0)
    fired = env.pipeline.on_bar_close()
    assert [t["ticker"] for t in fired] == ["NVDA", "AMD"]
    assert fired[0]["target_weight"] == pytest.approx(TARGET)
    assert fired[0]["sizing"]["binding"] is None
    assert fired[1]["sizing"]["binding"] == "cash_floor"
    assert fired[1]["target_weight"] == pytest.approx(0.082 - TARGET)
    assert sum(t["target_weight"] for t in fired) == pytest.approx(0.082)
    run_entries(env, fired)
    snap = env.portfolio.snapshot()
    assert snap.account.cash / snap.account.equity >= 0.15


def test_the_basket_ceiling_binds_across_two_live_entries(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.07))
    write_row(env, "NVDA", rank=1, percentile=95.0)
    write_row(env, "AMD", rank=2, percentile=85.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 2
    assert fired[0]["target_weight"] == pytest.approx(TARGET)
    assert fired[1]["sizing"]["binding"] == "basket"
    assert fired[1]["target_weight"] == pytest.approx(0.07 - TARGET)


def test_a_cluster_cap_binds_across_two_live_entries(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__ceilings__high_vol=0.35))
    for ticker in ("NVDA", "AMD"):
        env.store.append("correlation_snapshot",
                         {"ticker": ticker, "cluster": "c1",
                          "cluster_members": ["NVDA", "AMD"], "sector": "semiconductors",
                          "pairs": [], "degraded": [],
                          "inputs": {"window_bars": 60, "min_obs": 40, "bar_count": 60}},
                         producer="correlation", subject=ticker,
                         recorded_at=env.clock(), effective_at=env.clock())
    write_row(env, "NVDA", rank=1, percentile=95.0)
    write_row(env, "AMD", rank=2, percentile=85.0)
    fired = env.pipeline.on_bar_close()
    assert len(fired) == 2
    assert fired[0]["target_weight"] == pytest.approx(TARGET)
    assert fired[1]["sizing"]["binding"] == "cluster"
    assert fired[1]["target_weight"] == pytest.approx(0.10 - TARGET)
    # invariant 4: the cap changed the size, never the rank or the percentile
    assert fired[1]["rank"] == 2 and fired[1]["percentile"] == 85.0


# -- the gate the validator calls ---------------------------------------------


def test_a_confirmed_leader_passes_the_gate(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    assert env.pipeline.entry_block_reason("NVDA") is None


def test_an_unranked_name_is_refused(monkeypatch):
    env = make_env(monkeypatch)
    assert "no leaderboard row" in env.pipeline.entry_block_reason("NVDA")


@pytest.mark.parametrize("over,fragment", [
    ({"eligible": False, "reason": "spread too wide"}, "ineligible: spread too wide"),
    ({"blocked": True, "block_reason": "negative news block"}, "blocked: negative news"),
    ({"rank": 6, "top_n": False}, "outside the tradeable top 5"),
    ({"rank": None}, "outside the tradeable top 5"),
    ({"entry_ready": False}, "not confirmed for 2 consecutive completed bars"),
])
def test_every_rejection_path_names_itself(monkeypatch, over, fragment):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", **over)
    assert fragment in env.pipeline.entry_block_reason("NVDA")


def test_the_gate_is_config_driven(monkeypatch):
    env = make_env(monkeypatch, cfg=config_with(leaderboard__entry__top_n=3,
                                                leaderboard__entry__consecutive_bars=4))
    write_row(env, "NVDA", rank=4, entry_ready=False)
    reason = env.pipeline.entry_block_reason("NVDA")
    assert "top 3" in reason
    write_row(env, "AMD", rank=2, entry_ready=False)
    assert "4 consecutive completed bars" in env.pipeline.entry_block_reason("AMD")


def test_the_validator_refuses_a_buy_that_the_gate_blocks(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=False)
    c = cycle_env(env, target=0.05)
    result = c.validator.validate(proposal("NVDA", 0.05, c.eid), "d1", env.clock())
    assert not result.approved
    assert any("entry gate" in r and "top 5" in r for r in result.reasons)


def test_the_validator_accepts_a_confirmed_buy(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    c = cycle_env(env, target=TARGET)
    result = c.validator.validate(proposal("NVDA", TARGET, c.eid), "d1", env.clock())
    assert result.approved, result.reasons
    assert result.orders[0]["quantity"] == 54.0


def test_the_gate_never_blocks_an_exit(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 100)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=False,
              eligible=False, reason="drifted out of eligibility", blocked=True)
    c = cycle_env(env, target=0.0, action="sell")
    result = c.validator.validate(proposal("NVDA", 0.0, c.eid, action="sell"),
                                  "d1", env.clock())
    assert result.approved, result.reasons
    assert result.orders[0]["side"] == "sell"
    assert result.orders[0]["quantity"] == 100.0


def test_the_gate_is_read_at_validate_time_not_at_trigger_time(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1)
    assert env.pipeline.on_bar_close()[0]["kind"] == "leaderboard_entry"
    next_bar(env)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=False)
    c = cycle_env(env, target=0.05)
    result = c.validator.validate(proposal("NVDA", 0.05, c.eid), "d1", env.clock())
    assert not result.approved and any("entry gate" in r for r in result.reasons)


def test_without_the_gate_the_wall_is_unchanged(monkeypatch):
    """The seam is additive: an unwired validator behaves exactly as before."""
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=False)
    c = cycle_env(env, target=0.05, gate=False)
    assert c.validator.validate(proposal("NVDA", 0.05, c.eid), "d1", env.clock()).approved


# -- the deterministic exposure anchor ----------------------------------------


def test_a_leaderboard_entry_buys_the_sized_weight_not_the_agents(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    env.pipeline.on_bar_close()
    cycle = env.triggers.dequeue()
    c = cycle_env(env, target=0.20)                     # the agent asks for 20%
    c.orch.run(cycle)
    c.engine.drain()
    did = only_decision(env)
    assert current_state(env.store, did) == "filled"
    env.portfolio.refresh()
    assert weight(env, "NVDA") == pytest.approx(0.054, abs=1e-3)   # 54 shares, not 200
    anchor = anchors(env, did)
    assert len(anchor) == 1
    payload = anchor[0]
    assert payload["kind"] == "entry_anchor"
    assert payload["agent_target_weight"] == 0.20
    assert payload["sized_target_weight"] == pytest.approx(TARGET)
    assert payload["sizing"]["binding"] is None
    approved = env.store.latest("proposal", did).payload
    assert approved["target_weight"] == pytest.approx(TARGET)
    assert approved["thesis"] == "evidence-backed thesis"   # the thesis is still the agent's


def test_an_agent_already_at_the_sized_weight_logs_no_anchor(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")
    env.pipeline.on_bar_close()
    cycle = env.triggers.dequeue()
    c = cycle_env(env, target=TARGET)
    c.orch.run(cycle)
    did = only_decision(env)
    assert anchors(env, did) == []


def test_a_forming_bar_anchor_abandons_the_cycle(monkeypatch):
    env = make_env(monkeypatch)
    c = cycle_env(env, target=0.05)
    cycle = CycleInput(cycle_id="c9", ticker="NVDA", lane="slow",
                       interpretation_ids=[c.eid], source_item_ids=[],
                       triggers=[{"kind": "leaderboard_entry",
                                  "bar_end": to_utc_iso(NOW + timedelta(minutes=15)),
                                  "target_weight": TARGET}])
    c.orch.run(cycle)
    did = only_decision(env)
    assert current_state(env.store, did) == "abandoned"
    assert any("forming-bar" in r for r in reasons(env, did))
    assert env.fake.submit_count == 0


def test_a_sell_is_never_re_anchored(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "NVDA", 100)
    c = cycle_env(env, target=0.0, action="sell")
    cycle = CycleInput(cycle_id="c9", ticker="NVDA", lane="slow",
                       interpretation_ids=[c.eid], source_item_ids=[],
                       triggers=[{"kind": "leaderboard_entry", "bar_end": to_utc_iso(NOW),
                                  "target_weight": TARGET}])
    c.orch.run(cycle)
    c.engine.drain()
    did = only_decision(env)
    assert current_state(env.store, did) == "filled"
    assert env.store.latest("proposal", did).payload["target_weight"] == 0.0
    assert anchors(env, did) == []
    env.portfolio.refresh()
    assert weight(env, "NVDA") == 0.0


def test_a_cycle_without_an_anchor_keeps_the_agents_weight(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA")                              # tradeable, but no entry trigger
    c = cycle_env(env, target=0.05)
    cycle = CycleInput(cycle_id="c9", ticker="NVDA", lane="fast",
                       interpretation_ids=[c.eid], source_item_ids=[],
                       triggers=[{"kind": "interpretation", "priority": 0.8}])
    c.orch.run(cycle)
    c.engine.drain()
    did = only_decision(env)
    assert current_state(env.store, did) == "filled"
    assert env.store.latest("proposal", did).payload["target_weight"] == 0.05
    assert anchors(env, did) == []
    env.portfolio.refresh()
    assert weight(env, "NVDA") == pytest.approx(0.05, abs=1e-3)


def test_a_news_driven_buy_on_an_unranked_name_is_refused(monkeypatch):
    """Invariant 3 is about every entry, not just leaderboard-triggered ones:
    a name outside the confirmed top 5 cannot add risk on a news cycle either."""
    env = make_env(monkeypatch)
    c = cycle_env(env, target=0.05)
    cycle = CycleInput(cycle_id="c9", ticker="NVDA", lane="fast",
                       interpretation_ids=[c.eid], source_item_ids=[],
                       triggers=[{"kind": "interpretation", "priority": 0.8}])
    c.orch.run(cycle)
    c.engine.drain()
    did = only_decision(env)
    assert current_state(env.store, did) == "abandoned"
    assert any("entry gate" in r for r in reasons(env, did))
    assert env.fake.submit_count == 0


def test_a_stale_rank_is_refused_inside_the_full_cycle(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1)
    env.pipeline.on_bar_close()
    cycle = env.triggers.dequeue()
    next_bar(env)
    write_row(env, "NVDA", rank=6, top_n=False, entry_ready=False)
    c = cycle_env(env, target=0.20)
    c.orch.run(cycle)
    c.engine.drain()
    did = only_decision(env)
    assert current_state(env.store, did) == "abandoned"
    assert any("entry gate" in r for r in reasons(env, did))
    assert env.fake.submit_count == 0


def test_the_competition_wall_still_binds_after_the_anchor(monkeypatch):
    """Invariant 5: the anchor sizes inside the bot caps; the competition's 40%
    is still the outer bound and is checked on the anchored weight."""
    env = make_env(monkeypatch, cfg=config_with(
        leaderboard__sizing__max_target_weight=0.60,
        leaderboard__caps__single_name_pct=0.60,
        leaderboard__caps__sector_nav_pct=0.60,
        leaderboard__ceilings__high_vol=0.60,
        risk__max_position_pct=0.60, risk__max_factor_pct=0.60))
    write_row(env, "NVDA", atr=0.5, atr_pct=0.005)
    fired = env.pipeline.on_bar_close()
    assert fired[0]["target_weight"] > 0.40
    cycle = env.triggers.dequeue()
    c = cycle_env(env, target=0.10)
    c.orch.run(cycle)
    did = only_decision(env)
    assert current_state(env.store, did) == "abandoned"
    assert any("40" in r for r in reasons(env, did))
    assert env.fake.submit_count == 0


# -- scheduled reviews now cover the leaders too ------------------------------


def test_a_leader_is_reviewed_before_it_is_ever_held(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1)
    c = cycle_env(env)
    due = c.orch.scheduled_reviews_due()
    assert len(due) == 1 and "T08:00" in due[0]["schedule_et"]
    assert [cyc.ticker for cyc in queued(env)] == ["NVDA"]


def test_held_names_and_leaders_are_both_reviewed_once(monkeypatch):
    env = make_env(monkeypatch)
    seed(env, "AMD", 10)                                # held, not a leader
    write_row(env, "NVDA", rank=1)
    write_row(env, "AMD", rank=2)
    c = cycle_env(env)
    assert len(c.orch.scheduled_reviews_due()) == 1
    cycles = queued(env)
    assert [cyc.ticker for cyc in cycles] == ["AMD", "NVDA"]   # held first, no duplicate
    assert all(len(cyc.triggers) == 1 for cyc in cycles)


def test_ineligible_and_out_of_top_five_leaders_are_not_reviewed(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1, eligible=False, reason="halted")
    write_row(env, "AMD", rank=6, top_n=False)
    c = cycle_env(env)
    assert c.orch.scheduled_reviews_due() == []
    assert queued(env) == []


def test_a_blocked_leader_is_still_reviewed(monkeypatch):
    """A block stops an ENTRY, not an operator review of the name."""
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1, blocked=True, block_reason="negative news block")
    c = cycle_env(env)
    assert len(c.orch.scheduled_reviews_due()) == 1
    assert [cyc.ticker for cyc in queued(env)] == ["NVDA"]


def test_nothing_held_and_nothing_ranked_means_no_review(monkeypatch):
    env = make_env(monkeypatch)
    c = cycle_env(env)
    assert c.orch.scheduled_reviews_due() == []


def test_a_fired_schedule_is_not_re_fired_after_a_restart(monkeypatch):
    env = make_env(monkeypatch)
    write_row(env, "NVDA", rank=1)
    c = cycle_env(env)
    due = c.orch.scheduled_reviews_due()
    assert len(due) == 1
    assert len(queued(env)) == 1
    create_decision(env.store, producer="orchestrator",
                    trigger={"triggers": [{"kind": "scheduled_review",
                                           "schedule_et": due[0]["schedule_et"]}]},
                    config_snapshot=env.config.as_dict(), evidence_ids=[],
                    ticker="NVDA", recorded_at=env.clock())
    fresh = cycle_env(env)
    assert fresh.orch.scheduled_reviews_due() == []
    assert queued(env) == []


def test_reviews_do_not_run_on_a_weekend(monkeypatch):
    env = make_env(monkeypatch, now=DAY.replace(hour=11, minute=15) + timedelta(days=5))
    write_row(env, "NVDA", rank=1)
    c = cycle_env(env)
    assert c.orch.scheduled_reviews_due() == []


# -- the real leaderboard feeds the pipeline ----------------------------------


def test_the_real_leaderboard_feeds_the_pipeline(monkeypatch):
    """No hand-written rows: rank at bar t, confirm at t+1, propose at t+1's close."""
    from helpers import session_bars
    from moomoo_bot.bars import BarRecorder
    from moomoo_bot.features import IntradayFeatures
    from moomoo_bot.ranking import Leaderboard
    from moomoo_bot.scoring import NewsVelocity

    env = make_env(monkeypatch)
    names = ("NVDA", "AMD", "TSLA", "MU", "GOOGL")
    recorder = BarRecorder(env.store, env.session, env.config, env.calendar, now=env.clock)
    board = Leaderboard(env.store, env.config, env.baskets, recorder,
                        IntradayFeatures(env.config, recorder, now=env.clock),
                        NewsVelocity(env.store, env.config, now=env.clock), now=env.clock)
    series = {t: session_bars(t, DAY, start=100.0 + i, step=0.8, wiggle=0.01)
              for i, t in enumerate(names)}

    def close_bar():
        for ticker in names:
            recorder.record(ticker, series[ticker], now=env.clock())
        env.portfolio.refresh()
        return board.refresh(snapshot=env.portfolio.snapshot())

    assert env.pipeline.on_bar_close() == []            # nothing ranked yet
    close_bar()
    assert env.pipeline.on_bar_close() == []            # bar 1: persistence 1, not ready
    env.clock.advance(minutes=15)
    rows = close_bar()
    assert [r for r in rows if r.entry_ready], "two bars must confirm a leader"
    fired = env.pipeline.on_bar_close()
    assert fired and len(fired) <= 2
    assert all(t["kind"] == "leaderboard_entry" for t in fired)
    assert all(t["bar_end"] == to_utc_iso(env.clock()) for t in fired)
    assert all(t["target_weight"] > 0.0 for t in fired)
    by_ticker = {r.ticker: r for r in rows}
    for trigger in fired:
        row = by_ticker[trigger["ticker"]]
        assert row.rank <= 5 and row.persistence >= 2
        assert trigger["sizing"]["headrooms"]["single_name"] <= 0.08
        assert trigger["target_weight"] <= 0.08