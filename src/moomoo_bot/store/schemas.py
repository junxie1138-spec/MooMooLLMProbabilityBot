"""Frozen persisted schemas (plan S3 · PRD Configuration: a rename is a data
migration). State names, record types, and provenance_key construction are
persisted values — do not rename without a migration.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from ..clock import parse_utc

SCHEMA_VERSION = 1

# -- record types (persisted) -------------------------------------------------

RECORD_TYPES = (
    "feed_item",
    "extraction",
    "interpretation",
    "feature_snapshot",
    "risk_observation",
    "risk_resolution",
    "proposal",
    "decision",
    "decision_transition",
    "order_intent",
    "order",
    "order_transition",
    "thesis",
    "thesis_update",
    "quote",
    # additive (leaderboard plan P1/P4/P5): new types only, no rename, no
    # envelope change — existing rows and readers are untouched.
    "bar",
    "leaderboard_snapshot",
    "correlation_snapshot",
    # additive (S17): weekly measurement digest, one record per covered date
    "digest",
    # additive probability-entry migration (v2)
    "forecast",
    "forecast_label",
    "base_rate_snapshot",
    "calibration_fit",
    "trade",
    "trade_transition",
    # additive (discovery): one whole-market screen per trading day
    "discovery_snapshot",
    # additive (macro): index/VIX backdrop + calendar prints for the interpreter
    "macro_context",
    # additive (universe arrangement v1): sensor board and plan attribution
    "plate_registry",
    "sensor_snapshot",
    "story_cluster",
    "story_member",
    "arrangement_run",
    "arrangement_snapshot",
    "arrangement_rejection",
    # additive (dreaming): offline review runs/proposals and staged memory
    # versions; never read or written by the trading path.
    "dream_run",
    "dream_proposal",
    "dream_memory",
    # additive (directional strategy): one deterministic scan per bar and the
    # idempotent entry intent the validator authorizes.
    "directional_scan",
    "entry_decision",
    # additive (allocator): optional QCA review of a gate-passing entry; linked
    # to the entry decision and scan; never authorizes exposure by itself.
    "portfolio_allocation",
)

# -- decision state machine (§8.2, persisted names) ---------------------------

DECISION_STATES = (
    "proposed", "criticized", "revised", "validated", "risk_checked",
    "approved", "submitted", "accepted", "partially_filled", "filled",
    "rejected", "expired", "abandoned", "unknown",
)

DECISION_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"criticized", "validated", "abandoned"}),
    "criticized": frozenset({"revised", "abandoned"}),
    "revised": frozenset({"validated", "abandoned"}),
    "validated": frozenset({"risk_checked", "abandoned", "rejected"}),
    "risk_checked": frozenset({"approved", "abandoned", "rejected"}),
    "approved": frozenset({"submitted", "abandoned", "expired"}),
    "submitted": frozenset({"accepted", "rejected", "unknown", "abandoned", "expired"}),
    "accepted": frozenset({"partially_filled", "filled", "abandoned", "expired", "unknown"}),
    "partially_filled": frozenset({"filled", "abandoned", "expired", "unknown"}),
    "filled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
    "abandoned": frozenset(),
    "unknown": frozenset({"accepted", "partially_filled", "filled", "rejected", "abandoned", "expired"}),
}

TERMINAL_DECISION_STATES = frozenset({"filled", "rejected", "expired", "abandoned"})

# -- order state machine (§10.2, persisted names) ------------------------------

ORDER_STATES = (
    "created", "submitted", "accepted", "partially_filled",
    "filled", "cancelled", "rejected", "expired", "unknown",
)

ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"submitted", "cancelled"}),
    "submitted": frozenset({"accepted", "rejected", "unknown", "cancelled", "expired"}),
    "accepted": frozenset({"partially_filled", "filled", "cancelled", "expired", "unknown"}),
    "partially_filled": frozenset({"filled", "cancelled", "expired", "unknown"}),
    "filled": frozenset(),
    "cancelled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
    "unknown": frozenset({"accepted", "partially_filled", "filled", "cancelled", "rejected", "expired"}),
}

# -- enums ---------------------------------------------------------------------

SENTIMENTS = ("bullish", "bearish", "neutral")
CATEGORIES = ("earnings", "guidance", "product", "macro", "legal", "personnel", "commentary", "other")
THESIS_IMPACTS = ("supports", "contradicts", "no_effect")
ACTIONS = ("buy", "sell", "short", "hold", "no-action")
THESIS_STATUSES = ("active", "invalidated", "superseded")
RISK_TYPES = (
    "price_drawdown", "volume_anomaly", "news_severity", "thesis_contradiction",
    "concentration", "data_staleness", "execution_deviation", "cost_overrun",
)
TREND_STATES = ("none", "sustained", "escalating", "confirmed_hard_event", "spike_unconfirmed")
SIDES = ("buy", "sell")
ORDER_TYPES = ("market", "marketable_limit")

# -- probability-entry migration (plan S1 · PRD §7.1, §8.3, §12.3, §13) --------

LEGS = ("entry", "stop", "target", "time_exit")
PROTECTION_MODES = ("managed", "native")
TRIGGER_BASES = ("last", "bid", "ask", "unknown")
FORECAST_OUTCOMES = ("target_first", "stop_first", "neither")
FORECAST_DIRECTIONS = ("up", "down", "flat")
CALIBRATION_OBJECTIVES = ("llm_skill", "base_rate")

TRADE_STATES = ("opening", "open", "closing", "closed", "cancelled", "error", "unknown")
TRADE_TRANSITIONS: dict[str, frozenset[str]] = {
    "opening": frozenset({"open", "cancelled", "error", "unknown"}),
    "open": frozenset({"closing", "error", "unknown"}),
    "closing": frozenset({"closed", "error", "unknown"}),
    "closed": frozenset(),
    "cancelled": frozenset(),
    # error/unknown are recovery states, never retries: reconciliation resolves them
    "error": frozenset({"open", "closing", "closed", "cancelled", "unknown"}),
    "unknown": frozenset({"open", "closing", "closed", "cancelled", "error"}),
}


class SchemaError(ValueError):
    pass


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise SchemaError(msg)


def _number(value: Any, name: str) -> float:
    """Numbers only: bools are rejected so `True` never counts as 1."""
    _require(not isinstance(value, bool) and isinstance(value, (int, float)),
             f"{name} must be a number, got {value!r}")
    out = float(value)
    _require(math.isfinite(out), f"{name} must be a finite number, got {value!r}")
    return out


def _int_at_least(value: Any, name: str, minimum: int) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool),
             f"{name} must be an int, got {value!r}")
    _require(value >= minimum, f"{name} must be >= {minimum}, got {value!r}")
    return value


def _positive_number(value: Any, name: str) -> float:
    out = _number(value, name)
    _require(out > 0, f"{name} must be positive, got {value!r}")
    return out


def _positive_number_or_none(value: Any, name: str) -> None:
    if value is not None:
        _positive_number(value, name)


def _canonical_date(value: Any, name: str) -> None:
    """Canonical YYYY-MM-DD only: date.fromisoformat also parses '20261116' and
    ISO week dates, which would make persisted session keys non-canonical."""
    _require(isinstance(value, str) and bool(value),
             f"{name} must be a YYYY-MM-DD string, got {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise SchemaError(f"{name} must be YYYY-MM-DD, got {value!r}") from exc
    _require(parsed.isoformat() == value,
             f"{name} must be canonical YYYY-MM-DD, got {value!r}")


def _unit_interval(value: Any, name: str) -> None:
    _require(0.0 <= _number(value, name) <= 1.0, f"{name} must be in [0,1], got {value!r}")


def coerce_relevance(value: Any) -> float:
    """Relevance is continuous in [0,1]. Records written before that change
    stored a bool, so reading old data maps true -> 1.0 and false -> 0.0."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if not isinstance(value, (int, float)):
        raise SchemaError(f"relevance must be a float in [0,1], got {value!r}")
    val = float(value)
    if not math.isfinite(val) or not 0.0 <= val <= 1.0:
        raise SchemaError(f"relevance must be a finite float in [0,1], got {value!r}")
    return val


def provenance_key(scope: str, risk_type: str, origin: str) -> str:
    """FROZEN construction (§9.2): '<scope>:<risk_type>:<origin>'.

    scope is a ticker or 'portfolio'; origin identifies the cause, e.g.
    'cluster:abc123' or 'factor:semis'. Risk dedupe and decay depend on this
    exact format — changing it is a data migration.
    """
    _require(risk_type in RISK_TYPES, f"unknown risk_type {risk_type!r}")
    _require(bool(scope) and bool(origin), "scope and origin must be non-empty")
    _require(":" not in scope, "scope must not contain ':' (reserved separator)")
    return f"{scope}:{risk_type}:{origin}"


@dataclass
class Interpretation:
    """§2 Stage-2 output. Links: interpretation → extraction → source item.

    `relevant` is a continuous float in [0,1], not a bool. `event_time` is the
    event/published time the model read from the item (ISO-8601 UTC or null);
    it is distinct from the store's `recorded_at` (system receipt) and from
    interpretation/decision time, which the bitemporal envelope carries.
    """

    ticker: str
    relevant: float
    sentiment: str
    category: str
    thesis_impact: str
    importance: float
    supporting_evidence: list[str]
    uncertainty: float
    abstain: bool
    reasoning_summary: str
    source_item_id: str
    extraction_id: str | None = None
    chunk_offsets: list[dict] | None = None  # long-item reduce: per-chunk citation offsets
    event_time: str | None = None

    def __post_init__(self) -> None:
        self.relevant = coerce_relevance(self.relevant)

    def validate(self) -> None:
        _require(bool(self.ticker), "ticker required")
        _unit_interval(self.relevant, "relevance")
        _require(self.sentiment in SENTIMENTS, f"bad sentiment {self.sentiment!r}")
        _require(self.category in CATEGORIES, f"bad category {self.category!r}")
        _require(self.thesis_impact in THESIS_IMPACTS, f"bad thesis_impact {self.thesis_impact!r}")
        _unit_interval(self.importance, "importance")
        _unit_interval(self.uncertainty, "uncertainty")
        _require(isinstance(self.abstain, bool), "abstain must be bool")
        _require(isinstance(self.supporting_evidence, list), "supporting_evidence must be list")
        _require(bool(self.source_item_id), "source_item_id required")
        if self.event_time is not None:
            _require(isinstance(self.event_time, str),
                     "event_time must be an ISO-8601 UTC string or null")
            try:
                parse_utc(self.event_time)
            except (ValueError, TypeError) as exc:
                raise SchemaError(f"invalid event_time {self.event_time!r}: {exc}") from exc

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class Proposal:
    """§8.1 — target_weight is a TARGET fraction of equity, never a delta."""

    action: str
    ticker: str
    target_weight: float
    thesis: str
    thesis_evidence_ids: list[str]
    invalidation: str
    horizon: str
    confidence: float
    cited_evidence_ids: list[str] = field(default_factory=list)
    reference_price: float | None = None
    probability_forecast_id: str | None = None
    directional_decision_id: str | None = None

    def validate(self, max_position_pct: float = 1.0) -> None:
        _require(self.action in ACTIONS, f"bad action {self.action!r}")
        _require(bool(self.ticker), "ticker required")
        _require(0.0 <= self.target_weight <= max_position_pct,
                 f"target_weight {self.target_weight} outside [0, {max_position_pct}]")
        _require(bool(self.thesis), "thesis required")
        _require(bool(self.invalidation), "invalidation required")
        _require(bool(self.horizon), "horizon required")
        _unit_interval(self.confidence, "confidence")
        if self.action in ("buy", "sell", "short"):
            _require(bool(self.cited_evidence_ids or self.thesis_evidence_ids),
                     "exposure-changing proposal must cite evidence")
        if self.reference_price is not None:
            _positive_number(self.reference_price, "reference_price")
        if self.probability_forecast_id is not None:
            _require(isinstance(self.probability_forecast_id, str)
                     and bool(self.probability_forecast_id),
                     "probability_forecast_id must be a non-empty string or null")
        if self.directional_decision_id is not None:
            _require(isinstance(self.directional_decision_id, str)
                     and bool(self.directional_decision_id),
                     "directional_decision_id must be a non-empty string or null")

    def to_payload(self, max_position_pct: float = 1.0) -> dict[str, Any]:
        self.validate(max_position_pct)
        return asdict(self)


def _iso_utc(value: Any, name: str) -> None:
    _require(isinstance(value, str) and bool(value), f"{name} must be an ISO-8601 UTC string")
    try:
        parse_utc(value)
    except (ValueError, TypeError) as exc:
        raise SchemaError(f"invalid {name} {value!r}: {exc}") from exc


def _finite_or_none(value: Any, name: str) -> None:
    if value is not None:
        _number(value, name)


@dataclass
class Forecast:
    """§13.2 — one stored forecast. Field names are persisted values."""

    ticker: str
    as_of: str
    rank: int
    percentile: float
    basket: str
    screen_hash: str
    question_set_version: str
    forecaster_version: str
    geometry_hash: str
    cost_snapshot: dict[str, Any]
    raw_answers: dict[str, Any]
    parsed_answers: dict[str, Any]
    validation_issues: list[str]
    calibration_scope: dict[str, Any]
    calibration_weights: dict[str, Any]
    gate_trace: list[dict[str, Any]]
    # §6.3 fixed geometry identity: required so a reader can reconstruct the
    # bracket without trusting possibly-drifted current config.
    leaderboard_row: dict[str, Any]
    bracket_mode: str
    sl_bp: float
    tp_bp: float
    horizon_bars: int
    horizon_minutes: int
    reward_risk: float
    adjustment_epoch: int
    session_date: str
    action: str = "no-action"
    state_features_id: str | None = None
    base_rate_snapshot_id: str | None = None
    base_rates: dict[str, Any] = field(default_factory=dict)
    ev_raw_r: float | None = None
    ev_base_r: float | None = None
    ev_calibrated_r: float | None = None
    sizing: dict[str, Any] | None = None
    decision_id: str | None = None
    evidence_ids: list[str] = field(default_factory=list)
    # Replay metadata for the offline dream benchmark; never read by trading.
    input_packet: dict[str, Any] = field(default_factory=dict)
    sizing_inputs: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        _require(bool(self.ticker), "ticker required")
        _iso_utc(self.as_of, "as_of")
        _int_at_least(self.rank, "rank", 1)
        _require(0.0 <= _number(self.percentile, "percentile") <= 100.0,
                 f"percentile must be in [0,100] (ranking scale), got {self.percentile!r}")
        for name in ("basket", "screen_hash", "question_set_version",
                     "forecaster_version", "geometry_hash", "bracket_mode"):
            _require(isinstance(getattr(self, name), str) and bool(getattr(self, name)),
                     f"{name} required")
        _require(isinstance(self.leaderboard_row, dict), "leaderboard_row must be a dict")
        _positive_number(self.sl_bp, "sl_bp")
        _positive_number(self.tp_bp, "tp_bp")
        _positive_number(self.reward_risk, "reward_risk")
        _int_at_least(self.horizon_bars, "horizon_bars", 1)
        _int_at_least(self.horizon_minutes, "horizon_minutes", 1)
        _int_at_least(self.adjustment_epoch, "adjustment_epoch", 0)
        _canonical_date(self.session_date, "session_date")
        _require(self.action in ACTIONS, f"bad action {self.action!r}")
        for name in ("ev_raw_r", "ev_base_r", "ev_calibrated_r"):
            _finite_or_none(getattr(self, name), name)
        if self.action == "buy":
            _require(isinstance(self.sizing, dict) and bool(self.sizing),
                     "buy forecast must record its sizing output")
        _require(isinstance(self.evidence_ids, list), "evidence_ids must be a list")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class ForecastLabel:
    """§13.3 — outcome label for one forecast (traded or not)."""

    forecast_id: str
    session_date: str
    adjustment_epoch: int
    outcome: str | None = None
    direction: str | None = None
    return_pct: float | None = None
    mfe: float | None = None
    mae: float | None = None
    realized_r: float | None = None
    ambiguous: bool = False
    gap_through: bool = False
    effective_fill_price: float | None = None
    unlabelable: bool = False
    reason: str | None = None

    def validate(self) -> None:
        _require(bool(self.forecast_id), "forecast_id required")
        _canonical_date(self.session_date, "session_date")
        _int_at_least(self.adjustment_epoch, "adjustment_epoch", 0)
        for name in ("ambiguous", "gap_through", "unlabelable"):
            _require(isinstance(getattr(self, name), bool), f"{name} must be bool")
        if self.unlabelable:
            _require(bool(self.reason), "unlabelable label must record a reason")
            for name in ("outcome", "direction", "return_pct", "mfe", "mae",
                         "realized_r", "effective_fill_price"):
                _require(getattr(self, name) is None,
                         f"unlabelable label must not record {name}")
        else:
            _require(self.outcome in FORECAST_OUTCOMES, f"bad outcome {self.outcome!r}")
            _require(self.direction in FORECAST_DIRECTIONS, f"bad direction {self.direction!r}")
            for name in ("return_pct", "mfe", "mae", "realized_r"):
                _number(getattr(self, name), name)
            _positive_number_or_none(self.effective_fill_price, "effective_fill_price")
            if self.gap_through:
                _require(self.effective_fill_price is not None
                         and self.effective_fill_price > 0,
                         "gap_through label must record the effective fill price")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class BaseRateSnapshot:
    """§8.1 — raw counts + Laplace-smoothed probabilities for one ticker/geometry."""

    ticker: str
    as_of: str
    geometry_hash: str
    horizon_bars: int
    sl_bp: float
    tp_bp: float
    adjustment_epoch: int
    source_history_hash: str
    valid_windows: int
    independent_windows: int
    distinct_days: int
    raw_counts: dict[str, int]
    probabilities: dict[str, float]
    excluded: dict[str, int] = field(default_factory=dict)
    entry_blocked: bool = False
    gate_reasons: list[str] = field(default_factory=list)

    def validate(self) -> None:
        _require(bool(self.ticker) and bool(self.geometry_hash), "ticker/geometry_hash required")
        _iso_utc(self.as_of, "as_of")
        _int_at_least(self.horizon_bars, "horizon_bars", 1)
        _positive_number(self.sl_bp, "sl_bp")
        _positive_number(self.tp_bp, "tp_bp")
        _int_at_least(self.adjustment_epoch, "adjustment_epoch", 0)
        _require(bool(self.source_history_hash), "source_history_hash required")
        for name in ("valid_windows", "independent_windows", "distinct_days"):
            _int_at_least(getattr(self, name), name, 0)
        for name in ("raw_counts", "probabilities", "excluded"):
            _require(isinstance(getattr(self, name), dict), f"{name} must be a dict")
        _require(set(self.raw_counts) == set(self.probabilities) == set(FORECAST_OUTCOMES),
                 f"raw_counts/probabilities must cover exactly {FORECAST_OUTCOMES}")
        for key, count in self.raw_counts.items():
            _int_at_least(count, f"raw_counts[{key!r}]", 0)
        probs: list[float] = []
        for key, prob in self.probabilities.items():
            value = _number(prob, f"probabilities[{key!r}]")
            _require(0.0 <= value <= 1.0,
                     f"probabilities[{key!r}] must be in [0,1], got {prob!r}")
            probs.append(value)
        _require(abs(sum(probs) - 1.0) <= 1e-6, "probabilities must sum to 1")
        for key, count in self.excluded.items():
            _int_at_least(count, f"excluded[{key!r}]", 0)
        _require(isinstance(self.entry_blocked, bool), "entry_blocked must be bool")
        if self.entry_blocked:
            _require(bool(self.gate_reasons), "blocked snapshot must record gate reasons")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class CalibrationFit:
    """§9.2 — one fit, scoped by question/version/horizon/geometry/screen."""

    question: str
    forecaster_version: str
    horizon_bars: int
    geometry_hash: str
    screen_hash: str
    scope_hash: str
    fitted_at: str
    objective: str
    w_model: float
    prior_w: float
    n_windows: int
    effective_days: int
    brier_model: float | None = None
    brier_base: float | None = None
    brier_blended: float | None = None
    weight_ci: list[float] | None = None
    model_weight_zero: bool = False

    def validate(self) -> None:
        for name in ("question", "forecaster_version", "geometry_hash", "screen_hash", "scope_hash"):
            _require(bool(getattr(self, name)), f"{name} required")
        _int_at_least(self.horizon_bars, "horizon_bars", 1)
        _iso_utc(self.fitted_at, "fitted_at")
        _require(self.objective in CALIBRATION_OBJECTIVES, f"bad objective {self.objective!r}")
        _unit_interval(self.w_model, "w_model")
        _unit_interval(self.prior_w, "prior_w")
        _int_at_least(self.n_windows, "n_windows", 0)
        _int_at_least(self.effective_days, "effective_days", 0)
        for name in ("brier_model", "brier_base", "brier_blended"):
            _finite_or_none(getattr(self, name), name)
        if self.weight_ci is not None:
            _require(isinstance(self.weight_ci, list) and len(self.weight_ci) == 2,
                     "weight_ci must be [low, high]")
            low, high = (_number(self.weight_ci[0], "weight_ci[0]"),
                         _number(self.weight_ci[1], "weight_ci[1]"))
            _require(low <= high, "weight_ci must be [low, high]")
        _require(isinstance(self.model_weight_zero, bool), "model_weight_zero must be bool")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class Trade:
    """§13.4 — bracket aggregate. Legs keep the existing order state machine."""

    trade_id: str
    ticker: str
    side: str
    state: str
    decision_id: str | None = None
    forecast_id: str | None = None
    entry_quantity: float = 0.0
    filled_quantity: float = 0.0
    entry_price: float | None = None
    actual_risk_usd: float | None = None
    planned_stop: float | None = None
    planned_target: float | None = None
    actual_stop: float | None = None
    actual_target: float | None = None
    horizon_bars: int | None = None
    deadline: str | None = None
    session_date: str | None = None
    protection_mode: str = "managed"
    trigger_basis: str = "unknown"
    # additive (S7): fixed geometry, so restart recovery can rebuild the
    # actual stop/target from the fill without trusting drifted config.
    sl_bp: float | None = None
    tp_bp: float | None = None
    leg_client_ids: dict[str, str] = field(default_factory=dict)
    exit_reason: str | None = None
    exit_price: float | None = None
    fees: float | None = None
    slippage: float | None = None
    realized_pnl: float | None = None
    realized_r: float | None = None

    def validate(self) -> None:
        _require(bool(self.trade_id) and bool(self.ticker), "trade_id/ticker required")
        _require(self.side in SIDES, f"bad side {self.side!r}")
        _require(self.state in TRADE_STATES, f"bad trade state {self.state!r}")
        _require(self.protection_mode in PROTECTION_MODES,
                 f"bad protection_mode {self.protection_mode!r}")
        _require(self.trigger_basis in TRIGGER_BASES,
                 f"bad trigger_basis {self.trigger_basis!r}")
        for name in ("entry_quantity", "filled_quantity"):
            _require(_number(getattr(self, name), name) >= 0, f"{name} must be >= 0")
        _require(self.filled_quantity <= self.entry_quantity + 1e-9,
                 "filled_quantity cannot exceed entry_quantity")
        for name in ("entry_price", "planned_stop", "planned_target",
                     "actual_stop", "actual_target", "exit_price", "sl_bp", "tp_bp"):
            _positive_number_or_none(getattr(self, name), name)
        if self.actual_risk_usd is not None:
            _require(_number(self.actual_risk_usd, "actual_risk_usd") >= 0,
                     "actual_risk_usd must be >= 0")
        for name in ("fees", "slippage", "realized_pnl", "realized_r"):
            _finite_or_none(getattr(self, name), name)
        if self.horizon_bars is not None:
            _int_at_least(self.horizon_bars, "horizon_bars", 1)
        if self.deadline is not None:
            _iso_utc(self.deadline, "deadline")
        if self.session_date is not None:
            _canonical_date(self.session_date, "session_date")
        _require(isinstance(self.leg_client_ids, dict), "leg_client_ids must be a dict")
        for leg, client_id in self.leg_client_ids.items():
            _require(leg in LEGS, f"leg_client_ids keys must be among {LEGS}")
            _require(isinstance(client_id, str) and bool(client_id),
                     f"leg_client_ids[{leg!r}] must be a non-empty string")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class TradeTransition:
    """§12.3 bracket aggregate state transition (history is never rewritten)."""

    trade_id: str
    from_state: str
    to_state: str
    actor: str
    reason: str

    def validate(self) -> None:
        for name in ("trade_id", "actor", "reason"):
            _require(bool(getattr(self, name)), f"{name} required")
        validate_state_transition(self.from_state, self.to_state, TRADE_TRANSITIONS, "trade")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class RiskObservation:
    """§9.2 — same-provenance repeats update last_seen, never accumulate."""

    ticker: str                     # ticker or 'portfolio'
    scope: str                      # 'ticker' | 'portfolio'
    risk_type: str
    provenance: str                 # the provenance_key (frozen construction)
    severity: float
    evidence_ids: list[str]
    trend_state: str = "none"
    last_seen: str | None = None    # UTC ISO; set by the store on dedupe

    def validate(self) -> None:
        _require(self.scope in ("ticker", "portfolio"), f"bad scope {self.scope!r}")
        _require(bool(self.ticker), "ticker required")
        if self.scope == "portfolio":
            _require(self.ticker == "portfolio", "portfolio scope requires ticker='portfolio'")
        else:
            _require(self.ticker != "portfolio", "ticker scope must not use ticker='portfolio'")
        _require(self.risk_type in RISK_TYPES, f"bad risk_type {self.risk_type!r}")
        prefix = f"{self.ticker}:{self.risk_type}:"
        _require(self.provenance.startswith(prefix) and self.provenance.count(":") >= 2
                 and len(self.provenance) > len(prefix),
                 "provenance does not match frozen '<scope>:<risk_type>:<origin>' construction")
        _unit_interval(self.severity, "severity")
        _require(self.trend_state in TREND_STATES, f"bad trend_state {self.trend_state!r}")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class Thesis:
    """§11 — append-only lifecycle: active / invalidated / superseded."""

    ticker: str
    thesis_text: str
    assumptions: list[str]
    supporting_evidence_ids: list[str]
    invalidation_conditions: list[str]
    status: str = "active"
    invalidated_by: str | None = None   # condition that fired
    invalidation_evidence_ids: list[str] = field(default_factory=list)
    horizon: str = ""                   # the agent's stated holding horizon
    review_by: str | None = None        # UTC ISO: when the horizon review is due

    def validate(self) -> None:
        _require(bool(self.ticker), "ticker required")
        _require(bool(self.thesis_text), "thesis_text required")
        _require(self.status in THESIS_STATUSES, f"bad status {self.status!r}")
        _require(bool(self.invalidation_conditions), "invalidation_conditions required")
        if self.status == "invalidated":
            _require(bool(self.invalidated_by), "invalidated thesis must record which condition fired")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class OrderIntent:
    """§10.1 — write-ahead intent, flushed before any broker call."""

    intent_id: str
    decision_id: str
    ticker: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None
    client_order_id: str
    portfolio_state_version: int
    reference_price: float
    expires_at: str                 # UTC ISO
    attempt: int
    # v2 bracket linkage (plan S1 · §12.3); legacy entry intents leave these unset
    trade_id: str | None = None
    leg: str | None = None
    trigger_price: float | None = None
    trigger_basis: str | None = None
    protection_mode: str | None = None
    reduce_only: bool = False

    def validate(self) -> None:
        _require(bool(self.intent_id) and bool(self.decision_id), "intent_id/decision_id required")
        _require(bool(self.ticker), "ticker required")
        _require(self.side in SIDES, f"bad side {self.side!r}")
        _require(_number(self.quantity, "quantity") > 0, "quantity must be positive")
        _require(self.order_type in ORDER_TYPES, f"bad order_type {self.order_type!r}")
        if self.order_type == "marketable_limit":
            _require(self.limit_price is not None,
                     "marketable_limit requires positive limit_price")
            _positive_number(self.limit_price, "limit_price")
        _int_at_least(self.attempt, "attempt", 1)
        _require(isinstance(self.reduce_only, bool), "reduce_only must be bool")
        if self.trade_id is not None:
            _require(self.leg in LEGS, f"bracket intent requires leg in {LEGS}")
            _require(self.client_order_id
                     == derive_leg_client_order_id(self.trade_id, self.leg, self.attempt),
                     "client_order_id must equal "
                     "derive_leg_client_order_id(trade_id, leg, attempt) (§12.3)")
            _require(self.protection_mode in PROTECTION_MODES,
                     f"bracket intent requires protection_mode in {PROTECTION_MODES}, "
                     f"got {self.protection_mode!r}")
            if self.protection_mode == "native":
                _require(self.trigger_price is not None and self.trigger_basis is not None,
                         "native protection requires trigger_price and trigger_basis")
            else:
                _require(self.trigger_price is None and self.trigger_basis is None,
                         "managed protection must not record trigger_price/trigger_basis")
        else:
            _require(self.leg is None, "leg requires trade_id")
            _require(self.trigger_price is None and self.trigger_basis is None
                     and self.protection_mode is None,
                     "trigger_price/trigger_basis/protection_mode require trade_id")
            _require(self.client_order_id == derive_client_order_id(self.decision_id, self.attempt),
                     "client_order_id must equal derive_client_order_id(decision_id, attempt) (§10.1)")
        _require((self.trigger_price is None) == (self.trigger_basis is None),
                 "trigger_price and trigger_basis travel together")
        if self.trigger_price is not None:
            _positive_number(self.trigger_price, "trigger_price")
            _require(self.trigger_basis in TRIGGER_BASES, f"bad trigger_basis {self.trigger_basis!r}")
        if self.reduce_only:
            _require(self.side == "sell", "reduce_only applies to sells only")
        _int_at_least(self.portfolio_state_version, "portfolio_state_version", 0)
        _positive_number(self.reference_price, "reference_price")
        _require(bool(self.expires_at), "expires_at required")
        try:
            parse_utc(self.expires_at)
        except (ValueError, TypeError) as exc:
            raise SchemaError(f"expires_at must be a tz-aware ISO timestamp: {self.expires_at!r}") from exc

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


def derive_client_order_id(decision_id: str, attempt: int) -> str:
    """Deterministic, never random (§10.1): same (decision, attempt) ⇒ same id,
    so a retry after a crash is recognisably the same order."""
    import hashlib

    _int_at_least(attempt, "attempt", 1)
    digest = hashlib.sha256(f"{decision_id}:{attempt}".encode()).hexdigest()
    return f"moo-{digest[:24]}"


def derive_leg_client_order_id(trade_id: str, leg: str, attempt: int) -> str:
    """§12.3 — bracket legs get their own deterministic identity; the legacy
    (decision, attempt) form must not be reused across legs."""
    import hashlib

    _require(bool(trade_id), "trade_id required")
    _require(leg in LEGS, f"bad leg {leg!r}")
    _int_at_least(attempt, "attempt", 1)
    digest = hashlib.sha256(f"{trade_id}:{leg}:{attempt}".encode()).hexdigest()
    return f"moo-{digest[:24]}"


def validate_state_transition(current: str, new: str, table: dict[str, frozenset[str]],
                              kind: str) -> None:
    _require(current in table, f"unknown {kind} state {current!r}")
    _require(new in table, f"unknown {kind} state {new!r}")
    _require(new in table[current],
             f"illegal {kind} transition {current!r} -> {new!r}")