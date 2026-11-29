"""S10 tests: idempotent sizing, factor cap, funded pair, kill switch (§8.1/§9.1)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from helpers import entry_decision
from moomoo_bot.broker.fake import FakeBroker
import moomoo_bot.broker.fake as fake_mod
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import AccountInfo, NotConnectedError, OrderRequest, Position
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.portfolio import PortfolioSnapshot, PortfolioState
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config(competition=None, **risk_over):
    risk = {"max_position_pct": 0.25, "max_factor_pct": 0.40,
            "factor_groups": {"semis_ai_hardware": ["NVDA", "AMD", "MU"],
                              "mega_cap_tech": ["GOOGL", "TSLA"]},
            "min_trade_notional": 50, "daily_loss_stop_pct": 0.03,
            "max_drawdown_pct": 0.10}
    risk.update(risk_over)
    values = {"universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
              "risk": risk, "state": {"state_stale_seconds": 60},
              "trading": {"fractional_shares": "auto"},
              "broker": {"paper_acc_id": "paper-test"},
              "probability": {
                  "session_exit_buffer_minutes": 5,
                  "directional": {
                      "strategy_version": "directional-v1",
                      "model_version": "directional-hist-v1",
                      "exit_policy": "protective_stop_time_exit_no_target",
                      "contest_cutoff_et": "15:30",
                      "decision_ttl_seconds": 900,
                      "max_validation_drift_bp": 100}}}
    if competition is not None:
        values["competition"] = competition
    global _LAST_CONFIG
    _LAST_CONFIG = ConfigSnapshot(values)
    return _LAST_CONFIG


_LAST_CONFIG = None
_ACTIVE = None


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


@pytest.fixture
def env(monkeypatch):
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    monkeypatch.setattr(fake_mod, "now_utc", clock)  # quote stamps follow the test clock
    fake = FakeBroker(cash=10000.0)
    # wall-clock rate limits would stall tests that refresh many times per second
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (10000, 1.0),
                                                           "quote": (10000, 1.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=["NVDA", "AMD", "GOOGL", "MU", "TSLA"],
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, make_config(), portfolio, MarketCalendar(), now=clock)
    eid = store.append("feed_item", {"source": "news", "tickers": ["NVDA"],
                                     "title": "NVDA news", "text": "NVDA earnings beat.",
                                     "normalized": "NVDA earnings beat.",
                                     "event_type": "news", "is_official": False},
                       producer="test", recorded_at=clock() - timedelta(hours=1),
                       subject="ev-1")
    global _ACTIVE
    _ACTIVE = SimpleNamespace(store=store, clock=clock, portfolio=portfolio)
    yield store, clock, fake, portfolio, validator, eid
    store.close()


def fill(fake, portfolio, ticker, side, qty, price):
    fake.submit_order(OrderRequest(ticker=ticker, side=side, quantity=qty,
                                   order_type="market", client_order_id=f"test-{ticker}-{side}-{qty}"))
    portfolio.refresh()


def _buy_proposal(ticker, target, decision_id, evidence=()):
    return {"action": "buy", "ticker": ticker, "target_weight": target,
            "thesis": "evidence-backed thesis",
            "thesis_evidence_ids": list(evidence),
            "invalidation": "guidance cut", "horizon": "60m", "confidence": 0.6,
            "cited_evidence_ids": list(evidence),
            "directional_decision_id": decision_id}


def _allocation(store, clock, decision_id, *, target=0.10,
                validation_result="accepted", action="allocate",
                size_action="upsize", requested=0.04, horizon=4, stop_bp=150.0,
                side="long"):
    return store.append(
        "portfolio_allocation",
        {"decision_id": decision_id, "ticker": "NVDA", "side": side,
         "action": action, "validation_result": validation_result,
         "size_action": size_action, "target_weight": target,
         "requested_weight": requested, "max_weight": 0.20,
         "horizon_bars": horizon, "stop_bp": stop_bp,
         "deterministic": {"target_weight": requested}},
        producer="portfolio_manager", subject="NVDA",
        effective_at=clock(), recorded_at=clock())


def test_changed_target_requires_an_accepted_allocation(env):
    store, clock, fake, portfolio, validator, eid = env
    decision_id = entry_decision(
        store, clock, _LAST_CONFIG, "NVDA", 0.10,
        extra_sizing={"deterministic_target_weight": 0.04})
    result = validator.validate(
        _buy_proposal("NVDA", 0.10, decision_id, [eid]), "d1", clock())
    assert not result.approved
    assert any("without an accepted portfolio-manager allocation" in reason
               for reason in result.reasons), result.reasons


def test_accepted_allocation_authorizes_the_changed_target(env):
    store, clock, fake, portfolio, validator, eid = env
    decision_id = "dec-alloc-accepted"
    alloc_id = _allocation(store, clock, decision_id)
    entry_decision(
        store, clock, _LAST_CONFIG, "NVDA", 0.10,
        decision_id=decision_id, extra_payload={"allocation_id": alloc_id,
                                                "horizon_bars": 4,
                                                "stop_bp": 150.0},
        extra_sizing={"deterministic_target_weight": 0.04,
                      "deterministic_allocation_requested_weight": 0.04})
    result = validator.validate(
        _buy_proposal("NVDA", 0.10, decision_id, [eid]), "d1", clock())
    assert result.approved, result.reasons


def test_rejected_allocation_never_authorizes_the_target(env):
    store, clock, fake, portfolio, validator, eid = env
    decision_id = "dec-alloc-rejected"
    alloc_id = _allocation(store, clock, decision_id,
                           validation_result="rejected")
    entry_decision(
        store, clock, _LAST_CONFIG, "NVDA", 0.10,
        decision_id=decision_id, extra_payload={"allocation_id": alloc_id,
                                                "horizon_bars": 4,
                                                "stop_bp": 150.0},
        extra_sizing={"deterministic_target_weight": 0.04,
                      "deterministic_allocation_requested_weight": 0.04})
    result = validator.validate(
        _buy_proposal("NVDA", 0.10, decision_id, [eid]), "d1", clock())
    assert not result.approved
    assert any("allocation was not accepted" in reason
               for reason in result.reasons), result.reasons


def test_allocated_weight_mismatch_is_rejected(env):
    store, clock, fake, portfolio, validator, eid = env
    decision_id = "dec-alloc-mismatch"
    alloc_id = _allocation(store, clock, decision_id, target=0.08)
    entry_decision(
        store, clock, _LAST_CONFIG, "NVDA", 0.10,
        decision_id=decision_id, extra_payload={"allocation_id": alloc_id,
                                                "horizon_bars": 4,
                                                "stop_bp": 150.0},
        extra_sizing={"deterministic_target_weight": 0.04,
                      "deterministic_allocation_requested_weight": 0.04})
    result = validator.validate(
        _buy_proposal("NVDA", 0.10, decision_id, [eid]), "d1", clock())
    assert not result.approved
    assert any("does not match the proposal" in reason
               for reason in result.reasons), result.reasons


def test_allocation_side_mismatch_is_rejected(env):
    store, clock, fake, portfolio, validator, eid = env
    decision_id = "dec-alloc-side"
    alloc_id = _allocation(store, clock, decision_id, side="short")
    entry_decision(
        store, clock, _LAST_CONFIG, "NVDA", 0.10,
        decision_id=decision_id, extra_payload={"allocation_id": alloc_id,
                                                "horizon_bars": 4,
                                                "stop_bp": 150.0},
        extra_sizing={"deterministic_target_weight": 0.04,
                      "deterministic_allocation_requested_weight": 0.04})
    result = validator.validate(
        _buy_proposal("NVDA", 0.10, decision_id, [eid]), "d1", clock())
    assert not result.approved
    assert any("allocation side does not match" in reason
               for reason in result.reasons), result.reasons


def test_target_weight_sizing_idempotent_under_reapply(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    result = validator.validate(proposal(target=0.10, evidence=[eid]), "d1", started)
    assert result.approved
    assert result.orders[0]["side"] == "buy"
    assert result.orders[0]["quantity"] == 10.0  # 10% of 10k equity at $100
    fill(fake, portfolio, "NVDA", "buy", 10.0, 100.0)
    again = validator.validate(proposal(target=0.10, evidence=[eid]), "d1", started)
    assert again.approved and again.orders == []  # at target: no double-buy


def test_sell_when_target_below_current(env):
    store, clock, fake, portfolio, validator, eid = env
    fill(fake, portfolio, "NVDA", "buy", 10.0, 100.0)
    result = validator.validate(proposal(target=0.05, action="sell", evidence=[eid]), "d1", clock())
    assert result.approved
    assert result.orders[0]["side"] == "sell"
    assert result.orders[0]["quantity"] == 5.0


def test_factor_cap_on_default_universe(env):
    store, clock, fake, portfolio, validator, eid = env
    fill(fake, portfolio, "AMD", "buy", 12.0, 120.0)   # 14.4%
    fill(fake, portfolio, "MU", "buy", 16.0, 90.0)     # 14.4% -> semis 28.8%
    over = validator.validate(proposal(target=0.25, evidence=[eid]), "d1", clock())
    assert not over.approved and any("factor" in r for r in over.reasons)
    ok = validator.validate(proposal(target=0.10, evidence=[eid]), "d1", clock())
    assert ok.approved  # 28.8% + 10% = 38.8% <= 40%


def test_funded_pair_or_explicit_rejection(env):
    store, clock, fake, portfolio, validator, eid = env
    # rebuild with a cash-poor account holding TSLA
    fill(fake, portfolio, "TSLA", "buy", 20.0, 240.0)
    fake._cash = 100.0
    portfolio.refresh()
    buy = proposal(target=0.25, evidence=[eid])
    tsla_eid = store.append("feed_item", {"source": "news", "tickers": ["TSLA"],
                                          "title": "TSLA", "text": "TSLA news",
                                          "normalized": "TSLA news", "event_type": "news",
                                          "is_official": False},
                            producer="test", recorded_at=clock() - timedelta(hours=1),
                            subject="ev-tsla")
    sell = proposal(ticker="TSLA", target=0.0, action="sell", evidence=[tsla_eid])
    alone = validator.validate(buy, "d1", clock())
    assert not alone.approved and any("buying power" in r for r in alone.reasons)
    results = validator.validate_batch([buy, sell], "d1", clock())
    buy_r, sell_r = results
    assert sell_r.approved and sell_r.orders[0]["side"] == "sell"
    assert buy_r.approved and buy_r.orders[0].get("funded_by_sells")
    assert sell_r.orders[0]["sequence"] == 0 and buy_r.orders[0]["sequence"] == 1


def test_kill_switch_blocks_until_operator_resume(env):
    store, clock, fake, portfolio, validator, eid = env
    validator = ProposalValidator(store, make_config(daily_loss_stop_pct=0.5),
                                  portfolio, MarketCalendar(), now=clock)
    started = clock()
    assert validator.validate(proposal(evidence=[eid]), "d1", started).approved  # peak 10k
    fake._cash = 8900.0  # 11% drawdown
    portfolio.refresh()
    blocked = validator.validate(proposal(evidence=[eid]), "d2", clock())
    assert not blocked.approved and any("kill switch" in r for r in blocked.reasons)
    validator.resume_kill_switch("operator")
    assert validator.validate(proposal(evidence=[eid]), "d3", clock()).approved
    fake._cash = 9600.0  # recovered above threshold: re-arm
    portfolio.refresh()
    assert validator.validate(proposal(evidence=[eid]), "d4", clock()).approved
    fake._cash = 8500.0  # fresh 15% breach kills again
    portfolio.refresh()
    again = validator.validate(proposal(evidence=[eid]), "d5", clock())
    assert not again.approved and any("kill switch" in r for r in again.reasons)


def test_daily_loss_stop_counts_overnight_gap(env):
    store, clock, fake, portfolio, validator, eid = env
    fill(fake, portfolio, "NVDA", "buy", 20.0, 100.0)  # cash 8000 + 2000 position
    portfolio.refresh()  # Monday regular-session quotes at $100
    # first validate of the new window happens only after Tuesday's open
    clock.t = datetime(2026, 11, 17, 9, 31, tzinfo=ET)
    fake.set_price("NVDA", 80.0)  # 20% overnight gap on a 20% position = 4% equity loss
    portfolio.refresh()
    result = validator.validate(proposal(target=0.25, evidence=[eid]), "d1", clock())
    assert not result.approved and any("daily loss" in r for r in result.reasons)
    baseline = store.latest("feature_snapshot", subject="equity_baseline:2026-11-16")
    assert baseline is not None
    assert baseline.payload["equity"] == pytest.approx(10000.0)  # prior close, not post-gap


def test_daily_loss_stop_intraday_loss(env):
    store, clock, fake, portfolio, validator, eid = env
    assert validator.validate(proposal(evidence=[eid]), "d1", clock()).approved  # baseline 10k
    fake._cash = 9650.0  # 3.5% loss from prior-close basis
    portfolio.refresh()
    result = validator.validate(proposal(evidence=[eid]), "d2", clock())
    assert not result.approved and any("daily loss" in r for r in result.reasons)


def test_baseline_falls_back_to_avg_cost_without_quotes(env):
    store, clock, fake, portfolio, validator, eid = env
    # no stored quote at/before the window start (Friday close): value at cost
    snap = PortfolioSnapshot(
        as_of=clock(), state_version=1,
        account=AccountInfo(cash=1000.0, equity=1900.0, buying_power=1000.0, market_val=900.0),
        positions=(Position(ticker="MU", quantity=10.0, market_val=900.0,
                            avg_cost=100.0, unrealized_pl=-100.0),),
        open_orders=(), quotes={})
    assert validator.daily_loss_blocked(snap)  # baseline 2000, equity 1900 = 5% loss


def test_batch_buys_cannot_exceed_cash_plus_proceeds(env):
    store, clock, fake, portfolio, validator, eid = env
    # isolates sell-first funding: 60% targets need the competition ceiling
    # relaxed, otherwise the single-stock rule rejects them first
    validator = ProposalValidator(
        store, make_config(max_position_pct=0.6, max_factor_pct=1.0,
                           competition={"max_single_stock_pct": 1.0}),
        portfolio, MarketCalendar(), now=clock)
    fill(fake, portfolio, "TSLA", "buy", 5.0, 240.0)  # 1200 position
    fake._cash = 100.0
    portfolio.refresh()  # equity 1300, cash 100
    amd_eid = store.append("feed_item", {"source": "news", "tickers": ["AMD"],
                                         "title": "AMD", "text": "AMD news",
                                         "normalized": "AMD news", "event_type": "news",
                                         "is_official": False},
                           producer="test", recorded_at=clock() - timedelta(hours=1),
                           subject="ev-amd")
    tsla_eid = store.append("feed_item", {"source": "news", "tickers": ["TSLA"],
                                          "title": "TSLA", "text": "TSLA news",
                                          "normalized": "TSLA news", "event_type": "news",
                                          "is_official": False},
                            producer="test", recorded_at=clock() - timedelta(hours=1),
                            subject="ev-tsla")
    sell = proposal(ticker="TSLA", target=0.0, action="sell", evidence=[tsla_eid])
    buy1 = proposal(ticker="NVDA", target=0.6, evidence=[eid])
    buy2 = proposal(ticker="AMD", target=0.6, evidence=[amd_eid])
    results = validator.validate_batch([sell, buy1, buy2], "d1", clock())
    assert results[0].approved and results[1].approved
    total_buys = sum(o["notional"] for r in results for o in r.orders if o["side"] == "buy")
    proceeds = sum(o["notional"] for r in results for o in r.orders if o["side"] == "sell")
    cash = portfolio.snapshot().account.cash
    assert total_buys <= cash + proceeds
    assert not results[2].approved and any("buying power" in r for r in results[2].reasons)


def test_action_side_mismatch_rejected(env):
    store, clock, fake, portfolio, validator, eid = env
    validator = ProposalValidator(store, make_config(max_position_pct=0.6),
                                  portfolio, MarketCalendar(), now=clock)
    fill(fake, portfolio, "TSLA", "buy", 10.0, 240.0)  # 2400
    fake._cash = 500.0
    portfolio.refresh()  # equity 2900, cash 500
    amd_eid = store.append("feed_item", {"source": "news", "tickers": ["AMD"],
                                         "title": "AMD", "text": "AMD news",
                                         "normalized": "AMD news", "event_type": "news",
                                         "is_official": False},
                           producer="test", recorded_at=clock() - timedelta(hours=1),
                           subject="ev-amd")
    phantom = proposal(ticker="NVDA", target=0.10, action="sell", evidence=[eid])  # no NVDA position
    res = validator.validate(phantom, "d1", clock())
    assert not res.approved and res.repairable
    assert any("action" in r for r in res.reasons)
    buy = proposal(ticker="AMD", target=0.24, evidence=[amd_eid])  # 600 > cash 500
    results = validator.validate_batch([phantom, buy], "d2", clock())
    assert not results[0].approved
    assert not results[1].approved and any("buying power" in r for r in results[1].reasons)
    # reverse mismatch: action=buy sizing a sell is rejected too
    fill(fake, portfolio, "NVDA", "buy", 2.0, 100.0)
    portfolio.refresh()
    reverse = proposal(ticker="NVDA", target=0.01, action="buy", evidence=[eid])
    res2 = validator.validate(reverse, "d3", clock())
    assert not res2.approved and res2.repairable


def test_resume_persists_across_restart(env):
    store, clock, fake, portfolio, validator, eid = env
    validator = ProposalValidator(store, make_config(daily_loss_stop_pct=0.5),
                                  portfolio, MarketCalendar(), now=clock)
    assert validator.validate(proposal(evidence=[eid]), "d1", clock()).approved
    fake._cash = 8900.0  # 11% drawdown
    portfolio.refresh()
    assert not validator.validate(proposal(evidence=[eid]), "d2", clock()).approved
    validator.resume_kill_switch("operator")
    assert validator.validate(proposal(evidence=[eid]), "d3", clock()).approved
    restarted = ProposalValidator(store, make_config(daily_loss_stop_pct=0.5),
                                  portfolio, MarketCalendar(), now=clock)
    res = restarted.validate(proposal(evidence=[eid]), "d4", clock())
    assert res.approved, res.reasons  # resume survives restart while drawdown persists
    fake._cash = 8000.0  # worsening past the resume level re-kills even after restart
    portfolio.refresh()
    deeper = restarted.validate(proposal(evidence=[eid]), "d5", clock())
    assert not deeper.approved and any("kill switch" in r for r in deeper.reasons)


def test_deepening_drawdown_after_resume_rekills(env):
    store, clock, fake, portfolio, validator, eid = env
    validator = ProposalValidator(store, make_config(daily_loss_stop_pct=0.5),
                                  portfolio, MarketCalendar(), now=clock)
    assert validator.validate(proposal(evidence=[eid]), "d1", clock()).approved
    fake._cash = 8900.0
    portfolio.refresh()
    assert not validator.validate(proposal(evidence=[eid]), "d2", clock()).approved
    validator.resume_kill_switch("operator")
    fake._cash = 8000.0  # drawdown deepens 11% -> 20%, never recovered
    portfolio.refresh()
    res = validator.validate(proposal(evidence=[eid]), "d3", clock())
    assert not res.approved and any("kill switch" in r for r in res.reasons)
    validator.resume_kill_switch("operator")
    fake._cash = 9600.0  # recovered: re-arm
    portfolio.refresh()
    assert validator.validate(proposal(evidence=[eid]), "d4", clock()).approved
    fake._cash = 8500.0  # fresh 15% breach kills again
    portfolio.refresh()
    again = validator.validate(proposal(evidence=[eid]), "d5", clock())
    assert not again.approved and any("kill switch" in r for r in again.reasons)


def test_stale_snapshot_is_refreshed_at_decision_time(env):
    store, clock, fake, portfolio, validator, eid = env
    clock.advance(120)  # snapshot older than state_stale_seconds
    result = validator.validate(proposal(evidence=[eid]), "d1", clock())
    assert result.approved, result.reasons  # agent calls outlived the window, not the gateway
    assert portfolio.is_fresh()


def test_unreachable_gateway_still_blocks_on_stale_snapshot(env):
    store, clock, fake, portfolio, validator, eid = env
    clock.advance(120)

    def refuse():
        raise NotConnectedError("gateway down")

    fake.connect = refuse
    fake.drop_connection()
    result = validator.validate(proposal(evidence=[eid]), "d2", clock())
    assert not result.approved and any("stale" in r for r in result.reasons)


def test_min_notional_prevents_dust(env):
    store, clock, fake, portfolio, validator, eid = env
    result = validator.validate(proposal(target=0.001, evidence=[eid]), "d1", clock())
    assert result.approved and result.orders == []  # $10 target -> 0 whole shares


def test_citation_violations_rejected(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    foreign = store.append("feed_item", {"source": "news", "tickers": ["AMD"],
                                         "title": "AMD", "text": "AMD news",
                                         "normalized": "AMD news", "event_type": "news",
                                         "is_official": False},
                           producer="test", recorded_at=clock() - timedelta(hours=1),
                           subject="ev-2")
    late = store.append("feed_item", {"source": "news", "tickers": ["NVDA"],
                                      "title": "late", "text": "NVDA late",
                                      "normalized": "NVDA late", "event_type": "news",
                                      "is_official": False},
                        producer="test", recorded_at=clock() + timedelta(seconds=1),
                        subject="ev-3")
    result = validator.validate(proposal(evidence=[foreign, late, "missing-id"]),
                                "d1", started)
    assert not result.approved
    assert len(result.reasons) == 3


def test_one_repair_then_abstain(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    bad = proposal(evidence=[eid])
    del bad["thesis"]
    good = proposal(evidence=[eid])
    result, used = validator.validate_with_repair(bad, "d1", started,
                                                  lambda raw, reasons: good)
    assert result.approved and used == good
    calls = []

    def still_bad(raw, reasons):
        calls.append(1)
        return {**raw}  # still missing thesis

    result, _ = validator.validate_with_repair(bad, "d2", started, still_bad)
    assert not result.approved and any("abstain" in r for r in result.reasons)
    assert len(calls) == 1  # exactly one repair attempt


def test_negative_weight_is_schema_rejected(env):
    store, clock, fake, portfolio, validator, eid = env
    result = validator.validate(proposal(target=-0.1, evidence=[eid]), "d1", clock())
    assert not result.approved and result.repairable  # long-only via schema

def test_non_dict_proposal_is_repairable(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    result = validator.validate(None, "d1", started)
    assert not result.approved and result.repairable
    repaired, used = validator.validate_with_repair(
        None, "d1", started, lambda raw, reasons: proposal(evidence=[eid]))
    assert repaired.approved and used["ticker"] == "NVDA"


def test_citation_violation_is_repairable(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    bad = proposal(evidence=["missing-id"])
    result = validator.validate(bad, "d1", started)
    assert not result.approved and result.repairable
    repaired, _ = validator.validate_with_repair(
        bad, "d1", started, lambda raw, reasons: proposal(evidence=[eid]))
    assert repaired.approved


def test_expected_ticker_mismatch_is_repairable(env):
    store, clock, fake, portfolio, validator, eid = env
    started = clock()
    wrong = proposal(ticker="AMD", evidence=[eid])
    result = validator.validate(wrong, "d1", started, expected_ticker="NVDA")
    assert not result.approved and result.repairable
    assert any("ticker" in r for r in result.reasons)
    repaired, _ = validator.validate_with_repair(
        wrong, "d1", started, lambda raw, reasons: proposal(evidence=[eid]),
        expected_ticker="NVDA")
    assert repaired.approved


@pytest.mark.parametrize("action", ["hold", "no-action"])
def test_hold_still_requires_cycle_ticker(env, action):
    store, clock, fake, portfolio, validator, eid = env
    wrong = proposal(ticker="AMD", action=action, evidence=[eid])
    result = validator.validate(wrong, "d1", clock(), expected_ticker="NVDA")
    assert not result.approved and result.repairable
