"""S8 — integration: one probability entry path, labels/calibration wiring,
failure injection, digest sections, and the replay-harness dry run (plan S8,
PRD §18 acceptance matrix)."""

from __future__ import annotations

import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

import moomoo_bot.broker.fake as fake_mod
import moomoo_bot.probability.runner as runner_module
from helpers import (DAY, Clock, add_news, config_with, fake_session, real_config,
                     session_bars, store)
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import BrokerError
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.measurement import generate_digest, render_digest
from moomoo_bot.runtime import Runtime
from moomoo_bot.store.schemas import Trade

RESEARCH_ROLES = {"research_decision", "critic", "news_macro_analyst",
                  "fundamental_analyst", "technical_view"}

PRICES = {"NVDA": 100.0, "AMD": 120.0, "SPY": 500.0}
TICKERS = sorted(PRICES)
CALENDAR = MarketCalendar()
FRIDAY = DAY - timedelta(days=3)

BASKETS = {
    "baskets": {"broad_etf": {"tickers": ["SPY"]}, "high_vol": {"tickers": ["NVDA", "AMD"]}},
    "labels": {"SPY": {"sector": "broad", "theme": "index"},
               "NVDA": {"sector": "semis", "theme": "ai"},
               "AMD": {"sector": "semis", "theme": "ai"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-01", "coverage": 0.6,
                             "weights": {"NVDA": 0.06, "AMD": 0.01}}},
}


def probability_config(**over):
    base = dict(
        strategy__engine="probability", probability__enabled=True,
        orchestrator__research_cycle__enabled=False,
        universe__tickers=TICKERS,
        probability__calibration__min_independent_windows=3,
        probability__calibration__min_effective_days=1,
        probability__calibration__objective="base_rate",
        probability__policy__min_edge_r=0.05,
    )
    base.update(over)
    return config_with(**base)


class ForecasterTransport:
    """Deterministic forecaster answers; any other role is a wiring failure."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        if role == "interpretation":
            return {"relevant": True, "sentiment": "bullish", "category": "news",
                    "thesis_impact": "supports", "importance": 0.5,
                    "supporting_evidence": [], "uncertainty": 0.1,
                    "abstain": False, "reasoning_summary": "ok"}, 10
        if role != "probability_forecaster":
            raise AssertionError(f"unexpected dispatch {role}/{task}")
        cited = list(context.get("evidence_ids") or [])[:1]
        answer = {
            "long_bracket": {"type": "choice",
                             "probabilities": {"target_first": 0.41,
                                               "stop_first": 0.34, "neither": 0.25},
                             "choice": "target_first"},
            "direction": {"type": "noul", "noul": 0.57},
            "rationale": "deterministic test answer",
            "cited_evidence_ids": cited,
        }
        return answer, 40


class LeaderboardTransport:
    """Legacy agent stub proving the research cycle still works when re-enabled."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        if task == "propose":
            return {"action": "hold", "ticker": context.get("ticker", "NVDA"),
                    "target_weight": 0.0, "thesis": "t", "thesis_evidence_ids": [],
                    "invalidation": "i", "horizon": "h", "confidence": 0.5,
                    "cited_evidence_ids": [], "reference_price": 100.0}, 10
        if role == "news_macro_analyst":
            return {"ticker": context.get("ticker", "NVDA"), "summary": "ok",
                    "material_events": [], "macro_backdrop": "", "confidence": 0.5}, 10
        if role == "fundamental_analyst":
            return {"ticker": context.get("ticker", "NVDA"), "summary": "ok",
                    "financial_health": {"assessment": "ok", "evidence_ids": []},
                    "positive_factors": [], "negative_factors": [],
                    "confidence": 0.5}, 10
        return {"summary": "checked", "failure_modes": [], "contradictory_evidence": [],
                "missing_assumptions": [], "evidence_gaps": [],
                "missing_evidence_queries": [], "severity": 0.0,
                "recommend_revision": False, "evidence_ids": []}, 10


def make_env(tmp_path, monkeypatch, *, config=None, with_bars=True, transport=None):
    clock = Clock(DAY.replace(hour=10, minute=0))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    cfg = config or probability_config()
    path = tmp_path / "baskets.yaml"
    path.write_text(yaml.safe_dump(BASKETS), encoding="utf-8")
    fake = FakeBroker(cash=100_000.0, prices=dict(PRICES), now=clock)
    if with_bars:
        for ticker, price in PRICES.items():
            fake.set_bars(ticker, session_bars(ticker, FRIDAY, start=price, wiggle=0.01)
                          + session_bars(ticker, DAY, start=price, wiggle=0.01))
    session, fake = fake_session(fake)
    st = store()
    if with_bars:
        for seq, ticker in enumerate(TICKERS):
            add_news(st, f"{ticker} demand outlook improves", ticker=ticker,
                     age_hours=1.0, now=clock(), seq=seq)
    transport = transport or ForecasterTransport()
    client = QcaClient(transport, BudgetLedger(cfg, now=clock))
    env = SimpleNamespace(store=st, config=cfg, clock=clock, fake=fake,
                          session=session, baskets=BasketManager(path),
                          client=client, transport=transport, alerts=[], tmp_path=tmp_path)
    env.runtime = make_runtime(env, config=cfg, client=client)
    return env


def make_runtime(env, **over):
    config = over.pop("config", env.config)
    client = over.pop("client", env.client)
    kwargs = dict(calendar=CALENDAR, baskets=env.baskets, client=client,
                  connectors={}, now=env.clock, alert=env.alerts.append,
                  http_get=lambda *a, **k: b"")
    kwargs.update(over)
    return Runtime(env.store, config, env.session, **kwargs)


def fresh_env(tmp_path, monkeypatch, **kw):
    env = make_env(tmp_path, monkeypatch, **kw)
    env.runtime.start()
    return env


def tick_at(env, hour, minute):
    env.clock.now = DAY.replace(hour=hour, minute=minute)
    return env.runtime.tick()


def buy_rows(env):
    """One bar close deep enough that FX/candidates/policy can all run."""
    report = tick_at(env, 10, 0)
    return report["bar_close"]["probability"]


MODEL = {"target_first": 0.5, "stop_first": 0.3, "neither": 0.2}
BASE = {"target_first": 0.4, "stop_first": 0.35, "neither": 0.25}


def seed_labelled_forecast(st, *, as_of, label_at=None, epoch=0,
                           outcome="target_first", model=None, base=None,
                           geometry_hash="geom-fixed", screen_hash="screen-fixed"):
    """One stored forecast plus its label, exactly as label_pending writes them."""
    payload = {
        "ticker": "NVDA", "as_of": to_utc_iso(as_of), "basket": "high_vol",
        "parsed_answers": {"long_bracket": {"choice": "target_first",
                                            "probs": dict(model or MODEL)}},
        "base_rates": {"probabilities": dict(base or BASE)},
        "geometry_hash": geometry_hash, "screen_hash": screen_hash,
        "forecaster_version": "v1", "horizon_bars": 4, "horizon_minutes": 20,
    }
    fid = st.append("forecast", payload, producer="test", subject="NVDA",
                    recorded_at=as_of)
    st.append("forecast_label", {
        "forecast_id": fid, "session_date": as_of.date().isoformat(),
        "adjustment_epoch": epoch, "outcome": outcome, "unlabelable": False},
        producer="test", subject=fid,
        recorded_at=label_at or as_of + timedelta(minutes=21))
    return fid


# -- single entry path ---------------------------------------------------------

def test_probability_bar_close_is_the_only_entry_path(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    probability = buy_rows(env)
    bar = env.store.query(type="bar", subject="NVDA", limit=1)
    assert bar  # bars recorded before any forecast
    assert probability["candidates"]  # the leaderboard screen produced names
    assert probability["forecasts"], "one forecast per candidate"
    buys = [d for d in probability["decisions"] if d["action"] == "buy"]
    assert buys, f"expected at least one buy, got {probability['decisions']}"
    trade = env.store.latest("trade", buys[0]["trade_id"])
    assert trade.payload["state"] in ("opening", "open")
    assert trade.payload["forecast_id"]
    keys = {(r.payload.get("trigger") or {}).get("triggers", [{}])[0].get("kind")
            for r in env.store.query(type="decision", limit=1000)}
    assert "leaderboard_entry" not in keys
    # no research_decision / analyst / critic dispatch happened
    roles = {role for role, _ in env.transport.calls}
    assert "probability_forecaster" in roles and not (roles & RESEARCH_ROLES)
    # the forecast lineage carries the deterministic policy record
    record = env.store.get(buys[0]["proposal"]["probability_forecast_id"])
    assert record.payload["action"] == "buy"
    assert record.payload["sizing"]["target_weight"] == \
        pytest.approx(buys[0]["proposal"]["target_weight"])
    env.store.close()


def test_bar_close_backfills_a_slot_skipped_before_a_forecast(tmp_path, monkeypatch):
    cfg = probability_config(
        probability__candidates__allocation_mode="legacy",
        probability__candidates__max_forecasts_per_bar=2)
    env = fresh_env(tmp_path, monkeypatch, config=cfg)
    runner = env.runtime.probability_runner
    original = runner._run_candidate
    calls: list[str] = []

    def fake(row, *, screen, now, out):
        calls.append(row.ticker)
        if len(calls) <= 2:  # both configured slots are unforecastable
            out["decisions"].append({"ticker": row.ticker, "action": "skipped",
                                     "reason": "no recent evidence"})
            return False
        return original(row, screen=screen, now=now, out=out)

    monkeypatch.setattr(runner, "_run_candidate", fake)
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["candidates"] == ["SPY", "NVDA"]
    assert [f["ticker"] for f in probability["forecasts"]] == ["AMD"]
    assert probability["backfilled"] == ["AMD"]
    assert calls == ["SPY", "NVDA", "AMD"]
    env.store.close()


def test_entry_pipeline_and_agent_queues_never_fire_in_probability_mode(
        tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    pipeline_calls: list[dict] = []
    monkeypatch.setattr(env.runtime.pipeline, "on_bar_close",
                        lambda *a, **k: pipeline_calls.append({}) or [])
    queued: list[tuple] = []
    original = env.runtime.execution.queue_decision

    def spy(decision_id, **kwargs):
        queued.append((decision_id, kwargs))
        return original(decision_id, **kwargs)
    monkeypatch.setattr(env.runtime.execution, "queue_decision", spy)
    for minute in (0, 15):
        report = tick_at(env, 10, minute)
        assert report["bar_close"]["proposals"] == []
    assert pipeline_calls == [], "the leaderboard pipeline must never run in probability mode"
    assert queued == [], "ExecutionEngine must never see an agent entry in probability mode"
    env.store.close()


def test_per_bar_entry_cap_admits_one_name_per_bar(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(probability__sizing__max_entries_per_bar=1))
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    buys = [d for d in probability["decisions"] if d["action"] == "buy"]
    assert len(buys) == 1, probability["decisions"]
    reasons = [reason for d in probability["decisions"] if d["action"] == "no-action"
               for reason in d["reasons"]]
    assert any("max_entries_per_bar 1 reached" in reason for reason in reasons), reasons
    assert env.runtime.probability_runner._bar_entries == 1
    env.store.close()


def test_sizing_charges_only_the_candidates_own_basket(tmp_path, monkeypatch):
    captured: list = []
    real = runner_module.size_entry

    def capture(**kwargs):
        captured.append(kwargs["ctx"])
        return real(**kwargs)
    monkeypatch.setattr(runner_module, "size_entry", capture)
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(probability__sizing__max_entries_per_bar=10))
    tick_at(env, 10, 0)
    ctxs = {ctx.ticker: ctx for ctx in captured}
    # overlay gives each basket one slot and drops the correlated sibling (NVDA)
    assert set(ctxs) == {"AMD", "SPY"}, captured
    assert set(ctxs["AMD"].basket_members) == {"NVDA", "AMD"}
    assert set(ctxs["SPY"].basket_members) == {"SPY"}
    env.store.close()


def test_sizing_sees_volatility_drawdown_and_cold_sector_correlation(
        tmp_path, monkeypatch):
    captured: list[dict] = []
    real = runner_module.size_entry

    def capture(**kwargs):
        captured.append(kwargs)
        return real(**kwargs)
    monkeypatch.setattr(runner_module, "size_entry", capture)
    env = fresh_env(tmp_path, monkeypatch, config=probability_config(
        probability__candidates__allocation_mode="legacy",
        probability__sizing__max_entries_per_bar=10,
        # force cold clusters and a deterministic high-volatility trigger
        leaderboard__correlation__min_obs=10000,
        leaderboard__conformity_profiles__high_vol__atr_pct__low=0.0001))
    env.store.append("feature_snapshot", {"equity": 103_000.0},
                     producer="test", subject="equity_peak", recorded_at=env.clock())
    env.fake._positions["AMD"] = {"qty": 10.0, "cost": 120.0}
    tick_at(env, 10, 0)
    by_ticker = {kw["ctx"].ticker: kw for kw in captured}
    nvda = by_ticker["NVDA"]
    assert nvda["high_volatility"] is True
    assert nvda["drawdown"] == pytest.approx(
        (103_000.0 - 101_200.0) / 103_000.0, rel=1e-3)
    assert nvda["ctx"].cluster == "sector:semis"
    assert set(nvda["ctx"].cluster_members) == {"NVDA", "AMD"}
    # AMD is held with no learned cluster: same sector counts as correlated
    assert nvda["correlated"] is True
    env.store.close()


def test_screen_failure_writes_a_coverage_warning_and_no_entries(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    out = env.runtime.probability_runner.on_bar_close([], now=env.clock())
    assert out["coverage_warning"] and not out["forecasts"]
    kinds = [r.payload.get("kind") for r in env.store.query(type="extraction", limit=100)]
    assert "coverage_warning" in kinds
    assert env.store.query(type="forecast", limit=10) == []
    env.store.close()


def test_entry_is_refused_inside_the_session_close_window(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    out = tick_at(env, 15, 45)["bar_close"]["probability"]
    assert out["candidates"]  # the screen still runs
    assert out["forecasts"] == [], "no forecast whose window cannot finish"
    skipped = [d for d in out["decisions"] if d["action"] == "skipped"]
    assert skipped and all("close" in d["reason"] for d in skipped), out["decisions"]
    kinds = [r.payload.get("kind") for r in env.store.query(type="extraction", limit=100)]
    assert "forecast_skipped" in kinds
    assert env.store.query(type="forecast", limit=10) == []
    assert env.store.query(type="trade", limit=10) == []
    env.store.close()


def test_a_window_that_ends_before_the_close_still_forecasts(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    out = tick_at(env, 14, 45)["bar_close"]["probability"]
    # 14:45 + 60m horizon + 5m buffer = 15:50, inside the session
    assert out["forecasts"], out["decisions"]
    assert not [d for d in out["decisions"] if d["action"] == "skipped"]
    env.store.close()


def test_order_budget_blocks_new_entries(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(probability__sizing__max_entries_per_session=0))
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["forecasts"]
    assert all(d["action"] == "no-action" for d in probability["decisions"])
    assert any("max_entries_per_session" in " ".join(d["reasons"])
               for d in probability["decisions"])
    assert env.store.query(type="trade", limit=10) == []
    env.store.close()


# -- failure injection ---------------------------------------------------------

def test_stale_quote_fails_the_policy_gate_closed(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    runner = env.runtime.probability_runner
    snap = env.runtime.portfolio.snapshot()
    rows = env.runtime.leaderboard.refresh(now=env.clock(), snapshot=snap,
                                           spreads=env.runtime.spreads(), clusters={})
    stale_now = env.clock() + timedelta(minutes=10)  # snapshot/quote are now stale
    out = runner.on_bar_close(rows, now=stale_now)
    decisions = [d for d in out["decisions"] if d["action"] == "no-action"]
    assert decisions
    assert any("stale" in " ".join(d["reasons"]) for d in decisions)
    env.store.close()


def test_unknown_orders_block_the_ticker(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch, config=probability_config(
        probability__candidates__allocation_mode="legacy"))
    env.runtime.execution.block_ticker("NVDA", "injected unknown leg")
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    nvda = [d for d in probability["decisions"] if d["ticker"] == "NVDA"]
    assert nvda and nvda[0]["action"] == "no-action"
    assert any("unknown order" in " ".join(d["reasons"]) for d in nvda)
    env.store.close()


def test_global_bracket_block_is_recorded_as_a_no_action(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    # BracketManager blocks entries globally while any ticker has an unknown leg
    env.runtime.execution.block_ticker("AMD", "injected unknown order")
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["decisions"]
    assert all(d["action"] == "no-action" for d in probability["decisions"]), \
        probability["decisions"]
    assert any("unknown order" in " ".join(d.get("reasons") or [])
               for d in probability["decisions"])
    assert env.store.query(type="trade", limit=10) == []
    for ticker in probability["candidates"]:
        latest = env.store.latest("forecast", subject=ticker)
        assert latest is not None and latest.payload["action"] == "no-action"
        failed = {gate["gate"] for gate in latest.payload["gate_trace"]
                  if not gate["passed"]}
        assert "no_unknown_orders" in failed
    env.store.close()


def test_same_tick_evidence_cannot_block_a_valid_entry(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__candidates__allocation_mode="legacy",
                        probability__sizing__max_entries_per_bar=10))
    for seq, age in ((98, 2.0), (99, 3.0)):
        add_news(env.store, f"NVDA prior catalyst {seq}", ticker="NVDA",
                 age_hours=age, now=DAY.replace(hour=10, minute=0), seq=seq)
    _, fresh_id = add_news(env.store, "NVDA fresh catalyst", ticker="NVDA",
                           age_hours=0.0, now=DAY.replace(hour=10, minute=0), seq=100)
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    nvda = [d for d in probability["decisions"] if d["ticker"] == "NVDA"]
    assert nvda and nvda[0]["action"] == "buy", nvda
    record = env.store.get(next(f["record"] for f in probability["forecasts"]
                                if f["ticker"] == "NVDA"))
    evidence_ids = record.payload["evidence_ids"]
    assert len(evidence_ids) >= 2 and fresh_id not in evidence_ids, \
        "evidence recorded at the decision timestamp must not enter the forecast"
    cited = nvda[0]["proposal"]["cited_evidence_ids"]
    assert cited == record.payload["parsed_answers"]["cited_evidence_ids"]
    assert len(cited) == 1 and set(cited) <= set(evidence_ids), \
        "the proposal cites the model's own subset, never every supplied id"
    rejected = [r.payload for r in env.store.query(type="extraction", limit=100)
                if r.payload.get("kind") == "probability_entry_rejected"]
    assert not [r for r in rejected if r["ticker"] == "NVDA"]
    env.store.close()


def _base_rate_payload(ticker, geometry, as_of):
    return {"ticker": ticker, "as_of": to_utc_iso(as_of),
            "geometry_hash": geometry.geometry_hash,
            "horizon_bars": geometry.horizon_bars, "sl_bp": geometry.sl_bp,
            "tp_bp": geometry.tp_bp, "adjustment_epoch": geometry.adjustment_epoch,
            "source_history_hash": "test", "valid_windows": 80,
            "independent_windows": 80, "distinct_days": 22,
            "raw_counts": {"target_first": 40, "stop_first": 28, "neither": 20},
            "probabilities": dict(BASE), "excluded": {}, "entry_blocked": False,
            "gate_reasons": []}


class BaseMirrorTransport(ForecasterTransport):
    """Answers with exactly the base rates, so model contribution is zero."""

    def dispatch(self, role, task, context, timeout):
        if role != "probability_forecaster":
            return super().dispatch(role, task, context, timeout)
        self.calls.append((role, task))
        probabilities = {key: float(value) for key, value in
                         context["base_rates"]["probabilities"].items()}
        answer = {
            "long_bracket": {"type": "choice", "probabilities": probabilities,
                             "choice": max(probabilities, key=probabilities.get)},
            "direction": {"type": "noul", "noul": 0.6},
            "rationale": "mirrors the base rates",
            "cited_evidence_ids": list(context.get("evidence_ids") or [])[:1],
        }
        return answer, 40


class StaticFits(dict):
    def __init__(self, payload):
        super().__init__()
        self._payload = payload

    def get(self, key, default=None):
        return dict(self._payload)


def test_restored_fit_objective_cannot_override_the_live_config(tmp_path, monkeypatch):
    transport = BaseMirrorTransport()
    env = make_env(tmp_path, monkeypatch, transport=transport,
                   config=probability_config(
                       probability__calibration__objective="llm_skill",
                       probability__policy__min_edge_r=-1.0,
                       probability__sizing__max_entries_per_bar=10))
    monkeypatch.setattr(runner_module, "base_rate_snapshot",
                        lambda ticker, bars, geometry, cfg, **kw:
                        _base_rate_payload(ticker, geometry,
                                           kw.get("as_of") or env.clock()))
    env.runtime.start()
    runner = env.runtime.probability_runner
    # a fit restored from the store still says base_rate; the live config says llm_skill
    runner._fits = StaticFits({"objective": "base_rate", "w_model": 0.0})
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["forecasts"]
    assert all(d["action"] == "no-action" for d in probability["decisions"]), \
        probability["decisions"]
    assert any("model contribution" in " ".join(d.get("reasons") or [])
               for d in probability["decisions"])
    env.store.close()


def test_candidates_without_evidence_are_skipped_before_the_forecast(
        tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "add_news", lambda *a, **k: None)
    env = fresh_env(tmp_path, monkeypatch)
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["candidates"]
    assert probability["forecasts"] == []
    assert not [call for call in env.transport.calls
                if call[0] == "probability_forecaster"]
    skips = [r.payload for r in env.store.query(type="extraction", limit=200)
             if r.payload.get("kind") == "forecast_skipped"]
    assert {skip["ticker"] for skip in skips} == set(probability["candidates"])
    assert all(skip["reason"] == "no recent evidence" for skip in skips)
    env.store.close()


def test_injected_validator_rejection_is_recorded_and_alerted(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(probability__sizing__max_entries_per_bar=10))

    class RejectingValidator:
        def validate(self, raw, decision_id, started_at, **kwargs):
            return SimpleNamespace(approved=False, reasons=["injected rejection"])
    env.runtime.probability_runner._validator = RejectingValidator()
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["decisions"]
    assert all(d["action"] == "no-action" for d in probability["decisions"])
    assert all("injected rejection" in " ".join(d["reasons"])
               for d in probability["decisions"])
    assert env.store.query(type="trade", limit=10) == []
    rejections = [r.payload for r in env.store.query(type="extraction", limit=100)
                  if r.payload.get("kind") == "probability_entry_rejected"]
    assert len(rejections) == len(probability["candidates"])
    assert all("injected rejection" in " ".join(r["reasons"]) for r in rejections)
    assert any("injected rejection" in alert for alert in env.alerts)
    env.store.close()


def test_token_exhaustion_persists_a_no_action_forecast(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch,
                   config=probability_config(budgets__daily_token_budget=0))
    env.runtime.start()
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["forecasts"]
    assert not env.transport.calls, "an exhausted ledger never reaches the transport"
    stored = env.store.query(type="forecast", limit=10)
    assert stored and stored[0].payload["validation_issues"]
    assert all(d["action"] == "no-action" for d in probability["decisions"])
    env.store.close()


def test_watcher_failure_blocks_entries_instead_of_selling_blind(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    probability = buy_rows(env)
    buys = [d for d in probability["decisions"] if d["action"] == "buy"]
    assert buys
    env.fake.drop_connection()
    env.fake.connect = lambda: (_ for _ in ()).throw(BrokerError("down"))
    env.clock.advance(seconds=3)
    out = env.runtime.probability_runner.on_tick(now=env.clock())
    nvda_actions = [a for a in out.get("actions") or []
                    if a.get("trade_id") == buys[0]["trade_id"]]
    assert nvda_actions and nvda_actions[0]["action"] in (
        "position_unavailable", "quote_unavailable")
    assert env.runtime.execution.blocked_tickers
    env.store.close()


def test_epoch_change_makes_labels_unlabelable(tmp_path, monkeypatch):
    from dataclasses import replace
    env = fresh_env(tmp_path, monkeypatch)
    probability = buy_rows(env)
    forecast = env.store.get(probability["forecasts"][0]["record"])
    runner = env.runtime.probability_runner
    original = runner._recorder.completed

    def epoch_one(ticker, **kwargs):
        return [replace(bar, adjustment_epoch=1)
                for bar in original(ticker, **kwargs)]
    # an adjustment split lands before the forecast's horizon completes
    runner._recorder.completed = epoch_one
    for minute in (15, 30, 45):
        tick_at(env, 10, minute)
    tick_at(env, 11, 0)
    labels = [rec for rec in env.store.query(type="forecast_label", limit=100)
              if rec.payload["unlabelable"]]
    assert labels, f"the 10:00 forecasts could not be labelled across the split"
    assert all(rec.payload["reason"] in ("cross_epoch", "mixed_epochs")
               for rec in labels)
    env.store.close()


# -- recovery -----------------------------------------------------------------

def test_restart_recovers_open_brackets_before_entries_unlock(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    probability = buy_rows(env)
    buys = [d for d in probability["decisions"] if d["action"] == "buy"]
    assert buys
    restarted = make_runtime(env)
    out = restarted.start()
    assert "probability" in out["recovery"]
    report = out["recovery"]["probability"]
    recovered = next((entry for entry in report["trades"]
                      if entry["trade_id"] == buys[0]["trade_id"]), None)
    assert recovered is not None, report
    assert recovered["action"] in {"rearmed", "posture_known"}, recovered
    trade = env.store.latest("trade", buys[0]["trade_id"])
    assert trade.payload["state"] in ("opening", "open", "closing")
    env.store.close()


# -- research cycle gating ------------------------------------------------------

def test_research_cycle_is_disabled_in_probability_mode(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    env.runtime.triggers.request_cycle("NVDA", {"kind": "scheduled_review"})
    runs = env.runtime.tick()
    assert runs["cycles"] == [] and runs["reviews"] == []
    roles = {role for role, _ in env.transport.calls}
    assert not (roles & RESEARCH_ROLES)
    env.store.close()


def test_flipping_the_flag_back_on_restores_the_legacy_cycle(tmp_path, monkeypatch):
    transport = LeaderboardTransport()
    cfg = config_with(universe__tickers=TICKERS,
                      orchestrator__research_cycle__enabled=True)
    env = make_env(tmp_path, monkeypatch, config=cfg, with_bars=False,
                   transport=transport)
    env.runtime.start()
    env.runtime.triggers.request_cycle("NVDA", {"kind": "scheduled_review"})
    ran = env.runtime.run_cycles()
    assert ran, "the legacy orchestrator cycle runs when the flag is on"
    assert any(role == "research_decision" for role, _ in transport.calls)
    env.store.close()


# -- labels, calibration, digest -------------------------------------------------

def test_labels_are_written_for_traded_and_untraded_forecasts(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__objective="base_rate",
                        probability__sizing__max_entries_per_bar=1))
    tick_at(env, 10, 0)
    for minute in (15, 30, 45):
        tick_at(env, 10, minute)
    tick_at(env, 11, 0)  # horizon 4 bars after the 10:00 forecasts completes
    runner = env.runtime.probability_runner
    runner.label_pending(now=env.clock())
    labels = env.store.query(type="forecast_label", limit=100)
    assert len(labels) == 2, "every 10:00 lineage (traded or not) is labelled once"
    actions = {env.store.get(rec.payload["forecast_id"]).payload["action"]
               for rec in labels if env.store.get(rec.payload["forecast_id"])}
    assert actions == {"buy", "no-action"}, "untraded forecasts are labelled too"
    runner.refit_due_scopes(now=env.clock())
    fits = env.store.query(type="calibration_fit", limit=10)
    assert fits, "a scoped fit is persisted once labels exist"
    env.store.close()


def test_shipped_base_rate_gates_clear_with_the_full_stored_history(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__history_bars=370,
                        probability__calibration__min_independent_windows=60,
                        probability__calibration__min_effective_days=20))
    recorder = env.runtime.recorder
    day = DAY - timedelta(days=1)
    sessions = 0
    while sessions < 21:
        if CALENDAR.local_session(day.date()).is_open:
            for ticker, price in PRICES.items():
                recorder.record(ticker,
                                session_bars(ticker, day, start=price, wiggle=0.002),
                                now=env.clock())
            sessions += 1
        day -= timedelta(days=1)
    probability = tick_at(env, 10, 0)["bar_close"]["probability"]
    assert probability["candidates"]
    for ticker in probability["candidates"]:
        snapshot = env.store.latest("base_rate_snapshot", subject=ticker).payload
        assert snapshot["distinct_days"] >= 20, snapshot
        assert snapshot["independent_windows"] >= 60, snapshot
        assert snapshot["entry_blocked"] is False, snapshot["gate_reasons"]
    env.store.close()


def test_refit_fits_only_the_newest_adjustment_epoch(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=2,
                        probability__calibration__min_effective_days=1))
    store_ = env.store
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=0), epoch=1)
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=30), epoch=2)
    runner = env.runtime.probability_runner
    refitted = runner.refit_due_scopes(now=DAY.replace(hour=12, minute=0))
    assert refitted
    fit = store_.query(type="calibration_fit", limit=1)[0].payload
    assert fit["n_windows"] == 1, "labels from adjustment epoch 1 must not pool with epoch 2"
    env.store.close()


def test_refit_counts_labels_that_arrive_after_the_fit(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=1,
                        probability__calibration__min_effective_days=1,
                        probability__calibration__min_new_labels=2,
                        probability__calibration__refit_seconds=900))
    store_ = env.store
    runner = env.runtime.probability_runner
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=0),
                           label_at=DAY.replace(hour=9, minute=21))
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=0))
    # both labels arrive after that fit but belong to forecasts that started before it
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=15),
                           label_at=DAY.replace(hour=10, minute=10))
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=45),
                           label_at=DAY.replace(hour=10, minute=11))
    refitted = runner.refit_due_scopes(now=DAY.replace(hour=10, minute=20))
    assert refitted, "labels that arrived after the fit are new labels"
    assert len(store_.query(type="calibration_fit", limit=10)) == 2
    env.store.close()


def test_refit_is_throttled_between_fits(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=1,
                        probability__calibration__min_effective_days=1,
                        probability__calibration__min_new_labels=1,
                        probability__calibration__refit_seconds=3600))
    store_ = env.store
    runner = env.runtime.probability_runner
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=9, minute=0),
                           label_at=DAY.replace(hour=9, minute=21))
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=0))
    seed_labelled_forecast(store_, as_of=DAY.replace(hour=10, minute=5),
                           label_at=DAY.replace(hour=10, minute=26))
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=6)) == []
    assert len(store_.query(type="calibration_fit", limit=10)) == 1
    assert runner.refit_due_scopes(now=DAY.replace(hour=11, minute=1))
    assert len(store_.query(type="calibration_fit", limit=10)) == 2
    env.store.close()


def test_drift_pause_between_refits_is_recorded_once(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=1,
                        probability__calibration__min_effective_days=1,
                        probability__calibration__min_new_labels=50,
                        probability__calibration__refit_seconds=3600,
                        probability__calibration__drift_action="pause"))
    store_ = env.store
    runner = env.runtime.probability_runner
    good = {**MODEL}
    bad = {"target_first": 0.9, "stop_first": 0.05, "neither": 0.05}
    for index in range(3):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=9, minute=0) + timedelta(minutes=25 * index),
            model=good)
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=0))

    def drift_records():
        return [r.payload for r in store_.query(type="extraction", limit=200)
                if r.payload.get("kind") == "probability_drift"]

    assert drift_records() == []
    for index in range(10):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=10, minute=5) + timedelta(minutes=21 * index),
            model=bad, outcome="stop_first")
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=6)) == []
    assert runner._drift and next(iter(runner._drift.values()))["status"] == "pause"
    records = drift_records()
    assert len(records) == 1, "a drift transition between refits must be recorded"
    assert records[0]["status"] == "pause" and records[0]["entries_blocked"] is True
    assert any("drift (pause)" in alert for alert in env.alerts)
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=6)) == []
    assert len(drift_records()) == 1, "repeating the same status writes nothing new"
    env.store.close()


def test_drift_transition_on_refit_is_recorded_once(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=1,
                        probability__calibration__min_effective_days=1,
                        probability__calibration__min_new_labels=2,
                        probability__calibration__refit_seconds=60,
                        probability__calibration__drift_action="pause"))
    store_ = env.store
    runner = env.runtime.probability_runner
    good = {**MODEL}
    bad = {"target_first": 0.9, "stop_first": 0.05, "neither": 0.05}
    for index in range(3):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=9, minute=0) + timedelta(minutes=15 * index),
            model=good)
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=0))

    def drift_records():
        return [r.payload for r in store_.query(type="extraction", limit=200)
                if r.payload.get("kind") == "probability_drift"]

    assert drift_records() == [], "a clean refit records no drift"
    for index in range(10):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=10, minute=5) + timedelta(minutes=5 * index),
            model=bad, outcome="stop_first")
    assert runner.refit_due_scopes(now=DAY.replace(hour=11, minute=30))
    records = drift_records()
    assert len(records) == 1, "ok -> pause on a refit must be recorded once"
    assert records[0]["status"] == "pause" and records[0]["entries_blocked"] is True
    assert sum("drift (pause)" in alert for alert in env.alerts) == 1
    env.store.close()


def test_drift_persisting_across_refits_is_not_recorded_again(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch,
                    config=probability_config(
                        probability__calibration__min_independent_windows=1,
                        probability__calibration__min_effective_days=1,
                        probability__calibration__min_new_labels=2,
                        probability__calibration__refit_seconds=60,
                        probability__calibration__drift_action="pause"))
    store_ = env.store
    runner = env.runtime.probability_runner
    good = {**MODEL}
    bad = {"target_first": 0.9, "stop_first": 0.05, "neither": 0.05}
    for index in range(3):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=9, minute=0) + timedelta(minutes=15 * index),
            model=good)
    assert runner.refit_due_scopes(now=DAY.replace(hour=10, minute=0))
    for index in range(10):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=10, minute=5) + timedelta(minutes=5 * index),
            model=bad, outcome="stop_first")
    assert runner.refit_due_scopes(now=DAY.replace(hour=11, minute=30))

    def drift_records():
        return [r.payload for r in store_.query(type="extraction", limit=200)
                if r.payload.get("kind") == "probability_drift"]

    assert len(drift_records()) == 1
    for index in range(3):
        seed_labelled_forecast(
            store_, as_of=DAY.replace(hour=11, minute=35) + timedelta(minutes=5 * index),
            model=bad, outcome="stop_first")
    assert runner.refit_due_scopes(now=DAY.replace(hour=12, minute=30))
    assert len(store_.query(type="calibration_fit", limit=10)) == 3, "the refit did run"
    assert len(drift_records()) == 1, "a refit repeating the same drift status writes nothing new"
    assert sum("drift (pause)" in alert for alert in env.alerts) == 1
    env.store.close()


def test_digest_reports_skill_separately_from_attribution(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    buy_rows(env)
    for minute in (15, 30, 45):
        tick_at(env, 10, minute)
    tick_at(env, 11, 0)
    digest = generate_digest(env.store, env.config, CALENDAR,
                             start=DAY.date(), end=DAY.date(), now=env.clock)
    section = digest["probability"]
    lineages: dict[tuple, object] = {}
    for rec in env.store.query(type="forecast", limit=100000):
        key = (rec.subject, rec.payload.get("as_of"), rec.payload.get("geometry_hash"))
        lineages.setdefault(key, rec)
    labels = env.store.query(type="forecast_label", limit=100000)
    assert section["forecasts"] == len(lineages)
    assert labels and section["labels"]["total"] == len(labels)
    assert section["labels"]["unlabelable"] == sum(
        1 for rec in labels if rec.payload.get("unlabelable"))
    assert "trades_by_state" in section
    text = render_digest(digest)
    assert "Probability engine (separate from P&L attribution):" in text
    assert (f"labels: {len(labels) - section['labels']['unlabelable']} labelled, "
            f"{section['labels']['unlabelable']} unlabelable") in text
    assert "Attribution total" in text  # the P&L block is untouched
    env.store.close()


def test_legacy_position_is_left_until_flat(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    runner = env.runtime.probability_runner
    position = SimpleNamespace(ticker="SPY", quantity=10.0, market_val=5_000.0)
    runner._portfolio = SimpleNamespace(snapshot=lambda: SimpleNamespace(
        positions=[position]))
    assert runner._legacy_position("SPY") is True
    env.store.append("trade", Trade(trade_id="t-legacy", ticker="SPY", side="buy",
                                    state="open", forecast_id="f-1",
                                    entry_quantity=10.0, filled_quantity=10.0).to_payload(),
                     producer="test", subject="t-legacy")
    assert runner._legacy_position("SPY") is False
    assert runner._legacy_position("NVDA") is False
    env.store.close()


def test_shipped_cutover_values_are_pinned():
    cfg = real_config()
    assert cfg.get("strategy.engine") == "leaderboard"
    assert cfg.get("probability.enabled") is False
    assert cfg.get("orchestrator.research_cycle.enabled") is True
    assert cfg.get("probability.cutover.legacy_position") == "leave_until_flat"


def test_unimplemented_cutover_policy_fails_closed(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    cfg = probability_config(probability__cutover__legacy_position="adopt")
    with pytest.raises(ValueError, match="not implemented"):
        make_runtime(env, config=cfg)
    env.store.close()


# -- replay-harness dry run (bars mode) ------------------------------------------

@pytest.mark.slow
def test_replay_bars_mode_probability_soak(tmp_path, monkeypatch):
    from moomoo_bot.replay import BarReplay

    clock = Clock(DAY.replace(hour=9, minute=45))
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    days = [DAY + timedelta(days=offset) for offset in range(3)]
    bars = {ticker: [bar for day in days
                     for bar in session_bars(ticker, day, start=price, wiggle=0.01)]
            for ticker, price in PRICES.items()}
    news = []
    for day in days:
        for ticker in TICKERS:
            news.append({
                "at": day.replace(hour=9, minute=45),
                "item": {"source": "news", "tickers": [ticker],
                         "title": f"{ticker} demand outlook improves",
                         "text": f"{ticker} demand outlook improves.",
                         "normalized": f"{ticker} demand outlook improves.",
                         "event_type": "news", "is_official": False, "url": ""},
                "interpretation": {"ticker": ticker, "relevant": True,
                                   "sentiment": "bullish", "category": "product",
                                   "thesis_impact": "supports", "importance": 0.6,
                                   "supporting_evidence": [], "uncertainty": 0.1,
                                   "abstain": False, "reasoning_summary": "ok",
                                   "source": "news"},
            })
    transport = ForecasterTransport()
    replay = BarReplay(bars, config=probability_config(), news=news,
                       transport=transport)
    try:
        report = replay.run()
        stored = replay.store
        forecasts = stored.query(type="forecast", limit=100000)
        assert forecasts, "the soak produced forecasts"
        labels = stored.query(type="forecast_label", limit=100000)
        assert labels, "completed horizons were labelled"
        assert any(not rec.payload.get("unlabelable") for rec in labels)
        states: dict[str, str] = {}
        for rec in stored.query(type="trade", limit=100000):  # newest first
            states.setdefault(rec.payload["trade_id"], rec.payload["state"])
        assert states, "at least one bracket was opened and traced"
        assert set(states.values()) == {"closed"}, "every bracket exited and reconciled"
        legs = {(rec.payload.get("trade_id"), rec.payload.get("leg"))
                for rec in stored.query(type="order_intent", limit=100000)}
        assert all((tid, "entry") in legs and (tid, "time_exit") in legs
                   for tid in states), "each trade has distinct flushed leg intents"
        closed_r = [rec.payload["realized_r"]
                    for rec in stored.query(type="trade", limit=100000)
                    if rec.payload.get("realized_r") is not None]
        assert closed_r, "closed trades carry realized R"
        kinds = report["decision_kinds"]
        assert sum(kinds.values()) > 0, \
            "replay must derive decision kinds from the stored trigger"
        assert "leaderboard_entry" not in kinds
        orders = stored.query(type="order", limit=100000)
        assert orders and all(o.payload.get("trade_id") and o.payload.get("leg")
                              for o in orders), \
            "every soaked order belongs to a bracket leg (no legacy buys)"
        roles = {role for role, _ in transport.calls}
        assert not (roles & RESEARCH_ROLES)
    finally:
        replay.close()
