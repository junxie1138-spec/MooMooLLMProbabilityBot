"""Offline dream-note benchmark: arm selection, matching, scoring, decisions,
exports (deterministic; the model is a scripted client)."""

import json
import types
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.dreaming.proposals import note_fingerprint
from moomoo_bot.interpret import AgentError
from moomoo_bot.probability.dream_benchmark import (
    KILL_PROVENANCE,
    MARKET_GATES,
    ResultStore,
    _drift_as_of,
    _risk_gates,
    frozen_memory,
    run_session,
    session_open,
    write_exports,
)
from moomoo_bot.probability.forecaster import (
    ForecastRunner,
    input_packet,
    recent_evidence,
)
from moomoo_bot.probability.geometry import Geometry
from moomoo_bot.probability.policy import PolicyDecision, record_policy, size_entry
from moomoo_bot.sizing import SizingContext
from helpers import add_news, config_with, store

REPO = Path(__file__).resolve().parents[1]
SESSION = "2026-11-16"
AT = datetime(2026, 11, 16, 12, 0, tzinfo=ET)
LABEL_AT = datetime(2026, 11, 16, 16, 0, tzinfo=ET)
PRE_OPEN = datetime(2026, 11, 16, 8, 0, tzinfo=ET)
NEWS_AT = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
LATER = datetime(2026, 11, 16, 13, 0, tzinfo=ET)

HIGH = {"target_first": 0.55, "stop_first": 0.25, "neither": 0.20}
LOW = {"target_first": 0.30, "stop_first": 0.45, "neither": 0.25}


def geometry() -> Geometry:
    return Geometry(
        bracket_mode="atr", sl_bp=150.0, tp_bp=225.0, horizon_bars=4,
        horizon_minutes=60, reward_risk=1.5, geometry_version="equity-atr-v1",
        geometry_hash="geom-abc", atr=1.5, atr_pct=1.0, sessions_used=10,
        adjustment_epoch=0,
        cost_snapshot={"entry_bp": 5.5, "target_exit_bp": 2.0,
                       "stop_exit_bp": 10.0, "time_exit_bp": 4.0,
                       "source": "configured"})


def answer(probs: dict, *, p: float, evidence_id: str) -> dict:
    choice = max(probs, key=probs.get)
    return {"long_bracket": {"type": "choice", "probabilities": dict(probs),
                             "choice": choice},
            "direction": {"type": "noul", "noul": p},
            "rationale": "Fixture rationale.", "cited_evidence_ids": [evidence_id]}


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def dispatch(self, role, task, context, timeout):
        self.calls.append({"role": role, "task": task, "context": context})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 40


class FakeClient:
    """Same surface as QcaClient: dispatch(..., timeout=) plus a token ledger."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.ledger = types.SimpleNamespace(total_spent=0)

    def dispatch(self, role, task, context, *, timeout):
        self.calls.append({"role": role, "task": task, "context": context})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        self.ledger.total_spent += 40
        return item


def make_note(note_id="note-1", text=None, baskets=(), version_note=False) -> dict:
    text = text or ("prefer the freshest interpretation and say when evidence "
                    "is thin")
    return {"note_id": note_id, "key": f"key_{note_id.replace('-', '_')}",
            "note": text, "tags": [], "baskets": list(baskets),
            "source_forecast_ids": ["fc-source-1"], "evidence_ids": ["ev-source"],
            "observed_error": "stale evidence was cited", "supporting_cases": 1,
            "counterexamples": [], "fingerprint": note_fingerprint(text)}


def seed_memory(st, *, version=1, status="active", note=None,
                at=PRE_OPEN, baskets=()) -> None:
    payload = {"version": version, "status": status,
               "created_at": to_utc_iso(at), "activated_at": to_utc_iso(at),
               "source_run_id": f"run-{version}",
               "notes": [note or make_note(baskets=baskets)]}
    st.append("dream_memory", payload, producer="dream_service", subject="memory",
              recorded_at=at)


class Harness:
    def __init__(self, *, live_notes: bool):
        self.store = store()
        self.calendar = MarketCalendar()
        self.live_on = config_with(probability__dreaming__live__enabled=True,
                                   probability__forecaster__retries=0)
        self.live_off = config_with(probability__dreaming__live__enabled=False,
                                    probability__forecaster__retries=0)
        self.live_cfg = self.live_on if live_notes else self.live_off
        self.bench_cfg = self.live_off
        self._seed_risk()

    def _seed_risk(self) -> None:
        self.store.append("feature_snapshot", {"equity": 100_000.0},
                          producer="risk_engine", subject="equity_peak",
                          recorded_at=datetime(2026, 11, 13, 16, 0, tzinfo=ET))
        window = self.calendar.daily_loss_window_start(AT)
        self.store.append("feature_snapshot", {"equity": 100_000.0},
                          producer="proposal_validator",
                          subject=f"equity_baseline:{window.date().isoformat()}",
                          recorded_at=datetime(2026, 11, 13, 16, 1, tzinfo=ET))

    def news(self, ticker: str, at: datetime = NEWS_AT) -> None:
        add_news(self.store, f"{ticker} guidance raised", ticker=ticker, now=at)

    def sizing_ctx(self, ticker: str) -> SizingContext:
        return SizingContext(
            ticker=ticker, basket="high_vol", equity=100_000.0, cash=60_000.0,
            price=100.0, atr=1.5, atr_pct=1.0, percentile=99.0, rank=1,
            entry_ready=True, eligible=True, blocked=False, spread_bps=5.0,
            current_weight=0.0, effective_weights={}, cluster=None,
            cluster_members=(), sector=None, sector_members=(),
            basket_members=(ticker,), basket_ceiling=0.2)

    def forecast(self, ticker: str, at: datetime, probs: dict, *, p: float,
                 action: str = "buy", label: str | None = None,
                 realized_r: float | None = None,
                 transport=None, live_notes: bool | None = None) -> dict:
        self.news(ticker)
        evidence = recent_evidence(self.store, ticker, now=at, strict_before=at)
        raw = answer(probs, p=p, evidence_id=evidence[0]["id"])
        live_cfg = self.live_cfg
        if live_notes is not None:
            live_cfg = self.live_on if live_notes else self.live_off
        runner = ForecastRunner(self.store, live_cfg,
                                transport or ScriptedTransport(raw),
                                now=lambda: at)
        request = self._request(ticker, at, evidence, probs, p, live_cfg)
        outcome = runner.run(request)
        ctx = self.sizing_ctx(ticker)
        inputs = {"ctx": asdict(ctx), "sl_bp": 150.0, "correlated": False,
                  "high_volatility": False, "drawdown": 0.0,
                  "competition_room": 0.1, "config_hash": live_cfg.hash}
        sizing = None
        if action == "buy":
            sizing = size_entry(config=live_cfg, ctx=ctx, sl_bp=150.0,
                                confidence=p, correlated=False,
                                high_volatility=False, drawdown=0.0,
                                competition_room=0.1)
            assert not sizing.get("blocked"), sizing
        decision = PolicyDecision(
            action=action,
            gates=[{"gate": name, "passed": True, "reason": ""}
                   for name in MARKET_GATES],
            ev={}, reasons=[] if action == "buy" else ["fixture: no entry"])
        head = record_policy(self.store, forecast_record_id=outcome.record_id,
                             decision=decision, sizing=sizing,
                             sizing_inputs=inputs, now=at)
        if label is not None:
            self.store.append(
                "forecast_label",
                {"forecast_id": head, "session_date": SESSION,
                 "adjustment_epoch": 0, "outcome": label,
                 "realized_r": realized_r, "unlabelable": False},
                producer="probability_runner", subject=head, recorded_at=LABEL_AT)
        return {"base": outcome.record_id, "head": head,
                "evidence_ids": list(outcome.payload["evidence_ids"]),
                "sizing": sizing, "parsed": outcome.payload["parsed_answers"]}

    def _request(self, ticker, at, evidence, probs, p, cfg):
        from moomoo_bot.probability.forecaster import ForecastRequest
        ids = [row["id"] for row in evidence]
        return ForecastRequest(
            ticker=ticker, rank=1, percentile=99.0, basket="high_vol",
            leaderboard_row={"ticker": ticker, "rank": 1, "score": 0.9},
            geometry=geometry(), screen_hash="screen-abc",
            base_rates={"ticker": ticker, "geometry_hash": "geom-abc",
                        "entry_blocked": False, "probabilities": {
                            "target_first": 0.40, "stop_first": 0.35,
                            "neither": 0.25}},
            base_rate_snapshot_id="br-1", question_set_version="equity-v2.0",
            forecaster_version="v1", session_date=SESSION,
            evidence_ids=ids, evidence=evidence,
            bar_features={"bars": 370, "last_close": 100.0, "atr": 1.5,
                          "atr_pct": 1.0,
                          "last_bar_end": "2026-11-16T16:45:00Z"},
            portfolio_facts={"equity": 100_000.0, "cash": 60_000.0,
                             "current_weight": 0.0},
            config_snapshot={"hash": cfg.hash},
            calibration_scope={}, calibration_weights={"w_model": 0.5})

    def run(self, client=None, *, config=None, full_replay=False, now=None,
            factory=None) -> tuple[dict, ResultStore]:
        results = getattr(self, "_results", None) or ResultStore()
        self._results = results
        result = run_session(
            self.store, config or self.bench_cfg, results, session_date=SESSION,
            cutoff=datetime(2026, 11, 16, 17, 0, tzinfo=ET), full_replay=full_replay,
            client_factory=factory or (lambda: client), calendar=self.calendar,
            now=now or (lambda: datetime(2026, 11, 16, 17, 0, tzinfo=ET)))
        return result, results


def case_of(results: ResultStore, variant: str, forecast: dict) -> dict:
    return results.get_case(variant, forecast["base"])


# -- arm selection ---------------------------------------------------------------

def test_live_dreaming_reuses_live_arm_and_runs_only_offline_control():
    h = Harness(live_notes=True)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    client = FakeClient(answer(LOW, p=0.55, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["live_arm"] == "dreaming"
    assert case["offline_arm"] == "control"
    assert case["treatment"] == "control"
    assert case["arms"]["live"]["notes"]["note_ids"] == ["note-1"]
    assert case["arms"]["live"]["source"] == "live_record"
    assert len(client.calls) == 1
    assert "review_notes" not in client.calls[0]["context"]
    assert case["status"] == "scored"


def test_live_control_with_eligible_notes_runs_only_offline_dreaming():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["live_arm"] == "control"
    assert case["offline_arm"] == "dreaming"
    assert case["treatment"] == "dreaming"
    assert case["live_notes"] is None
    assert len(client.calls) == 1
    block = client.calls[0]["context"]["review_notes"]
    assert [note["id"] for note in block["notes"]] == ["note-1"]
    assert case["status"] == "scored"


def test_no_applicable_notes_makes_no_model_call_and_counts_as_coverage():
    h = Harness(live_notes=False)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)

    def explode():
        raise AssertionError("no model call may happen without a treatment")

    result, results = h.run(factory=explode)
    case = case_of(results, result["variant"], forecast)
    assert case["treatment"] == "none"
    assert case["status"] == "no_treatment"
    summary = json.loads(Path(write_exports(
        results, REPORTS, session_date=SESSION, variant=result["variant"]
    )["summary_path"]).read_text(encoding="utf-8"))
    assert summary["counts"]["no_treatment"] == 1
    assert summary["counts"]["valid_pairs"] == 0
    assert summary["coverage_view"]["cases"] == 1
    assert summary["offline"]["calls"] == 0
    assert summary["arms"]["pending"] == {"control": 0, "dreaming": 0}


def test_full_replay_without_applicable_notes_makes_zero_calls():
    h = Harness(live_notes=False)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)

    def explode():
        raise AssertionError("a no-treatment full replay must not dispatch")

    result, results = h.run(factory=explode, full_replay=True)
    case = case_of(results, result["variant"], forecast)
    assert result["mode"] == "full_replay"
    assert case["treatment"] == "none"
    assert case["status"] == "no_treatment"
    assert case["arms"] == {}
    again, _ = h.run(factory=explode, full_replay=True)
    assert again["stats"]["reused"] == 1  # complete, nothing left to build


def test_basket_mismatch_notes_are_not_applicable():
    h = Harness(live_notes=False)
    seed_memory(h.store, note=make_note(baskets=("other_basket",)))
    h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first", realized_r=2.0)

    def explode():
        raise AssertionError("basket-tagged notes do not apply here")

    h.run(factory=explode)


def test_live_refusal_is_preserved_and_not_replaced():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0,
                          transport=ScriptedTransport(AgentError("agent down")))
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["arms"]["live"]["issues"][0].startswith("agent failed:")
    assert case["arms"]["live"]["valid"] is False
    assert len(client.calls) == 1
    assert case["status"] == "unscorable"
    assert "agent down" in case["arms"]["live"]["issues"][0]
    assert case["arms"]["live"]["source"] == "live_record"


def test_live_entry_rejected_after_validation_scores_as_no_entry():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    h.store.append("extraction",
                   {"kind": "probability_entry_rejected", "ticker": "AAPL",
                    "forecast_id": forecast["head"], "reasons": ["stale citation"]},
                   producer="probability_runner", subject="AAPL",
                   recorded_at=AT + timedelta(seconds=1))
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["arms"]["live"]["entry_rejected"]["reasons"] == ["stale citation"]
    control = case["decision"]["control"]
    assert control["action"] == "no-action"
    assert control["reason"] == "entry_rejected_after_validation"
    assert control["pnl_usd"] == 0.0
    assert case["decision"]["dreaming"]["action"] == "buy"


def test_live_buy_validation_is_marked_recorded_not_passed():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    validation = case_of(results, result["variant"], forecast)["decision"]["control"]["validation"]
    assert validation["status"] == "recorded"
    assert validation["unverified"] == ["validation_not_replayed"]


# -- matching / replay modes ----------------------------------------------------

def test_prompt_mismatch_skips_by_default_and_full_replay_is_separate():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    changed = config_with(probability__forecaster__prompt_version="v2",
                          probability__forecaster__retries=0)

    def explode():
        raise AssertionError("a mismatched packet must not be dispatched")

    result, results = h.run(factory=explode, config=changed)
    case = case_of(results, result["variant"], forecast)
    assert case["status"] == "excluded"
    assert case["exclusion"] == "prompt_version_changed"

    client = FakeClient(answer(LOW, p=0.55, evidence_id=forecast["evidence_ids"][0]),
                        answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    full, full_results = h.run(client, config=changed, full_replay=True)
    assert full["mode"] == "full_replay"
    assert full["variant"] != result["variant"]
    assert len(client.calls) == 2
    full_case = case_of(full_results, full["variant"], forecast)
    assert full_case["mode"] == "full_replay"
    assert full_case["status"] == "scored"
    assert set(full_results.variants()) == {result["variant"], full["variant"]}


def test_missing_packet_is_unreplayable_even_in_full_replay():
    h = Harness(live_notes=False)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    head = h.store.get(forecast["head"]).payload
    bare = {k: v for k, v in head.items() if k != "input_packet"}
    bare_id = h.store.append("forecast", bare, producer="fixture",
                             subject="AAPL", recorded_at=AT, supersedes=forecast["head"])
    assert bare_id
    result, results = h.run(config=config_with(
        probability__forecaster__prompt_version="v2"))
    cases = results.cases(result["variant"], SESSION)
    assert any(c["exclusion"] == "no_input_packet" for c in cases)


def test_later_evidence_and_staged_notes_cannot_enter_either_prompt():
    h = Harness(live_notes=False)
    seed_memory(h.store, version=1)
    seed_memory(h.store, version=2, status="staged", at=LATER,
                note=make_note("note-2", text="staged text must never reach a prompt"))
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    later_item, later_interp = add_news(h.store, "AAPL later headline", ticker="AAPL",
                                        now=LATER, seq=9)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    context = client.calls[0]["context"]
    supplied = {row["id"] for row in context["evidence"]}
    assert later_item not in supplied and later_interp not in supplied
    assert supplied == set(forecast["evidence_ids"])
    assert [note["id"] for note in context["review_notes"]["notes"]] == ["note-1"]
    assert "staged text" not in json.dumps(context)
    frozen = frozen_memory(h.store, at=datetime(2026, 11, 16, 9, 30, tzinfo=ET))
    assert frozen["version"] == 1


def test_pending_label_joins_later_without_new_model_calls():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["status"] == "pending_label"
    assert case["scores"] is None
    assert len(client.calls) == 1
    h.store.append(
        "forecast_label",
        {"forecast_id": forecast["head"], "session_date": SESSION,
         "adjustment_epoch": 0, "outcome": "target_first", "realized_r": 2.0,
         "unlabelable": False},
        producer="probability_runner", subject=forecast["head"],
        recorded_at=LABEL_AT)

    def explode():
        raise AssertionError("a matured label must not regenerate forecasts")

    again, again_results = h.run(factory=explode)
    assert again["variant"] == result["variant"]
    case = case_of(again_results, again["variant"], forecast)
    assert case["status"] == "scored"
    assert case["scores"]["pair_count"] == 1
    assert case["decision"]["impact_usd"] is not None
    assert len(again_results.cases(again["variant"], SESSION)) == 1


def test_live_no_trade_attempt_can_be_scored_and_missing_gates_are_null():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, action="no-action",
                          label="target_first", realized_r=2.0)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    case = case_of(results, result["variant"], forecast)
    assert case["decision"]["control"]["pnl_usd"] == 0.0
    assert case["decision"]["dreaming"]["action"] == "buy"
    assert case["decision"]["impact_usd"] is not None

    # A head recorded without market gate facts cannot be re-decided honestly.
    h2 = Harness(live_notes=False)
    seed_memory(h2.store)
    blind = h2.forecast("AAPL", AT, HIGH, p=0.62, action="no-action",
                        label="target_first", realized_r=2.0)
    payload = dict(h2.store.get(blind["head"]).payload)
    payload["gate_trace"] = []
    blind_head = h2.store.append("forecast", payload, producer="fixture",
                                 subject="AAPL", recorded_at=AT,
                                 supersedes=blind["head"])
    h2.store.append("forecast_label",
                    {"forecast_id": blind_head, "session_date": SESSION,
                     "adjustment_epoch": 0, "outcome": "target_first",
                     "realized_r": 2.0, "unlabelable": False},
                    producer="probability_runner", subject=blind_head,
                    recorded_at=LABEL_AT)
    client2 = FakeClient(answer(HIGH, p=0.62, evidence_id=blind["evidence_ids"][0]))
    result2, results2 = h2.run(client2)
    case2 = results2.get_case(result2["variant"], blind["head"])
    assert case2["decision"]["impact_usd"] is None
    assert case2["decision"]["dreaming"]["reason"] == "market_gate_facts_missing"


# -- decisions -------------------------------------------------------------------

def test_signed_after_cost_totals_for_avoided_loser_missed_winner_added_trade():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    avoided = h.forecast("AAPL", AT, HIGH, p=0.62, action="buy",
                         label="stop_first", realized_r=-1.0)
    missed = h.forecast("MSFT", AT + timedelta(minutes=15), LOW, p=0.55,
                        action="no-action", label="target_first", realized_r=2.0)
    added = h.forecast("AMZN", AT + timedelta(minutes=30), HIGH, p=0.62,
                       action="buy", label="stop_first", realized_r=-0.5,
                       live_notes=True)
    client = FakeClient(
        answer(LOW, p=0.55, evidence_id=avoided["evidence_ids"][0]),
        answer(HIGH, p=0.62, evidence_id=missed["evidence_ids"][0]),
        answer(LOW, p=0.55, evidence_id=added["evidence_ids"][0]))
    result, results = h.run(client)
    a = case_of(results, result["variant"], avoided)["decision"]
    b = case_of(results, result["variant"], missed)["decision"]
    c = case_of(results, result["variant"], added)["decision"]
    assert a["control"]["pnl_usd"] == pytest.approx(-120.0)
    assert a["dreaming"]["pnl_usd"] == 0.0
    assert a["impact_usd"] == pytest.approx(120.0)
    assert a["entry_skipped"] is True
    assert b["control"]["pnl_usd"] == 0.0
    assert b["dreaming"]["pnl_usd"] == pytest.approx(240.0)
    assert b["impact_usd"] == pytest.approx(240.0)
    assert b["entry_added"] is True
    assert c["dreaming"]["pnl_usd"] == pytest.approx(-60.0)
    assert c["control"]["pnl_usd"] == 0.0
    assert c["impact_usd"] == pytest.approx(-60.0)
    summary = json.loads(Path(write_exports(
        results, REPORTS, session_date=SESSION, variant=result["variant"]
    )["summary_path"]).read_text(encoding="utf-8"))
    assert summary["decision"]["quantified"] == 3
    assert summary["decision"]["impact_usd"] == pytest.approx(
        a["impact_usd"] + b["impact_usd"] + c["impact_usd"])


# -- safety and exports ----------------------------------------------------------

def test_benchmark_writes_nothing_to_the_evidence_store():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    before = [(rec.id, rec.type) for rec in h.store.query(limit=100000)]
    memory_before = len(h.store.query(type="dream_memory", limit=10000))
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    h.run(client)
    after = [(rec.id, rec.type) for rec in h.store.query(limit=100000)]
    assert after == before
    assert len(h.store.query(type="dream_memory", limit=10000)) == memory_before


def test_runtime_paths_do_not_import_the_benchmark():
    for rel in ("src/moomoo_bot/runtime.py",
                "src/moomoo_bot/probability/directional.py",
                "src/moomoo_bot/probability/forecaster.py",
                "src/moomoo_bot/probability/dream_benchmark.py"):
        text = (REPO / rel).read_text(encoding="utf-8")
        if rel.endswith("dream_benchmark.py"):
            imports = [ln for ln in text.splitlines()
                       if ln.lstrip().startswith(("from ", "import "))]
            assert not any(word in ln for ln in imports
                           for word in (".broker", ".execution", ".runtime")), imports
        else:
            assert "dream_benchmark" not in text


def test_failing_offline_client_does_not_break_the_run():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)

    def broken():
        raise RuntimeError("no api key today")

    result, results = h.run(factory=broken)
    case = case_of(results, result["variant"], forecast)
    assert case["status"] == "offline_not_run"
    assert "no api key" in case["offline_error"]
    summary = json.loads(Path(write_exports(
        results, REPORTS, session_date=SESSION, variant=result["variant"]
    )["summary_path"]).read_text(encoding="utf-8"))
    assert summary["counts"]["offline_not_run"] == 1
    assert summary["counts"]["note_applied"] == 0  # notes never reached a model


def test_charts_regenerate_without_duplicating_totals_or_calling_models():
    h = Harness(live_notes=False)
    seed_memory(h.store)
    forecast = h.forecast("AAPL", AT, HIGH, p=0.62, label="target_first",
                          realized_r=2.0)
    client = FakeClient(answer(HIGH, p=0.62, evidence_id=forecast["evidence_ids"][0]))
    result, results = h.run(client)
    calls = len(client.calls)
    first = write_exports(results, REPORTS, session_date=SESSION,
                          variant=result["variant"])
    second = write_exports(results, REPORTS, session_date=SESSION,
                           variant=result["variant"])
    assert len(client.calls) == calls == 1
    assert len(results.cases(result["variant"], SESSION)) == 1
    assert second["chart_variant"] == result["variant"]
    daily = Path(second["daily_path"]).read_text(encoding="utf-8").splitlines()
    assert len(daily) == 1
    assert json.loads(daily[0])["decision"]["impact_usd"] == pytest.approx(
        json.loads(Path(first["summary_path"]).read_text(encoding="utf-8"))
        ["decision"]["impact_usd"])
    for chart in (second["decision_chart"], second["forecast_chart"]):
        assert "<svg" in Path(chart).read_text(encoding="utf-8")


def test_variant_is_independent_of_the_memory_version():
    h1 = Harness(live_notes=False)
    seed_memory(h1.store, version=1)
    f1 = h1.forecast("AAPL", AT, HIGH, p=0.62, label="target_first", realized_r=2.0)
    r1, _ = h1.run(FakeClient(answer(HIGH, p=0.62, evidence_id=f1["evidence_ids"][0])))

    h2 = Harness(live_notes=False)
    seed_memory(h2.store, version=2,
                note=make_note("note-2", text="different guidance for next week"))
    f2 = h2.forecast("AAPL", AT, HIGH, p=0.62, label="target_first", realized_r=2.0)
    r2, _ = h2.run(FakeClient(answer(HIGH, p=0.62, evidence_id=f2["evidence_ids"][0])))
    assert r1["variant"] == r2["variant"]


def test_session_open_ignores_the_broker_current_state():
    h = Harness(live_notes=False)
    assert session_open(h.calendar, SESSION) == datetime(2026, 11, 16, 9, 30, tzinfo=ET)


def test_drift_replay_carries_model_weight_zero():
    h = Harness(live_notes=False)
    h.store.append("extraction",
                   {"kind": "probability_drift", "status": "ok",
                    "model_weight_zero": True, "entries_blocked": False},
                   producer="measurement", subject="scope-1", recorded_at=AT)
    payload = {"calibration_scope": {"scope_hash": "scope-1"}}
    assert _drift_as_of(h.store, payload, AT + timedelta(minutes=1)) == {
        "status": "ok", "model_weight_zero": True}


def test_kill_gate_honors_the_operator_resume_level():
    h = Harness(live_notes=False)
    h.store.append("risk_resolution",
                   {"provenance": KILL_PROVENANCE, "reason": "operator resume",
                    "equity_at_resume": 88_000.0},
                   producer="ops", subject="portfolio",
                   recorded_at=AT - timedelta(minutes=5))
    cfg = {"risk": {"max_drawdown_pct": 0.10, "daily_loss_stop_pct": 0.03}}
    above = _risk_gates(h.store, cfg, h.calendar, equity=89_000.0, as_of=AT)
    assert above["kill_switch_clear"] is True  # 11% below peak, but above the resume
    below = _risk_gates(h.store, cfg, h.calendar, equity=87_000.0, as_of=AT)
    assert below["kill_switch_clear"] is False


def test_input_packet_tolerates_a_non_mapping_agent_block():
    cfg = config_with(agents__probability_forecaster="not-a-mapping")
    request = types.SimpleNamespace(bar_features={}, portfolio_facts={},
                                    config_snapshot={})
    packet = input_packet(request, cfg, {"task": "forecast"})
    assert packet["forecaster_settings"] == {}


REPORTS = Path(__file__).resolve().parent / "_benchmark_reports"


def _cli():
    import sys

    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import benchmark_dreaming
    finally:
        sys.path.remove(str(REPO / "scripts"))
    return benchmark_dreaming


def test_cli_report_needs_no_evidence_store_and_rejects_negative_caps(tmp_path):
    cli = _cli()
    results = tmp_path / "benchmark_results.sqlite3"
    assert cli.main(["report", "--results", str(results),
                     "--out", str(tmp_path / "out")]) == 2
    assert not results.exists()
    assert cli.main(["run", "--max-cases", "-1",
                     "--results", str(results)]) == 2


def test_cli_run_lock_blocks_a_second_run(tmp_path):
    cli = _cli()
    from moomoo_bot.store.store import EvidenceStore

    evidence = tmp_path / "evidence.sqlite3"
    EvidenceStore(evidence).close()
    results = tmp_path / "benchmark_results.sqlite3"
    Path(str(results) + ".lock").touch()
    try:
        code = cli.main(["run", "--store", str(evidence), "--results", str(results),
                         "--out", str(tmp_path / "out")])
        assert code == 2
    finally:
        Path(str(results) + ".lock").unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _clean_reports():
    REPORTS.mkdir(parents=True, exist_ok=True)
    for old in REPORTS.glob("*"):
        if old.is_file():
            old.unlink()
    yield
    for old in REPORTS.rglob("*"):
        if old.is_file():
            old.unlink()
    for old in sorted(REPORTS.rglob("*"), reverse=True):
        if old.is_dir():
            old.rmdir()
    REPORTS.rmdir()
