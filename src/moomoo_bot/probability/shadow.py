"""Shadow measurement (shadow-v1): read-only post-decision replay.

Nothing here writes to the store, sizes, or orders. Entry, barrier, cost and
timeout conventions are recorded in every output and in
docs/shadow-measurement-v1.md. The live policy path is untouched.
"""

from __future__ import annotations

import bisect
import itertools
import json
import sqlite3
import statistics
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..bars import Bar, bar_from_payload, newest_bars_by_end
from ..calendar import MarketCalendar
from ..clock import now_utc, parse_utc, to_et, to_utc_iso
from .geometry import all_in_costs
from .labels import long_bracket_outcome, select_windows
from .policy import blend_probabilities

SHADOW_VERSION = "shadow-v1"
QUOTE_ENTRY = "post_decision_quote"
BAR_ENTRY = "bar_open_after_decision"
OUTCOME_BUCKET = {"target_first": "target", "stop_first": "stop", "neither": "time"}
OUTCOMES = ("target_first", "stop_first", "neither")

CONVENTIONS = {
    "tie_policy": "stop_first",
    "gap_fill_policy": "bar_open",
    "timeout_exit": "close of the last horizon bar",
    "timeout_gross": "horizon exit price vs modeled entry, before exit costs",
    "entry_cost": "configured entry_bp charged once; no extra spread is added",
    "quote_entry_horizon": "the next horizon_bars full bars after the quote",
    "bar_open_entry_horizon": "horizon_bars starting at the entry bar open",
    "return_basis": "hypothetical post-decision replay; never a fill",
}

DISCLAIMER = (
    "Shadow measurement only. These returns are hypothetical replays of "
    "prices observed after the decision, not executions. The trading path, "
    "policy gates, and stored history are unchanged."
)


@dataclass(frozen=True)
class ShadowParams:
    """Measurement parameters; versioned because output compares over time."""

    version: str = SHADOW_VERSION
    max_quote_delay_seconds: float = 120.0
    min_timeout_samples: int = 10

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SourceRecord:
    id: str
    type: str
    recorded_at: datetime
    effective_at: datetime
    producer: str
    subject: str | None
    supersedes: str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class Decision:
    ticker: str
    session_date: str
    policy_id: str
    initial_id: str | None
    policy_recorded_at: datetime
    forecast_completed_at: datetime | None
    ready_at: datetime | None
    ranking_bar_end: datetime | None
    payload: dict[str, Any]
    legacy_label: dict[str, Any] | None
    legacy_label_at: datetime | None
    notes: tuple[str, ...]


@dataclass(frozen=True)
class EntryPoint:
    price: float
    source: str
    observed_at: datetime
    path_start: datetime
    delay_seconds: float
    quote_recorded_at: datetime | None = None


@dataclass(frozen=True)
class TimeoutEstimate:
    mean_gross_bp: float
    samples: int
    source: str
    horizon_bars: int
    covered_until: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# -- read-only store ------------------------------------------------------------


class ShadowSource:
    """SELECT-only view of the evidence store, opened with mode=ro."""

    def __init__(self, path: str | Path):
        resolved = Path(path).resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"store not found: {resolved}")
        self.path = str(resolved)
        self._db = sqlite3.connect(
            f"file:{resolved.as_posix()}?mode=ro", uri=True)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA query_only=ON")
        self._now = now_utc()
        self._bars: dict[str, list[Bar]] = {}

    def close(self) -> None:
        self._db.close()

    def _record(self, row: sqlite3.Row) -> SourceRecord:
        return SourceRecord(
            id=row["id"], type=row["type"],
            recorded_at=parse_utc(row["recorded_at"]),
            effective_at=parse_utc(row["effective_at"]),
            producer=row["producer"], subject=row["subject"],
            supersedes=row["supersedes"],
            payload=json.loads(row["payload"]))

    def forecasts(self) -> tuple[list[SourceRecord], list[SourceRecord]]:
        rows = [self._record(row) for row in self._db.execute(
            "SELECT * FROM records WHERE type='forecast' ORDER BY seq")]
        policies = [row for row in rows if row.producer == "probability_policy"]
        initials = [row for row in rows if row.producer != "probability_policy"]
        return initials, policies

    def labels(self) -> dict[str, SourceRecord]:
        out: dict[str, SourceRecord] = {}
        for row in self._db.execute(
                "SELECT * FROM records WHERE type='forecast_label' ORDER BY seq DESC"):
            rec = self._record(row)
            out.setdefault(rec.subject or "", rec)
        return out

    def extractions(self, kinds: Sequence[str]) -> list[SourceRecord]:
        marks = ",".join("?" for _ in kinds)
        sql = ("SELECT * FROM records WHERE type='extraction' "
               f"AND json_extract(payload,'$.kind') IN ({marks}) "
               "ORDER BY recorded_at, seq")
        return [self._record(row) for row in self._db.execute(sql, tuple(kinds))]

    def bar_list(self, ticker: str) -> list[Bar]:
        if ticker not in self._bars:
            rows = [self._record(row) for row in self._db.execute(
                "SELECT * FROM records WHERE type='bar' AND subject=?"
                " ORDER BY recorded_at DESC, seq DESC", (ticker,))]
            self._bars[ticker] = newest_bars_by_end(rows, now=self._now)
        return self._bars[ticker]

    def quotes_between(self, ticker: str, after: datetime,
                       until: datetime, limit: int = 20) -> list[SourceRecord]:
        rows = self._db.execute(
            "SELECT * FROM records WHERE type='quote' AND subject=?"
            " AND effective_at > ? AND effective_at <= ?"
            " ORDER BY effective_at, seq LIMIT ?",
            (ticker, to_utc_iso(after), to_utc_iso(until), limit))
        return [self._record(row) for row in rows]

    def count(self, type_: str) -> int:
        return int(self._db.execute(
            "SELECT COUNT(*) FROM records WHERE type=?", (type_,)).fetchone()[0])

    def bar_tickers(self) -> list[str]:
        rows = self._db.execute(
            "SELECT DISTINCT subject FROM records WHERE type='bar' "
            "AND subject IS NOT NULL")
        return sorted(row[0] for row in rows)


# -- decision lineage -----------------------------------------------------------


def collect_decisions(source: ShadowSource, *, start: str | None = None,
                      end: str | None = None) -> dict[str, Any]:
    """One decision per (initial forecast, superseding policy) lineage."""
    initials, policies = source.forecasts()
    by_id = {rec.id: rec for rec in initials}
    labels = source.labels()
    decisions: list[Decision] = []
    orphans = 0
    policies_in_range = 0
    for policy in policies:
        initial = by_id.get(policy.supersedes or "")
        if initial is None:
            orphans += 1
        payload = policy.payload
        session_date = str(payload.get("session_date")
                           or (initial.payload.get("session_date") if initial else "")
                           or "")
        if not session_date:
            continue
        if start and session_date < start:
            continue
        if end and session_date > end:
            continue
        policies_in_range += 1
        completed = _parse_or_none(payload.get("as_of"))
        sweep = policy.recorded_at
        ready = max(completed, sweep) if completed is not None else None
        notes = ["forecast_dispatch_start_not_recorded",
                 "decision_ready_at_is_a_lower_bound"]
        if completed is not None and sweep < completed:
            notes.append("policy_record_recorded_at_precedes_forecast_completion")
        if completed is None:
            notes.append("forecast_as_of_missing")
        row = payload.get("leaderboard_row") or {}
        ranking_bar_end = _parse_or_none(row.get("bar_end"))
        label = labels.get(policy.id) or (labels.get(initial.id) if initial else None)
        decisions.append(Decision(
            ticker=str(payload.get("ticker") or policy.subject or ""),
            session_date=session_date,
            policy_id=policy.id,
            initial_id=initial.id if initial else None,
            policy_recorded_at=sweep,
            forecast_completed_at=completed,
            ready_at=ready,
            ranking_bar_end=ranking_bar_end,
            payload=payload,
            legacy_label=label.payload if label is not None else None,
            legacy_label_at=label.recorded_at if label is not None else None,
            notes=tuple(notes)))
    superseded = {policy.supersedes for policy in policies if policy.supersedes}
    in_range_initials = [rec for rec in initials
                         if _in_range(str(rec.payload.get("session_date") or ""),
                                      start, end)]
    pending = [rec for rec in in_range_initials if rec.id not in superseded]
    decisions.sort(key=lambda item: (
        to_utc_iso(item.ready_at) if item.ready_at else "", item.ticker))
    return {"decisions": decisions, "initial_count": len(in_range_initials),
            "policy_count": policies_in_range, "orphan_policies": orphans,
            "pending": len(pending)}


def _in_range(day: str, start: str | None, end: str | None) -> bool:
    if not day:
        return False
    if start and day < start:
        return False
    if end and day > end:
        return False
    return True


def _parse_or_none(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return parse_utc(str(value))
    except (ValueError, TypeError):
        return None


# -- entry ----------------------------------------------------------------------


def resolve_entry(*, source: ShadowSource, decision: Decision,
                  calendar: MarketCalendar, params: ShadowParams
                  ) -> tuple[EntryPoint | None, str | None, dict[str, Any]]:
    """Prefer the first usable quote strictly after readiness; else the first
    full bar opening strictly after readiness."""
    ready = decision.ready_at
    detail: dict[str, Any] = {"quote": None, "fallback": None}
    if ready is None:
        return None, "decision_timestamp_missing", detail
    try:
        session_day = date.fromisoformat(decision.session_date)
    except ValueError:
        return None, "session_date_invalid", detail
    info = calendar.scheduled_session(session_day)
    open_dt, close_dt = info.open_dt(), info.close_dt()
    if open_dt is None or close_dt is None:
        return None, "session_closed", detail
    if ready >= close_dt:
        return None, "decision_after_close", detail
    bars = source.bar_list(decision.ticker)
    until = min(ready + timedelta(seconds=params.max_quote_delay_seconds), close_dt)
    if until > ready:
        for quote in source.quotes_between(decision.ticker, ready, until):
            price = float(quote.payload.get("price") or 0.0)
            stamp = quote.effective_at
            if (price <= 0 or to_et(stamp).date() != session_day
                    or not (open_dt <= stamp < close_dt)):
                continue
            detail["quote"] = {"effective_at": to_utc_iso(stamp),
                               "recorded_at": to_utc_iso(quote.recorded_at),
                               "price": price}
            path_bar = next((bar for bar in bars
                             if bar.start >= stamp
                             and to_et(bar.end).date() == session_day), None)
            path_start = path_bar.start if path_bar is not None else stamp
            return EntryPoint(
                price=price, source=QUOTE_ENTRY, observed_at=stamp,
                path_start=path_start,
                delay_seconds=(stamp - ready).total_seconds(),
                quote_recorded_at=quote.recorded_at), None, detail
    detail["fallback"] = "no_usable_quote_after_decision"
    candidate = next((bar for bar in bars
                      if bar.start > ready and to_et(bar.end).date() == session_day
                      and bar.start < close_dt), None)
    if candidate is None:
        return None, "no_entry_observation", detail
    return EntryPoint(
        price=candidate.open, source=BAR_ENTRY, observed_at=candidate.start,
        path_start=candidate.start,
        delay_seconds=(candidate.start - ready).total_seconds()), None, detail


def _containing_bar(bars: Iterable[Bar], at: datetime) -> Bar | None:
    return next((bar for bar in bars if bar.start < at < bar.end), None)


def _pre_entry_barrier(bar: Bar | None, price: float, sl_bp: float,
                       tp_bp: float) -> dict[str, Any] | None:
    if bar is None:
        return None
    stop = price * (1.0 - sl_bp / 10_000.0)
    target = price * (1.0 + tp_bp / 10_000.0)
    return {"bar_start": to_utc_iso(bar.start), "bar_end": to_utc_iso(bar.end),
            "high": bar.high, "low": bar.low,
            "stop_level": stop, "target_level": target,
            "stop_touched_before_entry": bar.low <= stop,
            "target_touched_before_entry": bar.high >= target,
            "excluded_from_outcome": True}


# -- labels ---------------------------------------------------------------------


def measure_shadow(*, decision: Decision, entry: EntryPoint, bars: list[Bar],
                   calendar: MarketCalendar, config: Any,
                   adjustment_epoch: int, sl_bp: float, tp_bp: float,
                   horizon_bars: int, cost_snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Barrier + timeout label from the modeled entry; explicit reject reasons."""
    session_day = date.fromisoformat(decision.session_date)
    close_dt = calendar.scheduled_session(session_day).close_dt()
    if close_dt is None:
        return {"status": "unscorable", "reason": "session_closed"}
    period = int(config.get("probability.bar_minutes", 15))
    planned_end = entry.path_start + timedelta(minutes=horizon_bars * period)
    if planned_end > close_dt:
        return {"status": "unscorable", "reason": "insufficient_pre_close_time",
                "detail": {"path_start": to_utc_iso(entry.path_start),
                           "planned_end": to_utc_iso(planned_end),
                           "close": to_utc_iso(close_dt)}}
    path = [bar for bar in bars
            if bar.start >= entry.path_start
            and to_et(bar.end).date() == session_day][:horizon_bars]
    if not path:
        return {"status": "unscorable", "reason": "no_post_decision_bars"}
    if path[0].start != entry.path_start:
        return {"status": "unscorable", "reason": "path_gap_at_entry",
                "detail": {"expected_start": to_utc_iso(entry.path_start),
                           "first_bar_start": to_utc_iso(path[0].start)}}
    if len(path) < horizon_bars:
        return {"status": "unscorable", "reason": "insufficient_path_bars",
                "detail": {"bars": len(path), "required": horizon_bars}}
    for previous, current in zip(path, path[1:]):
        if current.start != previous.end or current.period_minutes != period:
            return {"status": "unscorable", "reason": "non_contiguous_path",
                    "detail": {"after": to_utc_iso(previous.end),
                               "next_start": to_utc_iso(current.start)}}
    if path[-1].end > close_dt:
        return {"status": "unscorable", "reason": "insufficient_pre_close_time",
                "detail": {"path_end": to_utc_iso(path[-1].end),
                           "close": to_utc_iso(close_dt)}}
    if {bar.adjustment_epoch for bar in path} != {adjustment_epoch}:
        return {"status": "unscorable", "reason": "cross_epoch",
                "detail": {"path_epochs": sorted({bar.adjustment_epoch
                                                  for bar in path}),
                           "forecast_epoch": adjustment_epoch}}
    outcome = long_bracket_outcome(path, entry.price, sl_bp, tp_bp)
    bucket = OUTCOME_BUCKET[outcome["outcome"]]
    costs = all_in_costs(dict(cost_snapshot))
    exit_price = path[-1].close if outcome["outcome"] == "neither" else outcome["fill_price"]
    gross_bp = (exit_price / entry.price - 1.0) * 10_000.0
    return {
        "status": "scored",
        "outcome": outcome["outcome"],
        "bars": outcome["bars"],
        "ambiguous": bool(outcome["ambiguous"]),
        "gap_through": bool(outcome["gap_through"]),
        "exit_price": exit_price,
        # barrier exits are only known to the bar that contains the touch
        "exit_at": to_utc_iso(path[outcome["bars"] - 1].end),
        "gross_bp": gross_bp,
        "cost_bp": costs[bucket],
        "realized_r": (gross_bp - costs[bucket]) / sl_bp,
        "return_pct": exit_price / entry.price - 1.0,
        "entry_to_exit_seconds": (path[outcome["bars"] - 1].end
                                  - entry.observed_at).total_seconds(),
        "path": [{"start": to_utc_iso(bar.start), "end": to_utc_iso(bar.end),
                  "open": bar.open, "high": bar.high, "low": bar.low,
                  "close": bar.close} for bar in path],
    }


def legacy_entry(bars: list[Bar], decision: Decision) -> dict[str, Any] | None:
    """The pre-decision close the shipped labeler enters at, for comparison."""
    if decision.forecast_completed_at is None:
        return None
    prior = [bar for bar in bars if bar.end <= decision.forecast_completed_at]
    if not prior:
        return None
    bar = prior[-1]
    return {"bar_end": to_utc_iso(bar.end), "price": bar.close,
            "minutes_before_ready": ((decision.ready_at - bar.end).total_seconds() / 60.0
                                     if decision.ready_at else None)}


# -- timeout expectation and shadow EV -----------------------------------------


class TimeoutIndex:
    """Historical timeout returns, restricted to windows closed before a time.

    Windows are selected on the ticker's whole stored history and then filtered
    by closing time. `select_windows` is prefix-deterministic: a window that is
    selected before time T in the full run is also selected when the input is
    truncated at T, so this equals recomputing on pre-decision bars only.
    """

    def __init__(self, source: ShadowSource, config: Any, calendar: MarketCalendar,
                 params: ShadowParams):
        self._source = source
        self._config = config
        self._calendar = calendar
        self._params = params
        self._windows: dict[tuple[str, int], list[list[Bar]]] = {}
        self._samples: dict[tuple, list[tuple[datetime, float]]] = {}
        self._tickers: list[str] | None = None

    def _ticker_list(self) -> list[str]:
        if self._tickers is None:
            self._tickers = self._source.bar_tickers()
        return self._tickers

    def _window_list(self, ticker: str, horizon: int) -> list[list[Bar]]:
        key = (ticker, horizon)
        if key not in self._windows:
            bars = self._source.bar_list(ticker)
            selected, _excluded, _valid, _epoch = select_windows(
                bars, horizon_bars=horizon, config=self._config,
                calendar=self._calendar)
            self._windows[key] = selected
        return self._windows[key]

    def _sample_list(self, ticker: str, horizon: int, sl_bp: float,
                     tp_bp: float) -> list[tuple[datetime, float]]:
        key = (ticker, horizon, sl_bp, tp_bp)
        if key not in self._samples:
            rows: list[tuple[datetime, float]] = []
            for window in self._window_list(ticker, horizon):
                entry = window[0].close
                if entry <= 0:
                    continue
                outcome = long_bracket_outcome(window[1:], entry, sl_bp, tp_bp)
                if outcome["outcome"] != "neither":
                    continue
                gross_bp = (window[-1].close / entry - 1.0) * 10_000.0
                rows.append((window[-1].end, gross_bp))
            rows.sort()
            self._samples[key] = rows
        return self._samples[key]

    def estimate(self, ticker: str, ready_at: datetime, horizon: int,
                 sl_bp: float, tp_bp: float) -> TimeoutEstimate | None:
        minimum = max(1, int(self._params.min_timeout_samples))
        own = _before(self._sample_list(ticker, horizon, sl_bp, tp_bp), ready_at)
        if len(own) >= minimum:
            return _estimate(own, "ticker", horizon)
        pooled: list[float] = []
        covered: datetime | None = None
        for other in self._ticker_list():
            values = _before(self._sample_list(other, horizon, sl_bp, tp_bp), ready_at)
            pooled.extend(value for _end, value in values)
            if values and (covered is None or values[-1][0] > covered):
                covered = values[-1][0]
        if len(pooled) >= minimum:
            estimate = _estimate([(covered, value) for value in pooled],
                                 "pooled_pre_decision", horizon)
            return estimate
        return None


def _before(rows: list[tuple[datetime, float]],
            cutoff: datetime) -> list[tuple[datetime, float]]:
    position = bisect.bisect_right([row[0] for row in rows], cutoff)
    return rows[:position]


def _estimate(rows: list[tuple[datetime, float]], source: str,
              horizon: int) -> TimeoutEstimate:
    values = [value for _end, value in rows]
    ends = [end for end, _value in rows]
    return TimeoutEstimate(
        mean_gross_bp=sum(values) / len(values), samples=len(values),
        source=source, horizon_bars=horizon,
        covered_until=to_utc_iso(max(ends)))


def shadow_ev(payload: Mapping[str, Any], config: Any, *, sl_bp: float,
              tp_bp: float, cost_snapshot: Mapping[str, Any],
              timeout: TimeoutEstimate | None,
              min_samples: int | None = None) -> dict[str, Any]:
    parsed = payload.get("parsed_answers") or {}
    model = (parsed.get("long_bracket") or {}).get("probs")
    base = (payload.get("base_rates") or {}).get("probabilities")
    weight = payload.get("calibration_weights") or {}
    value = weight.get("w_model")
    w_model = float(value if value is not None
                    else config.get("probability.calibration.prior_w", 0.5))
    if timeout is None:
        return {"reason": "insufficient_pre_decision_timeout_sample",
                "min_samples": min_samples, "model_weight": w_model}
    try:
        calibrated = blend_probabilities(dict(model), dict(base), w_model)
    except (TypeError, ValueError):
        return {"reason": "invalid_probability_payload", "model_weight": w_model,
                "timeout": timeout.as_dict()}
    costs = all_in_costs(dict(cost_snapshot))
    payoffs = {
        "target_bp": tp_bp - costs["target"],
        "stop_bp": -(sl_bp + costs["stop"]),
        "timeout_bp": timeout.mean_gross_bp - costs["time"],
        "old_timeout_bp": -costs["time"],
    }

    def ev(probabilities: Mapping[str, float]) -> float:
        return (probabilities["target_first"] * payoffs["target_bp"]
                + probabilities["stop_first"] * payoffs["stop_bp"]
                + probabilities["neither"] * payoffs["timeout_bp"]) / sl_bp

    return {
        "reason": None,
        "model_weight": w_model,
        "probabilities": {"model": dict(model), "base": dict(base),
                          "calibrated": calibrated},
        "payoffs_bp": payoffs,
        "ev_raw_r": ev(model),
        "ev_base_r": ev(base),
        "ev_calibrated_r": ev(calibrated),
        "model_contribution_r": ev(calibrated) - ev(base),
        "timeout": timeout.as_dict(),
    }


# -- one decision ---------------------------------------------------------------


def measure_decision(source: ShadowSource, decision: Decision, *,
                     config: Any, calendar: MarketCalendar, params: ShadowParams,
                     index: TimeoutIndex) -> dict[str, Any]:
    payload = decision.payload
    sl_bp = float(payload.get("sl_bp") or 0.0)
    tp_bp = float(payload.get("tp_bp") or 0.0)
    horizon = int(payload.get("horizon_bars") or 0)
    epoch = int(payload.get("adjustment_epoch") or 0)
    cost_snapshot = payload.get("cost_snapshot") or {}
    bars = source.bar_list(decision.ticker)
    timeline = {
        "ranking_bar_end": (to_utc_iso(decision.ranking_bar_end)
                            if decision.ranking_bar_end else None),
        "sweep_started_at": to_utc_iso(decision.policy_recorded_at),
        "forecast_completed_at": (to_utc_iso(decision.forecast_completed_at)
                                  if decision.forecast_completed_at else None),
        "decision_ready_at": to_utc_iso(decision.ready_at) if decision.ready_at else None,
        "decision_ready_basis": ("max(forecast.as_of, policy record recorded_at); "
                                 "as_of is the last stored event before in-process "
                                 "policy evaluation, so this is a lower bound"),
        "legacy_label_at": (to_utc_iso(decision.legacy_label_at)
                            if decision.legacy_label_at else None),
        "notes": list(decision.notes),
    }
    record: dict[str, Any] = {
        "shadow_version": SHADOW_VERSION,
        "ticker": decision.ticker,
        "session_date": decision.session_date,
        "policy_record_id": decision.policy_id,
        "initial_forecast_id": decision.initial_id,
        "timeline": timeline,
        "geometry": {"sl_bp": sl_bp, "tp_bp": tp_bp, "horizon_bars": horizon,
                     "horizon_minutes": payload.get("horizon_minutes"),
                     "geometry_hash": payload.get("geometry_hash"),
                     "cost_snapshot": dict(cost_snapshot)},
        "policy": _policy_block(payload),
        "old": _old_block(decision, bars),
    }
    if decision.ready_at is None:
        record["entry"] = {"status": "unscorable",
                           "reason": "decision_timestamp_missing"}
        record["label"] = {"status": "unscorable",
                           "reason": "decision_timestamp_missing"}
        record["shadow_ev"] = None
        return record
    entry, reason, detail = resolve_entry(
        source=source, decision=decision, calendar=calendar, params=params)
    record["entry"] = {"detail": detail}
    if entry is None or reason is not None:
        record["entry"].update({"status": "unscorable", "reason": reason})
        record["label"] = {"status": "unscorable", "reason": reason}
        record["shadow_ev"] = None
        return record
    partial = _containing_bar(bars, entry.observed_at)
    pre_entry = _pre_entry_barrier(partial, entry.price, sl_bp, tp_bp)
    record["entry"].update({
        "status": "ok", "reason": None, "source": entry.source,
        "price": entry.price, "observed_at": to_utc_iso(entry.observed_at),
        "quote_recorded_at": (to_utc_iso(entry.quote_recorded_at)
                              if entry.quote_recorded_at else None),
        "delay_seconds": entry.delay_seconds,
        "path_start": to_utc_iso(entry.path_start),
        "partial_bar": ({"bar_start": to_utc_iso(partial.start),
                         "bar_end": to_utc_iso(partial.end)}
                        if partial is not None else None),
        "pre_entry_barrier": pre_entry,
        "is_proxy": True,
        "return_basis": "hypothetical",
    })
    label = measure_shadow(
        decision=decision, entry=entry, bars=bars, calendar=calendar,
        config=config, adjustment_epoch=epoch, sl_bp=sl_bp, tp_bp=tp_bp,
        horizon_bars=horizon, cost_snapshot=cost_snapshot)
    record["label"] = label
    if label["status"] != "scored":
        # no realized payoff exists, so there is no matching EV to report
        record["shadow_ev"] = None
        return record
    timeout = index.estimate(decision.ticker, decision.ready_at, horizon,
                             sl_bp, tp_bp)
    record["shadow_ev"] = shadow_ev(
        payload, config, sl_bp=sl_bp, tp_bp=tp_bp,
        cost_snapshot=cost_snapshot, timeout=timeout,
        min_samples=params.min_timeout_samples)
    return record


def _policy_block(payload: Mapping[str, Any]) -> dict[str, Any]:
    gates = payload.get("gate_trace") or []
    # policy gates carry `reason`; the forecaster's parser gate carries `reasons`
    failed = [{"gate": gate.get("gate"),
               "reason": (gate.get("reason")
                          or "; ".join(gate.get("reasons") or []))}
              for gate in gates if not gate.get("passed")]
    return {"action": payload.get("action"),
            "failed_gates": failed,
            "failed_gate_count": len(failed),
            "gate_names": [gate.get("gate") for gate in gates]}


def _old_block(decision: Decision, bars: list[Bar]) -> dict[str, Any]:
    payload = decision.payload
    label = decision.legacy_label or {}
    return {
        "ev_raw_r": payload.get("ev_raw_r"),
        "ev_base_r": payload.get("ev_base_r"),
        "ev_calibrated_r": payload.get("ev_calibrated_r"),
        "label_present": bool(decision.legacy_label),
        "label_unlabelable": bool(label.get("unlabelable")),
        "label_reason": label.get("reason"),
        "label_outcome": label.get("outcome"),
        "label_realized_r": label.get("realized_r"),
        "label_return_pct": label.get("return_pct"),
        "legacy_entry": legacy_entry(bars, decision),
        "legacy_entry_basis": "last completed bar close at or before forecast.as_of",
    }


# -- report ---------------------------------------------------------------------


def run_shadow_report(*, store_path: str | Path, config: Any, start: str,
                      end: str, calendar: MarketCalendar | None = None,
                      params: ShadowParams | None = None,
                      example_ticker: str | None = None,
                      now: datetime | None = None) -> dict[str, Any]:
    params = params or ShadowParams()
    calendar = calendar or MarketCalendar()
    source = ShadowSource(store_path)
    try:
        collected = collect_decisions(source, start=start, end=end)
        index = TimeoutIndex(source, config, calendar, params)
        measured = [measure_decision(source, decision, config=config,
                                     calendar=calendar, params=params, index=index)
                    for decision in collected["decisions"]]
        extractions = collect_extractions(source, start=start, end=end)
        trades = source.count("trade")
    finally:
        source.close()
    report = build_report(measured, extractions=extractions, collected=collected,
                          params=params, start=start, end=end,
                          store_path=str(Path(store_path).resolve()),
                          now=now or now_utc(), trade_records=trades)
    report["worked"] = _select_worked(measured, example_ticker)
    return report


def write_shadow_report(report: Mapping[str, Any],
                        out_dir: str | Path) -> tuple[Path, Path]:
    """Write the JSON and Markdown pair under the derived-results directory."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = (f"{report['shadow_version']}-"
            f"{report['range']['start']}_{report['range']['end']}")
    json_path = out / f"{stem}.json"
    md_path = out / f"{stem}.md"
    json_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8")
    md_path.write_text(render_markdown(report) + "\n", encoding="utf-8")
    return json_path, md_path


def collect_extractions(source: ShadowSource, *, start: str, end: str
                        ) -> list[dict[str, Any]]:
    kinds = ("forecast_skipped", "forecast_refused", "coverage_warning",
             "probability_entry_rejected")
    out: list[dict[str, Any]] = []
    for rec in source.extractions(kinds):
        day = to_et(rec.recorded_at).date().isoformat()
        if not _in_range(day, start, end):
            continue
        out.append({"kind": rec.payload.get("kind"), "ticker": rec.subject,
                    "recorded_at": to_utc_iso(rec.recorded_at),
                    "session_date": day,
                    "reason": rec.payload.get("reason"),
                    "warning": rec.payload.get("warning")})
    return out


def build_report(decisions: list[dict[str, Any]], *, extractions: list[dict[str, Any]],
                 collected: Mapping[str, Any], params: ShadowParams, start: str,
                 end: str, store_path: str, now: datetime,
                 trade_records: int) -> dict[str, Any]:
    scored = [row for row in decisions if row["label"].get("status") == "scored"]
    unscorable = [row for row in decisions if row["label"].get("status") != "scored"]
    days = sorted({row["session_date"] for row in decisions}
                  | {item["session_date"] for item in extractions})
    day_rows = []
    for day in days:
        day_decisions = [row for row in decisions if row["session_date"] == day]
        day_extractions = [item for item in extractions if item["session_date"] == day]
        day_scored = [row for row in day_decisions
                      if row["label"].get("status") == "scored"]
        day_rows.append({
            "session_date": day,
            "decisions": len(day_decisions),
            "selected_tickers": sorted({row["ticker"] for row in day_decisions}),
            "buy_actions": sum(1 for row in day_decisions
                               if (row["policy"].get("action") or "") == "buy"),
            "no_action": sum(1 for row in day_decisions
                             if (row["policy"].get("action") or "") == "no-action"),
            "forecast_skips": sum(1 for item in day_extractions
                                  if item["kind"] == "forecast_skipped"),
            "skipped_tickers": sorted({
                item["ticker"] for item in day_extractions
                if item["kind"] == "forecast_skipped" and item["ticker"]}),
            "skip_reasons": dict(Counter(
                item["reason"] for item in day_extractions
                if item["kind"] == "forecast_skipped")),
            "forecast_refusals": sum(1 for item in day_extractions
                                     if item["kind"] == "forecast_refused"),
            "entry_rejections": sum(1 for item in day_extractions
                                    if item["kind"] == "probability_entry_rejected"),
            "scored": len(day_scored),
            "unscorable": len(day_decisions) - len(day_scored),
            "old_labels_scored": sum(
                1 for row in day_decisions
                if row["old"]["label_present"] and not row["old"]["label_unlabelable"]),
            "quote_entries": sum(1 for row in day_scored
                                 if row["entry"].get("source") == QUOTE_ENTRY),
            "bar_open_entries": sum(1 for row in day_scored
                                    if row["entry"].get("source") == BAR_ENTRY),
            "mean_old_realized_r": _mean(
                [row["old"]["label_realized_r"] for row in day_decisions
                 if row["old"]["label_realized_r"] is not None]),
            "mean_shadow_realized_r": _mean(
                [row["label"]["realized_r"] for row in day_scored]),
        })
    failures: Counter = Counter()
    pair_counts: Counter = Counter()
    overlap: Counter = Counter()
    for row in decisions:
        names = [gate["gate"] for gate in row["policy"]["failed_gates"]]
        failures.update(names)
        overlap[len(names)] += 1
        for pair in itertools.combinations(sorted(set(names)), 2):
            pair_counts[pair] += 1
    old_present = [row for row in decisions if row["old"]["label_present"]]
    old_scored = [row for row in old_present if not row["old"]["label_unlabelable"]]
    matched = [row for row in decisions
               if row["label"].get("status") == "scored"
               and row["old"]["label_present"] and not row["old"]["label_unlabelable"]]
    matched_ev = [row for row in matched
                  if row["old"]["ev_calibrated_r"] is not None
                  and (row["shadow_ev"] or {}).get("ev_calibrated_r") is not None]
    old_r = [row["old"]["label_realized_r"] for row in matched
             if row["old"]["label_realized_r"] is not None]
    shadow_r = [row["label"]["realized_r"] for row in matched
                if row["old"]["label_realized_r"] is not None]
    old_ev = [row["old"]["ev_calibrated_r"] for row in matched_ev]
    shadow_ev_values = [row["shadow_ev"]["ev_calibrated_r"] for row in matched_ev]
    report_days = {
        "session_dates": days,
        "rows": day_rows,
    }
    coverage = {
        "decisions": len(decisions),
        "scored": len(scored),
        "unscorable": len(unscorable),
        "unscorable_reasons": dict(Counter(
            row["label"].get("reason") or "label_unavailable"
            for row in unscorable)),
        "entry_unscorable_reasons": dict(Counter(
            row["entry"].get("reason") or "entry_unavailable"
            for row in decisions if row["entry"].get("status") != "ok")),
        "old_label_present": len(old_present),
        "old_label_scored": len(old_scored),
        "old_label_unlabelable": dict(Counter(
            row["old"]["label_reason"] or "missing"
            for row in old_present if row["old"]["label_unlabelable"])),
        "old_scored_but_shadow_unscorable": sum(
            1 for row in decisions
            if row["old"]["label_present"] and not row["old"]["label_unlabelable"]
            and row["label"].get("status") != "scored"),
        "shadow_scored_but_old_unscorable_or_missing": sum(
            1 for row in decisions
            if row["label"].get("status") == "scored"
            and (not row["old"]["label_present"]
                 or row["old"]["label_unlabelable"])),
    }
    costs = {
        "snapshot": next((row["geometry"].get("cost_snapshot") for row in decisions
                          if row["geometry"].get("cost_snapshot")), None),
        "per_outcome_bp": _cost_table(scored),
        "mean_cost_bp": _mean([row["label"]["cost_bp"] for row in scored]),
    }
    return {
        "shadow_version": SHADOW_VERSION,
        "generated_at": to_utc_iso(now),
        "disclaimer": DISCLAIMER,
        "store": {"path": store_path, "access": "read-only (sqlite mode=ro)",
                  "trade_records": trade_records},
        "range": {"start": start, "end": end},
        "params": params.as_dict(),
        "conventions": dict(CONVENTIONS),
        "summary": {
            "initial_forecast_records": collected["initial_count"],
            "policy_records": collected["policy_count"],
            "decisions": len(decisions),
            "pending_without_policy_record": collected["pending"],
            "orphan_policy_records": collected["orphan_policies"],
            "buy_actions": sum(1 for row in decisions
                               if (row["policy"].get("action") or "") == "buy"),
            "no_action": sum(1 for row in decisions
                             if (row["policy"].get("action") or "") == "no-action"),
            "scored": len(scored),
            "unscorable": len(unscorable),
            "quote_entries": sum(1 for row in scored
                                 if row["entry"].get("source") == QUOTE_ENTRY),
            "bar_open_entries": sum(1 for row in scored
                                    if row["entry"].get("source") == BAR_ENTRY),
            "old_labels_scored": len(old_scored),
            "matched_old_and_shadow": len(matched),
        },
        "days": report_days,
        "gates": {
            "failures": dict(failures.most_common()),
            "overlap_distribution": {str(count): overlap[count]
                                     for count in sorted(overlap)},
            "top_pairs": [{"gates": list(pair), "decisions": count}
                          for pair, count in pair_counts.most_common(10)],
        },
        "coverage": coverage,
        "costs": costs,
        "comparison": {
            "matched_for_ev": len(matched_ev),
            "old_ev_calibrated": _stats(old_ev),
            "shadow_ev_calibrated": _stats(shadow_ev_values),
            "delta_ev_calibrated": _stats(
                [shadow - old for old, shadow in zip(old_ev, shadow_ev_values)]),
            "matched_for_r": len(old_r),
            "old_realized_r": _stats(old_r),
            "shadow_realized_r": _stats(shadow_r),
            "delta_realized_r": _stats(
                [shadow - old for old, shadow in zip(old_r, shadow_r)]),
            "outcome_changes": sum(
                1 for row in matched
                if row["old"]["label_outcome"] != row["label"]["outcome"]),
        },
        "decisions": decisions,
        "limitations": _limitations(decisions, trade_records),
    }


def _cost_table(scored: list[dict[str, Any]]) -> dict[str, Any]:
    table: dict[str, Any] = {}
    for outcome in OUTCOMES:
        rows = [row for row in scored if row["label"]["outcome"] == outcome]
        table[outcome] = {"n": len(rows),
                          "mean_cost_bp": _mean([row["label"]["cost_bp"] for row in rows])}
    return table


def _select_worked(decisions: list[dict[str, Any]],
                   ticker: str | None) -> dict[str, Any] | None:
    pool = [row for row in decisions if row["label"].get("status") == "scored"]
    if ticker:
        pool = [row for row in pool if row["ticker"].upper() == ticker.upper()]
    if not pool:
        return None
    # Best evidence first: quote entry, then a legacy label to compare, then the
    # latest decision; the last element after sorting is the pick.
    pool.sort(key=lambda row: (
        row["entry"].get("source") != QUOTE_ENTRY,
        not row["old"]["label_present"],
        row["timeline"]["decision_ready_at"] or ""))
    return pool[-1]


def _limitations(decisions: list[dict[str, Any]], trades: int) -> list[str]:
    preceded = sum(
        1 for row in decisions
        if "policy_record_recorded_at_precedes_forecast_completion"
        in row["timeline"]["notes"])
    no_dispatch = sum(
        1 for row in decisions
        if "forecast_dispatch_start_not_recorded" in row["timeline"]["notes"])
    notes = [
        "No record captures the forecast dispatch start"
        f" ({no_dispatch}/{len(decisions)} decisions) or the exact order-send "
        "instant; decision_ready_at is the forecast persist time, a lower bound.",
        "The superseding policy forecast carries the bar-close sweep time in "
        f"recorded_at; it precedes the forecast as_of on {preceded}/{len(decisions)} "
        "decisions and is not used as the decision timestamp.",
        "Stored quotes are last-price snapshots (quote_type unknown in this store), "
        "not executable bid/ask; quote entries are proxies.",
        f"The store holds {trades} trade records in this window, so every return "
        "here is hypothetical and none is a fill.",
        "A quote entry excludes the bar containing the quote because its "
        "pre-entry extremes are unknown; the horizon is the next horizon_bars "
        "full bars (60-75 minutes), not an exact 60.",
        "A bar-open fallback entry can be up to one bar later than readiness.",
        "The timeout expectation is a pre-decision conditional mean over "
        "historical neither-windows; the case's own return is never used.",
        "Pooled-fallback windows overlap in calendar time across tickers, so "
        "their sample count overstates independence.",
    ]
    return notes


def _stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "median": None}
    return {"n": len(values), "mean": sum(values) / len(values),
            "median": statistics.median(values)}


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


# -- markdown -------------------------------------------------------------------


def render_markdown(report: Mapping[str, Any], *, max_rows: int = 400) -> str:
    days = report["days"]["rows"]
    summary = report["summary"]
    lines = [
        f"# Shadow measurement report ({report['shadow_version']})",
        "",
        f"Generated: {report['generated_at']}  ",
        f"Store: `{report['store']['path']}` ({report['store']['access']})  ",
        f"Range: {report['range']['start']} → {report['range']['end']}  ",
        f"Params: {json.dumps(report['params'], sort_keys=True)}",
        "",
        f"> {report['disclaimer']}",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
    ]
    for key in ("initial_forecast_records", "policy_records", "decisions",
                "pending_without_policy_record", "orphan_policy_records",
                "buy_actions", "no_action", "scored", "unscorable",
                "quote_entries", "bar_open_entries", "old_labels_scored",
                "matched_old_and_shadow"):
        lines.append(f"| {key} | {summary[key]} |")
    lines += ["",
              f"{summary['initial_forecast_records']} initial forecast records and "
              f"{summary['policy_records']} policy records collapse to "
              f"{summary['decisions']} decisions (one per lineage).",
              "",
              "## Decisions by session", "",
              "| Day | Decisions | Skips | Refusals | Buy | No-action | Scored | "
              "Unscorable | Old labels | Quote entry | Bar-open entry | "
              "Mean old R | Mean shadow R |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in days:
        lines.append(
            f"| {row['session_date']} | {row['decisions']} | {row['forecast_skips']} | "
            f"{row['forecast_refusals']} | {row['buy_actions']} | {row['no_action']} | "
            f"{row['scored']} | {row['unscorable']} | {row['old_labels_scored']} | "
            f"{row['quote_entries']} | {row['bar_open_entries']} | "
            f"{_fmt(row['mean_old_realized_r'])} | {_fmt(row['mean_shadow_realized_r'])} |")
        picked = row["selected_tickers"]
        shown = ", ".join(picked[:30]) + (f" (+{len(picked) - 30} more)"
                                          if len(picked) > 30 else "")
        lines.append(f"| ↳ selected | {shown or '-'} | | | | | | | | | | | |")
        skipped = row["skipped_tickers"]
        shown = ", ".join(skipped[:30]) + (f" (+{len(skipped) - 30} more)"
                                           if len(skipped) > 30 else "")
        lines.append(f"| ↳ skipped | {shown or '-'} | | | | | | | | | | | |")
    gate_lines = ["", "## Why the bot did not act", "",
                  "Failed gates across decisions (one decision can fail several):",
                  "", "| Gate | Failures |", "| --- | --- |"]
    for gate, count in report["gates"]["failures"].items():
        gate_lines.append(f"| {gate} | {count} |")
    gate_lines += ["", "Overlapping failures per decision:", "",
                   "| Failed gates | Decisions |", "| --- | --- |"]
    for count, decisions in report["gates"]["overlap_distribution"].items():
        gate_lines.append(f"| {count} | {decisions} |")
    if report["gates"]["top_pairs"]:
        gate_lines += ["", "| Gate pair | Decisions |", "| --- | --- |"]
        for pair in report["gates"]["top_pairs"]:
            gate_lines.append(f"| {' + '.join(pair['gates'])} | {pair['decisions']} |")
    gate_lines += ["", "Pre-forecast skips:", "", "| Day | Reason | Count |", "| --- | --- | --- |"]
    for row in days:
        for reason, count in (row["skip_reasons"] or {}).items():
            gate_lines.append(f"| {row['session_date']} | {reason} | {count} |")
    coverage = report["coverage"]
    cov_lines = ["", "## Coverage and stricter timing", "",
                 f"Scored {coverage['scored']} / {coverage['decisions']} decisions; "
                 f"{coverage['old_label_scored']} legacy labels were scored.",
                 "", "| Unscorable reason | Decisions |", "| --- | --- |"]
    for reason, count in sorted(coverage["unscorable_reasons"].items()):
        cov_lines.append(f"| {reason} | {count} |")
    cov_lines += ["",
                  f"- Legacy scored but shadow unscorable: "
                  f"{coverage['old_scored_but_shadow_unscorable']}",
                  f"- Shadow scored but legacy missing/unlabelable: "
                  f"{coverage['shadow_scored_but_old_unscorable_or_missing']}",
                  "", "## Old vs corrected payoff (matched cases)", "",
                  "| Metric | Old | Corrected | Delta |",
                  "| --- | --- | --- | --- |"]
    comparison = report["comparison"]
    cov_lines.append(
        f"| Calibrated EV (R), n={comparison['matched_for_ev']} | "
        f"{_fmt(comparison['old_ev_calibrated']['mean'])} | "
        f"{_fmt(comparison['shadow_ev_calibrated']['mean'])} | "
        f"{_fmt(comparison['delta_ev_calibrated']['mean'])} |")
    cov_lines.append(
        f"| Realized R, n={comparison['matched_for_r']} | "
        f"{_fmt(comparison['old_realized_r']['mean'])} | "
        f"{_fmt(comparison['shadow_realized_r']['mean'])} | "
        f"{_fmt(comparison['delta_realized_r']['mean'])} |")
    cov_lines += ["",
                  f"Outcome changes between legacy and corrected labels: "
                  f"{comparison['outcome_changes']}",
                  "", "## Costs", "",
                  "Configured all-in costs are charged once on entry plus the "
                  "outcome-specific exit; no spread is added again.", ""]
    snapshot = report["costs"].get("snapshot") or {}
    if snapshot:
        cov_lines.append(
            f"Config snapshot `{snapshot.get('source', 'unknown')}`: entry "
            f"{snapshot['entry_bp']}bp, target exit {snapshot['target_exit_bp']}bp, "
            f"stop exit {snapshot['stop_exit_bp']}bp, time exit "
            f"{snapshot['time_exit_bp']}bp.")
        cov_lines.append("")
    cov_lines += ["| Outcome | Decisions | Mean cost (bp) |", "| --- | --- | --- |"]
    for outcome, row in report["costs"]["per_outcome_bp"].items():
        cov_lines.append(f"| {outcome} | {row['n']} | {_fmt(row['mean_cost_bp'])} |")
    worked = report.get("worked")
    worked_lines: list[str] = []
    if worked:
        worked_lines = _worked_markdown(worked)
    detail = ["", "## Decision detail", "",
              "| Ticker | Ready (UTC) | Entry source | Entry | Delay s | Outcome | "
              "Exit | R (legacy) | R (shadow) | EV old | EV shadow | Failed gates |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in report["decisions"][:max_rows]:
        label = row["label"]
        entry = row["entry"]
        worked_row = (
            f"| {row['ticker']} | {row['timeline']['decision_ready_at'] or '-'} | "
            f"{entry.get('source') or entry.get('reason') or '-'} | "
            f"{_fmt(entry.get('price'))} | {_fmt(entry.get('delay_seconds'))} | "
            f"{label.get('outcome') or label.get('reason') or '-'} | "
            f"{_fmt(label.get('exit_price'))} | "
            f"{_fmt(row['old'].get('label_realized_r'))} | "
            f"{_fmt(label.get('realized_r'))} | "
            f"{_fmt(row['old'].get('ev_calibrated_r'))} | "
            f"{_fmt((row.get('shadow_ev') or {}).get('ev_calibrated_r'))} | "
            f"{', '.join(g['gate'] for g in row['policy']['failed_gates']) or '-'} |")
        detail.append(worked_row)
    if len(report["decisions"]) > max_rows:
        detail.append(f"\n{len(report['decisions']) - max_rows} more decisions omitted.")
    limitations = ["", "## Limitations", ""]
    limitations += [f"- {note}" for note in report["limitations"]]
    return "\n".join(lines + gate_lines + cov_lines + worked_lines + detail + limitations)


def _worked_markdown(row: Mapping[str, Any]) -> list[str]:
    entry = row["entry"]
    label = row["label"]
    timeline = row["timeline"]
    old = row["old"]
    shadow = row.get("shadow_ev") or {}
    timeout = shadow.get("timeout") or {}
    lines = ["", "## Worked decision", "",
             f"**{row['ticker']} {row['session_date']}** — policy record "
             f"`{row['policy_record_id']}`", "",
             "| Step | Timestamp (UTC) | Price / value |", "| --- | --- | --- |",
             f"| Ranking bar end | {timeline['ranking_bar_end'] or '-'} | - |",
             f"| Bar-close sweep start | {timeline['sweep_started_at']} | - |",
             f"| Forecast completed (decision ready, lower bound) | "
             f"{timeline['decision_ready_at']} | - |",
             f"| Legacy label entry bar | "
             f"{(old.get('legacy_entry') or {}).get('bar_end') or '-'} | "
             f"{_fmt((old.get('legacy_entry') or {}).get('price'))} |",
             f"| Post-decision entry ({entry.get('source')}) | {entry.get('observed_at')} | "
             f"{_fmt(entry.get('price'))} |",
             f"| Entry delay after readiness | - | {_fmt(entry.get('delay_seconds'))} s |",
             f"| Horizon path start | {entry.get('path_start')} | - |",
             f"| Exit ({label.get('outcome')}) | {label.get('exit_at')} | "
             f"{_fmt(label.get('exit_price'))} |",
             f"| Realized R (shadow) | - | {_fmt(label.get('realized_r'))} |",
             f"| Realized R (legacy) | {timeline.get('legacy_label_at') or '-'} | "
             f"{_fmt(old.get('label_realized_r'))} |",
             ]
    if entry.get("pre_entry_barrier"):
        barrier = entry["pre_entry_barrier"]
        lines.append(f"| Pre-entry barrier check | bar ending {barrier['bar_end']} | "
                     f"low {barrier['low']} vs stop {barrier['stop_level']:.4f} → "
                     f"excluded={barrier['excluded_from_outcome']} |")
    gates = row["policy"]["failed_gates"]
    lines += ["", "Policy gates failed: "
              + ("; ".join(f"{gate['gate']} ({gate['reason']})" for gate in gates)
                 if gates else "none")]
    lines += ["",
              f"Legacy EV (stored): {_fmt(old.get('ev_calibrated_r'))} R; legacy label "
              f"entry basis: {old.get('legacy_entry_basis')}.",
              f"Shadow EV (corrected): {_fmt(shadow.get('ev_calibrated_r'))} R; "
              f"timeout mean {_fmt(timeout.get('mean_gross_bp'))} bp from "
              f"{timeout.get('samples')} pre-decision windows "
              f"({timeout.get('source')}).",
              f"Shadow payoffs (bp): {json.dumps(shadow.get('payoffs_bp'), sort_keys=True)}",
              "", "Path bars:", ""]
    for bar in label.get("path") or []:
        lines.append(f"- {bar['start']} → {bar['end']}: O {bar['open']} H {bar['high']} "
                     f"L {bar['low']} C {bar['close']}")
    return lines


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)
