"""Tests for the standalone replay harness (replay/replay.py).

Everything here is offline: the MCP transport is stubbed, so no test can reach
the broker or place a paper order. Delete the harness by deleting replay/ and
this file.
"""

from __future__ import annotations

import importlib.util
import socket
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from moomoo_bot.broker.moomoo_mcp import MoomooMCPClient
from moomoo_bot.broker.types import BrokerError, OrderRequest
from moomoo_bot.clock import now_utc, parse_utc

_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("replay_harness", _ROOT / "replay" / "replay.py")
replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay)

ACC = replay.HARNESS_ACCOUNT       # the only book this harness may touch
COMPETITION = "5829978"            # the contest book — never touched by the harness
OTHER_BOOK = "5827153"
PRICES = {"NVDA": 100.0, "AMD": 120.0, "GOOGL": 170.0, "MU": 90.0, "TSLA": 240.0}
TITLE = "US Margin Account [Paper Trading]"


# -- stubs ------------------------------------------------------------------------


class StubMCP:
    """Stands in for MCPClient: records tool calls and serves canned data."""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls: list[tuple[str, dict]] = []
        self._up = False

    def initialize(self):
        self._up = True

    def close(self):
        self._up = False

    def is_connected(self):
        return self._up

    def call(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        return self.results[name]

    def tools(self) -> list[str]:
        return [name for name, _ in self.calls]


class StubSecrets:
    def get(self, key, default=None):
        return "test-token" if key == "qoder_cloud.api_key" else default


def _row(account_id=ACC, market_id=100, account_type=1, title=TITLE):
    return {"account_id": account_id, "account_title": title,
            "market_id": market_id, "account_type": account_type}


def _accounts(*rows):
    return {"ret_code": 0, "data": {"accounts": list(rows)}}


def _guard(results=None, *, acc_id=ACC, market_id=100, max_orders=0):
    mcp = StubMCP(_accounts(_row()) if results is None else results)
    client = MoomooMCPClient(mcp, acc_id=acc_id, market_id=market_id)
    return replay.PaperGuard(client, max_orders=max_orders), mcp


TINY = {
    "id": "tiny",
    "clock": "2026-11-16T10:00:00-05:00",
    "broker": {"cash": 50000.0, "prices": PRICES},
    "steps": [{
        "articles": [{
            "source": "earnings_release", "tickers": ["NVDA"], "event_type": "earnings",
            "title": "Nvidia beats estimates on datacenter revenue",
            "text": "Nvidia quarterly results beat revenue estimates on continued "
                    "datacenter demand, according to the company's release.",
            "published": "2026-11-16T09:58:00-05:00"}],
        "agent": {
            "interpret": {"relevant": True, "sentiment": "bullish", "category": "earnings",
                          "thesis_impact": "supports", "importance": 0.9,
                          "uncertainty": 0.1, "abstain": False,
                          "reasoning_summary": "beat and raise"},
            "propose": {"action": "buy", "target_weight": 0.10, "confidence": 0.8,
                        "thesis": "beat supports the demand thesis",
                        "invalidation": "demand collapses"}},
        "advance": 5}],
    "expect": {"cycles": 1, "orders": 1, "fills": 1, "broker_submits": 1,
               "positions": {"NVDA": 50}, "cash": 45000.0},
}


def _run(scenario: dict, tmp_path: Path):
    run = replay.ReplayRun(scenario, store_path=tmp_path / f"{scenario['id']}.sqlite3")
    try:
        run.run()
        summary, trace = run.summary(), run.trace()
    finally:
        run.close()
    return run, summary, trace


def _failures(expect: dict, summary: dict) -> list[str]:
    return [f"{c['key']}: expected={c['expected']!r} observed={c['observed']!r}"
            for c in replay.check_expectations(expect, summary) if not c["pass"]]


# -- account pinning ----------------------------------------------------------------


def test_check_account_refuses_every_book_but_the_pinned_one():
    assert replay.check_account(None) == ACC
    assert replay.check_account(ACC) == ACC
    with pytest.raises(replay.HarnessAccountError, match="competition"):
        replay.check_account(COMPETITION)
    for other in (OTHER_BOOK, "5827150", "1", "  ", f"{ACC} ", f"0{ACC}"):
        with pytest.raises(replay.HarnessAccountError, match="not authorized"):
            replay.check_account(other)


def test_guard_re_checks_the_pin_before_every_account_scoped_call():
    guard, mcp = _guard({"sim_trade_account_list": _accounts(_row()),
                         "sim_trade_input_order": {"ret_code": 0, "data": {"order_id": "O1"}}})
    guard.client.connect()
    seen = len(mcp.calls)
    req = OrderRequest("NVDA", "buy", 1, "market", "cid-1")
    calls = [lambda: guard.get_quote("NVDA"), lambda: guard.get_account(),
             lambda: guard.get_positions(), lambda: guard.get_open_orders(),
             lambda: guard.submit_order(req), lambda: guard.cancel_order("cid-1"),
             lambda: guard.modify_order("cid-1", quantity=2), lambda: guard.connect()]

    guard.client.acc_id = COMPETITION          # a config/scenario/agent override attempt
    for call in calls:
        with pytest.raises(replay.HarnessAccountError, match="account pin lost"):
            call()
    guard.client.acc_id, guard.client.market_id = ACC, 1   # right book, wrong market
    for call in calls:
        with pytest.raises(replay.HarnessAccountError, match="account pin lost"):
            call()
    assert len(mcp.calls) == seen              # nothing reached the broker


def test_order_cap_blocks_submissions_before_the_broker():
    guard, mcp = _guard({"sim_trade_account_list": _accounts(_row()),
                         "sim_trade_cash_info": {"ret_code": 0, "data": {"balance": 1000000}},
                         "sim_trade_input_order": {"ret_code": 0, "data": {"order_id": "O1"}}},
                        max_orders=0)
    guard.client.connect()
    req = OrderRequest("NVDA", "buy", 1, "market", "cid-1")
    with pytest.raises(BrokerError, match="order cap"):
        guard.submit_order(req)
    assert "sim_trade_input_order" not in mcp.tools()   # reads stay allowed
    guard.get_account()

    guard.max_orders = 1
    guard.submit_order(req)
    with pytest.raises(BrokerError, match="order cap"):
        guard.submit_order(req)
    assert mcp.tools().count("sim_trade_input_order") == 1


@pytest.mark.parametrize("rows, match", [
    ([], "not in this login"),                                    # missing => fail closed
    ([_row(account_id=OTHER_BOOK)], "not in this login"),
    ([_row(market_id=1)], "market 1"),
    ([_row(account_type=2)], "competition account_type"),          # the challenge book type
    ([_row(account_type=9)], "unrecognized account_type"),
    ([{"account_id": ACC, "market_id": 100}], "unrecognized account_type"),
])
def test_verify_paper_account_fails_closed(rows, match):
    guard, _ = _guard({"sim_trade_account_list": _accounts(*rows)})
    with pytest.raises(replay.HarnessAccountError, match=match):
        replay.verify_paper_account(guard)


def test_verify_paper_account_picks_the_pinned_row_read_only():
    guard, mcp = _guard({"sim_trade_account_list": _accounts(
        _row(account_id=OTHER_BOOK), _row(), _row(account_id=COMPETITION, account_type=2))})
    assert replay.verify_paper_account(guard) == {
        "account_id": ACC, "account_title": TITLE, "account_type": 1, "market_id": 100}
    assert mcp.tools() == ["sim_trade_account_list"]


def test_build_paper_client_pins_the_book_and_opens_no_connection(monkeypatch):
    seen: dict[str, str] = {}

    def fake_mcp(url, token, **kwargs):
        seen.update(url=url, token=token)
        return StubMCP()

    monkeypatch.setattr(replay, "MCPClient", fake_mcp)
    monkeypatch.setattr(replay, "Secrets", StubSecrets)
    guard = replay.build_paper_client(max_orders=0)
    assert (guard.client.acc_id, guard.client.market_id) == (ACC, replay.HARNESS_MARKET)
    assert seen["token"] == "test-token" and seen["url"].startswith("https://")
    assert not guard.client.is_connected()      # credentials loaded, nothing dialed
    with pytest.raises(replay.HarnessAccountError):
        replay.build_paper_client(account=COMPETITION)


def test_harness_config_pins_the_snapshot_and_leaves_production_alone():
    on_disk = (_ROOT / "config" / "config.yaml").read_text(encoding="utf-8")
    config = replay.harness_config({"triggers.news_settle_seconds": 2})
    assert config.get("broker.paper_acc_id") == ACC
    assert config.get("triggers.news_settle_seconds") == 2
    assert config.get("risk.max_position_pct") == 0.25          # production values intact
    assert (_ROOT / "config" / "config.yaml").read_text(encoding="utf-8") == on_disk
    assert COMPETITION in on_disk                               # production pin untouched


# -- offline isolation --------------------------------------------------------------


def test_offline_replay_opens_no_socket_and_writes_only_its_own_store(tmp_path, monkeypatch):
    def no_network(self, *args, **kwargs):
        raise AssertionError("offline replay must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    prod = _ROOT / "data" / "evidence.sqlite3"
    before = prod.stat().st_mtime_ns if prod.exists() else None
    run, summary, _ = _run(TINY, tmp_path)
    assert _failures(TINY["expect"], summary) == []
    assert run.store_path == tmp_path / "tiny.sqlite3" and run.store_path.exists()
    assert (prod.stat().st_mtime_ns if prod.exists() else None) == before
    assert run.submits_baseline == 0 and summary["broker_submits"] == 1  # FakeBroker only


def test_offline_timestamps_follow_the_scenario_clock(tmp_path):
    _, _, trace = _run(TINY, tmp_path)
    start, real_now = parse_utc(TINY["clock"]), now_utc()
    item = trace["feed_items"][0]
    # a historical article keeps its publication time but arrives at test time
    assert parse_utc(item["effective_at"]) == parse_utc("2026-11-16T09:58:00-05:00")
    assert parse_utc(item["recorded_at"]) == start + timedelta(seconds=0)
    stamped = [parse_utc(r["recorded_at"])
               for key in ("feed_items", "extractions", "interpretations", "proposals",
                           "decisions", "decision_transitions", "order_intents", "orders",
                           "order_transitions", "quotes")
               for r in trace[key]]
    assert stamped and all(start <= ts < start + timedelta(hours=1) for ts in stamped)
    assert all(ts < real_now for ts in stamped)          # never wall-clock time


def test_offline_fill_and_order_identity_are_recorded(tmp_path):
    _, summary, trace = _run(TINY, tmp_path)
    intent, order = trace["order_intents"][0], trace["orders"][0]
    assert intent["client_order_id"] == order["client_order_id"]
    assert order["client_order_id"].startswith("moo-") and order["quantity"] == 50
    fills = [t for t in trace["order_transitions"] if t["to_state"] == "filled"]
    assert len(fills) == 1 and fills[0]["filled_qty"] == 50
    assert fills[0]["avg_fill_price"] == 100.0
    assert summary["filled_qty"] == {"NVDA": 50.0} and summary["cash"] == 45000.0
    # write-ahead intent precedes the order, so a crash is always reconcilable
    assert parse_utc(intent["recorded_at"]) <= parse_utc(order["recorded_at"])


# -- scenario data + selection ------------------------------------------------------


def test_paper_mode_refuses_fictional_state():
    for scenario in (
            {**TINY, "id": "p1"},
            {"id": "p2", "broker": {"cash": 1000.0}, "steps": []},
            {"id": "p3", "broker": {"prices": PRICES}, "steps": []},
            {"id": "p4", "broker": {"positions": [{"ticker": "NVDA", "quantity": 1}]},
             "steps": []},
            {"id": "p5", "steps": [{"quotes": {"NVDA": 101.0}}]},
            {"id": "p6", "steps": [{"faults": [{"kind": "lost_response"}]}]}):
        with pytest.raises(replay.HarnessError, match="offline-only"):
            replay.ReplayRun(scenario, mode="paper", max_orders=0,
                             store_path="/tmp/never-created.sqlite3")
        assert not Path("/tmp/never-created.sqlite3").exists()   # refused before wiring


def test_selection_never_mixes_offline_and_paper():
    scenarios = replay.load_scenarios(replay.SCENARIOS_PATH)
    assert "paper_smoke" in scenarios and len(scenarios) >= 7
    assert all(s["id"] != "paper_smoke"
               for s in replay._select(None, scenarios, "offline"))
    assert [s["id"] for s in replay._select("tiny,tiny", {"tiny": TINY}, "offline")] == \
        ["tiny", "tiny"]                                  # repeats and reorder allowed
    with pytest.raises(replay.HarnessError, match="mode: paper"):
        replay._select("paper_smoke", scenarios, "offline")
    with pytest.raises(replay.HarnessError, match="this command runs paper"):
        replay._select("duplicate_rumors", scenarios, "paper")
    with pytest.raises(replay.HarnessError, match="unknown scenario"):
        replay._select("nope", scenarios, "offline")


def test_cli_refuses_unbounded_paper_execution():
    assert replay.main(["list"]) == 0
    with pytest.raises(replay.HarnessError, match="--max-orders"):
        replay.main(["paper", "--max-orders", "0"])
    with pytest.raises(replay.HarnessError, match="this command runs paper"):
        replay.main(["paper", "--max-orders", "1", "--scenario", "duplicate_rumors"])
    with pytest.raises(replay.HarnessAccountError, match="competition"):
        replay.main(["preflight", "--account", COMPETITION])


def test_cli_run_and_bars_dispatch_end_to_end():
    assert replay.main(["run", "--scenario", "aged_news_slow_lane"]) == 0
    assert replay.main(["bars", "--scenario", "bars_cash_patience"]) == 0
    with pytest.raises(replay.HarnessError, match="this command runs bars"):
        replay.main(["bars", "--scenario", "duplicate_rumors"])


def test_expectation_checker_reports_mismatches():
    summary = {"cycles": 1, "cash": 45000.005, "positions": {"NVDA": 50.0},
               "decision_states": ["filled"], "reasons": ["hold: no exposure change"],
               "filled_qty": {"NVDA": 50.0}}
    ok = {"cycles": 1, "cash": 45000.0, "positions": {"NVDA": 50},
          "decision_states": ["filled"], "filled_qty": {"NVDA": 50},
          "reasons_contain": ["no exposure"]}
    assert _failures(ok, summary) == []
    bad = {"cycles": 2, "cash": 45001.0, "positions": {"NVDA": 51},
           "decision_states": ["abandoned"], "reasons_contain": ["kill switch"],
           "not_a_summary_key": 1}
    failures = _failures(bad, summary)
    assert len(failures) == 6 and any("not_a_summary_key" in f for f in failures)


def test_settle_waits_for_async_paper_fills_but_is_bounded(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(replay.time, "sleep", slept.append)

    class Engine:
        def __init__(self):
            self.polls = 0

        def poll_orders(self):
            self.polls += 1

        def _order_state(self, order_id):
            return "filled" if self.polls >= 3 else "submitted"

    class Run:
        _settle = replay.ReplayRun._settle

        def __init__(self):
            self.engine, self.events = Engine(), []
            self.portfolio = type("P", (), {"refresh": lambda self: None})()

        def _records(self, record_type):
            return [type("O", (), {"id": "o1"})]

        def _event(self, text):
            self.events.append(text)

    run = Run()
    run._settle(attempts=8, wait=2.0)
    assert run.engine.polls == 3 and slept == [2.0, 2.0]   # stops as soon as terminal
    assert len(run.events) == 2

    stuck = Run()
    stuck.engine._order_state = lambda order_id: "submitted"
    stuck._settle(attempts=2, wait=0)
    assert stuck.engine.polls == 2 and len(stuck.events) == 2   # never waits forever


def test_shipped_offline_scenarios_replay_green(tmp_path):
    """The starting scenarios are the harness's own regression suite."""
    scenarios = replay.load_scenarios(replay.SCENARIOS_PATH)
    offline = [s for s in scenarios.values() if (s.get("mode") or "offline") == "offline"]
    assert len(offline) == 7
    failures: list[str] = []
    for scenario in offline:
        _, summary, _ = _run(scenario, tmp_path)
        failures += [f"{scenario['id']} {f}"
                     for f in _failures(scenario.get("expect") or {}, summary)]
    assert failures == []


# -- bars mode: the full Phase 5 runtime over synthetic bars -------------------------


def test_scenario_bars_are_deterministic_and_session_aligned():
    spec = {"tickers": {"NVDA": {"start": 100.0, "step": 0.6, "seed": 1},
                        "AMD": {"start": 120.0, "amp": 1.5}}}
    first = replay.scenario_bars(spec)
    again = replay.scenario_bars(spec)
    assert {t: [(b.end, b.close) for b in bs] for t, bs in first.items()} == \
           {t: [(b.end, b.close) for b in bs] for t, bs in again.items()}
    assert len(first["NVDA"]) == 26                      # 09:45 … 16:00 ET
    assert all(b.completed and b.period_minutes == 15 for b in first["NVDA"])
    assert first["NVDA"][0].end == parse_utc("2026-11-16T14:45:00+00:00")


def test_expectation_bounds_audits_and_no_fills_for():
    summary = {"min_cash_pct": 0.9, "fills": 2,
               "audits": {"cash_floor_held": True, "all_fills_ranked": False},
               "fill_detail": [{"ticker": "NVDA"}, {"ticker": "AMD"}]}
    checks = replay.check_expectations(
        {"min_cash_pct>=": 0.15, "fills<=": 2, "fills>=": 3,
         "audits": {"cash_floor_held": True, "all_fills_ranked": True},
         "no_fills_for": ["SMCI"], "decision_kinds": {"leaderboard_entry": 1}},
        {**summary, "decision_kinds": {"leaderboard_entry": 2}})
    by_key = {c["key"]: c["pass"] for c in checks}
    assert by_key["min_cash_pct>="] and by_key["fills<="]
    assert not by_key["fills>="]
    assert by_key["audit cash_floor_held"] and not by_key["audit all_fills_ranked"]
    assert by_key["no_fills_for"] and by_key["decision_kinds"]
    blocked = replay.check_expectations({"no_fills_for": ["NVDA"]}, summary)
    assert not blocked[0]["pass"]


@pytest.mark.slow
def test_shipped_bars_scenarios_replay_green():
    """Leaderboard flow + new risk rules through the REAL runtime, offline."""
    scenarios = replay.load_scenarios(replay.SCENARIOS_PATH)
    bars = [s for s in scenarios.values() if s.get("mode") == "bars"]
    assert len(bars) == 9
    failures: list[str] = []
    for scenario in bars:
        run = replay.BarRun(scenario)
        try:
            summary = run.run()
        finally:
            run.close()
        failures += [f"{scenario['id']} {f}"
                     for f in _failures(scenario.get("expect") or {}, summary)]
    assert failures == []


@pytest.mark.slow
def test_bars_mode_opens_no_socket(monkeypatch):
    def _no_socket(*args, **kwargs):
        raise AssertionError("bars mode must never touch the network")
    monkeypatch.setattr(socket, "socket", _no_socket)
    scenario = {"id": "netcheck", "mode": "bars",
                "bars": {"tickers": {"NVDA": {"start": 100.0, "step": 0.6, "seed": 1}}},
                "news": [{"at": "2026-11-16T09:45:00-05:00", "tickers": ["NVDA"]}]}
    run = replay.BarRun(scenario)
    try:
        summary = run.run()
    finally:
        run.close()
    assert summary["bars"] == 26
    assert run.replay.store.path == ":memory:"


PROBABILITY_SCENARIOS = {
    name: spec for name, spec in replay.load_scenarios(replay.SCENARIOS_PATH).items()
    if spec.get("mode") == "probability"
}
REQUIRED_PROBABILITY_AUDITS = (
    "single_probability_entry_path", "no_legacy_entry_calls", "candidate_cap",
    "max_entries_per_bar", "max_entries_per_session", "leg_identity",
    "write_ahead_intents", "sells_capped_to_broker", "no_runtime_errors",
)


def test_probability_mode_is_explicit_and_cannot_change_the_account_or_entry_engine():
    before = (_ROOT / "config" / "config.yaml").read_bytes()
    legacy = replay.harness_config()
    probability = replay.harness_config(engine="probability")
    assert legacy.get("strategy.engine") == "leaderboard"
    assert not legacy.get("probability.enabled")
    assert probability.get("strategy.engine") == "probability"
    assert probability.get("probability.enabled")
    assert not probability.get("orchestrator.research_cycle.enabled")
    for overrides in ({"strategy.engine": "leaderboard"}, {"probability.enabled": False}):
        with pytest.raises(replay.HarnessError, match="cannot switch entry engines"):
            replay.harness_config(overrides, engine="probability")
    with pytest.raises(replay.HarnessAccountError, match="account pin"):
        replay.harness_config({"broker.paper_acc_id": COMPETITION}, engine="probability")
    assert (_ROOT / "config" / "config.yaml").read_bytes() == before
    with pytest.raises(replay.HarnessError, match="this command runs bars"):
        replay._select("probability_round_trip", PROBABILITY_SCENARIOS, "bars")


def test_probability_expectations_fail_closed_on_missing_fields_and_audits():
    summary = {"probability": {"labels": {"total": 3}}, "audits": {}}
    assert not _failures({"probability.labels.total>=": 3}, summary)
    assert len(_failures({"probability.labels.total>=": 4,
                          "probability.missing>=": 0,
                          "audits": {"misspelled": False}}, summary)) == 3
    with pytest.raises(replay.HarnessError, match="no runtime scenarios"):
        replay._run_bar_scenarios([], report_name="unused")
    with pytest.raises(replay.HarnessError, match="no expectations"):
        replay._run_bar_scenarios([{"id": "empty", "mode": "probability"}], report_name="unused")


def test_bar_overrides_preserve_explicit_gaps_and_epoch_changes():
    missing = "2026-11-16T10:30:00-05:00"
    changed = "2026-11-16T10:45:00-05:00"
    bars = replay.scenario_bars({"tickers": {"NVDA": {"overrides": {
        missing: {"missing": True}, changed: {
            "open": 95, "high": 96, "low": 94, "close": 95, "adjustment_epoch": 1}}}}})["NVDA"]
    assert len(bars) == 25
    assert all(b.end != parse_utc(missing) for b in bars)
    patched = next(b for b in bars if b.end == parse_utc(changed))
    assert (patched.open, patched.high, patched.low, patched.close, patched.adjustment_epoch) == \
        (95, 96, 94, 95, 1)


@pytest.fixture(scope="module")
def probability_runs():
    cached = {}
    production = _ROOT / "data" / "evidence.sqlite3"
    before = production.stat().st_mtime_ns if production.exists() else None

    def no_network(*args, **kwargs):
        raise AssertionError("probability replay must never open a socket")

    def get(name):
        name = f"probability_{name}" if not name.startswith("probability_") else name
        if name not in cached:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(socket, "socket", no_network)
                run = replay.BarRun(PROBABILITY_SCENARIOS[name])
                try:
                    summary = run.run()
                    trace = run.trace(summary)
                except BaseException:
                    run.close()
                    raise
            cached[name] = run, summary, trace
        return cached[name]

    yield get
    for run, _, _ in cached.values():
        run.close()
    assert (production.stat().st_mtime_ns if production.exists() else None) == before


@pytest.mark.slow
class TestProbabilityRuntime:
    @pytest.mark.parametrize("name", list(PROBABILITY_SCENARIOS))
    def test_shipped_scenarios(self, name, probability_runs):
        run, summary, _ = probability_runs(name)
        assert run.replay.store.path == ":memory:"
        assert _failures(PROBABILITY_SCENARIOS[name]["expect"], summary) == []
        assert all(summary["audits"][key] for key in REQUIRED_PROBABILITY_AUDITS)

    def test_end_to_end_lineage_and_actual_filled_risk(self, probability_runs):
        _, summary, trace = probability_runs("round_trip")
        records = trace["records"]
        assert all(records[kind] for kind in (
            "bar", "leaderboard_snapshot", "base_rate_snapshot", "forecast",
            "decision", "order_intent", "order", "trade", "forecast_label", "calibration_fit"))
        trade = summary["probability"]["trades"][0]
        proposal = next(d["proposal"] for s in trace["steps"]
                        for d in s.get("bar_close", {}).get("probability", {}).get("decisions", [])
                        if d.get("action") == "buy")
        assert proposal["probability_forecast_id"] == trade["forecast_id"]
        states = {r["payload"]["to_state"] for r in records["decision_transition"]
                  if r["subject"] == trade["decision_id"]}
        assert {"validated", "risk_checked", "approved", "filled"} <= states
        forecast = next(r for r in records["forecast"] if r["id"] == trade["forecast_id"])
        assert forecast["supersedes"] in {r["id"] for r in records["forecast"]}
        assert forecast["payload"]["action"] == "buy"
        assert all(g["passed"] for g in forecast["payload"]["gate_trace"])
        size = forecast["payload"]["sizing"]
        assert size["actual_notional"] < size["raw_notional"]
        assert trade["actual_risk_usd"] == pytest.approx(
            trade["entry_quantity"] * trade["entry_price"] * trade["sl_bp"] / 10000)
        assert all(fill["trade_id"] == trade["trade_id"] for fill in summary["fill_detail"])
        assert {fill["leg"] for fill in summary["fill_detail"]} == {"entry", "time_exit"}
        assert trace["config"]["values"]["strategy"]["engine"] == "probability"
        assert trace["config_hash"] == summary["config_hash"]

    def test_labels_include_untraded_forecasts_without_future_evidence(self, probability_runs):
        _, summary, trace = probability_runs("round_trip")
        forecasts = {r["id"]: r for r in trace["records"]["forecast"]}
        superseded = {r["supersedes"] for r in forecasts.values() if r["supersedes"]}
        labels = trace["records"]["forecast_label"]
        assert {r["payload"]["forecast_id"] for r in labels} == forecasts.keys() - superseded
        traded = {t["forecast_id"] for t in summary["probability"]["trades"]}
        assert any(r["payload"]["forecast_id"] not in traded for r in labels)
        evidence = {r["id"]: r for kind in ("interpretation", "feed_item", "bar", "quote")
                    for r in trace["records"][kind]}
        for record in forecasts.values():
            forecast = record["payload"]
            at = parse_utc(forecast["as_of"])
            assert all(parse_utc(evidence[rid]["recorded_at"]) < at
                       for rid in forecast["evidence_ids"])
            assert parse_utc(forecast["base_rates"]["as_of"]) <= at
        for record in labels:
            label = record["payload"]
            forecast = forecasts[label["forecast_id"]]["payload"]
            if not label["unlabelable"]:
                assert parse_utc(record["recorded_at"]) >= parse_utc(forecast["as_of"]) + \
                    timedelta(minutes=forecast["horizon_minutes"])
        for record in trace["records"]["calibration_fit"]:
            fit = record["payload"]
            assert fit["objective"] == "base_rate"
            assert fit["geometry_hash"] and fit["screen_hash"] and fit["question"]
            assert any(parse_utc(label["recorded_at"]) <= parse_utc(fit["fitted_at"])
                       and not label["payload"]["unlabelable"] for label in labels)

    @pytest.mark.parametrize("name,old_state,action", [
        ("restart", "open", "rearmed"), ("lost_response", "unknown", "closed")])
    def test_restart_uses_real_recovery_without_duplicate_entries(
            self, name, old_state, action, probability_runs):
        _, summary, trace = probability_runs(name)
        recovered = next(e for e in trace["events"] if e["action"] == "restart")
        recovery = recovered["result"]["recovery"]["probability"]
        assert recovery["trades"][0]["from_state"] == old_state
        assert recovery["trades"][0]["action"] == action
        assert not recovery["unresolved"] and not recovery["blocked_tickers"]
        assert len([s for s in trace["broker_submissions"] if s["side"] == "buy"]) == 1
        assert not summary["positions"]
        if name == "lost_response":
            assert any(r["payload"]["to_state"] == "unknown"
                       for r in trace["records"]["order_transition"])

    def test_partial_entry_cancels_remainder_and_sells_only_filled_quantity(self, probability_runs):
        _, summary, trace = probability_runs("partial_entry")
        buy, sell = trace["broker_submissions"]
        assert sell["quantity"] == buy["quantity"] / 2 == sell["held_before"]
        states = {r["payload"]["to_state"] for r in trace["records"]["order_transition"]}
        assert {"partially_filled", "cancelled", "filled"} <= states
        trade = summary["probability"]["trades"][0]
        assert trade["entry_quantity"] == buy["quantity"]
        assert trade["filled_quantity"] == sell["quantity"]
        assert trade["actual_risk_usd"] == pytest.approx(
            sell["quantity"] * trade["entry_price"] * trade["sl_bp"] / 10000)

    @pytest.mark.parametrize("name,price,outcome", [
        ("target", 110, "target_first"), ("stop", 95, "stop_first")])
    def test_gap_labels_use_open_not_planned_level(self, name, price, outcome, probability_runs):
        _, summary, trace = probability_runs(name)
        trade = summary["probability"]["trades"][0]
        label = next(r["payload"] for r in trace["records"]["forecast_label"]
                     if r["payload"]["forecast_id"] == trade["forecast_id"])
        assert label["outcome"] == outcome and label["gap_through"]
        assert label["effective_fill_price"] == price
        sell = next(f for f in summary["fill_detail"] if f["side"] == "sell")
        assert sell["reference_close"] == price and sell["price"] < price

    def test_same_bar_tie_is_labelled_conservatively_not_a_fake_intrabar_fill(self, probability_runs):
        _, summary, trace = probability_runs("same_bar_tie")
        trade = summary["probability"]["trades"][0]
        label = next(r["payload"] for r in trace["records"]["forecast_label"]
                     if r["payload"]["forecast_id"] == trade["forecast_id"])
        assert label["outcome"] == "stop_first" and label["ambiguous"]
        assert not label["gap_through"]
        assert trade["exit_reason"] == "time stop"

    def test_half_day_and_cross_basket_caps_are_nonvacuous(self, probability_runs):
        _, summary, trace = probability_runs("half_day")
        assert summary["bars"] == 13
        assert trace["steps"][-1]["as_of"] == "2026-11-27T18:00:00.000000Z"
        _, _, trace = probability_runs("candidate_caps")
        groups = [s["bar_close"]["probability"]["candidates"] for s in trace["steps"]
                  if s.get("bar_close", {}).get("probability")]
        assert any(len(group) == 2 for group in groups)
        assert all(group[0] == "SPY" and len(group) == 2 for group in groups)
        for record in trace["records"]["forecast"]:
            assert record["payload"]["rank"] == 1

    def test_overlay_reaches_every_active_basket(self, probability_runs):
        _, summary, trace = probability_runs("basket_coverage")
        broad = {"SPY", "QQQ", "IWM", "DIA", "VTI"}
        groups = [s["bar_close"]["probability"]["candidates"] for s in trace["steps"]
                  if s.get("bar_close", {}).get("probability")]
        assert groups
        assert all({"TSLA", "NVDA"} <= set(group) for group in groups)
        assert all(len(set(group) & broad) <= 2 for group in groups)
        counts = summary["probability"]["forecasts_by_ticker"]
        assert counts.get("TSLA", 0) >= 10 and counts.get("NVDA", 0) >= 10

    @pytest.mark.parametrize("mutation,audit", [
        ("intent", "write_ahead_intents"), ("link", "single_probability_entry_path"),
        ("sell", "sells_capped_to_broker"), ("legacy", "no_legacy_entry_calls")])
    def test_audits_reject_mutated_safety_evidence(self, mutation, audit, probability_runs, monkeypatch):
        run, summary, _ = probability_runs("round_trip")
        assert run.audits(summary)[audit]
        query = run.replay.store.query

        def changed_query(*args, **kwargs):
            rows = query(*args, **kwargs)
            if mutation == "intent" and kwargs.get("type") == "order_intent":
                return []
            if mutation == "link" and kwargs.get("type") == "order":
                return [replace(r, payload={**r.payload, "trade_id": None})
                        if r.payload["side"] == "buy" else r for r in rows]
            return rows

        monkeypatch.setattr(run.replay.store, "query", changed_query)
        if mutation == "sell":
            monkeypatch.setattr(run.replay.broker, "submissions", [
                {"side": "sell", "quantity": 2, "held_before": 1}])
        if mutation == "legacy":
            monkeypatch.setattr(run.transport, "calls", [("research_decision", "propose")])
        assert not run.audits(summary)[audit]

    def test_cli_writes_trace_and_cannot_override_required_audits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(replay, "REPORT_DIR", tmp_path)
        assert replay.main(["probability", "--scenario", "probability_round_trip"]) == 0
        trace_file = next(tmp_path.glob("*/probability_round_trip.trace.json"))
        trace = json.loads(trace_file.read_text())
        assert trace["records"]["forecast"] and trace["records"]["trade"]
        text = trace_file.with_name("report.txt").read_text()
        assert "forecast skill (not P&L)" in text and "engine=probability" in text
        original = replay.BarRun.audits

        def failed_audit(self, report):
            return {**original(self, report), "single_probability_entry_path": False}

        monkeypatch.setattr(replay.BarRun, "audits", failed_audit)
        scenario = {**PROBABILITY_SCENARIOS["probability_round_trip"],
                    "expect": {"audits": {"single_probability_entry_path": False}}}
        assert replay._run_bar_scenarios([scenario], report_name="must-fail") == 1
