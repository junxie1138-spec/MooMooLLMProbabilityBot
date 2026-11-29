"""Deterministic directional entry strategy — acceptance and exact fixtures.

The primary test starts the normal `Runtime` on the tournament config with a
fixed clock, deterministic prior-session bars, the real estimator/validator and
the fake paper broker. It must produce exactly one qualifying BUY from the first
eligible bar close, survive a replay of that bar, fill, and exit under the
managed stop/time clock. QCA is wired to a transport that fails the test if any
agent call is attempted.

Everything else here pins one contract at a time: hand-calculated pooled
probabilities/payoffs, the strict EV buffer, gap stops, sparse history,
no-look-ahead, blocked shorts not hiding longs, stale quotes, missing gates,
operator halts, early closes, partial fills/restart and pre-cutover management.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml

import moomoo_bot.broker.fake as fake_mod
from helpers import (DAY, HALF_DAY, Clock, config_with, entry_decision,
                     fake_session, session_bars, store)
from moomoo_bot.baskets import BasketManager
from moomoo_bot.bars import bar_record_id, bar_to_payload
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import Bar
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.probability.directional import ev_clears_buffer
from moomoo_bot.probability.estimator import (DirectionalEstimator,
                                              _payoff_values, _simulate_long,
                                              _simulate_short, Window)
from moomoo_bot.runtime import Runtime
from moomoo_bot.store.schemas import Trade
from moomoo_bot.validation import DIRECTIONAL_REQUIRED_GATES

PRICES = {"NVDA": 100.0, "AMD": 120.0, "SPY": 500.0}
TICKERS = sorted(PRICES)
CALENDAR = MarketCalendar()

HIGH_VOL_BASKETS = {
    "baskets": {"broad_etf": {"tickers": ["SPY"]},
                "high_vol": {"tickers": ["NVDA", "AMD"]}},
    "labels": {"SPY": {"sector": "broad", "theme": "index"},
               "NVDA": {"sector": "semis", "theme": "ai"},
               "AMD": {"sector": "semis", "theme": "ai"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-01", "coverage": 0.6,
                             "weights": {"NVDA": 0.06, "AMD": 0.01}}},
}

SPLIT_BASKETS = {
    "baskets": {"broad_etf": {"tickers": ["SPY"]},
                "low_vol": {"tickers": ["NVDA"]},
                "high_vol": {"tickers": ["AMD"]}},
    "labels": {"SPY": {"sector": "broad", "theme": "index"},
               "NVDA": {"sector": "semis", "theme": "ai"},
               "AMD": {"sector": "semis", "theme": "ai"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-01", "coverage": 0.6,
                             "weights": {"NVDA": 0.06, "AMD": 0.01}}},
}


class ForbiddenTransport:
    """QCA is unavailable during the deterministic entry decision."""

    def __init__(self):
        self.calls: list[tuple] = []

    def dispatch(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("QCA dispatch attempted during a directional scan")


def directional_config(**overrides):
    base = dict(
        strategy__engine="probability",
        probability__enabled=True,
        orchestrator__research_cycle__enabled=False,
        # The deterministic path never dispatches; ForbiddenTransport would turn
        # an enabled in-loop portfolio-manager review into a rejection.
        probability__allocator__enabled=False,
        universe__tickers=TICKERS,
        # The shipped config enables broad_etf/leveraged too; pin these tests to
        # the stock baskets so their universe and counts stay exact.
        probability__directional__baskets=["low_vol", "high_vol"],
        probability__directional__contest_cutoff_et="15:30",
    )
    base.update(overrides)
    return config_with(**base)


def prior_sessions(today: date, count: int = 12) -> list[date]:
    out: list[date] = []
    day = today - timedelta(days=1)
    while len(out) < count:
        if CALENDAR.is_trading_day(day):
            out.append(day)
        day -= timedelta(days=1)
    return list(reversed(out))


def seed_bars(fake: FakeBroker, today: datetime, sessions: list[date], *,
              steps: dict[str, float] | None = None,
              prices: dict[str, float] | None = None) -> None:
    steps = steps or {}
    for ticker, price in (prices or PRICES).items():
        bars: list[Bar] = []
        for day in sessions:
            stamp = today.replace(year=day.year, month=day.month, day=day.day)
            bars += session_bars(ticker, stamp, start=price,
                                 step=steps.get(ticker, 0.08), wiggle=0.002)
        bars += session_bars(ticker, today, start=price,
                             step=steps.get(ticker, 0.08), wiggle=0.002)
        fake.set_bars(ticker, bars)


def seed_historical_leaderboard(st, today: datetime, sessions: list[date],
                                members: dict[str, str]) -> None:
    """One as-of row per name per prior bar close, so the refined cell exists
    without handing today's ranks to older bars."""
    for day in sessions:
        base = today.replace(year=day.year, month=day.month, day=day.day)
        for ticker, basket in members.items():
            for quarter in range(1, 26):
                end = base.replace(hour=9, minute=30) + timedelta(minutes=15 * quarter)
                if end.hour * 60 + end.minute > 16 * 60:
                    break
                st.append(
                    "leaderboard_snapshot",
                    {"ticker": ticker, "basket": basket, "rank": 1,
                     "bar_end": to_utc_iso(end)},
                    producer="leaderboard", subject=f"{ticker}:{to_utc_iso(end)}",
                    effective_at=end, recorded_at=end)


def seed_position(fake: FakeBroker, ticker: str, quantity: float, price: float) -> None:
    fake._cash -= quantity * price
    fake._positions[ticker] = {"qty": float(quantity), "cost": float(price)}


def seed_legacy_trade(st, *, ticker: str, quantity: float, price: float,
                      deadline: datetime, now: datetime) -> str:
    trade_id = f"legacy-{ticker.lower()}"
    st.append(
        "trade",
        Trade(
            trade_id=trade_id, ticker=ticker, side="buy", state="open",
            forecast_id="legacy-forecast", entry_quantity=quantity,
            filled_quantity=quantity, entry_price=price,
            actual_stop=price * 0.99, planned_stop=price * 0.99,
            horizon_bars=4, deadline=to_utc_iso(deadline),
            session_date=now.date().isoformat(), protection_mode="managed",
            trigger_basis="unknown", sl_bp=100.0, tp_bp=None,
        ).to_payload(),
        producer="legacy", subject=trade_id, recorded_at=now)
    return trade_id


def make_env(tmp_path, monkeypatch, *, today: datetime = DAY,
             start_hour: int = 10, start_minute: int = 0,
             config=None, baskets: dict | None = None,
             steps: dict[str, float] | None = None, prior: int = 12,
             prices: dict[str, float] | None = None,
             instruments: dict[str, dict] | None = None,
             historical_rows: dict[str, str] | None = None,
             position: tuple[str, float, float] | None = None,
             legacy_trade: bool = False, transport=None,
             allow_short: bool = False):
    clock = Clock(today.replace(hour=start_hour, minute=start_minute))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    cfg = config or directional_config()
    prices = dict(prices or PRICES)
    path = tmp_path / "baskets.yaml"
    path.write_text(yaml.safe_dump(baskets or HIGH_VOL_BASKETS), encoding="utf-8")
    fake = FakeBroker(cash=100_000.0, prices=prices, now=clock,
                      instruments=instruments, allow_short=allow_short)
    sessions = prior_sessions(today.date(), prior)
    seed_bars(fake, today, sessions, steps=steps, prices=prices)
    st = store()
    if historical_rows:
        seed_historical_leaderboard(st, today, sessions, historical_rows)
    if position is not None:
        seed_position(fake, *position)
    if legacy_trade:
        seed_legacy_trade(st, ticker="AMD", quantity=50.0, price=120.0,
                          deadline=today.replace(hour=11, minute=45),
                          now=clock())
    session, fake = fake_session(fake)
    transport = transport or ForbiddenTransport()
    client = QcaClient(transport, BudgetLedger(cfg, now=clock))
    baskets_manager = BasketManager(path)
    alerts: list[str] = []
    rt = Runtime(st, cfg, session, calendar=CALENDAR, baskets=baskets_manager,
                 client=client, connectors={}, now=clock,
                 alert=alerts.append, http_get=lambda *a, **k: b"")
    return SimpleNamespace(rt=rt, fake=fake, session=session, store=st, config=cfg,
                           clock=clock, transport=transport, alerts=alerts,
                           baskets=baskets_manager, today=today,
                           sessions=sessions, prices=prices)


def latest_record(st, record_type: str):
    return st.query(type=record_type, limit=1)[0]


def scan_at(env, when: datetime):
    env.clock.now = when
    report = env.rt.tick(now=when)
    scan = latest_record(env.store, "directional_scan").payload
    return report, scan


# -- primary normal-runtime acceptance -------------------------------------------


def test_runtime_acceptance_one_entry_replay_and_managed_exit(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.rt.start()
    assert env.transport.calls == []

    when = env.today.replace(hour=10, minute=45)
    report, scan = scan_at(env, when)
    bar = report["bar_close"]
    assert bar["proposals"] == []  # the legacy pipeline never fired
    assert scan["status"] == "ENTRY_SUBMITTED"
    assert scan["counts"]["eligible"] == 2
    assert scan["counts"]["scored"] == 2
    assert scan["counts"]["submitted"] == 1
    assert scan["counts"]["filled"] == 1
    assert scan["selected_intent"]["submitted"] is True
    assert scan["selected_intent"]["filled"] is True
    assert scan["best_long"]["ev_net_bp"] > 5.0
    assert env.transport.calls == []  # no forecast, news or interpretation call

    ticker = scan["selected_intent"]["ticker"]
    assert env.fake.submit_count == 1
    positions = {p.ticker: p.quantity for p in env.fake.get_positions()}
    assert positions == {ticker: 50.0}
    trades = env.rt.brackets.trades()
    assert len(trades) == 1
    assert trades[0]["state"] == "open"
    assert trades[0]["filled_quantity"] == 50.0

    decision = env.store.latest("entry_decision", subject=ticker)
    assert decision.payload["status"] == "filled"
    assert decision.payload["broker_outcome"] == "filled"

    # Replaying the same completed bar must not resubmit.
    env.clock.now = when + timedelta(minutes=1)
    replay = env.rt.bar_close(now=when)
    assert replay["probability"]["replayed"] is True
    assert env.fake.submit_count == 1

    # An operator pause stops new entries but never abandons the managed exit.
    env.rt.control_state.paused = True
    exit_at = env.today.replace(hour=11, minute=45)
    env.clock.now = exit_at
    env.fake.set_price(ticker, 140.0)
    exit_report = env.rt.tick(now=exit_at)
    actions = exit_report["probability"]["actions"]
    assert any(action.get("action") == "closed" for action in actions), actions
    assert env.fake.submit_count == 2  # one entry + one time-stop exit
    assert env.fake.get_positions() == []
    closed = env.rt.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "time stop"
    assert closed["realized_r"] > 0
    env.store.close()


def test_missing_contest_cutoff_fails_closed(tmp_path, monkeypatch):
    cfg = directional_config(probability__directional__contest_cutoff_et="")
    env = make_env(tmp_path, monkeypatch, config=cfg)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "RISK_BLOCK"
    assert scan["gates"]["contest_cutoff"] == "failed"
    assert "contest cutoff is not documented" in scan["first_blocking_reason"]
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


# -- exact estimator fixtures ----------------------------------------------------


def _flat_bar(ticker: str, end: datetime, close: float) -> Bar:
    return Bar(ticker=ticker, start=end - timedelta(minutes=15), end=end,
               open=100.0, high=max(100.5, close), low=min(99.5, close),
               close=close, volume=1_000_000.0, turnover=100_000_000.0,
               completed=True, period_minutes=15)


def _record_session(st, ticker: str, day: date, r_bp: float) -> None:
    base = DAY.replace(year=day.year, month=day.month, day=day.day)
    end = base.replace(hour=9, minute=45)
    closes = [100.0, 100.0, 100.0, 100.0, 100.0 * (1 + r_bp / 10_000)]
    for close in closes:
        bar = _flat_bar(ticker, end, close)
        st.append("bar", bar_to_payload(bar, autype=1), producer="bar_recorder",
                  effective_at=bar.end, recorded_at=bar.end, subject=ticker,
                  id=bar_record_id(ticker, bar.end, 1, 0))
        end += timedelta(minutes=15)


def exact_estimator_env(tmp_path):
    sessions = prior_sessions(DAY.date(), 5)
    st = store()
    movements = [-15.0, 0.0, 20.0, -30.0, 40.0]
    for day, r_bp in zip(sessions, movements):
        _record_session(st, "AMD", day, r_bp)
    cfg = directional_config(probability__directional__min_root_windows=1,
                             probability__directional__min_root_sessions=1,
                             probability__directional__short_borrow_bp_per_day=None)
    est = DirectionalEstimator(st, cfg)
    cutoff = DAY.replace(hour=12)
    dataset = est.load_dataset(session=DAY.date(), cutoff=cutoff, tickers=["AMD"])
    estimate = est.estimate(ticker="AMD", basket="high_vol", rank=1, population=1,
                            snapshot_end=DAY.replace(hour=9, minute=45),
                            dataset=dataset)
    return st, cfg, est, dataset, estimate, cutoff


def test_hand_calculated_probabilities_and_payoff(tmp_path):
    st, cfg, est, dataset, estimate, cutoff = exact_estimator_env(tmp_path)
    try:
        assert estimate["status"] == "OK"
        # 5 windows: +20, -15, 0, +40, -30 bp -> 2 up / 2 down / 1 flat
        assert estimate["probabilities"] == pytest.approx(
            {"p_up": 0.4, "p_down": 0.4, "p_flat": 0.2})
        # Only the three windows with a pre-entry stop produce payoffs:
        # +20, -30, +40. Time cost = 5.5 + 4.0 = 9.5 bp.
        long = estimate["long"]
        assert long["supported"] is True
        assert long["windows"] == 3
        assert long["sessions"] == 3
        assert long["ev_gross_bp"] == pytest.approx(10.0)
        assert long["cost_bp"] == pytest.approx(9.5)
        assert long["ev_net_bp"] == pytest.approx(0.5)
        assert long["p_net_profit"] == pytest.approx(2 / 3)
        # Missing borrow cost leaves the short unsupported but does not
        # invalidate the long estimate; gross short payoff is still reported.
        short = estimate["short"]
        assert short["supported"] is False
        assert short["ev_net_bp"] is None
        assert short["ev_gross_bp"] == pytest.approx(-10.0)
        assert estimate["fallback"] == "segment_only"
        assert estimate["cell"] is None
        assert "selection_bias" in estimate
        assert estimate["fit_cutoff"] == to_utc_iso(cutoff)
    finally:
        st.close()


def test_no_lookahead_when_future_records_are_appended(tmp_path):
    st, cfg, est, dataset, estimate, cutoff = exact_estimator_env(tmp_path)
    try:
        # A bar whose recorded_at is inside the fit cutoff but whose END is
        # after it cannot enter a window: the store holds it, the fit ignores it.
        future = _flat_bar("AMD", cutoff + timedelta(minutes=15), 140.0)
        st.append("bar", bar_to_payload(future, autype=1), producer="bar_recorder",
                  effective_at=future.end, recorded_at=cutoff, subject="AMD",
                  id=bar_record_id("AMD", future.end, 1, 0))
        # A later session recorded after the cutoff is invisible too.
        next_day = DAY.replace(day=17)
        _record_session(st, "AMD", next_day.date(), 500.0)
        fresh = DirectionalEstimator(st, cfg)
        dataset2 = fresh.load_dataset(session=DAY.date(), cutoff=cutoff, tickers=["AMD"])
        estimate2 = fresh.estimate(ticker="AMD", basket="high_vol", rank=1,
                                   population=1,
                                   snapshot_end=DAY.replace(hour=9, minute=45),
                                   dataset=dataset2)
        assert estimate2["probabilities"] == estimate["probabilities"]
        assert estimate2["training"]["window_hash"] == estimate["training"]["window_hash"]
        assert estimate2["training"]["sessions"] == estimate["training"]["sessions"]
        assert estimate2["fit_cutoff"] == to_utc_iso(cutoff)
    finally:
        st.close()


# -- stops and the cost boundary -------------------------------------------------


def _session_window(entry: float, path: list[tuple[float, float, float, float]],
                    start: datetime) -> list[Bar]:
    return [Bar(ticker="AMD", start=start + timedelta(minutes=15 * i),
                end=start + timedelta(minutes=15 * (i + 1)),
                open=open_, high=high, low=low, close=close,
                volume=1.0, turnover=close, completed=True, period_minutes=15)
            for i, (open_, high, low, close) in enumerate(path)]


def test_stops_use_the_adverse_open_for_gaps_and_mirror_shorts():
    entry = datetime(2026, 11, 16, 9, 45, tzinfo=ET)
    gap_down = _session_window(100.0, [
        (100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100),
        (97.5, 98.0, 97.0, 97.5), (97.5, 98.0, 97.0, 97.5)],
        entry)
    assert _simulate_long(gap_down, 100.0, 98.0) == (97.5, "gap_stop")
    gap_up = _session_window(100.0, [
        (100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100),
        (103.0, 103.5, 102.5, 103.0), (103.0, 103.5, 102.5, 103.0)],
        entry)
    assert _simulate_short(gap_up, 100.0, 102.0) == (103.0, "gap_stop")

    intrabar_down = _session_window(100.0, [
        (100, 100.5, 99.5, 100), (100, 100.5, 97.0, 99.0),
        (99.0, 99.5, 98.0, 98.5), (98.5, 99.0, 98.0, 98.5)],
        entry)
    assert _simulate_long(intrabar_down, 100.0, 98.0) == (98.0, "stop")
    intrabar_up = _session_window(100.0, [
        (100, 100.5, 99.5, 100), (100, 100.5, 103.0, 101.0),
        (101.0, 102.0, 100.5, 101.5), (101.5, 102.0, 101.0, 101.5)],
        entry)
    assert _simulate_short(intrabar_up, 100.0, 102.0) == (102.0, "stop")

    time_down = _session_window(100.0, [
        (100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100),
        (100, 100.5, 99.5, 100), (100, 100.5, 99.5, 99.6)],
        entry)
    assert _simulate_long(time_down, 100.0, 98.0) == (99.6, "time")
    assert _simulate_short(time_down, 100.0, 102.0) == (99.6, "time")

    window = Window(
        ticker="AMD", session=date(2026, 11, 16),
        snapshot_end=entry, entry_bar_start=entry,
        deadline=entry + timedelta(minutes=60), entry=100.0, c4=99.6,
        r_bp=-40.0, segment="open", spy_sign=None, stop_bp=200.0,
        long_exit=99.6, long_kind="time", short_exit=99.6, short_kind="time",
        basket=None, tercile=None)
    costs = {"entry_bp": 5.5, "stop_exit_bp": 10.0, "time_exit_bp": 4.0}
    assert _payoff_values([window], "short", costs) == []  # borrow is never assumed
    costs["borrow_bp_per_day"] = 6.5  # 60/390 of a day = 1.0 bp
    long_payoff = _payoff_values([window], "long", costs)[0]
    short_payoff = _payoff_values([window], "short", costs)[0]
    assert long_payoff["gross"] == pytest.approx(-40.0)
    assert short_payoff["gross"] == pytest.approx(40.0)
    assert long_payoff["net"] == pytest.approx(-49.5)
    assert short_payoff["net"] == pytest.approx(29.5)


def test_ev_buffer_is_strict_and_uses_net_payoff_only():
    assert ev_clears_buffer(14.0 - 7.0, 5.0) is True
    assert ev_clears_buffer(12.0 - 7.0, 5.0) is False
    assert ev_clears_buffer(5.0, 5.0) is False
    assert ev_clears_buffer(5.0001, 5.0) is True
    assert ev_clears_buffer(None, 5.0) is False


def test_sparse_history_yields_insufficient_without_probabilities(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, prior=2)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "INSUFFICIENT_HISTORY"
    assert scan["counts"]["scored"] == 0
    assert scan["best_long"] is None and scan["best_short"] is None
    assert all(row["probabilities"] is None for row in scan["rows"])
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


# -- side selection, freshness and gates -----------------------------------------


def test_blocked_short_does_not_suppress_a_valid_long(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__directional__shorts_enabled=False,
        probability__directional__short_borrow_bp_per_day=5.0)
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=SPLIT_BASKETS,
                   steps={"NVDA": -0.12, "AMD": 0.2, "SPY": 0.05},
                   historical_rows={"NVDA": "low_vol", "AMD": "high_vol"})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "ENTRY_SUBMITTED"
    assert scan["counts"]["short_blocked"] >= 1
    assert scan["best_short"]["ticker"] == "NVDA"
    assert scan["best_short"]["permitted"] is False
    assert scan["best_short"]["ev_net_bp"] > 5.0
    assert scan["selected_intent"]["ticker"] == "AMD"
    assert scan["selected_intent"]["side"] == "long"
    assert env.fake.submit_count == 1
    env.store.close()


def test_stale_quote_blocks_the_scan(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    fresh = env.fake.get_quote
    stale_at = env.today.replace(hour=10, minute=40)

    def stale_quote(ticker):
        return replace(fresh(ticker), timestamp=stale_at)

    env.fake.get_quote = stale_quote
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "NO_EDGE"
    assert scan["gates"]["fresh_portfolio"] == "passed"
    assert "fresh_quote" in scan["first_blocking_reason"]
    assert scan["counts"]["submitted"] == 0
    assert env.fake.submit_count == 0
    env.store.close()


def test_missing_gate_cannot_authorize_an_entry(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.rt.start()
    when = env.today.replace(hour=10, minute=45)
    env.clock.now = when
    env.rt.portfolio.refresh()

    gates = [{"gate": name, "status": "passed"}
             for name in DIRECTIONAL_REQUIRED_GATES if name != "fresh_quote"]
    did = entry_decision(env.store, env.clock, env.config, "NVDA", 0.05,
                         price=100.0, gates=gates)
    proposal = {
        "action": "buy", "ticker": "NVDA", "target_weight": 0.05,
        "thesis": "missing gate", "thesis_evidence_ids": [],
        "invalidation": "none", "horizon": "4 bars", "confidence": 0.5,
        "cited_evidence_ids": ["test-evidence"], "reference_price": 100.0,
        "directional_decision_id": did,
    }
    verdict = env.rt.validator.validate(proposal, did, env.clock(),
                                        expected_ticker="NVDA")
    assert verdict.approved is False
    assert any("required gates missing" in reason and "fresh_quote" in reason
               for reason in verdict.reasons), verdict.reasons
    env.store.close()


def test_operator_halt_stops_new_entries(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.rt.start()
    env.rt.control_state.paused = True
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "RISK_BLOCK"
    assert scan["gates"]["operator_clear"] == "failed"
    assert "operator pause/kill active" in scan["first_blocking_reason"]
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


def test_half_day_close_rejects_a_horizon_that_crosses_it(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, today=HALF_DAY,
                   start_hour=11, start_minute=0)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=12, minute=45))
    assert scan["status"] == "NO_SCAN"
    assert scan["gates"]["horizon_fits"] == "failed"
    assert "deadline 13:45 ET" in scan["first_blocking_reason"]
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


# -- fills, restart and pre-cutover management -----------------------------------


def test_partial_entry_is_cancelled_and_only_the_fill_is_protected(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.fake.execution_price = lambda req, price: None
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "ENTRY_SUBMITTED"
    intent = scan["selected_intent"]
    assert intent["submitted"] is True
    assert intent["filled"] is False
    assert env.fake.submit_count == 1
    assert env.fake.get_positions() == []

    env.clock.now = env.today.replace(hour=10, minute=46)
    env.fake.inject_partial_fill(intent["client_order_id"], 25.0)
    env.rt.tick(now=env.clock())
    trade = env.rt.brackets.trades()[0]
    entry_leg = env.rt.execution.leg_status(trade["trade_id"], "entry")
    assert trade["state"] == "open"
    assert trade["filled_quantity"] == 25.0
    assert entry_leg["state"] == "cancelled"

    del env.fake.execution_price  # only the entry rested; the exit can fill
    env.fake.set_price(intent["ticker"], 140.0)
    env.clock.now = env.today.replace(hour=11, minute=45)
    env.rt.probability_runner.on_tick(now=env.clock())
    closed = env.rt.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["filled_quantity"] == 25.0
    assert env.fake.get_positions() == []
    assert env.fake.submit_count == 2
    env.store.close()


def test_restart_restores_the_managed_exit(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    trade_id = scan["selected_intent"]["trade_id"]
    assert env.rt.brackets.trades()[0]["state"] == "open"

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

    env.fake.set_price(scan["selected_intent"]["ticker"], 140.0)
    env.clock.now = env.today.replace(hour=11, minute=45)
    restarted.probability_runner.on_tick(now=env.clock())
    closed = restarted.brackets.trades()[0]
    assert closed["state"] == "closed"
    assert closed["exit_reason"] == "time stop"
    assert env.fake.get_positions() == []
    assert env.fake.submit_count == 2
    assert transport.calls == []
    env.store.close()


AMD_ONLY_BASKETS = {
    "baskets": {"broad_etf": {"tickers": ["SPY"]},
                "high_vol": {"tickers": ["AMD"]}},
    "labels": {"SPY": {"sector": "broad", "theme": "index"},
               "AMD": {"sector": "semis", "theme": "ai"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-01", "coverage": 0.6,
                             "weights": {"AMD": 0.01}}},
}


def test_pre_cutover_position_is_managed_but_cannot_open_a_new_entry(tmp_path, monkeypatch):
    cfg = directional_config(universe__tickers=["AMD", "SPY"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=AMD_ONLY_BASKETS,
                   position=("AMD", 50.0, 120.0), legacy_trade=True)
    env.rt.start()

    agent_buy = {
        "action": "buy", "ticker": "AMD", "target_weight": 0.05,
        "thesis": "old strategy", "thesis_evidence_ids": ["ev-1"],
        "invalidation": "none", "horizon": "days", "confidence": 0.7,
        "cited_evidence_ids": ["ev-1"], "reference_price": 120.0,
    }
    verdict = env.rt.validator.validate(agent_buy, "legacy-buy", env.clock(),
                                        expected_ticker="AMD")
    assert verdict.approved is False
    assert any("directional_decision_id" in reason for reason in verdict.reasons)

    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
    assert scan["status"] == "NO_EDGE"
    assert "duplicate_position" in scan["first_blocking_reason"]
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0

    env.clock.now = env.today.replace(hour=11, minute=45)
    env.rt.probability_runner.on_tick(now=env.clock())
    legacy = env.rt.brackets.trades()[0]
    assert legacy["state"] == "closed"
    assert legacy["exit_reason"] == "time stop"
    assert env.fake.get_positions() == []
    assert env.fake.submit_count == 1
    env.store.close()


# -- ETF and leveraged admission -------------------------------------------------

SPY_BASKETS = {"baskets": {"broad_etf": {"tickers": ["SPY"]}},
               "labels": {}, "etf_holdings": {}}


def row_for(scan: dict, ticker: str) -> dict:
    return next(row for row in scan["rows"] if row["ticker"] == ticker)


def sparse_bars(env, ticker: str, sessions: int = 3) -> None:
    """Regenerate one ticker's klines with only the last `sessions` prior days."""
    price = env.prices[ticker]
    bars: list[Bar] = []
    for day in env.sessions[-sessions:]:
        stamp = env.today.replace(year=day.year, month=day.month, day=day.day)
        bars += session_bars(ticker, stamp, start=price, step=0.08, wiggle=0.002)
    bars += session_bars(ticker, env.today, start=price, step=0.08, wiggle=0.002)
    env.fake.set_bars(ticker, bars)


def test_etf_in_an_enabled_basket_becomes_the_entry(tmp_path, monkeypatch):
    prices = {"SPY": 500.0}
    cfg = directional_config(
        universe__tickers=["SPY"],
        probability__directional__baskets=["broad_etf"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=SPY_BASKETS,
                   prices=prices, steps={"SPY": 0.8},
                   instruments={"SPY": {"instrument_type": "etf"}})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    assert scan["status"] == "ENTRY_SUBMITTED"
    assert scan["counts"]["universe"] == 1
    assert scan["counts"]["scored"] == 1
    intent = scan["selected_intent"]
    assert intent["ticker"] == "SPY"
    assert intent["submitted"] is True and intent["filled"] is True
    row = row_for(scan, "SPY")
    assert row["gates"]["instrument_eligible"] == "passed"
    assert row["gates"]["inverse_etf"] == "passed"
    assert row["training"]["family"] == "broad_etf"
    provenance = scan["basket_provenance"]
    assert provenance["enabled"] == ["broad_etf"]
    assert provenance["members"] == {"broad_etf": ["SPY"]}
    assert {p.ticker for p in env.fake.get_positions()} == {"SPY"}
    assert env.fake.submit_count == 1
    env.store.close()


def test_scan_records_basket_provenance_and_ignores_disabled_etf_universe(tmp_path, monkeypatch):
    # The basket file classifies SPY as broad_etf, but this config scans only
    # low_vol/high_vol (low_vol is absent from the file), so SPY is not scanned.
    env = make_env(tmp_path, monkeypatch,
                   instruments={"SPY": {"instrument_type": "etf"}})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    assert all(row["ticker"] != "SPY" for row in scan["rows"])
    assert scan["counts"]["universe"] == 2
    provenance = scan["basket_provenance"]
    assert provenance["configured"] == ["low_vol", "high_vol"]
    assert provenance["enabled"] == ["high_vol"]
    assert provenance["ignored"] == ["low_vol"]
    assert provenance["members"] == {"high_vol": ["NVDA", "AMD"]}
    assert provenance["instrument_types"] == ["stock", "etf"]
    assert provenance["distribution_families"] == {"high_vol": "stock"}
    assert {"SQQQ", "SPXU"} <= set(provenance["inverse_etfs"])
    env.store.close()


def test_option_in_a_directional_basket_fails_the_instrument_allowlist(tmp_path, monkeypatch):
    baskets = {"baskets": {"high_vol": {"tickers": ["AMD"]}},
               "labels": {}, "etf_holdings": {}}
    cfg = directional_config(
        universe__tickers=["AMD"],
        probability__directional__baskets=["high_vol"],
        competition__eligible_types=["stock", "etf", "option"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=baskets,
                   prices={"AMD": 120.0}, steps={"AMD": 0.2},
                   instruments={"AMD": {"instrument_type": "option"}})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    row = row_for(scan, "AMD")
    assert row["gates"]["leaderboard_row"] == "passed"  # competition allows it
    assert row["gates"]["instrument_eligible"] == "failed"
    assert "not in ['stock', 'etf']" in scan["first_blocking_reason"]
    assert scan["selected_intent"] is None
    assert env.fake.submit_count == 0
    env.store.close()


def test_inverse_etf_is_never_admitted_as_a_directional_long(tmp_path, monkeypatch):
    baskets = {"baskets": {"leveraged": {"tickers": ["TQQQ", "SQQQ"]}},
               "labels": {}, "etf_holdings": {}}
    cfg = directional_config(
        universe__tickers=["TQQQ", "SQQQ"],
        probability__directional__baskets=["leveraged"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=baskets,
                   prices={"TQQQ": 40.0, "SQQQ": 30.0},
                   steps={"TQQQ": 0.12, "SQQQ": 0.2},
                   instruments={"TQQQ": {"instrument_type": "etf"},
                                "SQQQ": {"instrument_type": "etf"}})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    inverse = row_for(scan, "SQQQ")
    assert inverse["gates"]["instrument_eligible"] == "passed"
    assert inverse["gates"]["inverse_etf"] == "failed"
    assert scan["selected_intent"]["ticker"] == "TQQQ"
    env.store.close()


def test_thin_etf_history_is_insufficient_and_never_pools_stock_windows(tmp_path, monkeypatch):
    baskets = {"baskets": {"broad_etf": {"tickers": ["SPY", "QQQ"]},
                           "high_vol": {"tickers": ["NVDA", "AMD"]}},
               "labels": {}, "etf_holdings": {}}
    prices = {"SPY": 500.0, "QQQ": 600.0, "NVDA": 100.0, "AMD": 120.0}
    cfg = directional_config(
        universe__tickers=sorted(prices),
        probability__directional__baskets=["high_vol", "broad_etf"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=baskets,
                   prices=prices,
                   instruments={"SPY": {"instrument_type": "etf"},
                                "QQQ": {"instrument_type": "etf"}})
    sparse_bars(env, "SPY")
    sparse_bars(env, "QQQ")
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    for ticker in ("SPY", "QQQ"):
        row = row_for(scan, ticker)
        assert row["estimate_status"] == "INSUFFICIENT_HISTORY"
        assert row["gates"]["history"] == "failed"
        assert row["training"]["family"] == "broad_etf"
        assert row["training"]["sessions"] <= 3
        assert row["training"]["windows"] < 60  # SPY+QQQ pooled, still thin
        assert "need 60/10" in row["reason"]
    for ticker in ("NVDA", "AMD"):
        row = row_for(scan, ticker)
        assert row["estimate_status"] == "OK"
        assert row["training"]["family"] == "stock"
        assert row["training"]["sessions"] >= 10
    assert scan["counts"]["insufficient_history"] == 2
    env.store.close()


def test_leveraged_candidate_never_exceeds_the_five_percent_basket_room(tmp_path, monkeypatch):
    baskets = {"baskets": {"leveraged": {"tickers": ["TQQQ"]}},
               "labels": {}, "etf_holdings": {}}
    cfg = directional_config(
        universe__tickers=["TQQQ"],
        probability__directional__baskets=["leveraged"])
    env = make_env(tmp_path, monkeypatch, config=cfg, baskets=baskets,
                   prices={"TQQQ": 40.0}, steps={"TQQQ": 0.12},
                   instruments={"TQQQ": {"instrument_type": "etf"}})
    env.rt.start()
    _, scan = scan_at(env, env.today.replace(hour=10, minute=45))

    assert scan["status"] == "ENTRY_SUBMITTED"
    decision = env.store.latest("entry_decision", subject="TQQQ").payload
    sizing = decision["sizing"]
    assert sizing["blocked"] is False
    assert sizing["headroom_notional"]["basket"] == pytest.approx(5_000.0)
    assert sizing["binding"] == "basket"
    assert sizing["target_weight"] == pytest.approx(0.05)
    assert sizing["quantity"] == 125
    assert 100.0 <= decision["stop_bp"] <= 300.0
    positions = env.fake.get_positions()
    assert positions[0].ticker == "TQQQ"
    assert positions[0].market_val <= 0.05 * 100_000.0
    env.store.close()
