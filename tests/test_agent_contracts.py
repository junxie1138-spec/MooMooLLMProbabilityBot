import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from moomoo_bot.config import ConfigManager
from moomoo_bot.store.schemas import SchemaError
from moomoo_bot.validation import validate_agent_output


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "tests" / "fixtures" / "agent-role-examples.json"
CONTRACTS = ROOT / "src" / "moomoo_bot" / "contracts"
NAMES = {
    "interpretation": "interpretation",
    "news_macro_analyst": "news_macro_analysis",
    "fundamental_analyst": "fundamental_analysis",
    "technical_view": "technical_view",
    "portfolio_manager": "portfolio_assessment",
    "research_decision": "research_proposal",
    "critic": "critic_findings",
}


def examples():
    return json.loads(EXAMPLES.read_text(encoding="utf-8"))


def context():
    return {"ticker": "NVDA", "evidence": [{"id": "e1"}], "features_id": "f1"}


@pytest.mark.parametrize("role", NAMES)
def test_packaged_example_matches_contract(role):
    schema = json.loads((CONTRACTS / f"{NAMES[role]}.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(examples()[role])


@pytest.mark.parametrize("role", ["news_macro_analyst", "fundamental_analyst", "technical_view", "critic"])
def test_runtime_accepts_valid_read_only_outputs(role):
    raw = examples()[role]
    original = deepcopy(raw)
    validate_agent_output(role, raw, context())
    assert raw == original


@pytest.mark.parametrize("fault", ["ticker", "missing_section", "invented_citation", "confidence_bool",
                                   "confidence_nan", "trade_field"])
def test_runtime_rejects_invalid_fundamental_output(fault):
    raw = examples()["fundamental_analyst"]
    if fault == "ticker":
        raw["ticker"] = "AMD"
    elif fault == "missing_section":
        del raw["financial_health"]
    elif fault == "invented_citation":
        raw["positive_factors"][0]["evidence_ids"] = ["e99"]
    elif fault == "confidence_bool":
        raw["confidence"] = True
    elif fault == "confidence_nan":
        raw["confidence"] = float("nan")
    else:
        raw["action"] = "buy"
    with pytest.raises(SchemaError):
        validate_agent_output("fundamental_analyst", raw, context())


def test_critic_query_requires_reason():
    raw = examples()["critic"]
    del raw["missing_evidence_queries"][0]["reason"]
    with pytest.raises(SchemaError):
        validate_agent_output("critic", raw, context())


def test_technical_can_cite_supplied_feature_id():
    validate_agent_output("technical_view", examples()["technical_view"], context())
    ctx = context()
    del ctx["features_id"]
    with pytest.raises(SchemaError):
        validate_agent_output("technical_view", examples()["technical_view"], ctx)


def test_pm_allocation_example_matches_contract():
    schema = json.loads((CONTRACTS / "portfolio_allocation.schema.json")
                        .read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(
        examples()["portfolio_manager_allocation"])
    validate_agent_output(
        "portfolio_manager", examples()["portfolio_manager_allocation"],
        {"ticker": "NVDA", "evidence": [{"id": "e1"}]}, task="allocate")


def test_pm_allocation_no_trade_requires_matching_size_action():
    raw = examples()["portfolio_manager_allocation"]
    raw.update(action="no_trade", size_action="downsize",
               target_weight=0, horizon_bars=0)
    with pytest.raises(SchemaError):
        validate_agent_output(
            "portfolio_manager", raw,
            {"ticker": "NVDA", "evidence": [{"id": "e1"}]}, task="allocate")
    raw["size_action"] = "no_trade"
    validate_agent_output(
        "portfolio_manager", raw,
        {"ticker": "NVDA", "evidence": [{"id": "e1"}]}, task="allocate")


def test_no_supplied_pm_evidence_means_no_citations():
    raw = examples()["portfolio_manager"]
    raw["evidence_ids"] = []
    validate_agent_output("portfolio_manager", raw, {})
    raw["evidence_ids"] = ["r1"]
    with pytest.raises(SchemaError):
        validate_agent_output("portfolio_manager", raw, {})


def test_interpretation_contract_accepts_fractional_relevance_and_event_time():
    schema = json.loads((CONTRACTS / "interpretation.schema.json").read_text(encoding="utf-8"))
    raw = examples()["interpretation"]
    raw.update(relevant=0.75, event_time="2026-11-16T14:30:00Z")
    Draft202012Validator(schema).validate(raw)


def test_config_holds_agent_ids_without_credentials():
    cfg = ConfigManager(ROOT / "config" / "config.yaml").current()
    for role in NAMES:
        settings = cfg.get(f"agents.{role}")
        assert "agent_id" in settings
        assert isinstance(settings["agent_version"], int)
        assert "api_key" not in settings
    assert not cfg.get("agents.technical_view.enabled")
