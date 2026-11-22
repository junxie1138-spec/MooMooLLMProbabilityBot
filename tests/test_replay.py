"""P8 tests: the bar-replay harness — no look-ahead, a pessimistic fill model,
the live code path end to end, logged parameter comparisons, and the correlation
stress check (spiking rho binds cluster caps and the excess stays in cash).
"""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import timedelta

import pytest

from helpers import DAY, analyst_report, bar, config_with, critic_report, pm_report, session_bars, store
from moomoo_bot.bars import bar_to_payload
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import Bar, BrokerError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.replay import (BarReplay, ReplayBroker, ReplayClock, changed_keys,
                               compare_configs, recorded_bars, render_comparison)
from moomoo_bot.store.decision_log import create_decision
from moomoo_bot.store.store import EvidenceStore

pytestmark = pytest.mark.slow

CALENDAR = MarketCalendar()
PRICES = {"NVDA": 100.0, "AMD": 120.0, "TSLA": 240.0}


class ReplayTransport:
    """Stub agents for a replay. The proposal cites whatever evidence the
    context carries and asks for MORE than the bot's own position cap, so only a
    leaderboard entry — whose weight is re-anchored by sizing.py — can survive
    validation. Every fill in a replay is therefore a ranked, sized entry."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def _proposal(self, context, ids):
        quote = context.get("quote") or {}
        features = (context.get("features") or {}).get("features") or {}
        price = quote.get("price") or features.get("last_close") or 100.0
        return {"action": "buy", "ticker": context.get("ticker", "NVDA"),
                "target_weight": 0.5, "thesis": "momentum and news align",
                "thesis_evidence_ids": list(ids), "invalidation": "momentum breaks",
                "horizon": "days", "confidence": 0.7, "cited_evidence_ids": list(ids),
                "reference_price": float(price)}

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        if task == "propose":
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 100
        if task == "critique":
            return critic_report(), 50
        if task == "assess_threshold":
            return pm_report(), 50
        if task == "revise":
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 100
        if task == "repair":
            return self._proposal(context, context.get("available_evidence_ids") or []), 100
        return analyst_report(role, context.get("ticker", "NVDA")), 10


def interpretation(ticker, *, sentiment="bullish", importance=0.8, uncertainty=0.1):
    return {"ticker": ticker, "relevant": True, "sentiment": sentiment,
            "category": "earnings", "thesis_impact": "supports", "importance": importance,
            "supporting_evidence": [f"{ticker} beat"], "uncertainty": uncertainty,
            "abstain": False, "reasoning_summary": "recorded replay interpretation",
            "source": "news"}


def news_at(tickers, when):
    return [{"at": when,
             "item": {"source": "news", "tickers": [t], "title": f"{t} earnings beat",
                      "text": f"{t} earnings beat revenue estimates",
                      "normalized": f"{t} earnings beat revenue estimates",
                      "event_type": "news", "is_official": False, "url": ""},
             "interpretation": interpretation(t)} for t in tickers]


def session_starts(days):
    out = []
    for day in days:
        info = CALENDAR.local_session(day.date())
        out.append(info.open_dt() + timedelta(minutes=15))
    return out


def independent_bars(days=(DAY,)):
    """Three high-vol names on different paths: scores differ, rho stays low."""
    steps = {"NVDA": 0.60, "AMD": 0.10, "TSLA": -0.30}
    seeds = {"NVDA": 1, "AMD": 2, "TSLA": 3}
    out: dict[str, list[Bar]] = {t: [] for t in PRICES}
    for day in days:
        for ticker, price in PRICES.items():
            start = out[ticker][-1].close if out[ticker] else price
            out[ticker].extend(session_bars(ticker, day, start=start, step=steps[ticker],
                                            wiggle=0.01, seed=seeds[ticker]))
    return out


def common_returns(day, count=26, seed=11):
    rng = random.Random(f"path:{day.date().isoformat()}:{seed}")
    return [rng.uniform(-0.004, 0.008) for _ in range(count)]


def scaled_bars(ticker, day, *, start, amp, returns, volume):
    """One shared return path scaled per name: rho = 1.0 exactly, but momentum
    (and therefore rank) differs — a correlation spike, not a tie."""
    info = CALENDAR.local_session(day.date())
    open_dt, close_dt = info.open_dt(), info.close_dt()
    out: list[Bar] = []
    price = start
    end = open_dt + timedelta(minutes=15)
    for r in returns:
        if end > close_dt:
            break
        open_ = price
        price = round(price * (1.0 + amp * r), 4)
        out.append(bar(ticker, end, close=price, open_=open_,
                       high=round(max(open_, price) * 1.001, 4),
                       low=round(min(open_, price) * 0.999, 4), volume=volume))
        end += timedelta(minutes=15)
    return out


SPIKE = {"NVDA": (100.0, 2.0), "AMD": (120.0, 1.5), "AVGO": (150.0, 1.0),
         "SMCI": (40.0, 0.75), "MU": (90.0, 0.5)}


def correlation_spike_bars(days=(DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))):
    """Two thin sessions (ineligible: ADDV below the gate) then one liquid session.
    By the time anything can be bought, 50+ bars of history exist, so the cluster
    is known BEFORE the first entry — the cap must bind on the very first add."""
    out: dict[str, list[Bar]] = {t: [] for t in SPIKE}
    for i, day in enumerate(days):
        returns = common_returns(day)
        volume = 2_000_000.0 if i == len(days) - 1 else 1_000.0
        for ticker, (start, amp) in SPIKE.items():
            first = out[ticker][-1].close if out[ticker] else start
            out[ticker].extend(scaled_bars(ticker, day, start=first, amp=amp,
                                           returns=returns, volume=volume))
    return out


_OPEN: list[BarReplay] = []


@pytest.fixture(autouse=True)
def _close_replays():
    yield
    for replay in _OPEN:
        replay.close()
    _OPEN.clear()


def leaderboard_config(**overrides):
    """The shipped engine is probability mode; these tests exercise the
    leaderboard entry path through the replay harness."""
    return config_with(strategy__engine="leaderboard", probability__enabled=False,
                       orchestrator__research_cycle__enabled=True, **overrides)


def run_replay(bars, **kw):
    """Run one path and keep the store open so the test can audit the evidence.
    Baskets are pinned: discovery rewrites the live file once per trading day, and
    a scenario must replay the classification it was written against."""
    kw.setdefault("baskets", {"high_vol": sorted(bars)})
    kw.setdefault("config", leaderboard_config())
    replay = BarReplay(bars, transport=ReplayTransport(), **kw)
    _OPEN.append(replay)
    return replay.run(), replay


def entry_triggers(replay):
    out = []
    for rec in replay.store.query(type="decision", limit=100000):
        for trigger in (rec.payload.get("trigger") or {}).get("triggers") or []:
            if trigger.get("kind") == "leaderboard_entry":
                out.append(trigger)
    return out


def exposure_per_bar(triggers, members=None):
    """Target weight claimed per bar, optionally restricted to a group. Caps bind
    at sizing/submission time — a marked-to-market weight may drift above a cap
    afterwards as the price moves, which is not a breach."""
    per_bar: dict[str, float] = {}
    for trigger in triggers:
        if members is not None and trigger["ticker"] not in members:
            continue
        key = trigger["as_of"]
        per_bar[key] = per_bar.get(key, 0.0) + trigger["target_weight"]
    return per_bar


# -- the virtual broker -----------------------------------------------------------


def test_replay_broker_serves_only_completed_bars():
    bars = session_bars("NVDA", DAY, start=100.0)
    clock = ReplayClock(bars[3].end)
    broker = ReplayBroker({"NVDA": bars}, now=clock)
    broker.connect()
    assert broker.get_quote("NVDA").price == bars[3].close
    assert [b.end for b in broker.get_cur_bars("NVDA", 30)] == [b.end for b in bars[:4]]
    assert all(b.completed for b in broker.get_cur_bars("NVDA", 30))
    assert broker.get_history_bars("NVDA", end=DAY.date())[-1].end == bars[3].end
    clock.set(bars[4].end)
    assert broker.get_quote("NVDA").price == bars[4].close
    assert broker.get_account().cash == 100_000.0
    clock.advance(minutes=5)
    assert broker.get_quote("NVDA").timestamp == bars[4].end
    assert broker.get_quote("NVDA").price == bars[4].close


def test_replay_warmup_history_and_restart_preserve_store_broker_and_clock():
    bars = session_bars("NVDA", DAY, start=100.0)
    replay = BarReplay({"NVDA": bars}, start_at=bars[5].end)
    try:
        assert replay.boundaries == [b.end for b in bars[5:]]
        replay.runtime.start()
        assert replay.broker.get_cur_bars("NVDA") == bars[:6]
        assert replay.store.query(type="forecast") == []
        assert replay.store.query(type="decision") == []
        assert replay.steps == []
        old_runtime, ledger, broker, store = (
            replay.runtime, replay.client.ledger, replay.broker, replay.store)
        replay.client.ledger.debit(25)
        replay.step(bars[5].end)
        replay.clock.advance(minutes=1)
        recovery = replay.restart()
        assert replay.runtime is not old_runtime
        assert replay.runtime.execution is not old_runtime.execution
        assert replay.broker is broker and replay.store is store
        assert replay.client.ledger is ledger and ledger.total_spent == 25
        assert replay.clock() == bars[5].end + timedelta(minutes=1)
        assert "recovery" in recovery
    finally:
        replay.close()
    with pytest.raises(ValueError, match="after the last recorded bar"):
        BarReplay({"NVDA": bars}, start_at=bars[-1].end + timedelta(seconds=1))


def test_probability_report_exposes_caught_runtime_errors():
    bars = session_bars("NVDA", DAY, start=100.0)[:1]
    config = config_with(strategy__engine="probability", probability__enabled=True,
                         orchestrator__research_cycle__enabled=False)
    replay = BarReplay({"NVDA": bars}, config=config)
    try:
        replay.runtime.start()

        def fail_bar_close(**kwargs):
            raise RuntimeError("injected runtime failure")

        replay.runtime.bar_close = fail_bar_close
        replay.step(bars[0].end)
        assert replay.report()["runtime_errors"] == ["injected runtime failure"]
    finally:
        replay.close()


def test_replay_broker_has_no_price_before_the_first_bar():
    bars = session_bars("NVDA", DAY, start=100.0)
    clock = ReplayClock(bars[0].end - timedelta(minutes=15))
    broker = ReplayBroker({"NVDA": bars}, now=clock)
    broker.connect()
    with pytest.raises(BrokerError):
        broker.get_quote("NVDA")
    assert broker.get_instrument_info(["NVDA"]) == []  # eligibility fails closed


def test_buy_crosses_the_ask_plus_slippage_and_sell_hits_the_bid():
    bars = [bar("NVDA", DAY.replace(hour=10, minute=0), close=100.0)]
    clock = ReplayClock(bars[0].end)
    broker = ReplayBroker({"NVDA": bars}, spread_bps=10.0, slippage_bps=5.0,
                          fee_per_order=1.0, now=clock)
    broker.connect()
    buy = broker.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10,
                                           order_type="market", client_order_id="b1"))
    assert buy.state == "filled"
    assert buy.avg_fill_price == pytest.approx(100.0 * (1 + 10 / 20_000) + 100.0 * 5 / 10_000)
    assert buy.fees == 1.0
    sell = broker.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=10,
                                            order_type="market", client_order_id="s1"))
    assert sell.avg_fill_price == pytest.approx(100.0 * (1 - 10 / 20_000) - 100.0 * 5 / 10_000)
    assert broker.get_account().cash == pytest.approx(100_000.0 - 2.0 - 10 * (buy.avg_fill_price
                                                                          - sell.avg_fill_price))


def test_a_limit_that_does_not_reach_the_book_rests():
    bars = [bar("NVDA", DAY.replace(hour=10, minute=0), close=100.0)]
    broker = ReplayBroker({"NVDA": bars}, spread_bps=10.0, slippage_bps=5.0,
                          now=ReplayClock(bars[0].end))
    broker.connect()
    status = broker.submit_order(OrderRequest(
        ticker="NVDA", side="buy", quantity=10, order_type="marketable_limit",
        limit_price=100.0, client_order_id="rest"))
    assert status.state == "accepted"  # marketable at the mid, NOT at the ask
    assert status.filled_qty == 0
    assert broker.get_account().cash == 100_000.0
    assert broker.get_positions() == []


def test_replay_clock_never_goes_backwards():
    clock = ReplayClock(DAY.replace(hour=10))
    clock.advance(minutes=15)
    with pytest.raises(ValueError):
        clock.set(DAY.replace(hour=10))


# -- the harness ------------------------------------------------------------------


def test_replay_drives_the_live_path_and_writes_only_to_its_own_store():
    bars = independent_bars()
    replay = BarReplay(bars, transport=ReplayTransport(),
                       news=news_at(sorted(bars), session_starts([DAY])[0]),
                       baskets={"high_vol": sorted(bars)})
    try:
        report = replay.run()
        assert replay.store.path == ":memory:"
        assert isinstance(replay.broker, FakeBroker)
        assert report["bars"] == len(replay.boundaries) == 26
        assert report["days"] == 1
        assert report["tickers"] == sorted(bars)
        assert report["capital"] == 100_000.0
        assert report["config_hash"] == replay.config.hash
        assert report["fill_model"] == {"spread_bps": 5.0, "slippage_bps": 5.0,
                                        "fee_per_order": 0.0}
        assert report["limitation"]
        # the same persisted evidence the live loop writes
        for ticker in bars:
            assert replay.store.query(type="bar", subject=ticker, limit=100)
            assert replay.store.latest("leaderboard_snapshot", ticker) is not None
        assert replay.store.query(type="quote", limit=10)
        assert report["min_cash_pct"] >= 0.15
    finally:
        replay.close()


def test_replay_entries_are_ranked_sized_and_inside_every_cap():
    bars = independent_bars()
    report, replay = run_replay(bars, news=news_at(sorted(bars), session_starts([DAY])[0]))
    assert report["fills"] >= 1, report["decision_kinds"]
    assert report["min_cash_pct"] >= 0.15
    triggers = entry_triggers(replay)
    assert triggers
    assert all(t["target_weight"] <= 0.08 + 1e-9 for t in triggers)
    assert all(t["sizing"]["headrooms"]["single_name"] >= -1e-9 for t in triggers)
    for fill in report["fill_detail"]:
        assert fill["side"] == "buy"
        assert fill["price"] > fill["reference_close"]  # crossed the spread
        decision = replay.store.get(fill["decision_id"])
        kinds = [t["kind"] for t in decision.payload["trigger"]["triggers"]]
        assert kinds == ["leaderboard_entry"]
        anchor = decision.payload["trigger"]["triggers"][0]
        proposal = replay.store.latest("proposal", subject=decision.id)
        assert proposal.payload["target_weight"] == pytest.approx(anchor["target_weight"])
        assert anchor["target_weight"] <= 0.08
    # the agent asked for 50%; sizing anchored it down and logged the difference
    anchors = replay.store.query(type="extraction", limit=1000)
    anchored = [a.payload for a in anchors if a.payload.get("kind") == "entry_anchor"]
    assert anchored
    assert all(a["agent_target_weight"] == 0.5 for a in anchored)
    assert all(a["sized_target_weight"] < 0.5 for a in anchored)


def test_replay_is_deterministic():
    bars = independent_bars()
    news = news_at(sorted(bars), session_starts([DAY])[0])
    first, _ = run_replay(bars, news=news)
    second, _ = run_replay(bars, news=news)
    for key in ("final_equity", "orders", "fills", "fees", "slippage_cost", "decisions",
                "min_cash_pct", "max_single_pct", "equity_curve"):
        assert first[key] == second[key], key


def test_replay_reports_the_control_arm():
    bars = independent_bars()
    report, _ = run_replay(bars, news=news_at(sorted(bars), session_starts([DAY])[0]))
    assert report["vs_control"] is not None
    assert "statement" in report["vs_control"]
    assert report["control_note"] is None or isinstance(report["control_note"], str)


def test_replay_without_news_ranks_on_bars_alone():
    """No interpretations ⇒ the news component is absent and the composite
    renormalizes onto the bar features. Entries still need a citable record:
    the persisted bars/quotes are that evidence, so a ranked name can still be
    bought — but nothing outside the leaderboard pipeline can trade."""
    bars = independent_bars()
    report, replay = run_replay(bars)
    assert report["bars"] == 26
    assert replay.store.query(type="interpretation", limit=10) == []
    assert report["decision_kinds"].get("interpretation", 0) == 0
    assert report["min_cash_pct"] >= 0.15
    for fill in report["fill_detail"]:
        decision = replay.store.get(fill["decision_id"])
        assert [t["kind"] for t in decision.payload["trigger"]["triggers"]] == \
            ["leaderboard_entry"]


def test_report_counts_decision_kinds_from_a_single_trigger_kind():
    """Probability/bracket decisions carry one trigger.kind and no legacy
    triggers list; the report's decision_kinds must still count them."""
    bars = session_bars("NVDA", DAY, start=100.0)[:1]
    replay = BarReplay({"NVDA": bars}, transport=ReplayTransport())
    replay.broker.connect()  # report() reads the account even before a run
    try:
        snapshot = replay.config.as_dict()
        for _ in range(3):
            create_decision(replay.store, producer="bracket_manager",
                            trigger={"kind": "risk", "reason": "close"},
                            config_snapshot=snapshot, evidence_ids=[], ticker="NVDA",
                            recorded_at=DAY)
        create_decision(replay.store, producer="orchestrator",
                        trigger={"lane": "fast", "triggers": [{"kind": "leaderboard_entry"},
                                                              {"kind": "news"}]},
                        config_snapshot=snapshot, evidence_ids=[], ticker="NVDA",
                        recorded_at=DAY)
        report = replay.report()
        assert report["decisions"] == 4
        assert report["decision_kinds"] == {"risk": 3, "leaderboard_entry": 1, "news": 1}
    finally:
        replay.close()


# -- calibration comparison ---------------------------------------------------------


def test_compare_configs_logs_hashes_and_the_exact_changed_keys(tmp_path):
    bars = independent_bars()
    baseline = config_with()
    candidate = config_with(leaderboard__sizing__risk_per_name_pct=0.005)
    log = tmp_path / "comparisons.jsonl"
    report = compare_configs(bars, baseline=baseline, candidate=candidate,
                             news=news_at(sorted(bars), session_starts([DAY])[0]),
                             label="risk-per-name 0.35% -> 0.5%", log_path=log,
                             transport=ReplayTransport())
    assert report["config_hash"] == {"baseline": baseline.hash, "candidate": candidate.hash}
    assert report["changed_keys"] == {
        "leaderboard.sizing.risk_per_name_pct": {"baseline": 0.0035, "candidate": 0.005}}
    assert report["logged_to"] == str(log)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    persisted = json.loads(lines[0])
    assert persisted["label"] == report["label"]
    assert persisted["changed_keys"] == report["changed_keys"]
    assert persisted["baseline"]["return_pct"] == report["baseline"]["return_pct"]
    text = render_comparison(report)
    assert "risk_per_name_pct" in text and "baseline" in text
    # a second comparison appends, never overwrites
    compare_configs(bars, baseline=baseline, candidate=candidate, log_path=log,
                    transport=ReplayTransport())
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


def test_compare_configs_can_skip_the_durable_log(tmp_path):
    bars = independent_bars()
    baseline = config_with()
    report = compare_configs(bars, baseline=baseline, candidate=baseline,
                             log_path=None, transport=ReplayTransport())
    assert report["changed_keys"] == {}
    assert "logged_to" not in report
    assert report["delta"]["return_pct"] == 0.0
    assert list(tmp_path.iterdir()) == []


def test_changed_keys_reports_additions_and_removals():
    baseline = ConfigSnapshot({"a": {"b": 1}, "gone": True})
    candidate = ConfigSnapshot({"a": {"b": 2}, "new": "x"})
    assert changed_keys(baseline, candidate) == {
        "a.b": {"baseline": 1, "candidate": 2},
        "gone": {"baseline": True, "candidate": None},
        "new": {"baseline": None, "candidate": "x"}}


# -- stress: spiking correlation binds cluster caps, excess stays cash --------------


def test_correlation_spike_binds_cluster_caps_and_excess_goes_to_cash():
    days = [DAY, DAY + timedelta(days=1), DAY + timedelta(days=2)]
    bars = correlation_spike_bars(days)
    news = [n for start in session_starts(days) for n in news_at(sorted(bars), start)]
    cfg = leaderboard_config(leaderboard__ceilings__high_vol=0.5)  # isolate the CLUSTER cap
    report, replay = run_replay(bars, config=cfg, news=news)

    clusters = replay.store.query(type="correlation_snapshot", limit=10000)
    assert clusters
    latest = {}
    for rec in clusters:
        latest[rec.subject] = rec.payload
    grouped = {t: p.get("cluster") for t, p in latest.items() if p.get("cluster")}
    assert len(set(grouped.values())) == 1, grouped
    assert set(grouped) >= {"NVDA", "AMD"}

    assert report["fills"] >= 2, report["decision_kinds"]
    triggers = entry_triggers(replay)
    per_bar = exposure_per_bar(triggers, members=set(grouped))
    assert per_bar
    for bar, weight in sorted(per_bar.items()):
        assert weight <= 0.10 + 1e-9, (bar, weight)
    assert any(t["sizing"]["binding"] == "cluster" for t in triggers), \
        [(t["ticker"], t["sizing"]["binding"]) for t in triggers]
    assert all(t["target_weight"] <= 0.08 + 1e-9 for t in triggers)
    assert report["min_cash_pct"] >= 0.15
    assert report["avg_cash_pct"] > 0.5  # the excess is cash, not a 6th name

    # the leader fills the cluster; the names behind it are ranked but get nothing
    account = replay.broker.get_account()
    held = {p.ticker: p.market_val / account.equity for p in replay.broker.get_positions()}
    assert set(held) == {"NVDA", "AMD"}, held
    assert account.cash / account.equity > 0.5


def test_uncorrelated_names_are_not_cluster_capped():
    """The same harness with independent paths: no cluster forms, so no cluster
    headroom is even computed — the cluster cap is not a blanket exposure limit."""
    bars = independent_bars()
    report, replay = run_replay(bars, news=news_at(sorted(bars), session_starts([DAY])[0]))
    payloads = [rec.payload for rec in replay.store.query(type="correlation_snapshot",
                                                          limit=10000)]
    assert payloads
    assert all(not p.get("cluster") for p in payloads)
    triggers = entry_triggers(replay)
    assert triggers
    assert all("cluster" not in t["sizing"]["headrooms"] for t in triggers)
    assert all(t["target_weight"] <= 0.08 + 1e-9 for t in triggers)
    assert report["fills"] >= 1


# -- reading recorded bars back ------------------------------------------------------


def test_recorded_bars_excludes_forming_and_future_bars():
    st = store()
    bars = session_bars("NVDA", DAY, start=100.0)
    now = bars[4].end
    for b in bars:
        payload = bar_to_payload(b, autype=1)
        payload["completed"] = b.end <= now
        st.append("bar", payload, producer="bar_recorder", subject="NVDA",
                  effective_at=b.end, recorded_at=b.end)
    out = recorded_bars(st, ["NVDA"], now=now)
    assert [b.end for b in out["NVDA"]] == [b.end for b in bars[:5]]
    assert all(b.completed for b in out["NVDA"])
    st.close()


def test_recorded_bars_dedupes_each_end_to_its_newest_epoch():
    st = store()
    bars = session_bars("NVDA", DAY, start=100.0)[:3]
    now0 = DAY.replace(hour=15, minute=0)
    now1 = DAY.replace(hour=15, minute=30)
    for b in bars:
        st.append("bar", bar_to_payload(b, autype=1), producer="bar_recorder", subject="NVDA",
                  effective_at=b.end, recorded_at=now0)
    for b in bars:
        newer = replace(b, close=b.close / 2, adjustment_epoch=1)
        st.append("bar", bar_to_payload(newer, autype=1), producer="bar_recorder",
                  subject="NVDA", effective_at=newer.end, recorded_at=now1)
    out = recorded_bars(st, ["NVDA"], now=now1)["NVDA"]
    assert [b.end for b in out] == [b.end for b in bars]
    assert {b.adjustment_epoch for b in out} == {1}
    assert [b.close for b in out] == [b.close / 2 for b in bars]
    st.close()


def test_recorded_bars_limit_applies_after_epoch_dedupe():
    st = store()
    bars = session_bars("NVDA", DAY, start=100.0)[:4]
    now1 = DAY.replace(hour=15, minute=0)   # epoch 1 recorded first
    now0 = DAY.replace(hour=15, minute=30)  # stale epoch-0 backfill lands later
    for b in bars:
        newer = replace(b, close=b.close / 2, adjustment_epoch=1)
        st.append("bar", bar_to_payload(newer, autype=1), producer="bar_recorder",
                  subject="NVDA", effective_at=newer.end, recorded_at=now1)
    for b in bars:
        st.append("bar", bar_to_payload(b, autype=1), producer="bar_recorder",
                  subject="NVDA", effective_at=b.end, recorded_at=now0)
    out = recorded_bars(st, ["NVDA"], now=now0, limit=2)["NVDA"]
    assert [b.end for b in out] == [b.end for b in bars][-2:]
    assert {b.adjustment_epoch for b in out} == {1}
    assert [b.close for b in out] == [b.close / 2 for b in bars][-2:]
    st.close()


def test_recorded_bars_round_trips_a_replay():
    bars = independent_bars()
    news = news_at(sorted(bars), session_starts([DAY])[0])
    report, replay = run_replay(bars, news=news)
    # re-open the recorded evidence and replay it again: identical path
    again = EvidenceStore(":memory:")
    try:
        for rec in replay.store.query(type="bar", limit=100000):
            again.append("bar", rec.payload, producer=rec.producer, subject=rec.subject,
                         effective_at=rec.effective_at, recorded_at=rec.recorded_at, id=rec.id)
        reread = recorded_bars(again, sorted(bars), now=replay.clock())
        assert {t: [b.end for b in bs] for t, bs in reread.items()} == \
            {t: [b.end for b in bs] for t, bs in bars.items()}
        second = BarReplay(reread, transport=ReplayTransport(), news=news,
                           baskets={"high_vol": sorted(reread)},
                           config=leaderboard_config())
        try:
            assert second.run()["final_equity"] == report["final_equity"]
        finally:
            second.close()
    finally:
        again.close()