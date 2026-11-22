"""Plain config with hot reload, hash + effective snapshot, secret separation.

- One plain YAML file; editable at any time, no versioning ceremony.
- Changes take effect on the NEXT decision cycle: a cycle grabs `current()`
  once at start and validates against that snapshot for its whole lifetime.
- Secrets live in a separate file, loaded only by broker/telegram connectors;
  they never enter the effective config, its hash, or agent context (§17.3).
"""

from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "config.yaml"
DEFAULT_SECRETS_PATH = Path(__file__).resolve().parents[2] / "config" / "secrets.yaml"

STRATEGY_ENGINES = ("probability", "leaderboard")


class ConfigError(Exception):
    pass


def validate_config(values: dict[str, Any]) -> None:
    """Cross-field contract (plan S1 · PRD §3.3): exactly one entry mode is
    active. `strategy.engine` selects it; `probability.enabled` must agree, so
    probability and the legacy rank-driven entry path can never run together."""
    strategy = values.get("strategy", {})
    engine = strategy.get("engine", "leaderboard") if isinstance(strategy, dict) else None
    if engine not in STRATEGY_ENGINES:
        raise ConfigError(f"strategy.engine must be one of {STRATEGY_ENGINES}, got {engine!r}")
    probability = values.get("probability", {})
    enabled = probability.get("enabled", False) if isinstance(probability, dict) else None
    if not isinstance(enabled, bool):
        raise ConfigError(f"probability.enabled must be a bool, got {enabled!r}")
    if (engine == "probability") != enabled:
        raise ConfigError(
            "strategy.engine and probability.enabled disagree — probability mode and the "
            "leaderboard entry path are mutually exclusive (engine=probability requires "
            "probability.enabled=true; engine=leaderboard requires probability.enabled=false)")
    orchestrator = values.get("orchestrator", {})
    if not isinstance(orchestrator, dict):
        raise ConfigError(f"orchestrator must be a mapping, got {orchestrator!r}")
    research = orchestrator.get("research_cycle", {})
    if not isinstance(research, dict):
        raise ConfigError(
            f"orchestrator.research_cycle must be a mapping, got {research!r}")
    if "enabled" in research and not isinstance(research["enabled"], bool):
        raise ConfigError(
            f"orchestrator.research_cycle.enabled must be a bool, got {research['enabled']!r}")


def flag_value(value: Any, default: bool = False) -> bool:
    """Strict read for safety flags: only real booleans (or an explicit
    true/false word) enable a feature. A quoted ``"false"`` must not become
    ``True`` through ``bool()``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return default


def research_cycle_enabled(config: "ConfigSnapshot") -> bool:
    """S8: the discretionary research cycle is off by default in probability
    mode; an explicit flag wins so re-enabling it is a config flip."""
    explicit = config.get("orchestrator.research_cycle.enabled")
    if explicit is not None:
        return bool(explicit)
    return config.get("strategy.engine", "leaderboard") != "probability"


def _validate_json_native(node: Any, path: Path) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                raise ConfigError(f"config key must be a string, got {key!r}: {path}")
            _validate_json_native(value, path)
    elif isinstance(node, list):
        for item in node:
            _validate_json_native(item, path)
    elif not isinstance(node, (str, int, float, bool, type(None))):
        raise ConfigError(f"config value must be a JSON-native type, got {node!r}: {path}")


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"config root must be a mapping: {path}")
    _validate_json_native(data, path)
    return data


def config_hash(config: dict[str, Any]) -> str:
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ConfigSnapshot:
    """Immutable effective config for one decision cycle (§12)."""

    def __init__(self, values: dict[str, Any]):
        self._values = deepcopy(values)
        self.hash = config_hash(self._values)

    @property
    def values(self) -> dict[str, Any]:
        return deepcopy(self._values)

    def get(self, dotted_key: str, default: Any = None) -> Any:
        node: Any = self._values
        for part in dotted_key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return deepcopy(node)

    def as_dict(self) -> dict[str, Any]:
        """Embeddable snapshot: hash + values. Contains no secrets by construction."""
        return {"hash": self.hash, "values": deepcopy(self._values)}


class ConfigManager:
    """Reloads when the file changes; `current()` is stable within a cycle."""

    def __init__(self, path: Path | str = DEFAULT_CONFIG_PATH):
        self.path = Path(path)
        self._snapshot: ConfigSnapshot | None = None
        self._mtime: float | None = None
        self.reload()

    def reload(self) -> ConfigSnapshot:
        values = _load_yaml(self.path)
        validate_config(values)
        snap = ConfigSnapshot(values)
        if self._snapshot is not None:
            old_engine = self._snapshot.get("strategy.engine", "leaderboard")
            new_engine = snap.get("strategy.engine", "leaderboard")
            if new_engine != old_engine:
                # Burn the mtime so the rejected edit is not re-read (and
                # re-logged) on every current() call.
                self._mtime = self.path.stat().st_mtime
                raise ConfigError(
                    f"strategy.engine change {old_engine!r} -> {new_engine!r} requires a "
                    "restart — the entry path is frozen at construction")
        self._snapshot = snap
        self._mtime = self.path.stat().st_mtime
        return self._snapshot

    def current(self) -> ConfigSnapshot:
        """Hot reload: if the file changed on disk, the new config is effective
        from this call onward (i.e. the next cycle). In-flight cycles keep the
        snapshot object they already hold."""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            log.error("config file missing: %s — keeping last good config", self.path)
            return self._snapshot  # type: ignore[return-value]
        if self._snapshot is None or mtime != self._mtime:
            try:
                snap = self.reload()
                log.info("config reloaded hash=%s", snap.hash[:12])
                return snap
            except (ConfigError, yaml.YAMLError, OSError, TypeError, ValueError) as exc:
                log.error("config reload failed (%s) — keeping last good config", exc)
        return self._snapshot  # type: ignore[return-value]


class Secrets:
    """Loaded separately; never merged into config, hash, snapshots, or context."""

    def __init__(self, path: Path | str = DEFAULT_SECRETS_PATH):
        self.path = Path(path)
        self._values: dict[str, Any] = {}
        if self.path.exists():
            self._values = _load_yaml(self.path)

    def get(self, dotted_key: str, default: Any = None) -> Any:
        node: Any = self._values
        for part in dotted_key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node