"""S13 tests: provenance dedupe, decay, trend validation, tiers, caps,
deterministic exits never trapped behind a failed agent (§9.2–9.5)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.interpret import AgentError, BudgetLedger, QcaClient
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.risk import RiskEngine, aggregate_risk, provenance_scores
from moomoo_bot.store.decision_log import append_transition, create_decision
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config(**over):
    values = {
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03, "max_drawdown_pct": 0.10,
                 "half_life_hours": {"news": 6, "structural": 24},
                 "risk_retention_half_lives": 4, "risk_single_cap": 0.6,
                 "tier_observe": 0.35, "tier_reduce": 0.60, "tier_close": 0.80,
                 "hysteresis_deescalate_below": 0.30, "risk_persist_minutes": 30,
                 "risk_persist_minutes_close": 60, "risk_escalation_windows": 3,
                 "risk_escalation_delta": 0.2, "risk_reduce_fraction": 0.5,
                 "risk_action_cooldown_minutes": 30, "max_auto_actions_per_day": 6,
                 "max_auto_closes_per_day": 3, "hard_event_severity": 0.9,
                 "portfolio_monitor": {"drawdown_bands": [0.02, 0.05, 0.10],
                                       "day_pnl_bands": [0.015, 0.03], "rearm_margin": 0.005}},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "agent_timeout_seconds": 180},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder", "partial_fill_grace_seconds": 60},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


class FailingPM:
    def dispatch(self, role, task, context, timeout):
        raise AgentError("PM unavailable")


class RecordingPM:
    def __init__(self):
        self.calls = []

    def dispatch(self, role, task, context, timeout=None):
        self.calls.append((role, task, context))


def buy(engine, store, config, clock, ticker, qty):
    did = create_decision(store, producer="test", trigger={"kind": "test"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker=ticker)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="test", reason="buy", recorded_at=clock())
    engine.queue_decision(did, priority="entry", side="buy", quantity=qty)
    engine.drain()
    return did


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    # These tests exercise news-severity risk mechanics on deliberately
    # concentrated books (often 100% one name). The competition's 40%
    # single-stock ceiling is relaxed here so it does not auto-reduce the
    # position under test; tests/test_competition.py covers the ceiling itself.
    config = make_config(**{"competition.max_single_stock_pct": 1.0})
    fake = FakeBroker(cash=100000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=config.get("universe.tickers"),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    alerts = []
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    risk = RiskEngine(store, config, portfolio, MarketCalendar(), engine,
                      now=clock, alert=alerts.append)
    yield store, clock, config, fake, portfolio, engine, risk, alerts
    store.close()


def test_same_provenance_reread_never_accumulates(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    for _ in range(5):
        risk.observe("NVDA", "news_severity", "cluster:abc", 0.8, ["e1"])
    scores = provenance_scores(store, "NVDA", clock(), config)
    assert len(scores) == 1  # one provenance, not five
    R, _ = aggregate_risk(store, "NVDA", clock(), config)
    assert R == pytest.approx(0.6, abs=1e-6)  # capped single source, not 5×0.8


def test_decay_and_age_out(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk.observe("NVDA", "news_severity", "cluster:x", 1.0, [])
    R0, _ = aggregate_risk(store, "NVDA", clock(), config)
    clock.advance(6 * 3600)  # one news half-life
    R1, _ = aggregate_risk(store, "NVDA", clock(), config)
    assert R1 == pytest.approx(R0 * 0.5, abs=1e-6)
    clock.advance(4 * 6 * 3600)  # past retention (4 half-lives total)
    scores = provenance_scores(store, "NVDA", clock(), config)
    assert scores == {}  # aged out entirely


def test_structural_decays_slower(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk.observe("NVDA", "concentration", "factor:semis", 1.0, [])
    clock.advance(6 * 3600)
    R, _ = aggregate_risk(store, "NVDA", clock(), config)
    # 24h half-life: 6h is only a quarter life ⇒ 0.6 * 0.5^0.25
    assert R == pytest.approx(0.6 * 0.5 ** 0.25, abs=1e-6)


def test_resolution_closes_provenance(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk.observe("NVDA", "news_severity", "cluster:r", 1.0, [])
    prov = "NVDA:news_severity:cluster:r"
    risk.resolve("NVDA", prov, "condition cleared")
    R, scores = aggregate_risk(store, "NVDA", clock(), config)
    assert R == 0.0 and scores == {}


def test_saturating_aggregate_never_exceeds_one(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    for i in range(10):
        risk.observe("NVDA", "news_severity", f"cluster:{i}", 1.0, [])
    R, _ = aggregate_risk(store, "NVDA", clock(), config)
    assert 0.0 < R <= 1.0
    assert R == pytest.approx(1 - 0.4 ** 10, abs=1e-6)


def test_spike_only_alerts_no_action(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk.observe("NVDA", "news_severity", "cluster:spike", 0.8, [])  # <0.9: not a hard event
    risk.evaluate()  # R=0.6 crosses reduce, starts sustain timer
    clock.advance(600)  # 10 min: decays below 0.6 before 30-min persist
    portfolio.refresh()
    risk.evaluate()
    assert fake.submit_count == 1  # only the initial buy; no risk sell
    assert any("spiked then eased" in a for a in alerts)


def test_sustained_reduce_sells_half(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    # sustained condition re-observed each tick keeps last_seen fresh (R=0.6)
    for _ in range(7):
        risk.observe("NVDA", "news_severity", "cluster:s", 0.8, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(300)  # 5 min steps; 30 min total
    risk.observe("NVDA", "news_severity", "cluster:s", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert sells, "sustained reduce must author a sell"
    assert sells[0].payload["quantity"] == 50.0  # 50% of 100
    assert any("Risk engine: cutting NVDA" in a for a in alerts)


def test_sustained_close_exits_full(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    for _ in range(13):  # two sources ⇒ R≈0.84; reduce at 30 min then close at 60 min
        risk.observe("NVDA", "news_severity", "cluster:a", 0.8, [])
        risk.observe("NVDA", "news_severity", "cluster:b", 0.8, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(300)
    risk.observe("NVDA", "news_severity", "cluster:a", 0.8, [])
    risk.observe("NVDA", "news_severity", "cluster:b", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    assert any("Risk engine: closing NVDA" in a for a in alerts)
    held = next((p.quantity for p in portfolio.refresh().positions if p.ticker == "NVDA"), 0.0)
    assert held == 0.0  # position fully exited


def test_hard_event_bypasses_caps(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._last_action["NVDA"] = clock()  # cooldown would normally suppress
    # two hard sources ⇒ R = 0.84 ≥ close; §9.4 confirms hard events for close only
    risk.observe("NVDA", "news_severity", "cluster:fraud", 0.95, [])
    risk.observe("NVDA", "news_severity", "cluster:halt", 0.95, [])
    portfolio.refresh()
    risk.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert sells and sells[0].payload["quantity"] == 100.0, "hard event must bypass cooldown caps"
    assert any("hard-event" in a and "overrode the usual limits" in a for a in alerts)


def test_cooldown_suppresses_non_hard(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    # already-sustained reduce condition, but a recent action puts us in cooldown
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1800)
    risk._last_action["NVDA"] = clock()
    risk.observe("NVDA", "news_severity", "cluster:c", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert not sells  # within 30-min cooldown of last_action
    assert any("too many risk actions" in a for a in alerts)


def test_stale_data_defers_reduce(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1800)
    clock.advance(120)  # snapshot now stale (no refresh)
    risk.observe("NVDA", "news_severity", "cluster:stale", 0.8, [])  # fresh score, stale snapshot
    risk.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert not sells
    assert any("prices are stale" in a for a in alerts)


def test_exit_never_trapped_behind_failed_agent(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    ledger = BudgetLedger(config, now=clock)
    client = QcaClient(FailingPM(), ledger)
    risk._client = client
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    for _ in range(13):
        risk.observe("NVDA", "news_severity", "cluster:a", 0.8, [])
        risk.observe("NVDA", "news_severity", "cluster:b", 0.8, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(300)
    risk.observe("NVDA", "news_severity", "cluster:a", 0.8, [])
    risk.observe("NVDA", "news_severity", "cluster:b", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    held = next((p.quantity for p in portfolio.refresh().positions if p.ticker == "NVDA"), 0.0)
    assert held == 0.0  # deterministic exit fires despite the failed PM agent


def test_portfolio_band_dispatches_pm_and_rearms(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env

    class PM:
        def __init__(self):
            self.calls = []

        def dispatch(self, role, task, context, timeout):
            self.calls.append(context)
            return {"ticker": "portfolio", "investigate": False, "risk_level": 0.0,
                    "reason": "noise", "trigger_type": "drawdown", "evidence_ids": [],
                    "abstain": False, "abstain_reason": None}, 100

    pm = PM()
    risk._client = QcaClient(pm, BudgetLedger(config, now=clock))
    buy(engine, store, config, clock, "NVDA", 1000)  # whole portfolio in NVDA @100
    portfolio.refresh()
    risk._peak_equity(portfolio.snapshot().account.equity)
    fake.set_price("NVDA", 90.0)  # 10% portfolio drawdown
    portfolio.refresh()
    fired = risk.monitor_portfolio(clock())
    assert fired and any(f["kind"] == "drawdown" for f in fired)
    assert pm.calls, "PM must receive the threshold snapshot"
    # same band does not re-fire without re-arm
    again = risk.monitor_portfolio(clock())
    assert not any(f["kind"] == "drawdown" and f["band"] == 0.10 for f in again)


def test_hard_event_bypass_is_single_shot(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    # hard source (0.6 score) + small second source ⇒ R≈0.68, reduce with trend
    for _ in range(5):
        risk.observe("NVDA", "news_severity", "cluster:fraud", 0.95, [])
        risk.observe("NVDA", "news_severity", "cluster:minor", 0.2, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(60)
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert len(sells) == 1, f"hard event bypassed caps {len(sells)} times"
    held = next((p.quantity for p in portfolio.refresh().positions if p.ticker == "NVDA"), 0.0)
    assert held == 50.0
    assert sum("hard-event" in a for a in alerts) == 1


def test_hard_event_alone_does_not_confirm_reduce(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk.observe("NVDA", "news_severity", "cluster:fraud", 0.95, [])  # R = 0.6 (capped)
    portfolio.refresh()
    result = next(r for r in risk.evaluate() if r["ticker"] == "NVDA")
    assert result["trend"] == "confirmed_hard_event"
    assert result["action"] == "observe"  # reduce needs sustained or escalating (§9.4)
    assert not [o for o in store.query(type="order", limit=10000) if o.payload["side"] == "sell"]


def test_sustained_confirmation_recorded_as_trend(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    for _ in range(8):
        risk.observe("NVDA", "news_severity", "cluster:s", 0.8, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(300)
    risk_decisions = [d for d in store.query(type="decision", limit=100)
                      if d.producer == "risk_engine"]
    assert risk_decisions
    reasons = [d.payload["trigger"]["reason"] for d in risk_decisions]
    assert any("trend=sustained" in r for r in reasons), reasons


def test_observe_alert_is_edge_triggered(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk.observe("NVDA", "news_severity", "cluster:o", 0.45, [])
    for _ in range(5):
        portfolio.refresh()
        risk.evaluate()
        clock.advance(60)
        risk.observe("NVDA", "news_severity", "cluster:o", 0.45, [])
    assert sum("Risk rising on NVDA" in a for a in alerts) == 1


def test_spike_recorded_once_per_crossing(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk.observe("NVDA", "news_severity", "cluster:p", 1.0, [])  # R = 0.6 (reduce tier)
    portfolio.refresh()
    risk.evaluate()
    risk.resolve("NVDA", "NVDA:news_severity:cluster:p", "story retracted")
    risk.observe("NVDA", "news_severity", "cluster:q", 0.45, [])
    for _ in range(5):
        portfolio.refresh()
        risk.evaluate()
        clock.advance(60)
    spike_alerts = [a for a in alerts if "spiked then eased" in a]
    spike_recs = [r for r in store.query(type="risk_observation", subject="NVDA", limit=1000)
                  if r.payload.get("trend_state") == "spike_unconfirmed"]
    assert len(spike_alerts) == 1
    assert len(spike_recs) == 1


def test_caps_and_cooldown_survive_restart(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 1000)
    portfolio.refresh()
    for _ in range(20):
        risk.observe("NVDA", "news_severity", "cluster:s", 0.8, [])
        portfolio.refresh()
        risk.evaluate()
        clock.advance(31 * 60)
    before = len([o for o in store.query(type="order", limit=10000)
                  if o.payload["side"] == "sell"])
    assert before == 6  # daily reduce cap reached

    restarted = RiskEngine(store, config, portfolio, MarketCalendar(), engine,
                           now=clock, alert=alerts.append)
    assert restarted._reduces_today == 6
    assert "NVDA" in restarted._last_action
    restarted._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    restarted.observe("NVDA", "news_severity", "cluster:s", 0.8, [])
    portfolio.refresh()
    restarted.evaluate()
    after = len([o for o in store.query(type="order", limit=10000)
                 if o.payload["side"] == "sell"])
    assert after == before, "restart reset the daily caps"


def test_observe_alert_respects_hysteresis(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    for _ in range(32):
        risk.observe("NVDA", "news_severity", "cluster:reg", 0.62, [])
        risk.evaluate()
        clock.advance(60)
        portfolio.refresh()
    alerts.clear()
    clock.advance(2 * 3600)
    risk.evaluate()
    assert risk._tier.get("NVDA") == 2  # R ≈ 0.48 ≥ 0.30: tier stays reduce
    assert not any("Risk rising on" in a for a in alerts)


def test_auto_action_notifies_portfolio_manager(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env

    class PM:
        def __init__(self):
            self.calls = []

        def dispatch(self, role, task, context, timeout=None):
            self.calls.append((role, task, context))

    class Trig:
        def __init__(self):
            self.cycles = []

        def request_cycle(self, ticker, info):
            self.cycles.append((ticker, info))

    pm, trig = PM(), Trig()
    risk._client, risk._triggers = pm, trig
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    risk.observe("NVDA", "news_severity", "cluster:c", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    assert any(role == "portfolio_manager" and task == "risk_action" for role, task, _ in pm.calls)
    assert any(info.get("kind") == "risk_advisory" for _, info in trig.cycles)


def test_observe_informs_orchestrator(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env

    class Trig:
        def __init__(self):
            self.cycles = []

        def request_cycle(self, ticker, info):
            self.cycles.append((ticker, info))

    trig = Trig()
    risk._triggers = trig
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk.observe("NVDA", "news_severity", "cluster:minor", 0.40, [])
    risk.evaluate()
    assert any(info.get("kind") == "risk_observe" for _, info in trig.cycles)


def test_failed_pm_transport_keeps_band_armed(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env

    class BrokenPM:
        def __init__(self):
            self.calls = 0

        def dispatch(self, role, task, context, timeout):
            self.calls += 1
            raise ConnectionError("qca transport reset")

    buy(engine, store, config, clock, "NVDA", 1000)
    portfolio.refresh()
    risk._peak_equity(portfolio.snapshot().account.equity)
    pm = BrokenPM()
    risk._client = pm
    fake.set_price("NVDA", 90.0)  # 10% drawdown
    portfolio.refresh()

    fired = risk.monitor_portfolio(clock())  # no exception escapes
    assert fired == []
    assert not risk._dd_fired and not risk._pnl_fired
    first_pass = pm.calls
    assert first_pass >= 3
    risk.monitor_portfolio(clock())
    assert pm.calls == 2 * first_pass  # bands re-attempted next pass


@pytest.mark.parametrize("ticker,investigate,abstain,success,cycle_count", [
    ("NVDA", True, False, True, 1),
    ("AMD", True, False, True, 1),
    ("MADE_UP", True, False, False, 0),
    ("portfolio", True, False, False, 0),
    (None, True, False, False, 0),
    ("portfolio", False, False, True, 0),
    ("NVDA", "false", False, False, 0),
    ("NVDA", True, True, True, 0),
])
def test_pm_only_starts_cycles_for_valid_allowed_tickers(env, ticker, investigate, abstain,
                                                        success, cycle_count):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    contexts, cycles = [], []

    def dispatch(role, task, context, timeout):
        contexts.append(context)
        return {"ticker": ticker, "investigate": investigate, "risk_level": 0.6,
                "reason": "threshold", "trigger_type": "drawdown", "evidence_ids": [],
                "abstain": abstain, "abstain_reason": "missing data" if abstain else None}

    risk._client = SimpleNamespace(dispatch=dispatch)
    risk._triggers = SimpleNamespace(request_cycle=lambda t, event: cycles.append((t, event)))
    result = risk._dispatch_pm(portfolio.snapshot(), 0.6, {"kind": "drawdown", "band": 0.05, "value": 0.06}, clock())
    assert result is success
    assert contexts[0]["candidate_tickers"] == config.get("universe.tickers")
    thresholds = contexts[0]["risk_thresholds"]
    assert thresholds["drawdown_bands"] == risk._dd_bands
    assert thresholds["day_pnl_bands"] == risk._pnl_bands
    assert thresholds["material_drawdown_band"] == risk._dd_bands[len(risk._dd_bands) // 2]
    assert thresholds["material_day_pnl_band"] == risk._pnl_bands[len(risk._pnl_bands) // 2]
    assert thresholds["single_name_cap_pct"] == config.get(
        "leaderboard.caps.single_name_pct", 0.08)
    assert len(cycles) == cycle_count
    assert all(t in contexts[0]["candidate_tickers"] for t, _ in cycles)


@pytest.mark.parametrize("raw", [None, [], {"investigate": "true"}])
def test_malformed_pm_response_keeps_monitoring_alive(env, raw):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk._client = SimpleNamespace(dispatch=lambda *args, **kwargs: raw)
    assert not risk._dispatch_pm(portfolio.snapshot(), 0.6, {"kind": "drawdown", "band": 0.05, "value": 0.06}, clock())


def test_pm_empty_universe_never_falls_back_to_portfolio(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk._tickers = []
    cycles = []
    raw = {"ticker": "portfolio", "investigate": True, "risk_level": 0.6,
           "reason": "threshold", "trigger_type": "drawdown", "evidence_ids": [],
           "abstain": False, "abstain_reason": None}
    risk._client = SimpleNamespace(dispatch=lambda *args, **kwargs: raw)
    risk._triggers = SimpleNamespace(request_cycle=lambda *args: cycles.append(args))
    assert not risk._dispatch_pm(portfolio.snapshot(), 0.6, {"kind": "drawdown", "band": 0.05, "value": 0.06}, clock())
    assert cycles == []


def test_pm_candidates_include_held_stocks_outside_universe(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk._tickers = ["AMD"]
    snapshot = SimpleNamespace(account=SimpleNamespace(equity=1000.0, cash=0.0),
                               positions=[SimpleNamespace(ticker="NVDA", quantity=10.0,
                                                          market_val=1000.0)], state_version=1)
    contexts = []

    def dispatch(role, task, context, timeout):
        contexts.append(context)
        return {"ticker": "NVDA", "investigate": True, "risk_level": 0.6,
                "reason": "held stock", "trigger_type": "drawdown", "evidence_ids": [],
                "abstain": False, "abstain_reason": None}

    risk._client = SimpleNamespace(dispatch=dispatch)
    assert risk._dispatch_pm(snapshot, 0.6, {"kind": "drawdown", "band": 0.05, "value": 0.06}, clock())
    assert contexts[0]["candidate_tickers"] == ["NVDA", "AMD"]


# -- QA3 M3/M5: bracket preempt outcomes on the risk path ----------------------------

def test_preempt_reduce_tier_books_an_atomic_close(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    pm = RecordingPM()
    risk._client = pm
    calls = []

    def preempt(ticker, *, reason, priority):
        calls.append((ticker, priority, reason))
        return {"ticker": ticker, "reason": reason,
                "outcomes": [{"trade_id": "t1", "decision_id": "d1", "quantity": 10.0}]}

    risk.exit_preempt = preempt
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    risk.observe("NVDA", "news_severity", "cluster:bracket", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    assert len(calls) == 1 and calls[0][0] == "NVDA" and calls[0][1] == "risk"
    assert calls[0][2].startswith("reduce:")
    # the bracket preempt flattens the whole trade: never booked as a reduce
    assert risk._reduces_today == 0
    assert risk._closes_today == 1
    assert any("auto-close" in a and "reduce" in a for a in alerts)
    actions = [ctx["risk_action"] for _, task, ctx in pm.calls if task == "risk_action"]
    assert actions and actions[0]["quantity"] == 10.0  # actual exited quantity


def test_preempt_bypass_notifies_operator_and_pm(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    pm = RecordingPM()
    risk._client = pm
    risk.exit_preempt = lambda ticker, *, reason, priority: {
        "ticker": ticker, "reason": reason,
        "outcomes": [{"trade_id": "t1", "decision_id": "d-hard", "quantity": 100.0}]}
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._closes_today = risk._max_closes  # caps already exhausted by prior actions
    for origin in ("fraud", "halt", "probe"):
        risk.observe("NVDA", "news_severity", f"cluster:{origin}", 0.95, [])
    portfolio.refresh()
    risk.evaluate()
    assert any("OPERATOR" in a and "bypassed caps" in a for a in alerts)
    actions = [ctx["risk_action"] for _, task, ctx in pm.calls if task == "risk_action"]
    assert actions and actions[0]["action"] == "close"
    assert risk._closes_today == risk._max_closes + 1


def test_refused_preempt_counts_nothing_and_never_falls_back(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    pm = RecordingPM()
    risk._client = pm
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    author_calls = []
    orig = engine.author_exit

    def spy(*args, **kwargs):
        author_calls.append(args)
        return orig(*args, **kwargs)

    engine.author_exit = spy
    risk.exit_preempt = lambda ticker, *, reason, priority: {
        "ticker": ticker, "reason": reason,
        "outcomes": [{"trade_id": "t1", "quantity": 0.0, "refused": "live_exit_legs"}]}
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    risk.observe("NVDA", "news_severity", "cluster:refused", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    assert risk._reduces_today == 0 and risk._closes_today == 0
    assert not [ctx for _, task, ctx in pm.calls if task == "risk_action"]
    assert author_calls == []  # never falls back to an uncapped legacy exit
    assert any("preempt refused" in a and "live_exit_legs" in a for a in alerts)
    assert not [o for o in store.query(type="order", limit=10000)
                if o.payload["side"] == "sell"]


def test_empty_preempt_outcomes_use_the_legacy_exit(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    risk.exit_preempt = lambda ticker, *, reason, priority: {
        "ticker": ticker, "reason": reason, "outcomes": []}  # held, no bracket
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    risk._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    risk.observe("NVDA", "news_severity", "cluster:legacy", 0.8, [])
    portfolio.refresh()
    risk.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert sells and sells[0].payload["quantity"] == 50.0
    assert risk._reduces_today == 1 and risk._closes_today == 0
    assert any("Risk engine: cutting NVDA" in a for a in alerts)


def test_bracket_preempt_close_survives_restart(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    create_decision(store, producer="bracket_manager",
                    trigger={"kind": "risk",
                             "reason": "close: R=0.936 trend=confirmed_hard_event"},
                    config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA",
                    recorded_at=clock())
    # a routine bracket leg from the same day must not inflate the close count
    create_decision(store, producer="bracket_manager",
                    trigger={"kind": "risk", "reason": "target hit",
                             "trade_id": "t1", "leg": "target"},
                    config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA",
                    recorded_at=clock())
    restarted = RiskEngine(store, config, portfolio, MarketCalendar(), engine,
                           now=clock, alert=alerts.append)
    assert restarted._closes_today == 1  # preempt exits count as closes on restart
    assert not restarted._caps_allow("NVDA", "close", clock(), False)  # cooldown holds


# -- QA3-eval F3: routine bracket legs are not risk auto-closes ----------------------

def test_routine_bracket_leg_does_not_book_a_close_on_restart(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    create_decision(store, producer="bracket_manager",
                    trigger={"kind": "risk", "reason": "stop hit",
                             "trade_id": "t1", "leg": "stop"},
                    config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA",
                    recorded_at=clock())
    restarted = RiskEngine(store, config, portfolio, MarketCalendar(), engine,
                           now=clock, alert=alerts.append)
    assert restarted._closes_today == 0  # a normal bracket exit exhausts nothing
    assert "NVDA" not in restarted._last_action
    assert restarted._caps_allow("NVDA", "close", clock(), False)  # no cooldown


# -- QA3-eval F4: the reduce tier must not evade the daily close cap ----------------

def test_reduce_tier_cannot_evade_the_close_cap_in_preempt_mode(env):
    store, clock, config, fake, portfolio, engine, risk, alerts = env
    capped = make_config(**{"risk.max_auto_closes_per_day": 1,
                            "competition.max_single_stock_pct": 1.0})
    buy(engine, store, config, clock, "NVDA", 100)
    portfolio.refresh()
    calls = []
    preempt_mode = RiskEngine(store, capped, portfolio, MarketCalendar(), engine,
                              now=clock, alert=alerts.append)
    preempt_mode.exit_preempt = lambda ticker, *, reason, priority: (
        calls.append(ticker) or
        {"ticker": ticker, "reason": reason,
         "outcomes": [{"trade_id": "t1", "decision_id": "d1", "quantity": 100.0}]})
    preempt_mode._closes_today = 1  # the daily close budget is already spent
    preempt_mode._above_since[("NVDA", "reduce")] = clock() - timedelta(seconds=1801)
    preempt_mode.observe("NVDA", "news_severity", "cluster:caps", 0.8, [])
    portfolio.refresh()
    preempt_mode.evaluate()
    assert calls == []  # the reduce tier checks the close budget before preempting
    assert any("Risk reduce on NVDA skipped" in a for a in alerts)

    # the same reduce condition in legacy mode has its own budget: still allowed
    buy(engine, store, config, clock, "AMD", 100)
    portfolio.refresh()
    legacy = RiskEngine(store, capped, portfolio, MarketCalendar(), engine,
                        now=clock, alert=alerts.append)
    assert legacy.exit_preempt is None
    legacy._closes_today = 1
    legacy._above_since[("AMD", "reduce")] = clock() - timedelta(seconds=1801)
    legacy.observe("AMD", "news_severity", "cluster:caps_legacy", 0.8, [])
    portfolio.refresh()
    legacy.evaluate()
    sells = [o for o in store.query(type="order", limit=10000)
             if o.payload["side"] == "sell"]
    assert sells and sells[0].payload["quantity"] == 50.0
    assert legacy._reduces_today == 1 and legacy._closes_today == 1
