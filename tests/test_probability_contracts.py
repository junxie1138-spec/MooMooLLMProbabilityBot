"""S1 contracts: engine switch + v2 config, frozen record schemas, leg-aware
identity, adjustment epochs, and hash derivations (implementation plan v2 S1).
"""

from dataclasses import replace

import pytest

from moomoo_bot.bars import (
    bar_from_payload,
    bar_record_id,
    bar_to_payload,
    common_adjustment_epoch,
)
from moomoo_bot.config import (
    ConfigError,
    ConfigManager,
    ConfigSnapshot,
    research_cycle_enabled,
    validate_config,
)
from moomoo_bot.probability.hashes import fit_scope_hash, geometry_hash, screen_hash
from moomoo_bot.store import (
    LEGS,
    TRADE_TRANSITIONS,
    BaseRateSnapshot,
    CalibrationFit,
    Forecast,
    ForecastLabel,
    OrderIntent,
    Proposal,
    SchemaError,
    Trade,
    TradeTransition,
    derive_client_order_id,
    derive_leg_client_order_id,
)
from helpers import DAY, bar, config_with, store

NOW = "2026-11-16T15:30:00Z"


# -- S1.1 config: engine switch, full v2 block, mutual exclusion ----------------

def test_real_config_ships_the_full_v2_probability_block():
    snapshot = ConfigManager().current()
    for key in [
        "strategy.engine", "probability.enabled", "probability.bar_minutes",
        "probability.history_bars", "probability.bar_max_age_seconds",
        "probability.include_extended_hours", "probability.session_exit_buffer_minutes",
        "probability.candidates.source", "probability.candidates.top_n",
        "probability.candidates.include_held", "probability.candidates.require_persistence",
        "probability.candidates.max_forecasts_per_bar",
        "probability.candidates.basket_priority",
        "probability.bracket.mode", "probability.bracket.horizon_bars",
        "probability.bracket.sl_atr", "probability.bracket.reward_risk",
        "probability.bracket.min_sl_bp", "probability.bracket.max_sl_bp",
        "probability.bracket.max_cost_r", "probability.bracket.geometry_version",
        "probability.questions.version", "probability.questions.long_bracket",
        "probability.questions.direction", "probability.questions.return_distribution",
        "probability.questions.big_move", "probability.questions.setup_quality",
        "probability.questions.short_bracket", "probability.questions.mean_reversion",
        "probability.questions.symmetrize",
        "probability.forecaster.agent", "probability.forecaster.timeout_seconds",
        "probability.forecaster.retries", "probability.forecaster.repairs",
        "probability.forecaster.max_concurrent", "probability.forecaster.max_requests_per_hour",
        "probability.forecaster.prompt_version", "probability.forecaster.model",
        "probability.calibration.min_independent_windows",
        "probability.calibration.min_effective_days", "probability.calibration.prior_w",
        "probability.calibration.refit_seconds", "probability.calibration.min_new_labels",
        "probability.calibration.drift_action", "probability.calibration.objective",
        "probability.calibration.min_model_contribution_r",
        "probability.calibration.bootstrap", "probability.calibration.bootstrap_samples",
        "probability.calibration.rolling_days",
        "probability.policy.min_edge_r", "probability.policy.direction_margin",
        "probability.policy.require_base_rates",
        "probability.policy.require_validated_skill",
        "probability.sizing.risk_per_trade_pct", "probability.sizing.confidence_clip",
        "probability.sizing.high_volatility_multiplier",
        "probability.sizing.drawdown_multiplier",
        "probability.sizing.drawdown_throttle_pct",
        "probability.sizing.correlation_method", "probability.sizing.max_open_brackets",
        "probability.sizing.max_entries_per_bar", "probability.sizing.max_entries_per_session",
        "probability.sizing.max_order_legs_per_session",
        "probability.sizing.max_notional_usd",
        "probability.costs.entry_bp", "probability.costs.target_exit_bp",
        "probability.costs.stop_exit_bp", "probability.costs.time_exit_bp",
        "probability.costs.measured_min_trades", "probability.costs.refresh_seconds",
        "probability.labels.same_session_only", "probability.labels.contiguous_only",
        "probability.labels.exclude_halts", "probability.labels.exclude_missing_bars",
        "probability.labels.tie_policy", "probability.labels.gap_fill_policy",
        "probability.labels.adjustment_epoch_required",
        "probability.execution.protection_mode", "probability.execution.entry_mode",
        "probability.execution.max_entry_slip_bp",
        "probability.execution.managed_exit_interval_seconds",
        "probability.execution.stop_exit_slip_bp",
        "probability.execution.exit_chase_step_bp",
        "probability.execution.exit_chase_max_bp", "probability.execution.time_stop",
        "probability.execution.allow_overnight_positions",
        "probability.execution.native_capability_required",
        "orchestrator.research_cycle.enabled",
    ]:
        assert snapshot.get(key, "MISSING") != "MISSING", f"missing v2 config key {key}"


def test_entry_modes_are_mutually_exclusive(tmp_path):
    with pytest.raises(ConfigError):
        validate_config({"strategy": {"engine": "probability"},
                         "probability": {"enabled": False}})
    with pytest.raises(ConfigError):
        validate_config({"strategy": {"engine": "leaderboard"},
                         "probability": {"enabled": True}})
    with pytest.raises(ConfigError):
        validate_config({"strategy": {"engine": "moon"}, "probability": {"enabled": False}})
    with pytest.raises(ConfigError):
        validate_config({"strategy": {"engine": "probability"},
                         "probability": {"enabled": "yes"}})
    validate_config({"strategy": {"engine": "leaderboard"}, "probability": {"enabled": False}})
    validate_config({"strategy": {"engine": "probability"}, "probability": {"enabled": True}})
    # keys are optional in minimal configs, which stay leaderboard-only
    validate_config({})

    good = tmp_path / "good.yaml"
    good.write_text("strategy:\n  engine: probability\nprobability:\n  enabled: true\n",
                    encoding="utf-8")
    assert ConfigManager(good).current().get("strategy.engine") == "probability"

    bad = tmp_path / "bad.yaml"
    bad.write_text("strategy:\n  engine: probability\nprobability:\n  enabled: false\n",
                   encoding="utf-8")
    with pytest.raises(ConfigError):
        ConfigManager(bad)


def test_research_cycle_default_is_off_in_probability_mode():
    leaderboard = config_with()
    assert research_cycle_enabled(leaderboard) is True  # explicit true in the shipped file
    unset = config_with(strategy__engine="leaderboard", probability__enabled=False)
    values = unset.values
    values.pop("orchestrator")
    assert research_cycle_enabled(ConfigSnapshot(values)) is True
    values["strategy"] = {"engine": "probability"}
    values["probability"] = {"enabled": True}
    assert research_cycle_enabled(ConfigSnapshot(values)) is False
    values["orchestrator"] = {"research_cycle": {"enabled": True}}
    assert research_cycle_enabled(ConfigSnapshot(values)) is True


# -- S1.2 record schemas: frozen fields and store round-trip --------------------

def sample_forecast(**kw) -> Forecast:
    base = dict(
        ticker="NVDA", as_of=NOW, rank=1, percentile=99.0, basket="high_vol",
        screen_hash="screen-1", question_set_version="equity-v2.0",
        forecaster_version="v1", geometry_hash="geom-1",
        cost_snapshot={"entry_bp": 5.5}, raw_answers={"direction": {"up": 0.6}},
        parsed_answers={"direction": {"up": 0.6}}, validation_issues=[],
        calibration_scope={"question": "long_bracket"}, calibration_weights={"w_model": 0.5},
        gate_trace=[{"gate": "base_rates", "passed": True}],
        leaderboard_row={"ticker": "NVDA", "rank": 1, "score": 0.91},
        bracket_mode="atr", sl_bp=135.0, tp_bp=202.5, horizon_bars=4,
        horizon_minutes=60, reward_risk=1.5, adjustment_epoch=0,
        session_date="2026-11-16", action="no-action",
        evidence_ids=["e1"],
    )
    base.update(kw)
    return Forecast(**base)


def sample_label(**kw) -> ForecastLabel:
    base = dict(forecast_id="f1", session_date="2026-11-16", adjustment_epoch=0,
                outcome="target_first", direction="up", return_pct=0.004,
                mfe=0.005, mae=-0.001, realized_r=1.2)
    base.update(kw)
    return ForecastLabel(**base)


def sample_base_rate(**kw) -> BaseRateSnapshot:
    base = dict(
        ticker="NVDA", as_of=NOW, geometry_hash="geom-1", horizon_bars=4,
        sl_bp=135.0, tp_bp=202.5, adjustment_epoch=0, source_history_hash="src-1",
        valid_windows=10, independent_windows=10, distinct_days=2,
        raw_counts={"target_first": 4, "stop_first": 3, "neither": 3},
        probabilities={"target_first": 5 / 13, "stop_first": 4 / 13, "neither": 4 / 13},
    )
    base.update(kw)
    return BaseRateSnapshot(**base)


def sample_fit(**kw) -> CalibrationFit:
    base = dict(
        question="long_bracket", forecaster_version="v1", horizon_bars=4,
        geometry_hash="geom-1", screen_hash="screen-1", scope_hash="fit-1",
        fitted_at=NOW, objective="llm_skill", w_model=0.4, prior_w=0.5,
        n_windows=80, effective_days=22, brier_model=0.61, brier_base=0.65,
        brier_blended=0.62, weight_ci=[0.2, 0.6],
    )
    base.update(kw)
    return CalibrationFit(**base)


def sample_trade(**kw) -> Trade:
    base = dict(
        trade_id="t1", ticker="NVDA", side="buy", state="open", decision_id="d1",
        forecast_id="f1", entry_quantity=27, filled_quantity=27, entry_price=180.0,
        actual_risk_usd=67.5, planned_stop=177.57, planned_target=183.64,
        actual_stop=177.57, actual_target=183.64, horizon_bars=4,
        deadline=NOW, session_date="2026-11-16", protection_mode="managed",
        trigger_basis="last",
        leg_client_ids={"entry": derive_leg_client_order_id("t1", "entry", 1),
                        "stop": derive_leg_client_order_id("t1", "stop", 1)},
    )
    base.update(kw)
    return Trade(**base)


def test_six_v2_record_types_round_trip_through_the_store():
    st = store()
    records = [
        ("forecast", sample_forecast(), "NVDA", None),
        ("forecast_label", sample_label(), "f1", None),
        ("base_rate_snapshot", sample_base_rate(), "NVDA", None),
        ("calibration_fit", sample_fit(), "geom-1", None),
        ("trade", sample_trade(state="opening"), "t1", "t1"),
        ("trade_transition",
         TradeTransition("t1", "opening", "open", "execution", "entry filled"), None, None),
    ]
    for rtype, obj, subject, record_id in records:
        payload = obj.to_payload()
        rid = st.append(rtype, payload, producer="test", subject=subject, id=record_id)
        rec = st.get(rid)
        assert rec.type == rtype and rec.schema_version == 1
        assert rec.payload == payload
        if rtype == "trade_transition":
            assert rec.subject == "t1"  # defaults to trade_id
    # the same supersede rules apply to the additive types
    first = st.append("forecast", sample_forecast().to_payload(), producer="test",
                      subject="NVDA")
    second = st.append("forecast", sample_forecast(action="buy", sizing={"quantity": 27}).to_payload(),
                       producer="test", subject="NVDA", supersedes=first)
    assert st.latest("forecast", "NVDA").id == second
    st.close()


def test_forecast_payload_carries_all_section_13_2_fields():
    payload = sample_forecast().to_payload()
    assert {
        "ticker", "as_of", "rank", "percentile", "basket", "screen_hash",
        "state_features_id", "question_set_version", "forecaster_version",
        "geometry_hash", "cost_snapshot", "base_rate_snapshot_id", "base_rates",
        "raw_answers", "parsed_answers", "validation_issues", "calibration_scope",
        "calibration_weights", "ev_raw_r", "ev_base_r", "ev_calibrated_r",
        "gate_trace", "action", "sizing", "decision_id", "evidence_ids",
        "leaderboard_row",
    } <= set(payload)
    with pytest.raises(SchemaError):
        sample_forecast(action="buy").validate()  # buy without sizing
    with pytest.raises(SchemaError):
        sample_forecast(percentile=140).validate()


def test_forecast_geometry_and_session_fields_are_required_and_validated():
    from dataclasses import MISSING, fields

    payload = sample_forecast().to_payload()
    assert {
        "bracket_mode", "sl_bp", "tp_bp", "horizon_bars", "horizon_minutes",
        "reward_risk", "adjustment_epoch", "session_date",
    } <= set(payload)
    declared = {f.name: f for f in fields(Forecast)}
    for name in ("leaderboard_row", "bracket_mode", "sl_bp", "tp_bp", "horizon_bars",
                 "horizon_minutes", "reward_risk", "adjustment_epoch", "session_date"):
        assert declared[name].default is MISSING, name
        assert declared[name].default_factory is MISSING, name
    for kw in (dict(leaderboard_row="row"),
               dict(bracket_mode=""), dict(bracket_mode=7),
               dict(sl_bp=0.0), dict(sl_bp="135"), dict(tp_bp=-1.0),
               dict(horizon_bars=0), dict(horizon_bars=True), dict(horizon_bars="4"),
               dict(horizon_minutes=0), dict(horizon_minutes=True),
               dict(reward_risk=0.0), dict(adjustment_epoch=-1),
               dict(adjustment_epoch=True), dict(session_date="20261116"),
               dict(session_date="2026-W47-1"), dict(session_date="16/11/2026"),
               dict(rank=True), dict(ev_raw_r=True)):
        with pytest.raises(SchemaError):
            sample_forecast(**kw).validate()


def test_label_payload_carries_all_section_13_3_fields():
    assert {
        "forecast_id", "outcome", "direction", "return_pct", "mfe", "mae",
        "realized_r", "ambiguous", "gap_through", "effective_fill_price",
        "session_date", "adjustment_epoch", "unlabelable", "reason",
    } <= set(sample_label().to_payload())
    with pytest.raises(SchemaError):
        sample_label(unlabelable=True).validate()  # no reason
    with pytest.raises(SchemaError):
        sample_label(gap_through=True).validate()  # no effective fill price
    sample_label(unlabelable=True, reason="halt", outcome=None, direction=None,
                 return_pct=None, mfe=None, mae=None, realized_r=None).validate()


def test_labelable_labels_require_every_measurement():
    for name in ("return_pct", "mfe", "mae", "realized_r"):
        with pytest.raises(SchemaError):
            sample_label(**{name: None}).validate()
        with pytest.raises(SchemaError):
            sample_label(**{name: "1.0"}).validate()
    with pytest.raises(SchemaError):
        sample_label(realized_r=True).validate()


def test_unlabelable_labels_carry_no_outcome_or_measurements():
    # measurements/direction still set on an unlabelable label
    with pytest.raises(SchemaError):
        sample_label(unlabelable=True, reason="halt", outcome=None, direction=None).validate()
    with pytest.raises(SchemaError):
        sample_label(unlabelable=True, reason="halt", outcome=None).validate()
    with pytest.raises(SchemaError):
        sample_label(unlabelable=True, reason="halt", outcome=None, direction=None,
                     return_pct=None, mfe=None, mae=None, realized_r=None,
                     effective_fill_price=100.0).validate()
    with pytest.raises(SchemaError):
        sample_label(unlabelable=True, outcome=None, direction=None,
                     return_pct=None, mfe=None, mae=None, realized_r=None).validate()  # no reason
    sample_label(unlabelable=True, reason="halt", outcome=None, direction=None,
                 return_pct=None, mfe=None, mae=None, realized_r=None).validate()


def test_label_flags_are_bool_and_session_date_is_canonical():
    for name in ("ambiguous", "gap_through", "unlabelable"):
        with pytest.raises(SchemaError):
            sample_label(**{name: "yes"}).validate()
        with pytest.raises(SchemaError):
            sample_label(**{name: 1}).validate()
    for session_date in ("20261116", "2026-W47-1", "2026-11-16Z", "16/11/2026"):
        with pytest.raises(SchemaError):
            sample_label(session_date=session_date).validate()
    sample_label(gap_through=True, effective_fill_price=101.25).validate()
    with pytest.raises(SchemaError):
        sample_label(gap_through=True, effective_fill_price=0).validate()


def test_base_rate_and_calibration_validation():
    sample_base_rate().validate()
    with pytest.raises(SchemaError):
        sample_base_rate(probabilities={"target_first": 0.5, "stop_first": 0.6,
                                        "neither": 0.1}).validate()
    with pytest.raises(SchemaError):
        sample_base_rate(entry_blocked=True).validate()  # reasons missing
    sample_fit().validate()
    with pytest.raises(SchemaError):
        sample_fit(w_model=1.2).validate()
    with pytest.raises(SchemaError):
        sample_fit(objective="vibes").validate()


def test_base_rate_and_fit_numeric_types_raise_schema_error_not_type_error():
    for kw in (dict(horizon_bars="4"), dict(horizon_bars=True), dict(horizon_bars=0),
               dict(sl_bp="135"), dict(sl_bp=True), dict(tp_bp=0),
               dict(adjustment_epoch=True), dict(valid_windows=True),
               dict(distinct_days="2")):
        with pytest.raises(SchemaError):
            sample_base_rate(**kw).validate()
    with pytest.raises(SchemaError):
        sample_base_rate(raw_counts={"target_first": True, "stop_first": 3,
                                     "neither": 3}).validate()
    with pytest.raises(SchemaError):
        sample_base_rate(probabilities={"target_first": True, "stop_first": False,
                                        "neither": False}).validate()
    with pytest.raises(SchemaError):
        sample_base_rate(probabilities={"target_first": "0.4", "stop_first": 0.35,
                                        "neither": 0.25}).validate()
    for kw in (dict(horizon_bars="4"), dict(horizon_bars=True), dict(n_windows=True),
               dict(n_windows="80"), dict(effective_days=True), dict(w_model=True),
               dict(prior_w=False), dict(weight_ci=["a", "b"]),
               dict(weight_ci=[0.6, 0.2]), dict(weight_ci=[0.2])):
        with pytest.raises(SchemaError):
            sample_fit(**kw).validate()


def test_trade_payload_carries_all_section_13_4_fields():
    assert {
        "trade_id", "decision_id", "forecast_id", "ticker", "side",
        "entry_quantity", "filled_quantity", "entry_price", "actual_risk_usd",
        "planned_stop", "planned_target", "actual_stop", "actual_target",
        "horizon_bars", "deadline", "session_date", "protection_mode",
        "trigger_basis", "leg_client_ids", "exit_reason", "exit_price", "fees",
        "slippage", "realized_pnl", "realized_r", "state",
    } <= set(sample_trade().to_payload())
    with pytest.raises(SchemaError):
        sample_trade(filled_quantity=30).validate()
    with pytest.raises(SchemaError):
        sample_trade(leg_client_ids={"profits": "x"}).validate()
    TradeTransition("t1", "open", "closing", "risk", "drawdown").validate()
    with pytest.raises(SchemaError):
        TradeTransition("t1", "closed", "opening", "execution", "no").validate()


def test_trade_rejects_impossible_prices_risk_session_and_leg_ids():
    for kw in (dict(entry_price=0.0), dict(entry_price=-5.0),
               dict(planned_stop=-1.0), dict(planned_target=0),
               dict(actual_stop=-1.0), dict(actual_target=0.0),
               dict(exit_price=-2.0), dict(actual_risk_usd=-1.0),
               dict(entry_price=True), dict(session_date="not-a-date"),
               dict(session_date="20261116"), dict(leg_client_ids={"entry": ""}),
               dict(leg_client_ids={"entry": 7}), dict(horizon_bars="4"),
               dict(horizon_bars=0), dict(horizon_bars=True),
               dict(entry_quantity=True)):
        with pytest.raises(SchemaError):
            sample_trade(**kw).validate()
    # losses are legitimate: fees/slippage/PnL/R may be negative, risk may be 0
    sample_trade(fees=-1.5, slippage=-0.2, realized_pnl=-3.0, realized_r=-0.4,
                 actual_risk_usd=0.0).validate()


def test_trade_state_machine_matches_prd_section_12_3():
    assert TRADE_TRANSITIONS["open"] == frozenset({"closing", "error", "unknown"})
    TradeTransition("t1", "opening", "cancelled", "operator", "kill").validate()
    with pytest.raises(SchemaError):
        TradeTransition("t1", "open", "cancelled", "operator", "kill").validate()
    TradeTransition("t1", "error", "open", "reconciler", "resolved").validate()
    TradeTransition("t1", "unknown", "closed", "reconciler", "resolved").validate()


def test_calibration_objectives_are_exported():
    import moomoo_bot.store as store_pkg

    assert store_pkg.CALIBRATION_OBJECTIVES == ("llm_skill", "base_rate")
    assert "CALIBRATION_OBJECTIVES" in store_pkg.__all__


def test_proposal_probability_forecast_id_must_be_a_nonempty_string():
    base = dict(action="buy", ticker="NVDA", target_weight=0.1, thesis="t",
                thesis_evidence_ids=["e1"], invalidation="i", horizon="h",
                confidence=0.5)
    for bad in (42, "", True):
        with pytest.raises(SchemaError):
            Proposal(**base, probability_forecast_id=bad).validate()
    Proposal(**base, probability_forecast_id=None).validate()
    Proposal(**base, probability_forecast_id="f1").validate()


# -- S1.3 leg-aware identity -----------------------------------------------------

def intent(**kw) -> OrderIntent:
    base = dict(
        intent_id="i1", decision_id="d1", ticker="NVDA", side="buy", quantity=10,
        order_type="market", limit_price=None,
        client_order_id=derive_client_order_id("d1", 1),
        portfolio_state_version=3, reference_price=100.0,
        expires_at="2026-11-17T15:00:00Z", attempt=1,
    )
    base.update(kw)
    return OrderIntent(**base)


def test_leg_client_ids_are_unique_deterministic_and_legacy_safe():
    ids = {derive_leg_client_order_id("t1", leg, 1) for leg in LEGS}
    assert len(ids) == len(LEGS)
    assert derive_leg_client_order_id("t1", "stop", 1) == derive_leg_client_order_id("t1", "stop", 1)
    assert derive_leg_client_order_id("t1", "stop", 1) != derive_leg_client_order_id("t1", "stop", 2)
    assert derive_leg_client_order_id("t1", "stop", 1) != derive_leg_client_order_id("t2", "stop", 1)
    assert derive_leg_client_order_id("d1", "entry", 1) != derive_client_order_id("d1", 1)
    assert all(leg_id.startswith("moo-") and len(leg_id) == 28 for leg_id in ids)


def test_bracket_leg_intent_validates_with_leg_aware_client_id():
    cid = derive_leg_client_order_id("t1", "stop", 1)
    intent(trade_id="t1", leg="stop", side="sell", quantity=27, client_order_id=cid,
           protection_mode="managed", reduce_only=True).validate()


def test_legacy_id_on_a_bracket_leg_is_rejected():
    cid = derive_leg_client_order_id("t1", "stop", 1)
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="stop", side="sell", protection_mode="managed",
               client_order_id=cid.replace("moo-", "mop-")).validate()


def test_real_legacy_client_id_on_a_bracket_leg_is_rejected():
    # derive_client_order_id('d1', 1) is the REAL id a legacy executor would
    # reuse for the bracket leg; well-formed but wrong derivation (§12.3).
    legacy = derive_client_order_id("d1", 1)
    with pytest.raises(SchemaError, match="derive_leg_client_order_id"):
        intent(trade_id="t1", leg="stop", side="sell", protection_mode="managed",
               client_order_id=legacy, reduce_only=True).validate()


def test_leg_without_a_trade_is_rejected():
    cid = derive_leg_client_order_id("t1", "stop", 1)
    with pytest.raises(SchemaError):
        intent(leg="stop", side="sell", client_order_id=cid).validate()


def test_bracket_linkage_without_a_trade_is_rejected():
    with pytest.raises(SchemaError):
        intent(trigger_price=95.0, trigger_basis="last").validate()
    with pytest.raises(SchemaError):
        intent(protection_mode="managed").validate()


def test_trigger_price_without_basis_is_rejected():
    cid = derive_leg_client_order_id("t1", "stop", 1)
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="stop", side="sell", client_order_id=cid,
               protection_mode="native", trigger_price=177.57).validate()


def test_protection_mode_gating_for_bracket_intents():
    stop_id = derive_leg_client_order_id("t1", "stop", 1)
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="stop", side="sell", client_order_id=stop_id,
               reduce_only=True).validate()  # protection_mode missing
    intent(trade_id="t1", leg="stop", side="sell", client_order_id=stop_id,
           protection_mode="native", trigger_price=177.57, trigger_basis="last",
           reduce_only=True).validate()
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="stop", side="sell", client_order_id=stop_id,
               protection_mode="native", reduce_only=True).validate()
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="stop", side="sell", client_order_id=stop_id,
               protection_mode="managed", trigger_price=177.57,
               trigger_basis="last", reduce_only=True).validate()


def test_reduce_only_buy_and_unknown_protection_are_rejected():
    with pytest.raises(SchemaError):
        intent(reduce_only=True).validate()
    with pytest.raises(SchemaError):
        intent(trade_id="t1", leg="entry",
               client_order_id=derive_leg_client_order_id("t1", "entry", 1),
               protection_mode="auto").validate()
    intent().validate()  # legacy entry intents keep validating unchanged
    intent(side="sell", reduce_only=True).validate()  # legacy reduce-only sells stay valid


def test_intent_numeric_and_flag_type_discipline():
    with pytest.raises(SchemaError):
        intent(quantity=True).validate()
    with pytest.raises(SchemaError):
        intent(attempt=True).validate()
    with pytest.raises(SchemaError):
        intent(side="sell", reduce_only="false").validate()
    with pytest.raises(SchemaError):
        intent(portfolio_state_version=True).validate()
    with pytest.raises(SchemaError):
        derive_client_order_id("d1", True)
    with pytest.raises(SchemaError):
        derive_leg_client_order_id("t1", "stop", True)


# -- S1.4 adjustment epochs ------------------------------------------------------

def test_bar_identity_and_payload_include_the_adjustment_epoch():
    original = bar("NVDA", DAY.replace(hour=10), close=100.0)
    epoch_one = replace(original, adjustment_epoch=1)
    assert bar_record_id("NVDA", original.end, 1) == bar_record_id(
        "NVDA", original.end, 1, 0)  # epoch 0 keeps the pre-v2 id
    assert bar_record_id("NVDA", original.end, 1, 1) != bar_record_id("NVDA", original.end, 1)
    restored = bar_from_payload(bar_to_payload(epoch_one, autype=1))
    assert restored.adjustment_epoch == 1
    assert restored == epoch_one
    assert bar_from_payload(bar_to_payload(original, autype=1)).adjustment_epoch == 0


def test_windows_cannot_cross_epochs():
    a = bar("NVDA", DAY.replace(hour=10), close=100.0)
    b = bar("NVDA", DAY.replace(hour=10, minute=15), close=100.0)
    assert common_adjustment_epoch([a, b]) == 0
    assert common_adjustment_epoch([a, replace(b, adjustment_epoch=1)]) is None
    assert common_adjustment_epoch([]) is None


# -- S1.5 hash derivations -------------------------------------------------------

GEOMETRY = dict(bracket_mode="atr", sl_bp=135.0, tp_bp=202.5, horizon_bars=4,
                horizon_minutes=60, reward_risk=1.5, geometry_version="equity-atr-v1")
SCREEN = dict(source="leaderboard", top_n=5, require_persistence=False, include_held=True,
              basket_priority=["broad_etf", "low_vol", "high_vol"],
              leaderboard_weights={"high_vol": {"conformity": 0.25, "news": 0.45, "momentum": 0.3}},
              eligibility={"max_spread_bps": 25, "min_addv_usd": 20000000},
              baskets={"high_vol": ["NVDA", "AMD"], "broad_etf": ["SPY"]})


def test_hashes_are_stable_and_scope_sensitive():
    assert geometry_hash(**GEOMETRY) == geometry_hash(**GEOMETRY)
    assert geometry_hash(**GEOMETRY) != geometry_hash(**{**GEOMETRY, "sl_bp": 140.0})
    assert screen_hash(**SCREEN) == screen_hash(**SCREEN)
    # dict insertion order never changes the hash
    reordered = dict(reversed(list(SCREEN.items())))
    assert screen_hash(**reordered) == screen_hash(**SCREEN)
    assert screen_hash(**SCREEN) != screen_hash(**{**SCREEN, "top_n": 6})
    assert screen_hash(**SCREEN) != screen_hash(**{**SCREEN, "source": "all"})
    fit = dict(question="long_bracket", forecaster_version="v1", horizon_bars=4,
               geometry_hash=geometry_hash(**GEOMETRY), screen_hash=screen_hash(**SCREEN))
    assert fit_scope_hash(**fit) == fit_scope_hash(**fit)
    assert fit_scope_hash(**fit) != fit_scope_hash(**{**fit, "horizon_bars": 2})
    assert fit_scope_hash(**fit) != fit_scope_hash(**{**fit, "forecaster_version": "v2"})


# -- demo boundary ---------------------------------------------------------------

def test_s1_demo_boundary():
    # probability-mode config loads
    values = config_with().values
    values["strategy"] = {"engine": "probability"}
    values["probability"] = dict(values["probability"], enabled=True)
    validate_config(values)
    # all six record types round-trip (covered above), and a bracket leg's intent
    # validates with a distinct leg-aware client ID
    entry = derive_leg_client_order_id("t9", "entry", 1)
    stop = derive_leg_client_order_id("t9", "stop", 1)
    assert entry != stop
    intent(trade_id="t9", leg="entry", client_order_id=entry,
           protection_mode="managed").validate()
    intent(trade_id="t9", leg="stop", side="sell", quantity=10,
           client_order_id=stop, protection_mode="managed",
           reduce_only=True).validate()
