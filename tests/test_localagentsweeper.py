import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import config_with
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.store.decision_log import create_decision
from test_probability_s8 import buy_rows, fresh_env

spec = importlib.util.spec_from_file_location(
    "localagentsweeper", Path(__file__).resolve().parents[1] / "scripts" / "localagentsweeper.py")
sweeper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweeper)


@pytest.fixture
def env(tmp_path, monkeypatch):
    env = fresh_env(tmp_path, monkeypatch)
    buy_rows(env)
    yield env
    env.store.close()


def audit(env, *, since=None, until=None, config=None):
    path = env.tmp_path / "audit.sqlite3"
    with sqlite3.connect(path) as db:
        env.store._db.backup(db)
    return sweeper.audit_store(
        path, since=since or env.clock() - timedelta(minutes=1),
        until=until or env.clock(), config=config or env.config)


def codes(report):
    return {f["code"] for f in report["findings"]}


def replace_record(env, record, **changes):
    return env.store.append(record.type, {**record.payload, **changes},
                            producer=record.producer, subject=record.subject,
                            supersedes=record.id, recorded_at=env.clock())


def test_real_v2_chain_is_healthy_without_legacy_proposal_records(env):
    report = audit(env)
    assert report["findings"] == []
    assert report["verdict"] == "GREEN"
    assert report["trade_states"]["open"] > 0
    assert report["forecast_lineages"] < report["counts"]["forecast"]
    assert report["pending_labels"] == report["forecast_lineages"]
    assert report["coverage_gaps"]


@pytest.mark.parametrize("changes, expected", [
    ({"gate_trace": []}, "buy_gate_bypass"),
    ({"validation_issues": ["bad output"]}, "buy_gate_bypass"),
    ({"base_rate_snapshot_id": "missing"}, "base_rate_missing"),
    ({"ev_raw_r": None}, "ev_missing"),
    ({"calibration_scope": {"question": "direction"}}, "calibration_scope_mismatch"),
    ({"sizing": {"quantity": 0.5}}, "sizing_mismatch"),
])
def test_forecast_guard_mutations_are_detected(env, changes, expected):
    record = next(r for r in env.store.query(type="forecast") if r.payload["action"] == "buy")
    replace_record(env, record, **changes)
    assert expected in codes(audit(env))


def test_agent_order_fields_cannot_hide_in_a_valid_forecast(env):
    record = env.store.query(type="forecast")[0]
    replace_record(env, record, raw_answers={**record.payload["raw_answers"], "quantity": 12})
    assert "parser_mismatch" in codes(audit(env))


def test_failed_gates_are_expected_no_action_not_runtime_failure(env):
    record = next(r for r in env.store.query(type="forecast") if r.payload["action"] == "no-action")
    replace_record(env, record, gate_trace=[{"gate": "base_rates_valid", "passed": False,
                                            "reason": "insufficient effective days"}])
    report = audit(env)
    assert report["findings"] == []
    assert report["failed_gates"]["base_rates_valid"] == 1


def test_mature_untraded_forecasts_need_labels_and_future_records_do_not_leak(env):
    before = env.clock()
    env.clock.now += timedelta(hours=2)
    env.runtime.probability_runner.label_pending(now=env.clock())
    historical = audit(env, since=before - timedelta(minutes=1), until=before)
    assert "label_overdue" not in codes(historical)
    assert historical["pending_labels"] == historical["forecast_lineages"]
    current = audit(env, since=before, until=env.clock())
    assert "label_overdue" in codes(current)


def test_label_scope_and_maturity_are_checked(env):
    record = env.store.query(type="forecast")[0]
    payload = {"forecast_id": record.id, "session_date": record.payload["session_date"],
               "adjustment_epoch": record.payload["adjustment_epoch"],
               "outcome": "stop_first", "direction": "down", "return_pct": -0.01,
               "mfe": 0.0, "mae": -0.01, "realized_r": -1, "unlabelable": False}
    lid = env.store.append("forecast_label", payload, producer="test", subject=record.id,
                           recorded_at=env.clock())
    assert "early_label" in codes(audit(env))
    replace_record(env, env.store.get(lid), adjustment_epoch=999)
    assert "label_scope_mismatch" in codes(audit(env))


@pytest.mark.parametrize("changes, expected", [
    ({"actual_stop": 1}, "unprotected_fill"),
    ({"forecast_id": "missing"}, "trade_forecast_missing"),
    ({"leg_client_ids": {"entry": "missing"}}, "leg_order_missing"),
    ({"deadline": "2026-01-01T00:00:00Z"}, "overdue_trade"),
])
def test_managed_bracket_guard_mutations_are_detected(env, changes, expected):
    replace_record(env, env.store.query(type="trade")[0], **changes)
    assert expected in codes(audit(env))


def test_open_trade_before_window_remains_in_scope(env):
    record = env.store.query(type="trade")[0]
    replace_record(env, record, actual_stop=1)
    assert "unprotected_fill" in codes(audit(
        env, since=env.clock() + timedelta(seconds=1), until=env.clock() + timedelta(seconds=2)))


def test_missing_intent_and_duplicate_client_id_are_detected(env):
    record = env.store.query(type="order")[0]
    replace_record(env, record, intent_id="missing")
    assert "intent_missing" in codes(audit(env))
    env.store.append("order", record.payload, producer="execution", subject=record.subject,
                     recorded_at=env.clock())
    assert "duplicate_client_id" in codes(audit(env))


def test_unknown_order_transition_is_authoritative(env):
    record = env.store.query(type="order")[0]
    env.store.append("order", {**record.payload, "client_order_id": "unresolved",
                               "initial_state": "unknown"},
                     producer="execution", subject="unresolved", recorded_at=env.clock())
    assert "unknown_order" in codes(audit(env))


def test_legacy_buy_in_probability_snapshot_is_rejected_but_exit_is_allowed(env):
    did = create_decision(env.store, producer="operator", trigger={"kind": "risk"},
                          config_snapshot=env.config.as_dict(), evidence_ids=[],
                          ticker="NVDA", recorded_at=env.clock())
    oid = env.store.append("order", {"client_order_id": "legacy", "decision_id": did,
                                     "ticker": "NVDA", "side": "sell", "initial_state": "filled"},
                           producer="execution", subject="legacy", recorded_at=env.clock())
    assert "legacy_buy" not in codes(audit(env))
    replace_record(env, env.store.get(oid), side="buy")
    assert "legacy_buy" in codes(audit(env))


def test_scoped_calibration_weight_and_hash_are_checked(env):
    record = env.store.query(type="forecast")[0]
    scope = {k: record.payload[k] for k in sweeper.SCOPE_FIELDS if k != "question"}
    scope["question"] = "long_bracket"
    fit = {**scope, "scope_hash": sweeper.fit_scope_hash(**scope),
           "fitted_at": to_utc_iso(env.clock() - timedelta(seconds=1)),
           "objective": "base_rate", "w_model": 0.0, "prior_w": 0.5,
           "n_windows": 60, "effective_days": 20, "model_weight_zero": True}
    fid = env.store.append("calibration_fit", fit, producer="calibration",
                           subject=fit["scope_hash"], recorded_at=env.clock() - timedelta(seconds=1))
    updated = replace_record(env, record, calibration_scope=scope, calibration_weights={"w_model": 0.0})
    assert "calibration_weight_mismatch" not in codes(audit(env))
    assert "fit_hash_mismatch" not in codes(audit(env))
    replace_record(env, env.store.get(updated), calibration_weights={"w_model": 0.8})
    assert "calibration_weight_mismatch" in codes(audit(env))
    replace_record(env, env.store.get(fid), scope_hash="wrong")
    assert "fit_hash_mismatch" in codes(audit(env))


def test_label_maturity_uses_bar_end_not_agent_completion_time(env):
    record = env.store.query(type="forecast")[0]
    bar_end = env.clock()
    env.clock.now += timedelta(minutes=2)
    fid = replace_record(env, record, as_of=to_utc_iso(env.clock()))
    env.clock.now = bar_end + timedelta(minutes=record.payload["horizon_minutes"])
    env.store.append("forecast_label", {
        "forecast_id": fid, "session_date": record.payload["session_date"],
        "adjustment_epoch": record.payload["adjustment_epoch"],
        "outcome": "stop_first", "direction": "down", "return_pct": -0.01,
        "mfe": 0.0, "mae": -0.01, "realized_r": -1, "unlabelable": False},
        producer="probability_runner", subject=fid, recorded_at=env.clock())
    assert "early_label" not in codes(audit(env, since=bar_end))


def test_future_supersession_cannot_change_historical_verdict(env):
    before = env.clock()
    record = env.store.query(type="trade")[0]
    env.clock.now += timedelta(seconds=1)
    replace_record(env, record, actual_stop=1)
    assert "unprotected_fill" not in codes(audit(env, since=before, until=before))
    assert "unprotected_fill" in codes(audit(env, since=before))


def test_unlabelable_reason_counts_as_a_label_once(env):
    record = env.store.query(type="forecast")[0]
    env.store.append("forecast_label", {
        "forecast_id": record.id, "session_date": record.payload["session_date"],
        "adjustment_epoch": record.payload["adjustment_epoch"],
        "unlabelable": True, "reason": "missing_bars"},
        producer="probability_runner", subject=record.id, recorded_at=env.clock())
    report = audit(env)
    assert not report["findings"]
    assert report["pending_labels"] == report["forecast_lineages"] - 1


def test_unknown_transition_is_reported_for_pre_window_order(env):
    original = env.store.query(type="order")[0]
    oid = env.store.append("order", {**original.payload, "client_order_id": "new",
                                    "initial_state": "submitted"},
                           producer="execution", subject="new", recorded_at=env.clock())
    env.clock.now += timedelta(seconds=1)
    env.store.append("order_transition", {"from_state": "submitted", "to_state": "unknown",
                                           "actor": "execution", "reason": "connection lost"},
                     producer="execution", subject=oid, recorded_at=env.clock())
    report = audit(env, since=env.clock())
    assert "unknown_order" in codes(report)
    assert report["order_states"]["unknown"] == 1


def test_no_v2_records_is_not_a_healthy_v2_run(env):
    env.clock.now += timedelta(minutes=1)
    env.store.append("extraction", {"kind": "coverage_warning", "warning": "empty screen"},
                     producer="probability_runner", subject="screen", recorded_at=env.clock())
    assert "v2_not_exercised" in codes(audit(env, since=env.clock()))


def test_supplied_config_does_not_reclassify_historical_legacy_orders(env):
    cfg = config_with(strategy__engine="leaderboard", probability__enabled=False)
    did = create_decision(env.store, producer="orchestrator", trigger={"kind": "entry"},
                          config_snapshot=cfg.as_dict(), evidence_ids=[], ticker="NVDA",
                          recorded_at=env.clock())
    env.store.append("order", {"client_order_id": "old", "decision_id": did,
                               "ticker": "NVDA", "side": "buy", "initial_state": "filled"},
                     producer="execution", subject="old", recorded_at=env.clock())
    assert "legacy_buy" not in codes(audit(env))
    assert "v2_not_active" in codes(audit(env, config=cfg))


def test_read_only_snapshot_sees_wal_and_cannot_write(env, monkeypatch):
    path = env.tmp_path / "wal.sqlite3"
    writer = sqlite3.connect(path)
    env.store._db.backup(writer)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE sentinel (value TEXT)")
    writer.commit()
    original = sweeper._audit_snapshot

    def verify(db, *args):
        assert db.execute("SELECT name FROM sqlite_master WHERE name='sentinel'").fetchone()
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("INSERT INTO sentinel VALUES ('not allowed')")
        return original(db, *args)

    monkeypatch.setattr(sweeper, "_audit_snapshot", verify)
    report = sweeper.audit_store(path, since=env.clock(), until=env.clock(), config=env.config)
    assert report["findings"] == []
    assert writer.execute("SELECT COUNT(*) FROM sentinel").fetchone()[0] == 0
    writer.close()


def test_missing_store_is_not_created(env):
    path = env.tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        sweeper.audit_store(path, since=env.clock(), until=env.clock(), config=env.config)
    assert not path.exists()


def test_audit_cli_never_loads_secrets_or_connects(env, monkeypatch, capsys):
    audit(env)
    def forbidden(*args, **kwargs):
        raise AssertionError("offline audit must not access broker/secrets")
    monkeypatch.setattr(sweeper, "Secrets", forbidden)
    monkeypatch.setattr(sweeper, "build_transport", forbidden)
    monkeypatch.setattr(sweeper, "ConfigManager", lambda: SimpleNamespace(current=lambda: env.config))
    assert sweeper.main(["--audit", "--store", str(env.tmp_path / "audit.sqlite3"),
                         "--since", to_utc_iso(env.clock()), "--until", to_utc_iso(env.clock())]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "GREEN"


@pytest.mark.parametrize("argv", [
    ["--audit"], ["--audit", "--since", "2026-11-19T10:00:00", "--until", "2026-11-19T11:00:00Z"],
    ["--audit", "--since", "2026-11-19T12:00:00Z", "--until", "2026-11-19T11:00:00Z"],
    ["--since", "2026-11-19T12:00:00Z", "sim_trade_position_list"],
])
def test_cli_requires_explicit_valid_window(argv):
    with pytest.raises(SystemExit) as exc:
        sweeper.main(argv)
    assert exc.value.code == 2


@pytest.mark.parametrize("tool", ["sim_trade_input_order", "sim_trade_cancel_order", "sim_trade_modify_order"])
def test_broker_writes_are_refused_before_connect(tool, monkeypatch):
    monkeypatch.setattr(sweeper, "build_transport", lambda *args: pytest.fail("must not connect"))
    assert sweeper.main([tool]) == 2


def test_broker_probe_keeps_paper_account_pin(monkeypatch):
    calls = []
    client = SimpleNamespace(acc_id=5830191, market_id=100, connect=lambda: None,
                             close=lambda: None,
                             _mcp=SimpleNamespace(call=lambda tool, args: (
                                 calls.append((tool, args)), {})[1]))
    monkeypatch.setattr(sweeper, "ConfigManager", lambda: SimpleNamespace(current=lambda: None))
    monkeypatch.setattr(sweeper, "Secrets", lambda: None)
    monkeypatch.setattr(sweeper, "build_transport", lambda *args: client)
    assert sweeper.main(["sim_trade_position_list", '{"acc_id":5828025}']) == 0
    assert calls == [("sim_trade_position_list", {"acc_id": 5830191, "market": 100})]


def test_position_list_gets_integer_market_and_pinned_account():
    args = sweeper.tool_args("sim_trade_position_list", {},
                             acc_id="5827152", market_id=100)
    assert args == {"acc_id": "5827152", "market": 100}
    assert isinstance(args["market"], int)  # -5 when the market is missing


def test_history_orders_translate_dates_to_microseconds():
    args = sweeper.tool_args("sim_trade_history_order_list",
                             {"start": "2026-11-18", "end": "2026-11-18"},
                             acc_id="5827152", market_id=100)
    begin = int(datetime(2026, 11, 18, tzinfo=UTC).timestamp()) * 1_000_000
    assert args["time_begin"] == begin
    assert args["time_end"] == begin + 86_400_000_000 - 1
    assert args["page_size"] == 100 and "start" not in args


def test_quote_tools_are_not_account_scoped():
    args = sweeper.tool_args("quote_stock_quote", {"code_list": ["US.NVDA"]},
                             acc_id="5827152", market_id=100)
    assert args == {"code_list": ["US.NVDA"]}
