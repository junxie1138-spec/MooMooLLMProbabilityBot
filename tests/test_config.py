import logging
import time

import pytest
import yaml

from moomoo_bot.config import (
    ConfigError,
    ConfigManager,
    ConfigSnapshot,
    Secrets,
    config_hash,
    validate_config,
)


def test_validate_config_rejects_non_mapping_orchestrator_shapes():
    with pytest.raises(ConfigError, match="orchestrator must be a mapping"):
        validate_config({"orchestrator": False})
    with pytest.raises(ConfigError, match="research_cycle must be a mapping"):
        validate_config({"orchestrator": {"research_cycle": False}})
    with pytest.raises(ConfigError):
        validate_config({"strategy": {"engine": "leaderboard"},
                         "probability": {"enabled": False},
                         "orchestrator": ["research_cycle"]})


def test_validate_config_accepts_the_documented_shapes():
    validate_config({})
    validate_config({"orchestrator": {}})
    validate_config({"strategy": {"engine": "leaderboard"}, "probability": {"enabled": False},
                     "orchestrator": {"research_cycle": {"enabled": False}}})
    validate_config({"strategy": {"engine": "probability"}, "probability": {"enabled": True},
                     "orchestrator": {"research_cycle": {"enabled": True}}})


def test_loads_all_v11_keys(tmp_path):
    mgr = ConfigManager()  # repo default config
    snap = mgr.current()
    for key in [
        "priority.priority_immediate",
        "priority.priority_floor",
        "priority.weights.w_relevance",
        "triggers.news_settle_seconds",
        "triggers.news_settle_max_seconds",
        "triggers.cluster_similarity",
        "triggers.cluster_window_hours",
        "triggers.max_concurrent_cycles",
        "interpretation.enrich_backlog_threshold",
        "interpretation.enrich_fanout",
        "risk.risk_persist_minutes",
        "risk.risk_escalation_windows",
        "risk.risk_escalation_delta",
        "risk.risk_single_cap",
        "risk.risk_action_cooldown_minutes",
        "risk.max_auto_actions_per_day",
        "risk.max_auto_closes_per_day",
        "risk.max_factor_pct",
        "risk.min_trade_notional",
        "execution.decision_ttl_seconds",
        "execution.max_adverse_move_pct",
        "execution.order_timeout_seconds",
        "execution.partial_fill_policy",
        "execution.partial_fill_grace_seconds",
        "market.allow_extended_hours",
        "budgets.daily_token_budget",
        "budgets.monthly_token_budget",
        "budgets.per_cycle_token_budget",
        "notifications.liveness_alert_minutes",
        "measurement.min_decisions",
        "measurement.min_trading_days",
    ]:
        assert snap.get(key) is not None, f"missing config key {key}"


def test_hash_stable_and_sensitive():
    a = {"x": 1, "y": {"z": 2}}
    b = {"y": {"z": 2}, "x": 1}
    assert config_hash(a) == config_hash(b)
    assert config_hash(a) != config_hash({"x": 2, "y": {"z": 2}})


def _write_cfg(path, value):
    path.write_text(f"universe:\n  tickers: [NVDA]\nvalue: {value}\n", encoding="utf-8")


def test_hot_reload_effective_next_call(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    cycle_snapshot = mgr.current()
    assert cycle_snapshot.get("value") == 1

    time.sleep(0.01)
    _write_cfg(p, 2)
    # in-flight cycle keeps its snapshot object
    assert cycle_snapshot.get("value") == 1
    # next cycle sees the edit
    assert mgr.current().get("value") == 2
    assert mgr.current().hash != cycle_snapshot.hash


def _write_engine_cfg(path, engine, enabled, tick_seconds=15):
    path.write_text(yaml.safe_dump({
        "strategy": {"engine": engine},
        "probability": {"enabled": enabled},
        "runtime": {"tick_seconds": tick_seconds},
    }), encoding="utf-8")


def test_hot_engine_flip_is_rejected_as_restart_only(tmp_path, caplog):
    p = tmp_path / "config.yaml"
    _write_engine_cfg(p, "leaderboard", False)
    mgr = ConfigManager(p)
    old = mgr.current()
    assert old.get("strategy.engine") == "leaderboard"

    time.sleep(0.01)
    _write_engine_cfg(p, "probability", True)
    with caplog.at_level(logging.ERROR, logger="moomoo_bot.config"):
        snap = mgr.current()
    assert snap is old  # same object: every cycle keeps the last good snapshot
    assert snap.get("strategy.engine") == "leaderboard"
    assert any("requires a restart" in rec.getMessage() for rec in caplog.records)

    caplog.clear()
    assert mgr.current() is old
    assert not caplog.records  # the rejected edit is not re-read on every call


def test_unrelated_edit_after_rejected_flip_still_applies(tmp_path):
    p = tmp_path / "config.yaml"
    _write_engine_cfg(p, "leaderboard", False, tick_seconds=15)
    mgr = ConfigManager(p)
    assert mgr.current().get("runtime.tick_seconds") == 15

    time.sleep(0.01)
    _write_engine_cfg(p, "probability", True, tick_seconds=15)
    assert mgr.current().get("strategy.engine") == "leaderboard"

    time.sleep(0.01)
    # engine back to the live value: the unrelated edit must now take effect
    _write_engine_cfg(p, "leaderboard", False, tick_seconds=5)
    snap = mgr.current()
    assert snap.get("runtime.tick_seconds") == 5
    assert snap.get("strategy.engine") == "leaderboard"


def test_restart_picks_up_the_engine_change(tmp_path):
    p = tmp_path / "config.yaml"
    _write_engine_cfg(p, "leaderboard", False)
    assert ConfigManager(p).current().get("strategy.engine") == "leaderboard"
    _write_engine_cfg(p, "probability", True)
    assert ConfigManager(p).current().get("strategy.engine") == "probability"


def test_invalid_edit_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    good = mgr.current()
    time.sleep(0.01)
    p.write_text("value: [unclosed", encoding="utf-8")
    assert mgr.current().get("value") == 1
    assert mgr.current().hash == good.hash


def test_hot_reload_invalid_orchestrator_shape_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    good = mgr.current()
    time.sleep(0.01)
    p.write_text("value: 1\norchestrator: false\n", encoding="utf-8")
    assert mgr.current().hash == good.hash
    with pytest.raises(ConfigError):
        mgr.reload()


def test_missing_file_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    p.unlink()
    assert mgr.current().get("value") == 1


def test_non_mapping_root_rejected(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        ConfigManager(p)


def test_secrets_never_in_snapshot(tmp_path):
    sec = tmp_path / "secrets.yaml"
    sec.write_text("telegram:\n  bot_token: SUPERSECRET\n", encoding="utf-8")
    secrets = Secrets(sec)
    assert secrets.get("telegram.bot_token") == "SUPERSECRET"
    snap = ConfigManager().current()
    assert "SUPERSECRET" not in str(snap.as_dict())
    assert "telegram" not in snap.values or "bot_token" not in str(snap.values.get("telegram"))


def test_snapshot_shape():
    snap = ConfigManager().current()
    d = snap.as_dict()
    assert set(d) == {"hash", "values"}
    assert len(d["hash"]) == 64


def test_snapshot_is_deeply_immutable(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("value: 1\nnested:\n  x: 1\n", encoding="utf-8")
    snap = ConfigManager(p).current()
    original_hash = snap.hash

    snap.values["value"] = 99
    snap.values["nested"]["x"] = 99
    exposed = snap.as_dict()
    exposed["values"]["value"] = 99
    exposed["values"]["nested"]["x"] = 99
    snap.get("nested")["x"] = 99

    assert snap.get("value") == 1
    assert snap.get("nested.x") == 1
    assert snap.hash == original_hash
    assert snap.as_dict()["values"]["nested"]["x"] == 1


def test_snapshot_copies_source_dict():
    source = {"nested": {"x": 1}}
    snap = ConfigSnapshot(source)
    source["nested"]["x"] = 99
    assert snap.get("nested.x") == 1


def test_yaml_bool_key_edit_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    good = mgr.current()
    time.sleep(0.01)
    # YAML 1.1 parses `on` as boolean True — a non-string key.
    p.write_text("value: 1\non: true\n", encoding="utf-8")
    assert mgr.current().get("value") == 1
    assert mgr.current().hash == good.hash
    with pytest.raises(ConfigError):
        mgr.reload()


def test_non_mapping_root_via_current_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    good = mgr.current()
    time.sleep(0.01)
    p.write_text("- a\n- b\n", encoding="utf-8")
    assert mgr.current().get("value") == 1
    assert mgr.current().hash == good.hash


def test_yaml_date_value_rejected(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("d: 2026-01-01\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        ConfigManager(p)


def test_yaml_date_value_via_current_keeps_last_good(tmp_path):
    p = tmp_path / "config.yaml"
    _write_cfg(p, 1)
    mgr = ConfigManager(p)
    good = mgr.current()
    time.sleep(0.01)
    p.write_text("value: 1\nd: 2026-01-01\n", encoding="utf-8")
    assert mgr.current().get("value") == 1
    assert mgr.current().hash == good.hash


def test_hash_deterministic_across_reloads():
    mgr = ConfigManager()  # repo default config
    first = mgr.reload().hash
    second = mgr.reload().hash
    assert first == second