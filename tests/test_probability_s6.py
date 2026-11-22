"""S6 — deterministic policy: EV, hard/quality gates, stop-risk sizing,
deterministic proposal, validator, entry caps (plan S6, PRD §4, §10, §11)."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.probability.candidates import select_candidates, select_with_coverage
from moomoo_bot.probability.policy import (
    build_proposal,
    competition_headroom,
    confidence_multiplier,
    entry_caps_report,
    evaluate_policy,
    policy_metrics,
    record_policy,
    risk_percent,
    size_entry,
)
from moomoo_bot.probability.parser import validate_forecast
from moomoo_bot.sizing import SizingContext
from moomoo_bot.store.schemas import CalibrationFit, Forecast, Proposal, Trade
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator
from helpers import DAY, config_with

COSTS = {"entry_bp": 5.5, "target_exit_bp": 2.0, "stop_exit_bp": 10.0,
         "time_exit_bp": 4.0, "source": "configured"}
NOW = DAY.replace(hour=10, minute=0)


class Clock:
    def __init__(self, value=NOW):
        self.value = value

    def __call__(self):
        return self.value


def forecast_payload(**kw):
    base = dict(
        ticker="NVDA", as_of=to_utc_iso(NOW), rank=1, percentile=99.0,
        basket="high_vol", screen_hash="screen-1", question_set_version="equity-v2.0",
        forecaster_version="v1", geometry_hash="geom-1", cost_snapshot=COSTS,
        raw_answers={},
        parsed_answers={
            "long_bracket": {"choice": "target_first",
                             "probs": {"target_first": 0.55, "stop_first": 0.25,
                                       "neither": 0.20}},
            "direction": {"p": 0.60},
        },
        validation_issues=[], calibration_scope={}, calibration_weights={},
        gate_trace=[], leaderboard_row={"ticker": "NVDA"}, bracket_mode="atr",
        sl_bp=100.0, tp_bp=150.0, horizon_bars=4, horizon_minutes=60,
        reward_risk=1.5, adjustment_epoch=0, session_date="2026-11-16",
    )
    base.update(kw)
    return base


def base_rate_payload(**kw):
    base = {"ticker": "NVDA", "geometry_hash": "geom-1", "entry_blocked": False,
            "gate_reasons": [],
            "probabilities": {"target_first": 0.40, "stop_first": 0.35,
                              "neither": 0.25}}
    base.update(kw)
    return base


def fit_payload(**kw):
    base = dict(
        question="long_bracket", forecaster_version="v1", horizon_bars=4,
        geometry_hash="geom-1", screen_hash="screen-1", scope_hash="scope-1",
        fitted_at=to_utc_iso(NOW), objective="llm_skill", w_model=1.0,
        prior_w=0.5, n_windows=80, effective_days=22, brier_model=0.61,
        brier_base=0.6, brier_blended=0.5, weight_ci=[0.5, 1.0],
        model_weight_zero=False,
    )
    base.update(kw)
    return CalibrationFit(**base).to_payload()


def policy_ctx(**kw):
    base = dict(
        forecast=forecast_payload(), forecast_id="f1",
        candidate={"ticker": "NVDA", "eligible": True, "blocked": False},
        base_rates=base_rate_payload(), calibration_fit=fit_payload(),
        config=config_with(), quote_price=100.0, quote_fresh=True,
        portfolio_fresh=True, legacy_position=False, open_bracket=False,
        unknown_orders=False, operator_blocked=False, competition_ok=True,
        competition_reason=None, session_entry_allowed=True,
        drift={"status": "ok"},
    )
    base.update(kw)
    return base


# -- EV ------------------------------------------------------------------------

def test_all_in_cost_ev_matches_hand_computation():
    model = {"target_first": 0.50, "stop_first": 0.25, "neither": 0.25}
    base = {"target_first": 0.40, "stop_first": 0.35, "neither": 0.25}
    metrics = policy_metrics(model, base, 0.5, sl_bp=100, tp_bp=150,
                             target_cost_bp=7.5, stop_cost_bp=15.5, time_cost_bp=9.5)
    assert metrics["ev_raw_r"] == pytest.approx(0.5 * (1.5 - 0.075)
                                                - 0.25 * 1.155 - 0.25 * 0.095)
    assert metrics["ev_base_r"] == pytest.approx(0.4 * 1.425
                                                 - 0.35 * 1.155 - 0.25 * 0.095)
    assert metrics["ev_calibrated_r"] == pytest.approx(
        0.45 * 1.425 - 0.30 * 1.155 - 0.25 * 0.095)
    assert metrics["model_contribution_r"] == pytest.approx(
        metrics["ev_calibrated_r"] - metrics["ev_base_r"])


def test_policy_ev_records_the_cost_source():
    decision = evaluate_policy(**policy_ctx())
    assert decision.action == "buy"
    assert decision.ev["cost_source"] == "configured"
    assert decision.ev["model_weight"] == 1.0
    assert decision.ev["ev_raw_r"] == pytest.approx(decision.ev["ev_calibrated_r"])


# -- hard gates ----------------------------------------------------------------

@pytest.mark.parametrize("overrides, failed", [
    ({}, None),
    ({"forecast": {**forecast_payload(), "parsed_answers": {}}}, "forecast_valid"),
    ({"forecast": {**forecast_payload(), "ticker": "AMD"}}, "ticker_match"),
    ({"candidate": {"ticker": "NVDA", "eligible": False, "blocked": False}},
     "candidate_eligible"),
    ({"candidate": {"ticker": "NVDA", "eligible": True, "blocked": True}},
     "candidate_eligible"),
    ({"open_bracket": True}, "no_open_bracket"),
    ({"legacy_position": True}, "legacy_position_cutover"),
    ({"quote_fresh": False}, "fresh_quote_and_state"),
    ({"portfolio_fresh": False}, "fresh_quote_and_state"),
    ({"quote_price": None, "quote_fresh": True}, "fresh_quote_and_state"),
    ({"quote_price": 0.0, "quote_fresh": True}, "fresh_quote_and_state"),
    ({"unknown_orders": True}, "no_unknown_orders"),
    ({"operator_blocked": True}, "operator_clear"),
    ({"competition_ok": False, "competition_reason": "order cap"},
     "competition_caps"),
    ({"session_entry_allowed": False}, "session_window"),
    ({"base_rates": None}, "base_rates_valid"),
    ({"base_rates": base_rate_payload(entry_blocked=True,
                                      gate_reasons=["insufficient windows"])},
     "base_rates_valid"),
    ({"base_rates": base_rate_payload(geometry_hash="geom-x")}, "geometry_match"),
    ({"base_rates": base_rate_payload(ticker="AMD")}, "geometry_match"),
    ({"forecast": {**forecast_payload(), "sl_bp": 10.0, "tp_bp": 15.0}},
     "cost_floor"),
    ({"drift": {"status": "pause"}}, "drift_not_paused"),
])
def test_every_hard_gate_fails_closed(overrides, failed):
    decision = evaluate_policy(**policy_ctx(**overrides))
    failed_names = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    if failed is None:
        assert decision.action == "buy" and failed_names == []
    else:
        assert decision.action == "no-action"
        assert failed in failed_names
        assert decision.reasons


# -- quality gates -------------------------------------------------------------

def test_quality_gates_block_low_edge_low_contribution_and_margin():
    low = {**forecast_payload(),
           "parsed_answers": {"long_bracket": {
               "choice": "target_first",
               "probs": {"target_first": 0.40, "stop_first": 0.35, "neither": 0.25}},
               "direction": {"p": 0.60}}}
    decision = evaluate_policy(**policy_ctx(forecast=low))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "min_edge" in failed

    no_skill = {**forecast_payload(),
                "parsed_answers": {"long_bracket": {
                    "choice": "target_first",
                    "probs": {"target_first": 0.40, "stop_first": 0.35,
                              "neither": 0.25}},
                    "direction": {"p": 0.60}}}
    decision = evaluate_policy(**policy_ctx(
        forecast=no_skill, config=config_with(probability__policy__min_edge_r=-1.0)))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert "model_contribution" in failed

    thin_margin = {**forecast_payload(),
                   "parsed_answers": {"long_bracket": {
                       "choice": "target_first",
                       "probs": {"target_first": 0.55, "stop_first": 0.25,
                                 "neither": 0.20}},
                       "direction": {"p": 0.51}}}
    decision = evaluate_policy(**policy_ctx(forecast=thin_margin))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert "direction_margin" in failed


def test_direction_and_bracket_contradiction_is_rejected():
    contradictory = {**forecast_payload(),
                     "parsed_answers": {"long_bracket": {
                         "choice": "stop_first",
                         "probs": {"target_first": 0.20, "stop_first": 0.55,
                                   "neither": 0.25}},
                         "direction": {"p": 0.70}}}
    decision = evaluate_policy(**policy_ctx(forecast=contradictory))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert "direction_consistency" in failed
    assert decision.action == "no-action"


def test_base_rate_objective_allows_zero_model_weight_explicitly():
    no_skill = {**forecast_payload(),
                "parsed_answers": {"long_bracket": {
                    "choice": "target_first",
                    "probs": {"target_first": 0.40, "stop_first": 0.35,
                              "neither": 0.25}},
                    "direction": {"p": 0.60}}}
    decision = evaluate_policy(**policy_ctx(
        forecast=no_skill,
        calibration_fit=fit_payload(objective="base_rate"),
        config=config_with(probability__policy__min_edge_r=-1.0)))
    assert decision.action == "buy"  # base-rate mode states zero weight is allowed


def test_drift_base_action_zeroes_weight_and_llm_skill_blocks_zero_contribution():
    drift = {"status": "base", "model_weight_zero": True}
    decision = evaluate_policy(**policy_ctx(
        drift=drift, config=config_with(probability__policy__min_edge_r=-1.0)))
    assert decision.ev["model_weight"] == 0.0
    assert decision.ev["ev_calibrated_r"] == pytest.approx(decision.ev["ev_base_r"])
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert "model_contribution" in failed

    decision = evaluate_policy(**policy_ctx(
        drift=drift, calibration_fit=fit_payload(objective="base_rate"),
        config=config_with(probability__policy__min_edge_r=-1.0)))
    assert decision.action == "buy"


def test_validated_skill_gate_only_runs_when_enabled():
    cfg = config_with(probability__policy__require_validated_skill=True)
    weak = evaluate_policy(**policy_ctx(
        config=cfg, calibration_fit=fit_payload(brier_blended=0.7, brier_base=0.6)))
    failed = [gate["gate"] for gate in weak.gates if not gate["passed"]]
    assert "validated_skill" in failed
    strong = evaluate_policy(**policy_ctx(
        config=cfg, calibration_fit=fit_payload(brier_blended=0.5, brier_base=0.6)))
    assert strong.action == "buy"


def test_validated_skill_gate_requires_enough_effective_days():
    cfg = config_with(probability__policy__require_validated_skill=True)
    thin = evaluate_policy(**policy_ctx(
        config=cfg, calibration_fit=fit_payload(effective_days=5)))
    failed = [gate["gate"] for gate in thin.gates if not gate["passed"]]
    assert thin.action == "no-action" and "validated_skill" in failed
    enough = evaluate_policy(**policy_ctx(
        config=cfg, calibration_fit=fit_payload(effective_days=20)))
    assert enough.action == "buy"


def test_forecast_with_recorded_validation_issues_fails_forecast_valid():
    forecast = forecast_payload(validation_issues=[
        "unexpected forecast fields ['alpha']"])
    decision = evaluate_policy(**policy_ctx(forecast=forecast))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "forecast_valid" in failed
    reason = next(gate["reason"] for gate in decision.gates
                  if gate["gate"] == "forecast_valid")
    assert "validation issues" in reason


def test_record_policy_keeps_the_parser_gate_trace():
    store = EvidenceStore()
    parser_gates = [{"gate": "parser", "passed": False,
                     "reasons": ["unexpected forecast fields ['alpha']"]}]
    payload = Forecast(**forecast_payload(gate_trace=parser_gates)).to_payload()
    rid = store.append("forecast", payload, producer="test", subject="NVDA")
    decision = SimpleNamespace(
        action="no-action",
        gates=[{"gate": "forecast_valid", "passed": False,
                "reason": "forecast has recorded validation issues"}],
        ev={}, reasons=["forecast has recorded validation issues"])
    new_id = record_policy(store, forecast_record_id=rid, decision=decision,
                           sizing=None, now=NOW)
    trace = store.get(new_id).payload["gate_trace"]
    assert trace[0] == parser_gates[0]
    assert [gate["gate"] for gate in trace] == ["parser", "forecast_valid"]
    store.close()


@pytest.mark.parametrize("override", [
    {"geometry_hash": "geom-x"}, {"screen_hash": "screen-x"},
    {"forecaster_version": "v9"}, {"horizon_bars": 8}, {"question": "direction"}])
def test_calibration_fit_for_another_scope_fails_geometry_match(override):
    decision = evaluate_policy(**policy_ctx(
        calibration_fit=fit_payload(**override)))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "geometry_match" in failed
    reason = next(gate["reason"] for gate in decision.gates
                  if gate["gate"] == "geometry_match")
    assert next(iter(override)) in reason
    assert decision.ev["model_weight"] == 0.5  # prior_w, not the out-of-scope fit


def test_missing_cost_inputs_fail_closed_as_a_no_action():
    decision = evaluate_policy(**policy_ctx(
        forecast=forecast_payload(cost_snapshot={})))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "cost_floor" in failed
    assert "entry_bp" in decision.ev["error"]


def test_malformed_probabilities_fail_closed_as_a_no_action():
    bad = {**forecast_payload(), "parsed_answers": {
        "long_bracket": {"choice": "target_first",
                         "probs": {"target_first": 0.50, "stop_first": 0.30,
                                   "neither": 0.10}},
        "direction": {"p": 0.60}}}
    decision = evaluate_policy(**policy_ctx(forecast=bad))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "min_edge" in failed
    assert "sum to 1" in decision.ev["error"]


@pytest.mark.parametrize("objective", ["llmskill", None])
def test_unknown_objective_requires_model_contribution(objective):
    zero_skill = {**forecast_payload(), "parsed_answers": {
        "long_bracket": {"choice": "target_first",
                         "probs": {"target_first": 0.40, "stop_first": 0.35,
                                   "neither": 0.25}},
        "direction": {"p": 0.60}}}
    decision = evaluate_policy(**policy_ctx(
        forecast=zero_skill,
        calibration_fit={**fit_payload(), "objective": objective},
        config=config_with(probability__policy__min_edge_r=-1.0)))
    failed = [gate["gate"] for gate in decision.gates if not gate["passed"]]
    assert decision.action == "no-action" and "model_contribution" in failed


# -- sizing --------------------------------------------------------------------

def appendix_context(**kw) -> SizingContext:
    base = dict(ticker="NVDA", basket="high_vol", equity=100_000.0, cash=60_000.0,
                price=180.0, atr=2.7, atr_pct=1.5, percentile=99.0, rank=1,
                entry_ready=True, eligible=True, basket_ceiling=0.05,
                current_weight=0.0, effective_weights={}, basket_members=())
    base.update(kw)
    return SizingContext(**base)


def test_appendix_b_sizing_example_reconciles_to_the_cent():
    result = size_entry(config=config_with(), ctx=appendix_context(),
                        sl_bp=135.0, confidence=1.0)
    assert result["blocked"] is False
    assert result["target_risk_usd"] == pytest.approx(525.0)
    assert result["raw_notional"] == pytest.approx(525.0 / 0.0135)
    assert result["actual_notional"] == pytest.approx(5_000.0)
    assert result["actual_risk_usd"] == pytest.approx(67.5)
    assert result["quantity"] == 27
    assert result["target_weight"] == pytest.approx(0.05)
    assert result["binding"] == "basket"
    assert result["multipliers"]["confidence"] == pytest.approx(1.5)
    # stop at 135bp from the 180 fill
    assert 180.0 * (1 - 135 / 10_000) == pytest.approx(177.57)


def test_sizing_has_no_rank_multiplier_and_clips_confidence():
    low = size_entry(config=config_with(), ctx=appendix_context(percentile=1.0),
                     sl_bp=135.0, confidence=1.0)
    high = size_entry(config=config_with(), ctx=appendix_context(percentile=99.0),
                      sl_bp=135.0, confidence=1.0)
    assert low["target_weight"] == pytest.approx(high["target_weight"])
    assert confidence_multiplier(0.1, [0.5, 1.5]) == 0.5
    assert confidence_multiplier(2.0, [0.5, 1.5]) == 1.5
    assert confidence_multiplier(0.5, [0.5, 1.5]) == 1.0


def test_risk_multiplier_stack_halves_on_high_vol_drawdown_and_correlation():
    base = risk_percent(config_with(), confidence=0.5)
    penalized = risk_percent(config_with(), confidence=0.5, high_volatility=True,
                             drawdown=0.02, correlated=True)
    assert penalized["risk_pct"] == pytest.approx(base["risk_pct"] * 0.5 * 0.5 * 0.5)


def test_caps_bind_actual_notional_and_block_breached_rooms():
    competition = size_entry(config=config_with(), ctx=appendix_context(),
                             sl_bp=135.0, confidence=1.0, competition_room=0.02)
    assert competition["actual_notional"] == pytest.approx(2_000.0)
    assert competition["binding"] == "competition"

    capped = size_entry(config=config_with(probability__sizing__max_notional_usd=1000.0),
                        ctx=appendix_context(), sl_bp=135.0, confidence=1.0)
    assert capped["actual_notional"] == pytest.approx(1_000.0)
    assert capped["binding"] == "configured_notional_cap"

    breached = size_entry(config=config_with(), ctx=appendix_context(cash=1_000.0),
                          sl_bp=135.0, confidence=1.0)
    assert breached["blocked"] is True
    assert breached["binding"] == "cash_floor"


def test_sizing_blocks_a_floored_order_below_the_minimum_notional():
    # cash headroom $55, price $30: actual_notional clears the $50 minimum but
    # the one-share order itself ($30) does not — the executor would no-op.
    result = size_entry(config=config_with(),
                        ctx=appendix_context(price=30.0, cash=15_055.0),
                        sl_bp=135.0, confidence=1.0)
    assert result["quantity"] == 1
    assert result["blocked"] is True
    assert result["binding"] == "min_notional"
    assert "30.00" in result["blocked_reason"]
    assert "50.00" in result["blocked_reason"]


def test_competition_headroom_respects_position_and_single_stock_caps():
    rules = SimpleNamespace(max_positions=1, max_single_stock_pct=0.40)
    empty = SimpleNamespace(account=SimpleNamespace(equity=100_000.0), positions=())
    assert competition_headroom(rules, "NVDA", empty) == pytest.approx(0.40)
    held = SimpleNamespace(account=SimpleNamespace(equity=100_000.0),
                           positions=(SimpleNamespace(ticker="AMD", market_val=10_000.0),))
    assert competition_headroom(rules, "NVDA", held) == 0.0  # position cap full
    same = SimpleNamespace(account=SimpleNamespace(equity=100_000.0),
                           positions=(SimpleNamespace(ticker="NVDA", market_val=30_000.0),))
    assert competition_headroom(rules, "NVDA", same) == pytest.approx(0.10)


# -- proposal, record, validator ----------------------------------------------

def policy_record(store, *, decision_action="buy", sizing=None, **payload_kw) -> str:
    payload = Forecast(**forecast_payload(**payload_kw)).to_payload()
    rid = store.append("forecast", payload, producer="test", subject="NVDA")
    if decision_action == "buy":
        sizing = sizing or {"target_weight": 0.05, "blocked": False,
                            "actual_risk_usd": 67.5}
        decision = SimpleNamespace(action="buy",
                                   gates=[{"gate": "min_edge", "passed": True,
                                           "reason": ""}],
                                   ev={"ev_raw_r": 0.4, "ev_base_r": 0.14,
                                       "ev_calibrated_r": 0.27}, reasons=[])
        return record_policy(store, forecast_record_id=rid, decision=decision,
                             sizing=sizing, now=NOW)
    decision = SimpleNamespace(action="no-action",
                               gates=[{"gate": "min_edge", "passed": False,
                                       "reason": "low edge"}],
                               ev={}, reasons=["low edge"])
    return record_policy(store, forecast_record_id=rid, decision=decision,
                         sizing=None, now=NOW)


def validator_env(store):
    clock = Clock()
    config = config_with(strategy__engine="probability", probability__enabled=True)
    fake = FakeBroker(cash=10_000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}))
    session.connect()
    portfolio = PortfolioState(session, store, tickers=["NVDA"], stale_seconds=60,
                               now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    return validator, clock


def proposal_for(forecast_id, *, ticker="NVDA", target=0.05) -> Proposal:
    return Proposal(action="buy", ticker=ticker, target_weight=target,
                    thesis="t", thesis_evidence_ids=["e1"], invalidation="i",
                    horizon="4 bars", confidence=0.7, cited_evidence_ids=["e1"],
                    probability_forecast_id=forecast_id)


def proposal_raw(**kw) -> dict:
    base = {"geometry_hash": "geom-1", "screen_hash": "screen-1"}
    base.update(kw)
    return base


def test_probability_validator_accepts_a_deterministic_proposal():
    store = EvidenceStore()
    rid = policy_record(store)
    validator, clock = validator_env(store)
    assert validator._probability_entry_violations(
        proposal_raw(), proposal_for(rid), clock()) == []
    store.close()


def test_probability_validator_fails_closed_on_every_section_11_check():
    store = EvidenceStore()
    rid = policy_record(store)
    validator, clock = validator_env(store)

    def violations(proposal=None, raw=None):
        return validator._probability_entry_violations(
            raw or proposal_raw(), proposal or proposal_for(rid), clock())

    assert any("not found" in v for v in violations(proposal_for("missing")))
    assert any("not buy" in v for v in violations(
        proposal_for(policy_record(store, decision_action="no-action"))))
    assert any("ticker" in v for v in violations(proposal_for(rid, ticker="AMD")))
    assert any("deterministic sizing" in v for v in violations(
        proposal_for(rid, target=0.06)))
    assert any("geometry_hash" in v for v in violations(
        raw=proposal_raw(geometry_hash="geom-x")))
    assert any("screen_hash" in v for v in violations(
        raw=proposal_raw(screen_hash="screen-x")))

    stale_id = policy_record(store, as_of=to_utc_iso(NOW - timedelta(hours=2)))
    assert any("TTL" in v for v in
               validator._probability_entry_violations(
                   proposal_raw(), proposal_for(stale_id), clock()))

    bad_gate = policy_record(store)
    record = store.get(bad_gate)
    payload = {**record.payload, "gate_trace": [{"gate": "min_edge", "passed": False,
                                                 "reason": "low"}]}
    failed_id = store.append("forecast", payload, producer="test", subject="NVDA",
                             supersedes=record.id)
    assert any("gates not passed" in v for v in
               validator._probability_entry_violations(
                   proposal_raw(), proposal_for(failed_id), clock()))

    superseded = policy_record(store)
    store.append("forecast", store.get(superseded).payload, producer="test",
                 subject="NVDA", supersedes=superseded)
    assert any("superseded" in v for v in violations(proposal_for(superseded)))
    store.close()


def test_validator_requires_a_non_empty_gate_trace_on_buys():
    store = EvidenceStore()
    validator, clock = validator_env(store)
    payload = Forecast(**forecast_payload(
        action="buy", gate_trace=[],
        sizing={"target_weight": 0.05, "blocked": False})).to_payload()
    rid = store.append("forecast", payload, producer="test", subject="NVDA")
    violations = validator._probability_entry_violations(
        proposal_raw(), proposal_for(rid), clock())
    assert any("gate trace" in violation for violation in violations)
    store.close()


def test_validator_rejects_buy_forecasts_with_validation_issues():
    store = EvidenceStore()
    validator, clock = validator_env(store)
    payload = Forecast(**forecast_payload(
        action="buy",
        gate_trace=[{"gate": "parser", "passed": True, "reasons": []}],
        validation_issues=["unexpected forecast fields ['alpha']"],
        sizing={"target_weight": 0.05, "blocked": False})).to_payload()
    rid = store.append("forecast", payload, producer="test", subject="NVDA")
    violations = validator._probability_entry_violations(
        proposal_raw(), proposal_for(rid), clock())
    assert any("validation_issues" in violation for violation in violations)
    store.close()


def test_build_proposal_carries_forecast_ev_and_hashes():
    sizing = {"target_weight": 0.05, "blocked": False, "binding": "basket"}
    ev = {"ev_raw_r": 0.4, "ev_base_r": 0.14, "ev_calibrated_r": 0.27}
    proposal = build_proposal(forecast_id="f1", ticker="NVDA", sizing=sizing, ev=ev,
                              evidence_ids=["e1"], geometry_hash="geom-1",
                              screen_hash="screen-1", horizon_bars=4,
                              reference_price=100.0, confidence=0.7)
    Proposal(**{key: proposal[key] for key in (
        "action", "ticker", "target_weight", "thesis", "thesis_evidence_ids",
        "invalidation", "horizon", "confidence", "cited_evidence_ids",
        "reference_price", "probability_forecast_id")}).validate()
    assert proposal["probability_forecast_id"] == "f1"
    assert proposal["ev_calibrated_r"] == 0.27
    assert proposal["sizing"] == sizing
    assert proposal["geometry_hash"] == "geom-1"


# -- candidates + caps ---------------------------------------------------------

def row(ticker, basket, rank, percentile=90.0, *, eligible=True, blocked=False,
        persistence=2, **fields):
    return SimpleNamespace(ticker=ticker, basket=basket, rank=rank,
                           percentile=percentile, eligible=eligible,
                           blocked=blocked, persistence=persistence, **fields)


def test_overlay_reserves_one_slot_per_active_basket():
    cfg = config_with(probability__candidates__allocation_mode="overlay",
                      probability__candidates__max_forecasts_per_bar=3,
                      probability__candidates__basket_priority=[
                          "broad_etf", "low_vol", "high_vol"])
    rows = [row(f"ETF{i}", "broad_etf", i) for i in range(1, 6)]
    rows += [row("TSLA", "low_vol", 1), row("NVDA", "high_vol", 1)]
    chosen = select_candidates(rows, cfg, held_tickers={"NVDA"})
    assert [r.ticker for r in chosen] == ["ETF1", "TSLA", "NVDA"]


def test_overlay_caps_a_basket_at_its_share():
    cfg = config_with(probability__candidates__allocation_mode="overlay",
                      probability__candidates__max_forecasts_per_bar=5,
                      probability__candidates__basket_priority=["broad_etf", "low_vol"])
    rows = [row(f"ETF{i}", "broad_etf", i) for i in range(1, 6)]
    rows += [row("TSLA", "low_vol", 1)]
    chosen = select_candidates(rows, cfg)
    assert sum(r.basket == "broad_etf" for r in chosen) == 3  # ceil(5 / 2)
    assert "TSLA" in {r.ticker for r in chosen}


def test_overlay_never_selects_the_same_row_twice():
    cfg = config_with(probability__candidates__allocation_mode="overlay",
                      probability__candidates__max_forecasts_per_bar=5,
                      probability__candidates__basket_priority=["broad_etf", "low_vol"])
    rows = [row(f"ETF{i}", "broad_etf", i) for i in range(1, 6)]
    rows += [row("TSLA", "low_vol", 1)]
    report = select_with_coverage(rows, cfg)
    chosen = [r.ticker for r in report["candidates"]]
    assert len(chosen) == len(set(chosen))
    assert chosen.count("TSLA") == 1
    assert [r.ticker for r in report["deferred_rows"]] == ["ETF4", "ETF5"]


def test_deferred_rows_order_the_slot_backfill_queue():
    cfg = config_with(probability__candidates__allocation_mode="legacy",
                      probability__candidates__top_n=2,
                      probability__candidates__max_forecasts_per_bar=2,
                      probability__candidates__basket_priority=["high_vol", "broad_etf"])
    rows = [row("NVDA", "high_vol", 1), row("AMD", "high_vol", 2),
            row("SPY", "broad_etf", 1), row("QQQ", "broad_etf", 2)]
    report = select_with_coverage(rows, cfg)
    assert [r.ticker for r in report["candidates"]] == ["NVDA", "AMD"]
    assert [r.ticker for r in report["deferred_rows"]] == ["SPY", "QQQ"]


def test_overlay_skips_correlated_rows_by_cluster_then_sector():
    cfg = config_with(probability__candidates__allocation_mode="overlay",
                      probability__candidates__max_forecasts_per_bar=3,
                      probability__candidates__basket_priority=["high_vol"])
    rows = [row("NVDA", "high_vol", 1, cluster="semis_ai", sector="semiconductors"),
            row("AMD", "high_vol", 2, cluster="semis_ai", sector="semiconductors"),
            row("MU", "high_vol", 3, sector="semiconductors"),
            row("PLTR", "high_vol", 4, sector="technology")]
    assert [r.ticker for r in select_candidates(rows, cfg)] == ["NVDA", "PLTR"]


def test_overlay_readiness_can_outrank_a_better_rank():
    cfg = config_with(probability__candidates__allocation_mode="overlay",
                      probability__candidates__max_forecasts_per_bar=1,
                      probability__candidates__basket_priority=["broad_etf"])
    rows = [row("SPY", "broad_etf", 1), row("QQQ", "broad_etf", 2)]
    ready = {"QQQ": {"independent_windows": 60, "distinct_days": 20}}
    assert [r.ticker for r in
            select_candidates(rows, cfg, readiness=ready)] == ["QQQ"]


def test_candidate_selection_reports_coverage_source_and_deferred():
    cfg = config_with(probability__candidates__top_n=1,
                      probability__candidates__max_forecasts_per_bar=2,
                      probability__candidates__basket_priority=["high_vol"])
    rows = [row("NVDA", "high_vol", 1), row("AMD", "high_vol", 2),
            row("SPY", "broad_etf", 1)]
    report = select_with_coverage(rows, cfg)
    assert [r.ticker for r in report["candidates"]] == ["NVDA", "SPY"]
    assert report["coverage_warning"] is None
    assert report["entries_allowed"] is True
    assert report["source"] == "leaderboard"
    assert "AMD" in report["deferred"]

    empty = select_with_coverage([], cfg)
    assert empty["candidates"] == []
    assert empty["entries_allowed"] is False
    assert "coverage warning" in empty["coverage_warning"]

    all_rows = select_with_coverage(
        rows, config_with(probability__candidates__source="all"))
    assert all_rows["source"] == "all"
    assert {r.ticker for r in all_rows["candidates"]} == {"NVDA", "AMD", "SPY"}


def test_candidate_selection_pins_held_order_and_include_held_flag():
    cfg = config_with(probability__candidates__allocation_mode="legacy",
                      probability__candidates__top_n=2,
                      probability__candidates__basket_priority=["high_vol"])
    rows = [row("AMD", "high_vol", 1), row("NVDA", "high_vol", 2),
            row("TSLA", "high_vol", 7)]
    held = select_candidates(rows, cfg, held_tickers={"TSLA"})
    assert [r.ticker for r in held] == ["TSLA", "AMD", "NVDA"]  # held first
    without_held = select_candidates(
        rows, config_with(probability__candidates__top_n=2,
                          probability__candidates__basket_priority=["high_vol"],
                          probability__candidates__include_held=False),
        held_tickers={"TSLA"})
    assert [r.ticker for r in without_held] == ["AMD", "NVDA"]


def test_candidate_selection_pins_the_persistence_flag():
    cfg = config_with(probability__candidates__top_n=2,
                      probability__candidates__basket_priority=["high_vol"],
                      probability__candidates__require_persistence=True,
                      leaderboard__entry__consecutive_bars=3)
    rows = [row("AMD", "high_vol", 1)]
    assert select_candidates(rows, cfg) == []
    assert [r.ticker for r in
            select_candidates([row("AMD", "high_vol", 1, persistence=3)], cfg)
            ] == ["AMD"]


def test_candidate_selection_source_all_still_applies_the_total_cap():
    rows = [row(f"T{i}", "high_vol", i) for i in range(1, 7)]
    cfg = config_with(probability__candidates__source="all",
                      probability__candidates__max_forecasts_per_bar=2)
    assert len(select_candidates(rows, cfg)) == 2


def test_record_policy_supersedes_and_latest_returns_the_new_record():
    store = EvidenceStore()
    payload = Forecast(**forecast_payload()).to_payload()
    rid = store.append("forecast", payload, producer="test", subject="NVDA",
                       recorded_at=NOW)
    decision = SimpleNamespace(
        action="no-action",
        gates=[{"gate": "min_edge", "passed": False, "reason": "low edge"}],
        ev={}, reasons=["low edge"])
    new_id = record_policy(store, forecast_record_id=rid, decision=decision,
                           sizing=None, now=NOW)
    latest = store.latest("forecast", subject="NVDA")
    assert latest.id == new_id and latest.supersedes == rid
    assert store.is_superseded(rid)
    assert [record.id for record in store.query(type="forecast", subject="NVDA")
            ] == [new_id]
    assert [record.id for record in store.history("forecast", subject="NVDA")
            ] == [rid, new_id]
    store.close()


def test_entry_caps_enforce_session_open_bracket_and_leg_limits():
    store = EvidenceStore()
    now = Clock()()
    calendar = MarketCalendar()
    cfg = config_with(probability__sizing__max_entries_per_session=1,
                      probability__sizing__max_open_brackets=1,
                      probability__sizing__max_order_legs_per_session=1)
    trade = Trade(trade_id="t1", ticker="NVDA", side="buy", state="open",
                  entry_quantity=10, filled_quantity=10)
    store.append("trade", trade.to_payload(), producer="test", subject="t1",
                 recorded_at=now)
    store.append("order_intent", {"trade_id": "t1", "leg": "entry"},
                 producer="test", subject="coid-1", recorded_at=now)
    report = entry_caps_report(store, cfg, calendar, now)
    assert report["allowed"] is False
    assert any("max_entries_per_session 1 reached" in reason
               for reason in report["reasons"])
    assert any("max_open_brackets 1 reached" in reason
               for reason in report["reasons"])
    assert any("max_order_legs_per_session 1 reached" in reason
               for reason in report["reasons"])
    store.close()


def test_entry_caps_count_ledger_rows_and_expose_reasons():
    store = EvidenceStore()
    now = Clock()()
    config = config_with()
    calendar = MarketCalendar()
    trade = Trade(trade_id="t1", ticker="NVDA", side="buy", state="open",
                  entry_quantity=10, filled_quantity=10)
    store.append("trade", trade.to_payload(), producer="test", subject="t1",
                 recorded_at=now)
    store.append("order_intent", {"trade_id": "t1", "leg": "entry"},
                 producer="test", subject="coid-1", recorded_at=now)
    report = entry_caps_report(store, config, calendar, now)
    assert report["allowed"] is True
    assert report["open_brackets"] == 1 and report["session_trades"] == 1

    assert entry_caps_report(store, config, calendar, now,
                             bar_entries=1)["allowed"] is False
    assert any("max_entries_per_bar" in reason for reason in
               entry_caps_report(store, config, calendar, now,
                                 bar_entries=1)["reasons"])
    exhausted = entry_caps_report(store, config, calendar, now,
                                  token_remaining=0, broker_requests_ok=False)
    assert exhausted["allowed"] is False
    assert any("token budget" in reason for reason in exhausted["reasons"])
    assert any("broker request" in reason for reason in exhausted["reasons"])

    tight = entry_caps_report(store, config_with(), calendar, now)
    assert tight["allowed"] is True
    store.close()


def test_entry_caps_count_a_trade_by_its_opening_record():
    store = EvidenceStore()
    calendar = MarketCalendar()
    config = config_with()
    anchor = store.append("trade",
                          {"trade_id": "t-yday", "ticker": "SPY", "side": "buy",
                           "state": "open", "entry_quantity": 10.0,
                           "filled_quantity": 10.0},
                          producer="test", subject="t-yday",
                          recorded_at=NOW - timedelta(days=1))
    store.append("trade",
                 {"trade_id": "t-yday", "ticker": "SPY", "side": "buy",
                  "state": "closed", "entry_quantity": 10.0,
                  "filled_quantity": 10.0},
                 producer="test", subject="t-yday", supersedes=anchor,
                 recorded_at=NOW)
    report = entry_caps_report(store, config, calendar, NOW)
    assert report["open_brackets"] == 0
    assert report["session_trades"] == 0, \
        "a trade opened in a previous session must not consume today's entry budget"
    store.close()


def test_parser_accepts_the_reference_answer_shape():
    raw = {
        "long_bracket": {"type": "choice",
                         "probabilities": {"target_first": 0.41, "stop_first": 0.34,
                                           "neither": 0.25},
                         "choice": "target_first"},
        "direction": {"type": "noul", "noul": 0.57},
        "rationale": "evidence-backed",
        "cited_evidence_ids": ["ev-1"],
    }
    parsed, issues = validate_forecast(raw, evidence_ids={"ev-1"})
    assert issues == []
    assert parsed["long_bracket"]["choice"] == "target_first"
    assert parsed["direction"]["p"] == 0.57
