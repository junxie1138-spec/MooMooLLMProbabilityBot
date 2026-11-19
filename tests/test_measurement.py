"""S15 tests: identical-day control comparison, attribution on fixtures,
exposure accounting, statistical discipline, digest generation (§16)."""

from datetime import date, datetime, timedelta

import pytest

from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.measurement import (
    VirtualBook,
    _live_daily_values,
    aggregate_attribution,
    attribute_decision,
    conclusion_allowed,
    exposure_accounting,
    generate_digest,
    render_digest,
    returns_by_day,
    sample_size_met,
    strategy_minus_control,
    write_analysis_plan,
)
from moomoo_bot.store.decision_log import create_decision
from moomoo_bot.store.schemas import Trade
from moomoo_bot.store.store import EvidenceStore

D1 = datetime(2026, 11, 16, 10, 0, tzinfo=ET)  # Monday
D2 = datetime(2026, 11, 17, 10, 0, tzinfo=ET)
D3 = datetime(2026, 11, 18, 10, 0, tzinfo=ET)


def make_config(**over):
    values = {"universe": {"tickers": ["NVDA"], "capital": 10000},
              "measurement": {"min_decisions": 100, "min_trading_days": 60, "control_spy_arm": True}}
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


def add_quote(store, ticker, price, dt):
    store.append("quote", {"source": "moomoo_quote", "tickers": [ticker], "event_type": "quote",
                           "is_official": True, "title": f"{ticker} quote", "price": price,
                           "volume": 1e6, "quote_type": "synthetic", "normalized": ""},
                 producer="test", effective_at=dt, recorded_at=dt, subject=ticker)


@pytest.fixture
def store():
    s = EvidenceStore()
    yield s
    s.close()


def test_virtualbook_places_no_orders_and_tracks_prices(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "NVDA", 100.0, D1)
    add_quote(store, "NVDA", 110.0, D2)
    add_quote(store, "NVDA", 90.0, D3)
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(date(2026, 11, 16))
    assert book.value_on(date(2026, 11, 16)) == pytest.approx(10000)
    assert book.value_on(date(2026, 11, 17)) == pytest.approx(11000)
    assert book.value_on(date(2026, 11, 18)) == pytest.approx(9000)
    assert store.query(type="order", limit=100) == []  # control arm never trades
    assert store.query(type="order_intent", limit=100) == []


def test_virtualbook_whole_shares_and_cash(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "NVDA", 30.0, D1)  # 10000/30 = 333.33 → 333 shares, cash left
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(date(2026, 11, 16))
    assert book._shares["NVDA"] == 333
    assert book._cash == pytest.approx(10000 - 333 * 30)


def test_identical_day_control_comparison_zero(store):
    config = make_config()
    cal = MarketCalendar()
    for dt, p in ((D1, 100.0), (D2, 110.0), (D3, 105.0)):
        add_quote(store, "NVDA", p, dt)
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(date(2026, 11, 16))
    ctrl = book.daily_values(date(2026, 11, 16), date(2026, 11, 18))
    # live book identical to control ⇒ difference is exactly zero
    result = strategy_minus_control(returns_by_day(ctrl), returns_by_day(ctrl))
    assert result["mean"] == pytest.approx(0.0)
    assert result["width"] == pytest.approx(0.0)


def test_spy_arm(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "SPY", 400.0, D1)
    add_quote(store, "SPY", 420.0, D2)
    spy = VirtualBook(store, config, cal, tickers=["SPY"], capital=10000)
    spy.initialize(date(2026, 11, 16))
    assert spy.value_on(date(2026, 11, 17)) == pytest.approx(10000 * 420 / 400)


def _filled_decision(store, did, ticker, side, qty, fill_price, fill_time):
    coid = f"test-{did}"
    oid = store.append("order", {"client_order_id": coid, "decision_id": did, "ticker": ticker,
                                 "side": side, "quantity": qty, "order_type": "market",
                                 "initial_state": "accepted"},
                       producer="execution", subject=coid, recorded_at=fill_time)
    store.append("order_transition", {"from_state": "accepted", "to_state": "filled",
                                      "actor": "execution", "reason": "fill",
                                      "filled_qty": qty, "avg_fill_price": fill_price},
                 producer="execution", subject=oid, recorded_at=fill_time)
    return oid


def test_attribution_buy_and_sell(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "NVDA", 110.0, D2)
    add_quote(store, "NVDA", 110.0, D3)
    buy = create_decision(store, producer="orchestrator", trigger={"kind": "interpretation", "lane": "fast"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA", recorded_at=D1)
    _filled_decision(store, buy, "NVDA", "buy", 10, 100.0, D1)
    row = attribute_decision(store, cal, buy, end=D3)
    assert row["attribution"] == pytest.approx(100.0)  # +10 × (110−100)
    assert row["lane"] == "fast"
    sell = create_decision(store, producer="risk_engine", trigger={"kind": "risk", "lane": "slow"},
                           config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA", recorded_at=D1)
    _filled_decision(store, sell, "NVDA", "sell", 10, 100.0, D1)
    row2 = attribute_decision(store, cal, sell, end=D3)
    assert row2["attribution"] == pytest.approx(-100.0)  # sold before the rise


def test_aggregate_attribution(store):
    rows = [{"decision_id": "a", "ticker": "NVDA", "side": "buy", "attribution": 100.0,
             "lane": "fast", "role": "orchestrator", "kind": "interpretation"},
            {"decision_id": "b", "ticker": "AMD", "side": "sell", "attribution": -50.0,
             "lane": "slow", "role": "orchestrator", "kind": "interpretation"}]
    agg = aggregate_attribution(rows)
    assert agg["total"] == pytest.approx(50.0)
    assert agg["by_lane"]["fast"] == 100.0
    assert agg["leaders"][0]["decision_id"] == "a"
    assert agg["laggards"][0]["decision_id"] == "b"


def test_exposure_accounting(store):
    cal = MarketCalendar()
    for dt, gross, qty in ((D1, 0.0, 0.0), (D2, 0.5, 10.0), (D3, 0.8, 20.0)):
        store.append("feature_snapshot", {"ticker": "NVDA",
                                          "features": {"gross_exposure": gross, "position_qty": qty,
                                                       "equity": 10000}},
                     producer="feature_engine", effective_at=dt, recorded_at=dt, subject="NVDA")
    exp = exposure_accounting(store, cal)
    assert exp["days"] == 3
    assert exp["time_in_cash"] == pytest.approx(1 / 3)
    assert exp["avg_position_count"] == pytest.approx(2 / 3)
    assert exp["avg_gross_exposure"] == pytest.approx((0.0 + 0.5 + 0.8) / 3)


def test_conclusion_gating():
    config = make_config()
    assert not conclusion_allowed(99, 60, config)
    assert not conclusion_allowed(100, 59, config)
    assert conclusion_allowed(100, 60, config)


def test_strategy_minus_control_ci():
    days = [date(2026, 11, 2) + timedelta(days=i) for i in range(5)]
    strat = dict(zip(days, [0.01, 0.02, -0.01, 0.015, 0.005]))
    ctrl = dict(zip(days, [0.005, 0.01, -0.005, 0.01, 0.0]))
    result = strategy_minus_control(strat, ctrl)
    assert result["n"] == 5
    assert result["ci_low"] <= result["mean"] <= result["ci_high"]
    assert result["width"] == pytest.approx(result["ci_high"] - result["ci_low"])
    assert "upper bound" in result["statement"]


def test_analysis_plan_written_before_results(tmp_path):
    config = make_config()
    path = write_analysis_plan(tmp_path / "plan.md", config)
    text = path.read_text()
    assert "Pre-registered" in text and "Primary metric" in text
    assert "min_decisions" in text and "UPPER BOUND" in text


def test_digest_generation(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "NVDA", 100.0, D1)
    add_quote(store, "NVDA", 110.0, D2)
    iid = store.append("interpretation", {"ticker": "NVDA", "source_item_id": "s", "token_usage": 500,
                                          "relevant": True, "sentiment": "bullish", "category": "earnings",
                                          "thesis_impact": "supports", "importance": 0.8,
                                          "supporting_evidence": [], "uncertainty": 0.2, "abstain": False,
                                          "reasoning_summary": "x"},
                       producer="test", subject="s", recorded_at=D1)
    did = create_decision(store, producer="orchestrator", trigger={"kind": "interpretation", "lane": "fast"},
                          config_snapshot=config.as_dict(), evidence_ids=[iid], ticker="NVDA", recorded_at=D1)
    _filled_decision(store, did, "NVDA", "buy", 10, 100.0, D1)
    store.append("feature_snapshot", {"ticker": "NVDA", "features": {"gross_exposure": 0.5,
                                                                     "position_qty": 10, "equity": 10000}},
                 producer="feature_engine", effective_at=D2, recorded_at=D2, subject="NVDA")
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(date(2026, 11, 16))
    digest = generate_digest(store, config, cal, control=book, start=date(2026, 11, 16),
                             end=date(2026, 11, 18), now=lambda: D3)
    assert digest["n_decisions"] == 1
    assert digest["decisions_by_lane"]["fast"] == 1
    assert digest["token_cost_per_decision_avg"] == pytest.approx(500)
    assert digest["attribution"]["total"] == pytest.approx(100.0)
    assert digest["vs_control"] is not None
    assert not digest["conclusion_allowed"]  # only 1 decision
    assert not digest["sample_size_met"] and not digest["thesis_supported"]
    text = render_digest(digest)
    assert "Weekly digest" in text and "vs control" in text and "upper bound" in text


def _add_snapshot(store, dt, equity, qty=0.0, gross=0.0, ticker="NVDA"):
    store.append("feature_snapshot",
                 {"ticker": ticker, "features": {"gross_exposure": gross,
                                                 "position_qty": qty, "equity": equity}},
                 producer="feature_engine", effective_at=dt, recorded_at=dt, subject=ticker)


def test_control_comparison_aligns_by_trading_date(store):
    config = make_config()
    cal = MarketCalendar()
    for dt, p in ((D1, 100.0), (D2, 100.0), (D3, 110.0)):
        add_quote(store, "NVDA", p, dt)
    for dt, eq in ((D1, 10000.0), (D3, 11000.0)):  # live snapshot missing on D2
        _add_snapshot(store, dt, eq, qty=100.0, gross=1.0)
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(date(2026, 11, 16))
    dg = generate_digest(store, config, cal, control=book, start=date(2026, 11, 16),
                         end=date(2026, 11, 18), now=lambda: D3)
    assert dg["vs_control"]["n"] == 1  # only 11-18 is a common trading day
    assert dg["vs_control"]["mean"] == pytest.approx(0.0)


def test_live_series_uses_latest_feature_snapshot(store):
    cal = MarketCalendar()
    store.append("feature_snapshot", {"equity": 12000.0}, producer="risk_engine",
                 subject="equity_peak", effective_at=D1.replace(hour=9, minute=31),
                 recorded_at=D1.replace(hour=9, minute=31))
    store.append("feature_snapshot", {"equity": 11800.0, "window_start": "x"},
                 producer="proposal_validator", subject="equity_baseline:2026-11-16",
                 effective_at=D1.replace(hour=9, minute=32),
                 recorded_at=D1.replace(hour=9, minute=32))
    _add_snapshot(store, D1, 10000.0, qty=100.0, gross=1.0)
    _add_snapshot(store, D1.replace(hour=15, minute=59), 9000.0, qty=100.0, gross=0.9)
    series = _live_daily_values(store, cal, date(2026, 11, 16), date(2026, 11, 16))
    assert series == [(date(2026, 11, 16), 9000.0)]


def test_virtual_book_history_beyond_row_cap(store):
    config = make_config()
    cal = MarketCalendar()
    start = date(2026, 11, 16)
    second = cal.next_trading_day(start)
    add_quote(store, "NVDA", 100.0, datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    base = datetime(second.year, second.month, second.day, 9, 30, tzinfo=ET)
    for i in range(10001):
        add_quote(store, "NVDA", 100.0, base + timedelta(seconds=i))
    assert len(store.query(type="quote", subject="NVDA", limit=10**9)) > 10000
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(start)
    assert book._close_on("NVDA", start) is not None  # older than the newest 10k
    assert book.value_on(start) == pytest.approx(10000)


def test_avg_position_count_counts_open_positions(store):
    cal = MarketCalendar()
    for minute in (0, 5, 10):  # three cycles, one held name
        _add_snapshot(store, D1.replace(minute=minute), 10000.0, qty=10.0, gross=0.5)
    exp = exposure_accounting(store, cal)
    assert exp["avg_position_count"] == pytest.approx(1.0)


def test_digest_scoped_to_window(store):
    config = make_config()
    cal = MarketCalendar()
    early = datetime(2026, 11, 2, 11, 0, tzinfo=ET)
    late = datetime(2026, 11, 13, 11, 0, tzinfo=ET)
    for when in (early, late):
        create_decision(store, producer="orchestrator", trigger={"kind": "news", "lane": "fast"},
                        config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA",
                        recorded_at=when)
    dg = generate_digest(store, config, cal, start=date(2026, 11, 2), end=date(2026, 11, 3),
                         now=lambda: late)
    assert dg["n_decisions"] == 1
    assert dg["decisions_by_lane"] == {"fast": 1}
    assert dg["trading_days"] == 1


def test_digest_probability_trades_scoped_to_window(store):
    config = make_config()
    cal = MarketCalendar()
    week = date(2026, 11, 16)
    sep = datetime(2026, 9, 1, 11, 0, tzinfo=ET)
    store.append("trade", Trade(trade_id="t-closed", ticker="NVDA", side="buy", state="closed",
                                entry_quantity=10.0, filled_quantity=10.0,
                                realized_r=1.5).to_payload(),
                 producer="bracket_manager", subject="t-closed",
                 recorded_at=datetime(2026, 10, 5, 14, 0, tzinfo=ET))
    store.append("trade", Trade(trade_id="t-open", ticker="AMD", side="buy", state="open",
                                entry_quantity=5.0, filled_quantity=5.0).to_payload(),
                 producer="bracket_manager", subject="t-open", recorded_at=sep)
    dg = generate_digest(store, config, cal, start=week, end=week,
                         now=lambda: datetime(2026, 11, 20, 18, 0, tzinfo=ET))
    assert dg["probability"]["trades_by_state"] == {}
    assert dg["probability"]["trade_mean_realized_r"] is None
    # a state change inside the window belongs to the week although the trade opened earlier
    opened = store.append("trade", Trade(trade_id="t-closed-now", ticker="NVDA", side="buy",
                                         state="open", entry_quantity=10.0,
                                         filled_quantity=10.0).to_payload(),
                          producer="bracket_manager", subject="t-closed-now", recorded_at=sep)
    store.append("trade", Trade(trade_id="t-closed-now", ticker="NVDA", side="buy",
                                state="closed", entry_quantity=10.0, filled_quantity=10.0,
                                realized_r=2.0).to_payload(),
                 producer="bracket_manager", subject="t-closed-now", supersedes=opened,
                 recorded_at=datetime(2026, 11, 16, 15, 0, tzinfo=ET))
    dg = generate_digest(store, config, cal, start=week, end=week,
                         now=lambda: datetime(2026, 11, 20, 18, 0, tzinfo=ET))
    assert dg["probability"]["trades_by_state"] == {"closed": 1}
    assert dg["probability"]["trade_mean_realized_r"] == pytest.approx(2.0)


def test_token_cost_not_double_counted(store):
    config = make_config()
    cal = MarketCalendar()
    iid = store.append("interpretation", {"ticker": "NVDA", "token_usage": 1000},
                       producer="interpreter", subject="NVDA", recorded_at=D1)
    for _ in range(2):
        create_decision(store, producer="orchestrator", trigger={"kind": "news", "lane": "fast"},
                        config_snapshot=config.as_dict(), evidence_ids=[iid], ticker="NVDA",
                        recorded_at=D1)
    dg = generate_digest(store, config, cal, now=lambda: D1)
    assert dg["token_cost_per_decision_avg"] * dg["n_decisions"] <= 1000.0


def test_token_cost_prefers_recorded_decision_usage(store):
    config = make_config()
    cal = MarketCalendar()
    for usage in (300, 700):
        store.append("decision", {"trigger": {"kind": "news", "lane": "fast"},
                                  "ticker": "NVDA", "config_snapshot": config.as_dict(),
                                  "evidence_ids": [], "initial_state": "proposed",
                                  "token_usage": usage},
                     producer="orchestrator", subject=f"d{usage}", recorded_at=D1, id=f"d{usage}")
    dg = generate_digest(store, config, cal, now=lambda: D1)
    assert dg["token_cost_per_decision_avg"] == pytest.approx(500)


def test_token_cost_reads_linked_agent_usage_record(store):
    # the orchestrator persists cycle usage as a linked extraction/agent_usage
    # record (decision records are immutable); the digest must read it (M6/A11)
    config = make_config()
    cal = MarketCalendar()
    did = create_decision(store, producer="orchestrator", trigger={"kind": "news", "lane": "fast"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA",
                          recorded_at=D1)
    store.append("extraction", {"kind": "agent_usage", "token_usage": 380,
                                "per_role": {"research_decision": 200, "critic": 80}},
                 producer="orchestrator", subject=did, recorded_at=D1,
                 links=[{"rel": "decision", "id": did}])
    dg = generate_digest(store, config, cal, now=lambda: D1)
    assert dg["token_cost_per_decision_avg"] == pytest.approx(380)


def test_exposure_holding_period_and_turnover(store):
    cal = MarketCalendar()
    _add_snapshot(store, D1, 10000.0, qty=10.0, gross=0.1)
    buy = create_decision(store, producer="orchestrator", trigger={"kind": "news", "lane": "fast"},
                          config_snapshot=make_config().as_dict(), evidence_ids=[],
                          ticker="NVDA", recorded_at=D1)
    _filled_decision(store, buy, "NVDA", "buy", 10, 100.0, D1)
    _filled_decision(store, "sell-1", "NVDA", "sell", 10, 101.0, D2)
    exp = exposure_accounting(store, cal)
    assert exp["avg_holding_period"] == pytest.approx(1.0)
    assert exp["turnover"] == pytest.approx((10 * 100.0 + 10 * 101.0) / 10000)


def test_digest_shows_cited_evidence(store):
    config = make_config()
    cal = MarketCalendar()
    add_quote(store, "NVDA", 100.0, D1)
    add_quote(store, "NVDA", 110.0, D2)
    did = create_decision(store, producer="orchestrator", trigger={"kind": "news", "lane": "fast"},
                          config_snapshot=config.as_dict(), evidence_ids=["ev-cited-42"],
                          ticker="NVDA", recorded_at=D1)
    _filled_decision(store, did, "NVDA", "buy", 10, 100.0, D1)
    dg = generate_digest(store, config, cal, now=lambda: D2)
    assert dg["best_3"][0]["evidence_ids"] == ["ev-cited-42"]
    assert "ev-cited-42" in render_digest(dg)


def test_control_arm_applies_configured_fee(store):
    config = make_config(**{"measurement.fee_model": "broker",
                            "measurement.fee_per_trade": 5.0})
    cal = MarketCalendar()
    add_quote(store, "NVDA", 100.0, D1)
    book = VirtualBook(store, config, cal)
    book.initialize(date(2026, 11, 16))
    assert book._shares == {"NVDA": 100}
    assert book._cash == pytest.approx(10000 - 100 * 100 - 5.0)


def test_thesis_supported_requires_positive_ci(store):
    config = make_config()
    cal = MarketCalendar()
    day, days = date(2026, 1, 5), []
    while len(days) < 60:
        if cal.is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    for i, d in enumerate(days):
        when = datetime(d.year, d.month, d.day, 10, 0, tzinfo=ET)
        add_quote(store, "NVDA", 100.0 * (1.01 ** i), when)
        _add_snapshot(store, when, 10000.0)  # live book stays in cash
        for _ in range(2):
            create_decision(store, producer="orchestrator",
                            trigger={"kind": "news", "lane": "fast"},
                            config_snapshot=config.as_dict(), evidence_ids=[],
                            ticker="NVDA", recorded_at=when)
    book = VirtualBook(store, config, cal, tickers=["NVDA"], capital=10000)
    book.initialize(days[0])
    last = days[-1]
    dg = generate_digest(store, config, cal, control=book, start=days[0], end=last,
                         now=lambda: datetime(last.year, last.month, last.day, 17, 0, tzinfo=ET))
    assert dg["sample_size_met"] and dg["conclusion_allowed"]
    assert dg["vs_control"]["ci_high"] < 0  # the strategy underperforms control
    assert not dg["thesis_supported"]
    assert "thesis_supported=False" in render_digest(dg)