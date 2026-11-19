"""S4 — probability forecaster: contract, strict parser, context, dispatch,
persistence (implementation plan v2 S4, PRD §7)."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from moomoo_bot.clock import to_utc_iso
from moomoo_bot.interpret import AgentError
from moomoo_bot.probability.forecaster import (
    ConcurrencyGuard,
    ForecastError,
    ForecastRequest,
    ForecastRunner,
    bar_features,
    build_context,
    recent_evidence,
)
from moomoo_bot.probability.geometry import Geometry
from moomoo_bot.probability.parser import forecast_is_tradeable, validate_forecast
from helpers import DAY, config_with, store

REPO = Path(__file__).resolve().parents[1]

GOOD = {
    "long_bracket": {"type": "choice",
                     "probabilities": {"target_first": 0.41, "stop_first": 0.34,
                                       "neither": 0.25},
                     "choice": "target_first"},
    "direction": {"type": "noul", "noul": 0.57},
    "rationale": "Evidence-backed paragraph.",
    "cited_evidence_ids": ["ev-1"],
}


class Clock:
    def __init__(self, value=DAY.replace(hour=11, minute=0)):
        self.value = value

    def __call__(self):
        return self.value


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def dispatch(self, role, task, context, timeout):
        self.calls.append({"role": role, "task": task, "context": context,
                           "timeout": timeout})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 40


def geometry() -> Geometry:
    return Geometry(
        bracket_mode="atr", sl_bp=150.0, tp_bp=225.0, horizon_bars=4,
        horizon_minutes=60, reward_risk=1.5, geometry_version="equity-atr-v1",
        geometry_hash="geom-abc", atr=1.5, atr_pct=1.0, sessions_used=10,
        adjustment_epoch=0,
        cost_snapshot={"entry_bp": 5.5, "target_exit_bp": 2.0,
                       "stop_exit_bp": 10.0, "time_exit_bp": 4.0,
                       "source": "configured"})


def request(**kw) -> ForecastRequest:
    base = dict(
        ticker="NVDA", rank=1, percentile=99.0, basket="high_vol",
        leaderboard_row={"ticker": "NVDA", "rank": 1, "score": 0.91},
        geometry=geometry(), screen_hash="screen-abc",
        base_rates={"target_first": 0.4, "stop_first": 0.35, "neither": 0.25},
        base_rate_snapshot_id="br-1", question_set_version="equity-v2.0",
        forecaster_version="v1", session_date="2026-11-16",
        evidence_ids=["ev-1"],
        evidence=[{"id": "ev-1", "summary": "guidance raised", "as_of": "2026-11-16T15:00:00Z"}],
        bar_features={"bars": 370, "last_close": 100.0},
        portfolio_facts={"equity": 100_000.0, "cash": 60_000.0, "current_weight": 0.0},
        config_snapshot={"hash": "cfg-1", "values": {"risk": {"max_position_pct": 0.25}}},
        calibration_scope={"question": "long_bracket"}, calibration_weights={"w_model": 0.5},
    )
    base.update(kw)
    return ForecastRequest(**base)


def runner(transport, *, cfg=None, st=None, clock=None) -> ForecastRunner:
    cfg = cfg or config_with(probability__forecaster__retries=0)
    return ForecastRunner(st or store(), cfg, transport, now=clock or Clock())


# -- contract ------------------------------------------------------------------

def test_forecast_schema_exists_in_both_agent_and_runtime_contracts():
    agent = REPO / "qoder-agents" / "contracts" / "probability_forecast.schema.json"
    runtime = REPO / "src" / "moomoo_bot" / "contracts" / "probability_forecast.schema.json"
    assert agent.read_text(encoding="utf-8") == runtime.read_text(encoding="utf-8")
    validator = Draft202012Validator(json.loads(agent.read_text(encoding="utf-8")))
    validator.validate(GOOD)
    for invalid in (
        {**GOOD, "action": "buy"},
        {**GOOD, "target_weight": 0.1},
        {k: v for k, v in GOOD.items() if k != "direction"},
        {**GOOD, "direction": {"type": "noul", "noul": 1.5}},
        {**GOOD, "long_bracket": {**GOOD["long_bracket"], "choice": "up"}},
    ):
        with pytest.raises(Exception):
            validator.validate(invalid)


def test_parser_rejects_every_malformed_variant_without_coercion():
    cases = {
        "missing": {k: v for k, v in GOOD.items() if k != "long_bracket"},
        "unknown option": {**GOOD, "long_bracket": {
            **GOOD["long_bracket"],
            "probabilities": {"target_first": 0.5, "stop_first": 0.3, "neither": 0.15,
                              "big_move": 0.05}}},
        "non-finite": {**GOOD, "long_bracket": {
            **GOOD["long_bracket"],
            "probabilities": {"target_first": float("nan"), "stop_first": 0.5,
                              "neither": 0.5}}},
        "out of range": {**GOOD, "direction": {"type": "noul", "noul": 1.2}},
        "non-summing": {**GOOD, "long_bracket": {
            **GOOD["long_bracket"],
            "probabilities": {"target_first": 0.6, "stop_first": 0.6, "neither": 0.1}}},
        "non-argmax": {**GOOD, "long_bracket": {**GOOD["long_bracket"], "choice": "stop_first"}},
        "sizing field": {**GOOD, "target_weight": 0.1, "action": "buy"},
        "answer extra field": {**GOOD, "long_bracket": {**GOOD["long_bracket"],
                                                       "quantity": 10}},
        "direction extra field": {**GOOD, "direction": {"type": "noul", "noul": 0.5,
                                                        "action": "buy"}},
        "bad type": {**GOOD, "long_bracket": {**GOOD["long_bracket"], "type": "noul"}},
        "missing rationale": {k: v for k, v in GOOD.items() if k != "rationale"},
        "unknown evidence": {**GOOD, "cited_evidence_ids": ["foreign"]},
    }
    for name, raw in cases.items():
        parsed, issues = validate_forecast(raw, evidence_ids={"ev-1"})
        assert issues, name
        assert not forecast_is_tradeable(parsed, issues), name
        if name in ("non-argmax", "non-summing", "non-finite", "answer extra field"):
            assert "long_bracket" not in parsed, name  # never coerced


# -- runner --------------------------------------------------------------------

def test_good_forecast_is_parsed_and_persisted_as_no_action():
    st = store()
    transport = ScriptedTransport(GOOD)
    cfg = config_with(probability__forecaster__retries=0)
    outcome = runner(transport, cfg=cfg, st=st).run(request())
    assert outcome.tradeable is True and outcome.issues == []
    assert transport.calls[0]["role"] == "probability_forecaster"
    assert transport.calls[0]["task"] == "forecast"
    context = transport.calls[0]["context"]
    assert context["geometry"]["geometry_hash"] == "geom-abc"
    assert context["screen_hash"] == "screen-abc"
    assert context["evidence_ids"] == ["ev-1"]
    assert context["session"]["regular_session"] == "09:30-16:00 ET"
    assert context["questions"]["version"] == "equity-v2.0"
    record = st.latest("forecast", "NVDA")
    assert record.id == outcome.record_id
    assert record.payload["action"] == "no-action"
    assert record.payload["parsed_answers"]["long_bracket"]["choice"] == "target_first"
    assert record.payload["validation_issues"] == []
    assert record.payload["sl_bp"] == 150.0 and record.payload["tp_bp"] == 225.0
    assert record.payload["gate_trace"][0] == {"gate": "parser", "passed": True,
                                               "reasons": []}
    st.close()


def test_invalid_answer_gets_one_repair_then_persists_the_repair():
    st = store()
    bad = {**GOOD, "long_bracket": {
        **GOOD["long_bracket"],
        "probabilities": {"target_first": 0.6, "stop_first": 0.6, "neither": 0.1}}}
    transport = ScriptedTransport(bad, GOOD)
    outcome = runner(transport, st=st).run(request())
    assert [call["task"] for call in transport.calls] == ["forecast", "repair"]
    assert transport.calls[1]["context"]["invalid_output"] == bad
    assert outcome.tradeable is True and outcome.issues == []
    record = st.latest("forecast", "NVDA")
    assert [g["gate"] for g in record.payload["gate_trace"]] == ["parser_repair", "parser"]
    assert record.payload["gate_trace"][0]["passed"] is True
    st.close()


def test_repair_failure_persists_no_action_with_reasons():
    st = store()
    bad = {**GOOD, "direction": {"type": "noul", "noul": 2.0}}
    transport = ScriptedTransport(bad, bad)
    outcome = runner(transport, st=st).run(request())
    assert outcome.tradeable is False
    assert outcome.issues and "direction" in " ".join(outcome.issues)
    record = st.latest("forecast", "NVDA")
    assert record.payload["action"] == "no-action"
    assert record.payload["validation_issues"]
    st.close()


def test_agent_error_after_retries_persists_no_action():
    st = store()
    transport = ScriptedTransport(AgentError("timeout"), AgentError("timeout"))
    outcome = runner(transport, st=st).run(request())
    assert outcome.tradeable is False
    assert any("agent failed" in issue for issue in outcome.issues)
    record = st.latest("forecast", "NVDA")
    assert record.payload["action"] == "no-action"
    st.close()


def test_agent_sizing_fields_are_rejected_and_repaired():
    st = store()
    extra = {**GOOD, "action": "buy", "target_weight": 0.5, "quantity": 10,
             "order_type": "market"}
    transport = ScriptedTransport(extra, GOOD)
    outcome = runner(transport, st=st).run(request())
    assert outcome.tradeable is True
    assert any("unexpected forecast fields" in issue
               for issue in transport.calls[1]["context"]["validation_error"].split("; "))
    st.close()


def test_hourly_request_budget_stops_new_forecasts():
    st = store()
    cfg = config_with(probability__forecaster__retries=0,
                      probability__forecaster__max_requests_per_hour=1)
    transport = ScriptedTransport(GOOD)
    forecast_runner = runner(transport, cfg=cfg, st=st)
    forecast_runner.run(request())
    with pytest.raises(ForecastError, match="request budget"):
        forecast_runner.run(request())
    assert len(transport.calls) == 1
    st.close()


def test_recent_evidence_and_bar_features_feed_the_context():
    st = store()
    clock = Clock()
    for i in range(3):
        st.append("interpretation",
                  {"ticker": "NVDA", "source": "news", "sentiment": "bullish",
                   "importance": 0.5, "reasoning_summary": f"item {i}"},
                  producer="test", recorded_at=clock() - timedelta(minutes=i),
                  subject=f"src-{i}")
    st.append("interpretation", {"ticker": "AMD", "reasoning_summary": "other"},
              producer="test", recorded_at=clock(), subject="src-x")
    evidence = recent_evidence(st, "NVDA", now=clock())
    assert [row["summary"] for row in evidence] == ["item 0", "item 1", "item 2"]
    assert all(row["id"] for row in evidence)

    from moomoo_bot.probability.labels import select_windows  # noqa: F401
    from helpers import bar
    bars = [bar("NVDA", DAY.replace(hour=9, minute=45) + timedelta(minutes=15 * i),
                close=100.0 + i * 0.1, open_=100.0 + i * 0.1,
                high=100.6 + i * 0.1, low=99.4 + i * 0.1) for i in range(26)]
    bars += [bar("NVDA", (DAY + timedelta(days=1)).replace(hour=9, minute=45)
                 + timedelta(minutes=15 * i), close=102.6 + i * 0.1,
                 open_=102.6 + i * 0.1, high=103.2 + i * 0.1, low=102.0 + i * 0.1)
             for i in range(3)]
    features = bar_features(bars, config_with(),
                            as_of=(DAY + timedelta(days=1)).replace(hour=11, minute=0))
    assert features["bars"] == 29 and features["atr"] is not None
    assert features["regime"] is not None

    context = build_context(request(evidence=evidence,
                                    evidence_ids=[row["id"] for row in evidence]),
                            config_with())
    assert context["evidence_ids"] == sorted(row["id"] for row in evidence)
    assert context["portfolio"]["equity"] == 100_000.0
    assert context["geometry"]["reward_risk"] == 1.5
    st.close()


# -- regression fixes ----------------------------------------------------------

def test_transport_failure_is_never_repaired_into_a_tradeable_answer():
    st = store()
    transport = ScriptedTransport(AgentError("transport down"), GOOD)
    outcome = runner(transport, st=st).run(request())
    assert [call["task"] for call in transport.calls] == ["forecast"]
    assert outcome.tradeable is False
    assert any("agent failed" in issue for issue in outcome.issues)
    assert len(st.query(type="forecast")) == 1
    record = st.latest("forecast", "NVDA")
    assert record.payload["action"] == "no-action"
    st.close()


def test_every_dispatch_attempt_counts_against_the_hourly_request_budget():
    st = store()
    cfg = config_with(probability__forecaster__retries=2,
                      probability__forecaster__max_requests_per_hour=1)
    transport = ScriptedTransport(*[AgentError("timeout")] * 3)
    forecast_runner = runner(transport, cfg=cfg, st=st)
    outcome = forecast_runner.run(request())
    assert outcome.tradeable is False
    assert len(transport.calls) == 3  # one dispatch, client-level retries (1 + 2)
    assert st.latest("forecast", "NVDA").payload["action"] == "no-action"
    with pytest.raises(ForecastError, match="request budget"):
        forecast_runner.run(request())
    assert len(transport.calls) == 3
    st.close()


def test_repair_budget_refusal_keeps_the_malformed_forecast_persisted():
    st = store()
    cfg = config_with(probability__forecaster__retries=0,
                      probability__forecaster__max_requests_per_hour=1)
    bad = {**GOOD, "long_bracket": {**GOOD["long_bracket"], "choice": "stop_first"}}
    transport = ScriptedTransport(bad, GOOD)
    outcome = runner(transport, cfg=cfg, st=st).run(request())
    assert [call["task"] for call in transport.calls] == ["forecast"]
    assert outcome.tradeable is False
    assert any(issue.startswith("repair skipped:") for issue in outcome.issues)
    assert len(st.query(type="forecast")) == 1
    record = st.latest("forecast", "NVDA")
    assert record.payload["action"] == "no-action"
    assert record.payload["validation_issues"]
    st.close()


def test_bar_features_never_cross_an_adjustment_epoch():
    from dataclasses import replace
    from helpers import bar
    old = bar("NVDA", DAY.replace(hour=15, minute=45), close=100.0)
    new = replace(bar("NVDA", (DAY + timedelta(days=1)).replace(hour=9, minute=45),
                      close=50.0), adjustment_epoch=1)
    features = bar_features([old, new], config_with(),
                            as_of=(DAY + timedelta(days=1)).replace(hour=10, minute=0))
    assert features["bars"] == 2 and features["epoch_bars"] == 1
    assert features["return_1_bar"] is None  # a 2:1 split is never a -50% return
    assert features["atr"] is None
    assert features["adjustment_epoch"] == 1


def test_return_session_covers_only_the_most_recent_session():
    from helpers import bar
    next_day = DAY + timedelta(days=1)
    bars = [
        bar("NVDA", DAY.replace(hour=15, minute=30), close=100.0),
        bar("NVDA", DAY.replace(hour=15, minute=45), close=101.3),
        bar("NVDA", next_day.replace(hour=9, minute=45), close=200.0),
        bar("NVDA", next_day.replace(hour=10, minute=0), close=200.0),
    ]
    features = bar_features(bars, config_with(),
                            as_of=next_day.replace(hour=10, minute=5))
    assert features["return_session"] == pytest.approx(0.0)
    assert features["session_date"] == next_day.date().isoformat()


def test_bar_features_mixed_epochs_and_as_of_filtering():
    from dataclasses import replace
    from helpers import bar
    next_day = DAY + timedelta(days=1)
    bars = [
        bar("NVDA", DAY.replace(hour=15, minute=30), close=100.0),
        bar("NVDA", DAY.replace(hour=15, minute=45), close=101.3),
        replace(bar("NVDA", next_day.replace(hour=9, minute=45), close=200.0),
                adjustment_epoch=1),
        replace(bar("NVDA", next_day.replace(hour=10, minute=0), close=200.0),
                adjustment_epoch=1),
        replace(bar("NVDA", next_day.replace(hour=10, minute=15), close=250.0),
                adjustment_epoch=1),
    ]
    features = bar_features(bars, config_with(),
                            as_of=next_day.replace(hour=10, minute=5))
    assert features["bars"] == 4  # the 10:15 bar ends after as_of
    assert features["epoch_bars"] == 2
    assert features["return_session"] == pytest.approx(0.0)  # never 100 -> 200


def test_concurrency_guard_enforces_the_limit_and_releases_slots():
    with pytest.raises(ForecastError):
        ConcurrencyGuard(0)
    guard = ConcurrencyGuard(1)
    with guard.slot():
        with pytest.raises(ForecastError, match="max_concurrent"):
            with guard.slot():
                pass
    with guard.slot():  # the limit-hit slot released
        pass
    with pytest.raises(RuntimeError):
        with guard.slot():
            raise RuntimeError("boom")
    with guard.slot():  # released on exception
        pass


def test_runner_shares_an_existing_qca_client_and_requires_a_transport():
    from moomoo_bot.interpret import BudgetLedger, QcaClient
    cfg = config_with(probability__forecaster__retries=0)
    clock = Clock()
    ledger = BudgetLedger(cfg, now=clock)
    transport = ScriptedTransport(GOOD, GOOD)
    client = QcaClient(transport, ledger, retries=0)
    first = ForecastRunner(store(), cfg, client=client, now=clock)
    second = ForecastRunner(store(), cfg, client=client, now=clock)
    assert first.client is client and second.client is client
    first.run(request())
    assert ledger.day_spent == 40  # shared ledger, debited once
    second.run(request())
    assert ledger.day_spent == 80
    with pytest.raises(ValueError):
        ForecastRunner(store(), cfg, now=clock)
    st = store()
    positional = ForecastRunner(st, cfg, transport, now=clock)
    assert positional.client is not None
    st.close()
