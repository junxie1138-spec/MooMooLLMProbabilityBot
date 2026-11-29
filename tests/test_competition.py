"""Competition guardrails — Moomoo x Qoder AI Paper Trading Agent Challenge.

Covers the challenge's hard ceilings (200 executed orders/day, 100 positions,
<=40% single-stock exposure, eligible universe, simulator costs), the rule that
no cap ever traps an exit, and the no-reset/no-revival invariant.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from helpers import entry_decision
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.moomoo_mcp import _instrument_type
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import InstrumentInfo
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.competition import CompetitionGuard, CompetitionRules, instrument_eligibility
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.measurement import VirtualBook
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.risk import RiskEngine
from moomoo_bot.store.decision_log import append_transition, create_decision, current_state
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator

TICKERS = ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config(**over):
    values = {
        "universe": {"tickers": TICKERS, "capital": 100000},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 1.0, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03,
                 "max_drawdown_pct": 0.10},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder",
                      "partial_fill_grace_seconds": 60},
        "broker": {"paper_acc_id": "paper-test"},
        "probability": {
            "session_exit_buffer_minutes": 5,
            "directional": {
                "strategy_version": "directional-v1",
                "model_version": "directional-hist-v1",
                "exit_policy": "protective_stop_time_exit_no_target",
                "contest_cutoff_et": "15:30",
                "decision_ttl_seconds": 900,
                "max_validation_drift_bp": 100}},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    global _LAST_CONFIG
    _LAST_CONFIG = ConfigSnapshot(values)
    return _LAST_CONFIG


_LAST_CONFIG = None
_ACTIVE = None


def evidence(store, clock, ticker):
    return store.append("feed_item",
                        {"source": "news", "tickers": [ticker], "title": f"{ticker} news",
                         "text": f"{ticker} earnings beat.", "normalized": f"{ticker} earnings beat.",
                         "event_type": "news", "is_official": False},
                        producer="test", recorded_at=clock() - timedelta(hours=1),
                        subject=f"ev-{ticker}")


def proposal(ticker="NVDA", target=0.10, action="buy", evidence=()):
    out = {"action": action, "ticker": ticker, "target_weight": target,
           "thesis": "evidence-backed thesis", "thesis_evidence_ids": list(evidence),
           "invalidation": "guidance cut", "horizon": "weeks", "confidence": 0.7,
           "cited_evidence_ids": list(evidence)}
    if action == "buy" and _ACTIVE is not None:
        snapshot = _ACTIVE.portfolio.snapshot()
        quote = snapshot.quotes.get(ticker) if snapshot is not None else None
        out["directional_decision_id"] = entry_decision(
            _ACTIVE.store, _ACTIVE.clock, _LAST_CONFIG, ticker, target,
            price=quote.price if quote is not None else 100.0)
    return out


def order_record(store, at, ticker, side, states, *, coid=None):
    """Append an order plus its transition history at a chosen instant."""
    coid = coid or f"test-{ticker}-{side}-{at.isoformat()}-{len(states)}"
    oid = store.append("order",
                       {"client_order_id": coid, "decision_id": "d-test", "ticker": ticker,
                        "side": side, "quantity": 1, "order_type": "market",
                        "initial_state": "created"},
                       producer="test", subject=coid, recorded_at=at)
    prev = "created"
    for state in states:
        store.append("order_transition",
                     {"from_state": prev, "to_state": state, "actor": "test", "reason": "test"},
                     producer="test", subject=oid, recorded_at=at)
        prev = state
    return oid


def direct_buy(engine, store, config, clock, ticker, qty):
    """Author an entry without the validator, to build a position for exit tests."""
    did = create_decision(store, producer="test", trigger={"kind": "test"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker=ticker,
                          recorded_at=clock())
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="test", reason="buy", recorded_at=clock())
    engine.queue_decision(did, priority="entry", side="buy", quantity=qty)
    engine.drain()
    return did


def engine_with(store, fake, portfolio, config, clock):
    """A fresh validator/engine pair on a different config, same broker and store."""
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (10000, 1.0),
                                                          "quote": (10000, 1.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock)
    engine.recover()
    return validator, engine


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    config = make_config()
    fake = FakeBroker(cash=100000.0)
    portfolio = PortfolioState(_session(fake), store, tickers=TICKERS,
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator, engine = engine_with(store, fake, portfolio, config, clock)
    global _ACTIVE
    _ACTIVE = SimpleNamespace(store=store, clock=clock, portfolio=portfolio)
    yield store, clock, config, fake, portfolio, validator, engine
    store.close()


def _session(fake):
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (10000, 1.0),
                                                          "quote": (10000, 1.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    return session


def info(ticker="NVDA", **kw):
    base = dict(ticker=ticker, instrument_type="stock", market_cap=1e10,
                sec_status="NORMAL", suspended=False, lot_size=1,
                timestamp=datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    base.update(kw)
    return InstrumentInfo(**base)


# -- rules ----------------------------------------------------------------------


def test_rules_default_to_the_competition_limits():
    rules = CompetitionRules.from_config(ConfigSnapshot({}))
    assert rules.max_executed_orders_per_day == 200
    assert rules.max_positions == 100
    assert rules.max_single_stock_pct == 0.40
    assert rules.min_price == 1.0
    assert rules.min_market_cap == 500_000_000
    assert rules.eligible_types == ("stock", "etf")
    assert rules.initial_capital == 100_000


def test_rules_read_config_overrides():
    rules = CompetitionRules.from_config(make_config(**{
        "competition.max_positions": 7, "competition.max_single_stock_pct": 0.30}))
    assert rules.max_positions == 7
    assert rules.max_single_stock_pct == 0.30


def test_shipped_config_matches_the_competition_rules():
    from moomoo_bot.config import ConfigManager
    rules = CompetitionRules.from_config(ConfigManager().current())
    assert (rules.max_executed_orders_per_day, rules.max_positions,
            rules.max_single_stock_pct) == (200, 100, 0.40)
    assert rules.initial_capital == 100_000


# -- instrument classification ----------------------------------------------------


@pytest.mark.parametrize("flag,expected", [
    ("equity_valid", "stock"), ("trust_valid", "etf"), ("option_valid", "option"),
    ("index_valid", "index"), ("wrt_valid", "warrant"), ("future_valid", "future"),
])
def test_snapshot_flags_classify_instrument(flag, expected):
    assert _instrument_type({flag: True}) == expected


def test_contract_wins_over_equity_flag():
    assert _instrument_type({"option_valid": True, "equity_valid": True}) == "option"


def test_no_flags_is_unknown():
    assert _instrument_type({}) == "unknown"


# -- universe eligibility -----------------------------------------------------------


def test_eligible_large_cap_stock_passes():
    ok, why = instrument_eligibility(info(), 150.0, CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert ok and why == ""


def test_etf_is_eligible():
    ok, _ = instrument_eligibility(info("SPY", instrument_type="etf"), 740.0,
                                   CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert ok


def test_sub_dollar_stock_rejected():
    ok, why = instrument_eligibility(info(), 0.85, CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "floor" in why


def test_company_below_500m_rejected():
    ok, why = instrument_eligibility(info(market_cap=499_000_000), 5.0,
                                     CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "500,000,000" in why


def test_unknown_market_cap_fails_closed():
    ok, why = instrument_eligibility(info(market_cap=0.0), 5.0,
                                     CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "unknown" in why


def test_missing_metadata_fails_closed():
    ok, why = instrument_eligibility(None, 5.0, CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "unavailable" in why


def test_stale_metadata_fails_closed():
    now = datetime(2026, 11, 16, 12, 0, tzinfo=ET)
    ok, why = instrument_eligibility(info(timestamp=now - timedelta(hours=2)), 150.0,
                                     CompetitionRules(), now)
    assert not ok and "stale" in why


def test_suspended_instrument_rejected():
    ok, why = instrument_eligibility(info(suspended=True), 150.0,
                                     CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "not tradable" in why


def test_non_normal_sec_status_rejected():
    ok, why = instrument_eligibility(info(sec_status="HALTED"), 150.0,
                                     CompetitionRules(), datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    assert not ok and "not tradable" in why


def test_options_permitted_by_rules_but_not_traded_by_mvp():
    now = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    ok, why = instrument_eligibility(info(instrument_type="option"), 5.0, CompetitionRules(), now)
    assert not ok and "option" in why
    # the rules permit options; the MVP config chooses not to trade them
    permissive = CompetitionRules(eligible_types=("stock", "etf", "option"))
    assert instrument_eligibility(info(instrument_type="option"), 5.0, permissive, now)[0]


def test_index_and_warrant_never_eligible():
    now = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    for kind in ("index", "warrant", "future", "unknown"):
        assert not instrument_eligibility(info(instrument_type=kind), 150.0,
                                          CompetitionRules(), now)[0]


# -- daily executed-order budget ------------------------------------------------------


def test_only_broker_accepted_orders_count(env):
    store, clock, config, *_ = env
    guard = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    at = clock()
    order_record(store, at, "NVDA", "buy", [])                              # created
    order_record(store, at, "NVDA", "buy", ["submitted"])                   # not accepted
    order_record(store, at, "NVDA", "buy", ["submitted", "rejected"])       # rejected
    order_record(store, at, "AMD", "buy", ["submitted", "accepted"])        # counts
    order_record(store, at, "AMD", "buy", ["submitted", "accepted", "partially_filled"])
    order_record(store, at, "MU", "buy", ["submitted", "accepted", "filled"])
    assert guard.executed_orders_today() == 3


def test_one_order_counts_once_across_fill_transitions(env):
    store, clock, config, *_ = env
    guard = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    order_record(store, clock(), "NVDA", "buy",
                 ["submitted", "accepted", "partially_filled", "filled"])
    assert guard.executed_orders_today() == 1


def test_budget_rolls_at_the_session_open(env):
    store, clock, config, *_ = env
    guard = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    order_record(store, clock(), "NVDA", "buy", ["submitted", "accepted"])
    assert guard.executed_orders_today() == 1
    clock.advance(24 * 3600)  # next trading day, same time
    assert guard.executed_orders_today() == 0


def test_budget_survives_a_restart(env):
    store, clock, config, *_ = env
    at = clock()
    for i in range(4):
        order_record(store, at, "NVDA", "buy", ["submitted", "accepted"], coid=f"r-{i}")
    first = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    assert first.executed_orders_today() == 4
    restarted = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    assert restarted.executed_orders_today() == 4  # derived from the ledger, not memory


def test_overnight_order_counts_on_the_day_it_executes(env):
    store, clock, config, *_ = env
    guard = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    # created Sunday night, accepted at Monday's open
    created = datetime(2026, 11, 15, 20, 0, tzinfo=ET)
    accepted = datetime(2026, 11, 16, 9, 35, tzinfo=ET)
    coid = "overnight-1"
    oid = store.append("order", {"client_order_id": coid, "decision_id": "d-test",
                                 "ticker": "NVDA", "side": "buy", "quantity": 1,
                                 "order_type": "market", "initial_state": "created"},
                       producer="test", subject=coid, recorded_at=created)
    for prev, state, at in (("created", "submitted", created), ("submitted", "accepted", accepted)):
        store.append("order_transition", {"from_state": prev, "to_state": state,
                                          "actor": "test", "reason": "test"},
                     producer="test", subject=oid, recorded_at=at)
    assert guard.executed_orders_today() == 1


def test_budget_counts_only_orders_accepted_before_the_as_of_time(env):
    store, clock, config, *_ = env
    early = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    late = datetime(2026, 11, 16, 15, 0, tzinfo=ET)
    order_record(store, early, "NVDA", "buy", ["submitted", "accepted"], coid="early")
    order_record(store, late, "AMD", "buy", ["submitted", "accepted"], coid="late")
    noon = datetime(2026, 11, 16, 12, 0, tzinfo=ET)
    at_close = datetime(2026, 11, 16, 16, 0, tzinfo=ET)
    replay = CompetitionGuard(store, MarketCalendar(), config, now=lambda: noon)
    assert replay.executed_orders_today() == 1
    live = CompetitionGuard(store, MarketCalendar(), config, now=lambda: at_close)
    assert live.executed_orders_today() == 2


def test_entry_rejected_when_daily_cap_reached(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"competition.max_executed_orders_per_day": 2})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    at = clock()
    order_record(store, at, "NVDA", "buy", ["submitted", "accepted"], coid="c1")
    order_record(store, at, "AMD", "buy", ["submitted", "accepted"], coid="c2")
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("executed orders/day" in r for r in result.reasons)


# -- position cap ---------------------------------------------------------------------


def test_new_position_blocked_at_cap(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"competition.max_positions": 1})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    direct_buy(engine, store, config, clock, "NVDA", 10)
    portfolio.refresh()
    eid = evidence(store, clock, "AMD")
    result = validator.validate(proposal(ticker="AMD", evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("position cap" in r for r in result.reasons)


def test_adding_to_an_existing_position_opens_no_new_position(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"competition.max_positions": 1})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    direct_buy(engine, store, config, clock, "NVDA", 10)
    portfolio.refresh()
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(ticker="NVDA", target=0.20, evidence=[eid]), "d1", clock())
    assert result.approved


def test_pending_buy_counts_toward_the_position_cap(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"competition.max_positions": 1})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    # a resting buy for AMD will open a position even though it has not filled
    order_record(store, clock(), "AMD", "buy", ["submitted"])
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(ticker="NVDA", evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("position cap" in r for r in result.reasons)


# -- single-stock exposure ---------------------------------------------------------------


def test_buy_breaching_the_ceiling_rejected(env):
    store, clock, config, fake, portfolio, validator, engine = env
    # working cap relaxed to 60%, but the competition ceiling stays at 40%
    config = make_config(**{"risk.max_position_pct": 0.60})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(target=0.50, evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("single-stock exposure" in r for r in result.reasons)


def test_buy_at_the_ceiling_is_allowed(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"risk.max_position_pct": 0.60})
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(target=0.40, evidence=[eid]), "d1", clock())
    assert result.approved


def test_drift_above_the_ceiling_is_detected(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 400)  # 40% of 100k @ 100
    portfolio.refresh()
    guard = CompetitionGuard(store, MarketCalendar(), config, now=clock)
    assert not guard.over_ceiling_holdings(portfolio.snapshot())
    fake.set_price("NVDA", 200.0)  # appreciation alone pushes it to ~57%
    portfolio.refresh()
    over = guard.over_ceiling_holdings(portfolio.snapshot())
    assert [t for t, _ in over] == ["NVDA"]
    assert over[0][1] > 0.40


def test_ceiling_blocks_a_buy_that_would_worsen_an_existing_breach(env):
    store, clock, config, fake, portfolio, validator, engine = env
    # build the over-concentrated holding with the ceiling relaxed, then re-arm it
    loose = make_config(**{"risk.max_position_pct": 0.90,
                           "competition.max_single_stock_pct": 1.0})
    _, loose_engine = engine_with(store, fake, portfolio, loose, clock)
    direct_buy(loose_engine, store, loose, clock, "NVDA", 500)  # 50% — already over
    portfolio.refresh()
    strict = make_config(**{"risk.max_position_pct": 0.90})
    validator, _ = engine_with(store, fake, portfolio, strict, clock)
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(target=0.60, evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("single-stock exposure" in r for r in result.reasons)


# -- simulator costs -----------------------------------------------------------------------


def test_cost_reserve_is_fee_plus_slippage():
    config = make_config(**{"execution.cost_model.fee_per_order": 1.5,
                            "execution.cost_model.slippage_bps": 10.0})
    guard = CompetitionGuard(EvidenceStore(), MarketCalendar(), config)
    assert guard.cost_reserve(10_000.0) == pytest.approx(1.5 + 10.0)


def test_cost_reserve_can_reject_a_buy_that_fits_cash_exactly(env):
    store, clock, config, fake, portfolio, validator, engine = env
    config = make_config(**{"execution.cost_model.slippage_bps": 50.0,
                            "risk.max_position_pct": 1.0,
                            "competition.max_single_stock_pct": 1.0})
    validator, _ = engine_with(store, fake, portfolio, config, clock)
    fake._cash = 10_000.0
    portfolio.refresh()
    eid = evidence(store, clock, "NVDA")
    # 100 shares @ 100 = 10000 notional, exactly cash; the 50bp reserve must reject
    result = validator.validate(proposal(target=1.0, evidence=[eid]), "d1", clock())
    assert not result.approved
    assert any("cost reserve" in r for r in result.reasons)


# -- no cap ever traps an exit ----------------------------------------------------------------


def test_sell_allowed_when_the_daily_cap_is_reached(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 10)
    portfolio.refresh()
    capped = make_config(**{"competition.max_executed_orders_per_day": 0})
    validator, _ = engine_with(store, fake, portfolio, capped, clock)
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(target=0.0, action="sell", evidence=[eid]), "d1", clock())
    assert result.approved


def test_sell_allowed_for_a_holding_that_drifted_out_of_eligibility(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 10)
    portfolio.refresh()
    fake.set_instrument("NVDA", sec_status="HALTED", suspended=True)
    portfolio.refresh()
    eid = evidence(store, clock, "NVDA")
    result = validator.validate(proposal(target=0.0, action="sell", evidence=[eid]), "d1", clock())
    assert result.approved  # an exit must never be trapped by the universe gate


def test_risk_exit_submits_even_at_the_order_cap(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 10)
    portfolio.refresh()
    capped = make_config(**{"competition.max_executed_orders_per_day": 0})
    _, capped_engine = engine_with(store, fake, portfolio, capped, clock)
    capped_engine.author_exit("NVDA", 10, priority="risk", reason="test exit")
    capped_engine.drain()
    sells = [o for o in store.query(type="order", limit=10000) if o.payload["side"] == "sell"]
    assert sells, "a risk exit must submit even when the entry budget is exhausted"


def test_entry_abandoned_at_the_order_cap_during_execution(env):
    store, clock, config, fake, portfolio, validator, engine = env
    capped = make_config(**{"competition.max_executed_orders_per_day": 0})
    _, capped_engine = engine_with(store, fake, portfolio, capped, clock)
    did = direct_buy(capped_engine, store, capped, clock, "NVDA", 10)
    assert current_state(store, did) == "abandoned"


# -- no reset or revival ------------------------------------------------------------------------


def test_daily_loss_baseline_is_not_reset_after_a_loss(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 400)
    fake._cash = 55_000.0  # realized costs: prior-close equity is 95k, not the 100k stake
    portfolio.refresh()
    # the baseline is keyed by the window start (the prior session close), not today
    subject = ("equity_baseline:"
               + MarketCalendar().daily_loss_window_start(clock()).date().isoformat())
    validator.daily_loss_blocked(portfolio.snapshot())  # establishes the baseline
    baseline = store.latest("feature_snapshot", subject=subject)
    assert baseline is not None
    assert baseline.payload["equity"] == pytest.approx(95_000)  # derived, not the stake
    fake.set_price("NVDA", 50.0)  # a real loss
    portfolio.refresh()
    assert validator.daily_loss_blocked(portfolio.snapshot())
    after = store.latest("feature_snapshot", subject=subject)
    assert after.id == baseline.id  # never rewritten
    assert after.payload["equity"] == pytest.approx(95_000)


def test_drawdown_peak_is_not_reset_after_a_loss(env):
    store, clock, config, fake, portfolio, validator, engine = env
    direct_buy(engine, store, config, clock, "NVDA", 400)
    portfolio.refresh()
    eid = evidence(store, clock, "NVDA")
    assert validator.validate(proposal(target=0.25, action="sell", evidence=[eid]),
                              "d1", clock()).approved
    peak = store.latest("feature_snapshot", subject="equity_peak").payload["equity"]
    assert peak == pytest.approx(100_000)
    fake.set_price("NVDA", 50.0)  # 20% drawdown on a 40% position
    portfolio.refresh()
    assert validator.kill_switch_blocked(portfolio.snapshot())
    assert store.latest("feature_snapshot", subject="equity_peak").payload["equity"] == peak


def test_control_book_starts_at_the_competition_stake(env):
    store, clock, config, *_ = env
    book = VirtualBook(store, config, MarketCalendar())
    assert book._capital == 100_000
    assert book._cash == 100_000  # no top-up: the stake is the whole bankroll


# -- drift feeds the risk engine -------------------------------------------------------------------


def test_drift_emits_a_concentration_observation(env):
    store, clock, config, fake, portfolio, validator, engine = env
    risk = RiskEngine(store, config, portfolio, MarketCalendar(), engine, now=clock)
    direct_buy(engine, store, config, clock, "NVDA", 400)
    portfolio.refresh()
    fake.set_price("NVDA", 200.0)
    portfolio.refresh()
    risk.monitor_portfolio(clock())
    obs = [r for r in store.query(type="risk_observation", subject="NVDA", limit=1000)
           if r.payload.get("risk_type") == "concentration"]
    assert obs, "drift above the ceiling must raise a concentration risk"
    assert obs[0].payload["provenance"] == "NVDA:concentration:competition_ceiling"


def test_drift_observation_resolves_when_back_under_the_ceiling(env):
    store, clock, config, fake, portfolio, validator, engine = env
    risk = RiskEngine(store, config, portfolio, MarketCalendar(), engine, now=clock)
    direct_buy(engine, store, config, clock, "NVDA", 400)
    portfolio.refresh()
    fake.set_price("NVDA", 200.0)
    portfolio.refresh()
    risk.monitor_portfolio(clock())
    fake.set_price("NVDA", 100.0)
    portfolio.refresh()
    risk.monitor_portfolio(clock())
    res = [r for r in store.query(type="risk_resolution", subject="NVDA", limit=1000)
           if r.payload.get("provenance") == "NVDA:concentration:competition_ceiling"]
    assert res, "returning under the ceiling must resolve the observation"