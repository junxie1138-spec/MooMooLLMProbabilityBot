from datetime import timedelta
from types import SimpleNamespace

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator
from moomoo_bot.probability.calibration import fit_weight
from moomoo_bot.probability.candidates import select_candidates
from moomoo_bot.probability.geometry import Geometry
from moomoo_bot.probability.labels import (base_rate_snapshot, label_forecast,
                                           long_bracket_outcome)
from moomoo_bot.probability.parser import validate_forecast
from moomoo_bot.probability.policy import bracket_ev, policy_metrics
from helpers import DAY, bar, config_with


def row(ticker, basket, rank, percentile, *, eligible=True, blocked=False, persistence=2):
    return SimpleNamespace(ticker=ticker, basket=basket, rank=rank,
                           percentile=percentile, eligible=eligible,
                           blocked=blocked, persistence=persistence)


def test_probability_candidates_keep_leaderboard_screen_and_total_cap():
    cfg = config_with(
        probability__candidates__allocation_mode="legacy",
        probability__candidates__top_n=2,
        probability__candidates__max_forecasts_per_bar=3,
        probability__candidates__basket_priority=["high_vol", "broad_etf"],
    )
    rows = [row("SPY", "broad_etf", 1, 99), row("NVDA", "high_vol", 2, 90),
            row("AMD", "high_vol", 3, 80), row("TSLA", "high_vol", 1, 100),
            row("BAD", "high_vol", 1, 100, eligible=False)]
    assert [r.ticker for r in select_candidates(rows, cfg)] == ["TSLA", "NVDA", "SPY"]


def test_long_bracket_uses_open_for_gap_through():
    path = [bar("NVDA", DAY.replace(hour=10, minute=0), open_=98.0,
                high=99.0, low=97.0, close=98.5)]
    result = long_bracket_outcome(path, 100.0, sl_bp=100, tp_bp=200)
    assert result["outcome"] == "stop_first"
    assert result["gap_through"] is True
    assert result["fill_price"] == 98.0


def test_label_forecast_refuses_overnight_window():
    from moomoo_bot.clock import to_utc_iso

    before_close = bar("NVDA", DAY.replace(hour=15, minute=30), close=100.0,
                       open_=100.0, high=100.0, low=100.0)
    next_open = bar("NVDA", (DAY + timedelta(days=1)).replace(hour=9, minute=45),
                    close=110.0, open_=110.0, high=110.0, low=110.0)
    forecast = {"as_of": to_utc_iso(DAY.replace(hour=15, minute=30)),
                "session_date": "2026-11-16", "adjustment_epoch": 0,
                "horizon_bars": 1, "sl_bp": 100.0, "tp_bp": 200.0,
                "cost_snapshot": {"entry_bp": 0.0, "target_exit_bp": 0.0,
                                  "stop_exit_bp": 0.0, "time_exit_bp": 0.0}}
    label = label_forecast("f1", forecast, [before_close, next_open], config=config_with())
    assert label["unlabelable"] is True
    assert label["reason"] == "cross_session"


def test_base_rates_use_non_overlapping_same_session_windows():
    start = DAY.replace(hour=9, minute=45)
    bars = [bar("NVDA", start + timedelta(minutes=15 * i),
                close=100.0 + i, open_=100.0 + i, high=101.0 + i, low=99.0 + i)
            for i in range(5)]
    geometry = Geometry(
        bracket_mode="atr", sl_bp=100.0, tp_bp=200.0, horizon_bars=1,
        horizon_minutes=15, reward_risk=2.0, geometry_version="test",
        geometry_hash="geom-test", atr=1.0, atr_pct=1.0, sessions_used=1,
        adjustment_epoch=0,
        cost_snapshot={"entry_bp": 0.0, "target_exit_bp": 0.0,
                       "stop_exit_bp": 0.0, "time_exit_bp": 0.0})
    cfg = config_with(probability__calibration__min_independent_windows=2,
                      probability__calibration__min_effective_days=1)
    rates = base_rate_snapshot("NVDA", bars, geometry, cfg)
    assert rates["independent_windows"] == 4
    assert rates["distinct_days"] == 1
    assert rates["entry_blocked"] is False
    assert sum(rates["raw_counts"].values()) == 4


def test_probability_mode_rejects_agent_buy_without_forecast():
    class Clock:
        def __init__(self, value):
            self.value = value

        def __call__(self):
            return self.value

    store = EvidenceStore()
    clock = Clock(DAY.replace(hour=10))
    fake = FakeBroker(cash=10000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (10000, 1.0), "quote": (10000, 1.0)}))
    session.connect()
    portfolio = PortfolioState(session, store, tickers=["NVDA"], stale_seconds=60, now=clock)
    portfolio.refresh()
    values = config_with().values
    values["strategy"] = {"engine": "probability"}
    validator = ProposalValidator(store, ConfigSnapshot(values), portfolio, MarketCalendar(), now=clock)
    evidence = store.append("feed_item", {"source": "test", "tickers": ["NVDA"],
                                          "title": "NVDA", "text": "NVDA", "normalized": "NVDA",
                                          "event_type": "news", "is_official": False},
                            producer="test", recorded_at=clock())
    raw = {"action": "buy", "ticker": "NVDA", "target_weight": 0.05,
           "thesis": "evidence-backed thesis", "thesis_evidence_ids": [evidence],
           "invalidation": "guidance cut", "horizon": "weeks", "confidence": 0.7,
           "cited_evidence_ids": [evidence]}
    result = validator.validate(raw, "d1", clock())
    assert not result.approved
    assert "probability_forecast_id" in result.reasons[0]
    store.close()


def test_parser_rejects_non_argmax_and_unknown_evidence():
    raw = {
        "long_bracket": {"type": "choice",
                         "probabilities": {"target_first": 0.6, "stop_first": 0.2, "neither": 0.2},
                         "choice": "stop_first"},
        "direction": {"type": "noul", "noul": 0.55},
        "rationale": "because",
        "cited_evidence_ids": ["missing"],
    }
    parsed, issues = validate_forecast(raw, evidence_ids={"known"})
    assert "long_bracket" not in parsed  # strict: never coerced to the argmax
    assert "direction" in parsed
    assert any("argmax" in issue for issue in issues)
    assert any("unknown IDs" in issue for issue in issues)


def _schema_answer(**overrides):
    raw = {
        "long_bracket": {"type": "choice",
                         "probabilities": {"target_first": 0.41, "stop_first": 0.34,
                                           "neither": 0.25},
                         "choice": "target_first"},
        "direction": {"type": "noul", "noul": 0.57},
        "rationale": "evidence-backed",
        "cited_evidence_ids": ["ev-1"],
    }
    raw.update(overrides)
    return raw


def test_parser_accepts_the_inclusive_probability_tolerance():
    def bracket(probabilities):
        return _schema_answer(long_bracket={
            "type": "choice", "probabilities": probabilities,
            "choice": "target_first"})

    for probabilities in (
        {"target_first": 0.42, "stop_first": 0.35, "neither": 0.25},  # sum 1.02
        {"target_first": 0.41, "stop_first": 0.33, "neither": 0.24},  # sum 0.98
    ):
        parsed, issues = validate_forecast(bracket(probabilities),
                                           evidence_ids={"ev-1"})
        assert issues == [] and parsed["long_bracket"]["choice"] == "target_first"
    parsed, issues = validate_forecast(
        bracket({"target_first": 0.6, "stop_first": 0.5, "neither": 0.2}),  # sum 1.3
        evidence_ids={"ev-1"})
    assert any("sum to" in issue for issue in issues)
    assert "long_bracket" not in parsed


def test_parser_requires_type_citations_and_unique_citation_ids():
    missing_type = _schema_answer(long_bracket={
        "probabilities": {"target_first": 0.41, "stop_first": 0.34, "neither": 0.25},
        "choice": "target_first"})
    parsed, issues = validate_forecast(missing_type, evidence_ids={"ev-1"})
    assert any("long_bracket: type is required" in issue for issue in issues)
    assert "long_bracket" not in parsed

    parsed, issues = validate_forecast(_schema_answer(direction={"noul": 0.57}),
                                       evidence_ids={"ev-1"})
    assert any("direction: type is required" in issue for issue in issues)
    assert "direction" not in parsed

    without_ids = {k: v for k, v in _schema_answer().items()
                   if k != "cited_evidence_ids"}
    parsed, issues = validate_forecast(without_ids, evidence_ids={"ev-1"})
    assert any("cited_evidence_ids" in issue and "required" in issue
               for issue in issues)

    parsed, issues = validate_forecast(
        _schema_answer(cited_evidence_ids=[]), evidence_ids={"ev-1"})
    assert issues == []  # the schema allows an empty citation list

    parsed, issues = validate_forecast(
        _schema_answer(cited_evidence_ids=["ev-1", "ev-1"]),
        evidence_ids={"ev-1"})
    assert any("cited_evidence_ids: duplicates" in issue for issue in issues)


def test_policy_records_base_and_model_contribution():
    model = {"target_first": 0.50, "stop_first": 0.25, "neither": 0.25}
    base = {"target_first": 0.40, "stop_first": 0.35, "neither": 0.25}
    metrics = policy_metrics(model, base, 0.5, sl_bp=100, tp_bp=150,
                             target_cost_bp=8, stop_cost_bp=15, time_cost_bp=8)
    assert metrics["ev_calibrated_r"] > metrics["ev_base_r"]
    assert metrics["model_contribution_r"] > 0
    assert bracket_ev(base, sl_bp=100, tp_bp=150, target_cost_bp=8,
                      stop_cost_bp=15, time_cost_bp=8) == pytest.approx(metrics["ev_base_r"])


def test_calibration_thins_overlapping_windows_and_fits_weight():
    rows = []
    for i in range(4):
        rows.append({
            "ticker": "NVDA", "timestamp": i * 3600, "horizon_seconds": 3600,
            "session_date": "2026-11-16", "outcome": "target_first",
            "model": {"target_first": 0.9, "stop_first": 0.05, "neither": 0.05},
            "base": {"target_first": 0.34, "stop_first": 0.33, "neither": 0.33},
        })
    report = fit_weight(rows, min_independent_windows=2)
    assert report["n"] == 4
    assert report["fitted"] is True
    assert report["weight"] > 0.5
