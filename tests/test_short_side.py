"""Short side — permission gate, sell-to-open, covers, flips and recovery.

Every behavioural test drives the real `Runtime` on the shipped config with an
explicit shorts switch, or on an explicit short-enabled config. The fake paper
broker must opt in with `allow_short=True`; the disabled path never sends it a
sell entry no matter what the estimator would have earned. No borrow rate is
ever assumed.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from helpers import entry_decision
from test_directional_strategy import (CALENDAR, DAY, SPLIT_BASKETS,
                                       ForbiddenTransport, directional_config,
                                       exact_estimator_env, make_env, scan_at,
                                       seed_position)
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import BrokerError, NotConnectedError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.competition import CompetitionGuard
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.probability.directional import DirectionalRunner
from moomoo_bot.probability.estimator import DirectionalEstimator
from moomoo_bot.runtime import Runtime
from moomoo_bot.store.store import EvidenceStore

TREND_DOWN = {"NVDA": -0.12, "SPY": 0.05}


def short_config(**overrides):
    base = dict(probability__directional__shorts_enabled=True,
                probability__directional__short_capability_verified=True,
                probability__directional__short_borrow_bp_per_day=8.0,
                # Pin the in-loop portfolio manager off so these tests exercise
                # the deterministic short path in isolation; short allocation
                # review has its own fixtures.
                probability__allocator__enabled=False,
                universe__tickers=["NVDA", "SPY"],
                probability__directional__baskets=["low_vol"])
    base.update(overrides)
    return directional_config(**base)


def short_env(tmp_path, monkeypatch, **kwargs):
    cfg = kwargs.pop("config", None) or short_config()
    return make_env(tmp_path, monkeypatch, config=cfg, baskets=SPLIT_BASKETS,
                    steps=TREND_DOWN, historical_rows={"NVDA": "low_vol"},
                    allow_short=True, **kwargs)


def enter_short(env):
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "ENTRY_SUBMITTED", scan
    assert scan["side"] == "short"
    return scan


def order_sides(env, ticker):
    return [(order.payload.get("leg"), order.payload.get("side"))
            for order in env.store.query(type="order", limit=200)
            if order.payload.get("ticker") == ticker]


def cited_news(env, ticker):
    return env.store.append(
        "feed_item",
        {"source": "news", "tickers": [ticker], "title": f"{ticker} news",
         "text": f"{ticker} guidance update.", "normalized": f"{ticker} guidance update.",
         "event_type": "news", "is_official": False},
        producer="test", recorded_at=env.clock() - timedelta(hours=1),
        subject=f"ev-{ticker}-short-test")


# -- permission ------------------------------------------------------------------


def test_short_permission_requires_switch_borrow_and_capability():
    def check(**overrides):
        return DirectionalRunner._short_permission(
            None, directional_config(**overrides))

    ok = dict(probability__directional__shorts_enabled=True,
              probability__directional__short_capability_verified=True,
              probability__directional__short_borrow_bp_per_day=8.0)
    permitted, reason = check(**ok)
    assert permitted is True and "explicit operator configuration" in reason

    permitted, reason = check(**dict(ok, probability__directional__shorts_enabled=False))
    assert permitted is False and "disabled" in reason

    permitted, reason = check(**dict(
        ok, probability__directional__short_borrow_bp_per_day=None))
    assert permitted is False and "borrow cost is not configured" in reason

    assert check(**dict(
        ok, probability__directional__short_borrow_bp_per_day=0.0))[0] is False

    permitted, reason = check(**dict(
        ok, probability__directional__short_capability_verified=False))
    assert permitted is False and "not been verified" in reason


def test_missing_borrow_still_produces_no_short_estimate(tmp_path):
    st, cfg, est, dataset, estimate, cutoff = exact_estimator_env(tmp_path)
    try:
        assert estimate["short"]["supported"] is False
        assert estimate["short"]["ev_net_bp"] is None
        borrowed = directional_config(
            probability__directional__min_root_windows=1,
            probability__directional__min_root_sessions=1,
            probability__directional__short_borrow_bp_per_day=25.0)
        est2 = DirectionalEstimator(st, borrowed)
        dataset2 = est2.load_dataset(session=DAY.date(), cutoff=cutoff,
                                     tickers=["AMD"])
        estimate2 = est2.estimate(
            ticker="AMD", basket="high_vol", rank=1, population=1,
            snapshot_end=DAY.replace(hour=9, minute=45), dataset=dataset2)
        short = estimate2["short"]
        assert short["supported"] is True
        windows = dataset2.windows_by_ticker["AMD"]
        held_minutes = (windows[0].deadline
                        - windows[0].entry_bar_start).total_seconds() / 60
        expected_cost = 9.5 + 25.0 * held_minutes / 390.0
        assert short["cost_bp"] == pytest.approx(expected_cost)
        assert short["ev_net_bp"] == pytest.approx(
            short["ev_gross_bp"] - expected_cost)
        assert short["side"] == "short"
        assert short["borrow_bp_per_day"] == 25.0
    finally:
        st.close()


# -- disabled shorts ------------------------------------------------------------


def test_disabled_shorts_never_submit_a_sell_entry(tmp_path, monkeypatch):
    cfg = directional_config(probability__directional__shorts_enabled=False,
                             probability__directional__short_borrow_bp_per_day=8.0)
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=SPLIT_BASKETS,
                   steps=TREND_DOWN, historical_rows={"NVDA": "low_vol"},
                   allow_short=True)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "SHORT_UNAVAILABLE"
    assert scan["side"] is None
    assert scan["counts"]["short_blocked"] >= 1
    assert scan["counts"]["submitted"] == 0
    assert scan["best_short"]["permitted"] is False
    assert scan["best_short"]["ev_net_bp"] > 5.0
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


# -- enabled: sell-to-open, covers ---------------------------------------------


def test_enabled_short_opens_sell_to_open_and_time_covers(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    scan = enter_short(env)
    assert scan["counts"]["short_executable"] >= 1
    intent = scan["selected_intent"]
    assert intent["side"] == "short"
    assert env.fake.submit_count == 1

    ticker = intent["ticker"]
    positions = {p.ticker: p.quantity for p in env.fake.get_positions()}
    trade = env.rt.brackets.trades()[0]
    assert positions == {ticker: -trade["filled_quantity"]}

    assert trade["state"] == "open"
    assert trade["side"] == "sell"
    assert trade["actual_stop"] > trade["entry_price"]
    assert trade["actual_target"] is None
    assert trade["actual_risk_usd"] > 0
    assert ("entry", "sell") in order_sides(env, ticker)

    decision = env.store.latest("entry_decision", subject=ticker).payload
    assert decision["action"] == "short"
    assert decision["side"] == "short"

    # A pause blocks entries but never a risk-reducing cover.
    env.rt.control_state.paused = True
    env.fake.set_price(ticker, 95.0)
    exit_at = env.today.replace(hour=11, minute=45)
    env.clock.now = exit_at
    report = env.rt.tick(now=exit_at)
    actions = report["probability"]["actions"]
    assert any(action.get("action") == "closed" for action in actions), actions
    assert env.fake.submit_count == 2
    assert env.fake.get_positions() == []
    closed = env.rt.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "time stop"
    assert closed["realized_r"] > 0
    assert ("time_exit", "buy") in order_sides(env, ticker)
    env.store.close()


def test_short_stop_cover_at_a_gap_above_the_fill(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    enter_short(env)
    trade = env.rt.brackets.trades()[0]
    ticker = trade["ticker"]
    env.fake.set_price(ticker, trade["entry_price"] * 1.10)
    when = env.today.replace(hour=11, minute=0)
    env.clock.now = when
    env.rt.probability_runner.on_tick(now=when)
    closed = env.rt.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "stop level"
    assert closed["realized_r"] < 0
    assert env.fake.get_positions() == []
    assert ("stop", "buy") in order_sides(env, ticker)
    env.store.close()


def test_partial_short_entry_protects_only_the_fill_and_covers_it(
        tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    env.fake.execution_price = lambda req, price: None  # the sell-to-open rests
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "ENTRY_SUBMITTED", scan
    intent = scan["selected_intent"]
    assert intent["side"] == "short"
    assert intent["submitted"] is True and intent["filled"] is False
    ordered = intent["quantity"]
    assert ordered > 0 and env.fake.get_positions() == []

    ticker = intent["ticker"]
    partial = ordered / 2.0
    env.clock.now = env.today.replace(hour=10, minute=46)
    env.fake.inject_partial_fill(intent["client_order_id"], partial)
    env.rt.tick(now=env.clock())
    trade = env.rt.brackets.trades()[0]
    entry_leg = env.rt.execution.leg_status(trade["trade_id"], "entry")
    assert trade["state"] == "open"
    assert trade["side"] == "sell"
    assert trade["entry_quantity"] == ordered
    assert trade["filled_quantity"] == partial
    assert trade["actual_stop"] > trade["entry_price"]
    assert entry_leg["state"] == "cancelled"
    assert {p.ticker: p.quantity for p in env.fake.get_positions()} == {
        ticker: -partial}

    del env.fake.execution_price  # only the entry rested; the cover can fill
    env.fake.set_price(ticker, 95.0)
    env.clock.now = env.today.replace(hour=11, minute=45)
    env.rt.probability_runner.on_tick(now=env.clock())
    closed = env.rt.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "time stop"
    assert closed["filled_quantity"] == partial
    assert closed["realized_r"] > 0
    assert env.fake.get_positions() == []
    covers = [order.payload["quantity"]
              for order in env.store.query(type="order", limit=200)
              if order.payload.get("ticker") == ticker
              and order.payload.get("leg") == "time_exit"]
    assert covers == [partial]  # never the ordered size
    env.store.close()


def test_partial_fill_injection_cannot_flip_or_crash_a_short():
    fake = FakeBroker(cash=100_000.0, prices={"NVDA": 100.0, "AMD": 120.0},
                      allow_short=True)
    fake.connect()
    sold = fake.submit_order(OrderRequest(
        ticker="NVDA", side="sell", quantity=50.0, order_type="market",
        client_order_id="open-short"))
    assert sold.state == "filled"
    assert {p.ticker: p.quantity for p in fake.get_positions()} == {"NVDA": -50.0}

    fake.execution_price = lambda req, price: None
    fake.submit_order(OrderRequest(
        ticker="NVDA", side="buy", quantity=50.0, order_type="market",
        client_order_id="cover"))
    fake.inject_partial_fill("cover", 25.0)
    assert {p.ticker: p.quantity for p in fake.get_positions()} == {"NVDA": -25.0}

    # A cover order larger than the short is refused outright, exactly like
    # _fill: injecting part of it must not cross zero into a long.
    fake.submit_order(OrderRequest(
        ticker="NVDA", side="buy", quantity=75.0, order_type="market",
        client_order_id="oversized-cover"))
    with pytest.raises(BrokerError):
        fake.inject_partial_fill("oversized-cover", 50.0)
    assert {p.ticker: p.quantity for p in fake.get_positions()} == {"NVDA": -25.0}

    # A partially dealt sell-to-open leaves a short, not an oversell error.
    fake.submit_order(OrderRequest(
        ticker="AMD", side="sell", quantity=40.0, order_type="market",
        client_order_id="resting-short"))
    fake.inject_partial_fill("resting-short", 10.0)
    assert {p.ticker: p.quantity for p in fake.get_positions()} == {
        "NVDA": -25.0, "AMD": -10.0}

    disabled = FakeBroker(cash=100_000.0, prices={"AMD": 120.0}, allow_short=False)
    disabled.connect()
    disabled.execution_price = lambda req, price: None
    disabled.submit_order(OrderRequest(
        ticker="AMD", side="sell", quantity=40.0, order_type="market",
        client_order_id="resting-short"))
    with pytest.raises(BrokerError):
        disabled.inject_partial_fill("resting-short", 10.0)
    assert disabled.get_positions() == []


def test_operator_flatten_covers_a_short(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    enter_short(env)
    ticker = env.rt.brackets.trades()[0]["ticker"]
    result = env.rt.controls.flatten()
    assert result["exited"]
    assert env.fake.get_positions() == []
    assert env.rt.brackets.trades()[0]["state"] == "closed"
    assert any(side == "buy" for _, side in order_sides(env, ticker))
    env.store.close()


# -- unknown covers, recovery and flips ----------------------------------------


def test_unknown_cover_blocks_entries_then_recovery_buys_to_cover(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    enter_short(env)
    ticker = env.rt.brackets.trades()[0]["ticker"]
    original = env.fake.submit_order
    dropped = []

    def drop_first_cover(req):
        if req.side == "buy" and not dropped:
            dropped.append(req)
            raise NotConnectedError("gateway lost mid-cover")
        return original(req)

    env.fake.submit_order = drop_first_cover
    env.fake.set_price(ticker, 95.0)
    when = env.today.replace(hour=11, minute=45)
    env.clock.now = when
    env.rt.tick(now=when)
    assert dropped, "the time cover should have been attempted"
    assert env.rt.brackets.trades()[0]["state"] == "unknown"
    assert ticker in env.rt.execution.blocked_tickers
    assert env.rt.brackets.entries_blocked()
    assert env.fake.submit_count == 1
    position = {p.ticker: p.quantity for p in env.fake.get_positions()}

    # Recovery must not resubmit a full-size cover while the dropped exit may
    # still be live at the broker: a duplicate cover could fill twice and flip
    # the short into a long. Every further watcher tick stays fail-closed.
    for minute in (46, 47):
        env.clock.now = env.today.replace(hour=11, minute=minute)
        actions = env.rt.probability_runner.on_tick(now=env.clock())["actions"]
        assert any(action.get("action") == "unknown_exit" for action in actions), actions
    assert env.fake.submit_count == 1
    assert {p.ticker: p.quantity for p in env.fake.get_positions()} == position
    assert env.rt.brackets.trades()[0]["state"] == "unknown"

    # Scanning without the watcher proves entries stay blocked while unknown.
    env.clock.now = env.today.replace(hour=12, minute=0)
    env.rt.bar_close(now=env.clock())
    blocked_scan = env.store.query(type="directional_scan", limit=1)[0].payload
    assert blocked_scan["selected_intent"] is None
    assert blocked_scan["counts"]["submitted"] == 0
    assert env.fake.submit_count == 1

    # A restart reconciles the orphaned cover intent, then the bracket
    # recovery covers the real negative position and unblocks the ticker.
    env.fake.submit_order = original
    transport = ForbiddenTransport()
    client = QcaClient(transport, BudgetLedger(env.config, now=env.clock))
    restarted = Runtime(env.store, env.config, env.session, calendar=CALENDAR,
                        baskets=env.baskets, client=client, connectors={},
                        now=env.clock, alert=env.alerts.append,
                        http_get=lambda *a, **k: b"")
    start = restarted.start()
    assert start["recovery"]["probability"]["trades"], start["recovery"]
    assert restarted.brackets.trades()[0]["state"] == "closed"
    assert env.fake.get_positions() == []
    assert ticker not in restarted.execution.blocked_tickers
    assert not restarted.brackets.entries_blocked()
    assert env.fake.submit_count == 2  # entry + recovery cover
    env.store.close()


def test_restart_rearms_a_short_bracket_and_covers_on_time(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    scan = enter_short(env)
    trade_id = scan["selected_intent"]["trade_id"]
    ticker = scan["selected_intent"]["ticker"]
    trade = env.rt.brackets.trades()[0]
    assert {p.ticker: p.quantity for p in env.fake.get_positions()} == {
        ticker: -trade["filled_quantity"]}

    transport = ForbiddenTransport()
    client = QcaClient(transport, BudgetLedger(env.config, now=env.clock))
    restarted = Runtime(env.store, env.config, env.session, calendar=CALENDAR,
                        baskets=env.baskets, client=client, connectors={},
                        now=env.clock, alert=env.alerts.append,
                        http_get=lambda *a, **k: b"")
    start = restarted.start()
    recovered = start["recovery"]["probability"]["trades"]
    assert any(item["trade_id"] == trade_id and item["action"] == "rearmed"
               for item in recovered), recovered

    env.fake.set_price(ticker, 95.0)
    env.clock.now = env.today.replace(hour=11, minute=45)
    restarted.probability_runner.on_tick(now=env.clock())
    closed = restarted.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "time stop"
    assert closed["realized_r"] > 0
    assert env.fake.get_positions() == []
    assert env.fake.submit_count == 2
    assert transport.calls == []
    env.store.close()


def test_recovery_never_flips_an_opposite_broker_position(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    enter_short(env)
    trade = env.rt.brackets.trades()[0]
    ticker = trade["ticker"]
    seed_position(env.fake, ticker, 50.0, trade["entry_price"])
    when = env.today.replace(hour=11, minute=0)
    env.clock.now = when
    report = env.rt.tick(now=when)
    actions = report["probability"]["actions"]
    assert any(action.get("action") == "position_opposite" for action in actions), actions
    assert env.fake.submit_count == 1  # no cover, no flip
    assert {p.ticker: p.quantity for p in env.fake.get_positions()} == {ticker: 50.0}
    assert ticker in env.rt.execution.blocked_tickers
    env.store.close()


def test_validator_refuses_a_short_against_an_existing_long(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, config=short_config(),
                   baskets=SPLIT_BASKETS, steps=TREND_DOWN,
                   historical_rows={"NVDA": "low_vol"},
                   position=("NVDA", 50.0, 100.0), allow_short=True)
    env.rt.start()
    env.rt.portfolio.refresh()
    price = env.fake.get_quote("NVDA").price
    evidence = cited_news(env, "NVDA")
    did = entry_decision(env.store, env.clock, env.config, "NVDA", 0.05,
                         price=price, action="short")
    verdict = env.rt.validator.validate(
        {"action": "short", "ticker": "NVDA", "target_weight": 0.05,
         "thesis": "short the strength", "thesis_evidence_ids": [evidence],
         "invalidation": "reclaim", "horizon": "4 bars", "confidence": 0.6,
         "cited_evidence_ids": [evidence], "reference_price": price,
         "directional_decision_id": did},
        did, env.clock())
    assert verdict.approved is False
    assert any("existing long" in reason for reason in verdict.reasons)
    assert env.fake.submit_count == 0
    env.store.close()


def test_validator_refuses_a_long_against_an_open_short(tmp_path, monkeypatch):
    env = short_env(tmp_path, monkeypatch)
    enter_short(env)
    ticker = env.rt.brackets.trades()[0]["ticker"]
    env.rt.portfolio.refresh()
    price = env.fake.get_quote(ticker).price
    evidence = cited_news(env, ticker)
    did = entry_decision(env.store, env.clock, env.config, ticker, 0.05,
                         price=price)
    verdict = env.rt.validator.validate(
        {"action": "buy", "ticker": ticker, "target_weight": 0.05,
         "thesis": "reclaim", "thesis_evidence_ids": [evidence],
         "invalidation": "lose support", "horizon": "4 bars", "confidence": 0.6,
         "cited_evidence_ids": [evidence], "reference_price": price,
         "directional_decision_id": did},
        did, env.clock())
    assert verdict.approved is False
    assert any("broker position is short" in reason for reason in verdict.reasons)
    assert env.fake.submit_count == 1
    env.store.close()


def test_unmanaged_short_position_blocks_a_new_entry(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, config=short_config(),
                   baskets=SPLIT_BASKETS, steps=TREND_DOWN,
                   historical_rows={"NVDA": "low_vol"},
                   position=("NVDA", -50.0, 100.0), allow_short=True)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "NO_EDGE"
    row = scan["rows"][0]
    assert row["gates"]["duplicate_position"] == "failed"
    assert row["short"]["ev_net_bp"] > 5.0
    assert scan["counts"]["short_executable"] == 0
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


# -- risk: short exposure is absolute ------------------------------------------


def test_short_exposure_uses_the_same_single_stock_ceiling():
    store = EvidenceStore()
    try:
        guard = CompetitionGuard(store, MarketCalendar(), ConfigSnapshot({}),
                                 now=lambda: DAY.replace(hour=11))
        snapshot = SimpleNamespace(
            account=SimpleNamespace(equity=100_000.0),
            positions=[SimpleNamespace(ticker="NVDA", quantity=-45.0,
                                       market_val=-45_000.0)])
        assert guard.single_stock_weight("NVDA", snapshot) == pytest.approx(0.45)
        assert guard.single_stock_breach("NVDA", snapshot) is True
        assert [(ticker, round(weight, 4))
                for ticker, weight in guard.over_ceiling_holdings(snapshot)
                ] == [("NVDA", 0.45)]
    finally:
        store.close()
