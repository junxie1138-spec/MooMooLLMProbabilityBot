"""Session-safe long-bracket labels, base rates, and horizon measurement.

Windows are built only from completed regular-session bars that are contiguous,
share one adjustment epoch, and end before the session close (half-days use the
calendar, never a fixed clock). OHLC cannot reveal intrabar order, so a same-bar
target/stop touch is conservatively stop-first and flagged `ambiguous`; a bar
opening through a level fills at the open (`gap_through`).

Laplace smoothing: p_k = (count_k + 1) / (n_windows + 3) (PRD Appendix A).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..bars import Bar, common_adjustment_epoch, regime_of
from ..calendar import MarketCalendar
from ..clock import now_utc, parse_utc, to_et, to_utc_iso
from ..store.schemas import BaseRateSnapshot, ForecastLabel
from .geometry import Geometry, GeometryError, all_in_costs, build_geometry

OUTCOMES = ("target_first", "stop_first", "neither")
WINDOW_REASONS = ("insufficient_bars", "cross_session", "non_contiguous", "cross_close",
                  "cross_epoch", "mixed_epochs", "incomplete_bar", "closed_session",
                  "excluded_regime")


def _session_date(bar: Bar) -> date:
    return to_et(bar.end).date()


def _contiguous(previous: Bar, current: Bar) -> bool:
    return (current.start == previous.end
            and current.period_minutes == previous.period_minutes)


def long_bracket_outcome(path: Iterable[Bar], entry: float, sl_bp: float,
                         tp_bp: float) -> dict[str, Any]:
    """Label a long bracket, using bar-open prices for gap-through outcomes."""
    bars = list(path)
    if entry <= 0 or sl_bp <= 0 or tp_bp <= 0:
        raise ValueError("entry and bracket distances must be positive")
    stop = entry * (1 - sl_bp / 10_000)
    target = entry * (1 + tp_bp / 10_000)
    for index, bar in enumerate(bars):
        gap_stop = bar.open <= stop
        gap_target = bar.open >= target
        hit_stop = gap_stop or bar.low <= stop
        hit_target = gap_target or bar.high >= target
        if hit_stop and hit_target:
            if gap_target:
                # The open already cleared the target, so it was hit first.
                return {"outcome": "target_first", "bars": index + 1,
                        "ambiguous": False, "gap_through": True,
                        "fill_price": bar.open}
            if gap_stop:
                return {"outcome": "stop_first", "bars": index + 1,
                        "ambiguous": True, "gap_through": True,
                        "fill_price": bar.open}
            return {"outcome": "stop_first", "bars": index + 1,
                    "ambiguous": True, "gap_through": False,
                    "fill_price": stop}
        if hit_stop:
            return {"outcome": "stop_first", "bars": index + 1,
                    "ambiguous": False, "gap_through": gap_stop,
                    "fill_price": bar.open if gap_stop else stop}
        if hit_target:
            return {"outcome": "target_first", "bars": index + 1,
                    "ambiguous": False, "gap_through": gap_target,
                    "fill_price": bar.open if gap_target else target}
    return {"outcome": "neither", "bars": len(bars),
            "ambiguous": False, "gap_through": False, "fill_price": None}


def _window_reason(bars: list[Bar], index: int, horizon_bars: int, *,
                   calendar: MarketCalendar, period_minutes: int, epoch: int | None,
                   exclude_regimes: Iterable[str], config: Any) -> str | None:
    entry = bars[index]
    if not entry.completed:
        return "incomplete_bar"
    day = _session_date(entry)
    close_dt = calendar.session(day).close_dt()
    if close_dt is None:
        return "closed_session"
    # Checked against the schedule, not the data: a truncated sample must not
    # turn a genuinely too-late window into a mere "insufficient bars".
    expected_end = entry.end + timedelta(minutes=horizon_bars * period_minutes)
    if expected_end > close_dt:
        return "cross_close"
    window = bars[index:index + horizon_bars + 1]
    if len(window) < horizon_bars + 1:
        return "insufficient_bars"
    if any(not bar.completed for bar in window):
        return "incomplete_bar"
    if any(_session_date(bar) != day for bar in window):
        return "cross_session"
    if epoch is None:
        return "mixed_epochs"
    if any(bar.adjustment_epoch != epoch for bar in window):
        return "cross_epoch"
    if any(not _contiguous(a, b) for a, b in zip(window, window[1:])):
        return "non_contiguous"
    # An explicit close exclusion uses the actual session close: the final hour
    # is the closing bucket even when the configured 15:00-16:00 bucket
    # mislabels a 13:00 half-day. Other regimes keep the configured buckets.
    excluded_regimes = set(exclude_regimes)
    if excluded_regimes and (
            ("close" in excluded_regimes
             and entry.start >= close_dt - timedelta(minutes=60))
            or regime_of(entry.start, config) in excluded_regimes):
        return "excluded_regime"
    return None


def select_windows(bars: Iterable[Bar], *, horizon_bars: int, config: Any,
                   calendar: MarketCalendar | None = None,
                   period_minutes: int | None = None,
                   exclude_regimes: Iterable[str] | None = None,
                   epoch: int | None = None,
                   ) -> tuple[list[list[Bar]], Counter, int, int | None]:
    """Greedy non-overlapping validated windows.

    Returns (selected windows, excluded-reason counts over every candidate
    start, structurally valid-window count before thinning, shared adjustment
    epoch). Every start is evaluated: a valid start whose window would overlap
    already-selected path bars counts as `overlap`; the next selected start is
    the previous window's last path bar, so entries chain close-to-close without
    reusing a path bar. `exclude_regimes` defaults to
    `probability.labels.exclude_regimes`; empty means no regime is excluded.
    """
    if int(horizon_bars) < 1:
        raise ValueError("horizon_bars must be >= 1")
    calendar = calendar or MarketCalendar()
    if exclude_regimes is None:
        exclude_regimes = config.get("probability.labels.exclude_regimes", []) or []
    period = period_minutes if period_minutes is not None else int(
        config.get("probability.bar_minutes", 15))
    ordered = sorted((bar for bar in bars if bar.completed), key=lambda bar: bar.end)
    shared_epoch = epoch if epoch is not None else common_adjustment_epoch(ordered)
    selected: list[list[Bar]] = []
    excluded: Counter = Counter()
    valid = 0
    next_free = 0
    index = 0
    while index < len(ordered):
        reason = _window_reason(
            ordered, index, horizon_bars, calendar=calendar,
            period_minutes=period, epoch=shared_epoch,
            exclude_regimes=exclude_regimes, config=config)
        if reason is not None:
            excluded[reason] += 1
            index += 1
            continue
        valid += 1
        if index < next_free:
            excluded["overlap"] += 1
            index += 1
            continue
        selected.append(ordered[index:index + horizon_bars + 1])
        next_free = index + horizon_bars
        index += 1
    return selected, excluded, valid, shared_epoch


def window_measurements(window: list[Bar], *, sl_bp: float, tp_bp: float,
                        cost_snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Outcome + horizon measurements for one window (entry = window[0].close)."""
    entry = window[0].close
    path = window[1:]
    outcome = long_bracket_outcome(path, entry, sl_bp, tp_bp)
    final = window[-1].close
    fill = final if outcome["outcome"] == "neither" else outcome["fill_price"]
    costs = all_in_costs(dict(cost_snapshot))
    bucket = {"target_first": "target", "stop_first": "stop"}.get(
        outcome["outcome"], "time")
    gross_bp = (fill / entry - 1.0) * 10_000.0
    direction = "up" if final > entry else "down" if final < entry else "flat"
    return {
        "outcome": outcome["outcome"],
        "direction": direction,
        "bars": outcome["bars"],
        "ambiguous": outcome["ambiguous"],
        "gap_through": outcome["gap_through"],
        "fill_price": outcome["fill_price"],
        "return_pct": final / entry - 1.0,
        "mfe": max(bar.high for bar in path) / entry - 1.0,
        "mae": min(bar.low for bar in path) / entry - 1.0,
        "realized_r": (gross_bp - costs[bucket]) / sl_bp,
        "session_date": _session_date(window[0]).isoformat(),
        "adjustment_epoch": window[0].adjustment_epoch,
    }


def source_history_hash(ticker: str, bars: Iterable[Bar], epoch: int | None) -> str:
    """Deterministic identity of the exact history a base rate was built from."""
    rows = [[to_utc_iso(bar.end), bar.open, bar.high, bar.low, bar.close, bar.volume,
             bar.adjustment_epoch]
            for bar in sorted(bars, key=lambda bar: bar.end)]
    canonical = json.dumps([ticker, epoch, rows], separators=(",", ":"))
    return "hist-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def base_rate_snapshot(ticker: str, bars: Iterable[Bar], geometry: Geometry,
                       config: Any, *, calendar: MarketCalendar | None = None,
                       as_of: datetime | None = None) -> dict[str, Any]:
    """One §8.1 snapshot payload, validated by the frozen BaseRateSnapshot."""
    completed = [bar for bar in bars
                 if bar.completed and (as_of is None or bar.end <= as_of)]
    selected, excluded, valid, epoch = select_windows(
        completed, horizon_bars=geometry.horizon_bars, config=config,
        calendar=calendar)
    labels = [window_measurements(
        window, sl_bp=geometry.sl_bp, tp_bp=geometry.tp_bp,
        cost_snapshot=geometry.cost_snapshot) for window in selected]
    counts = Counter(label["outcome"] for label in labels)
    n = len(labels)
    probabilities = {name: (counts[name] + 1) / (n + len(OUTCOMES)) for name in OUTCOMES}
    days = len({label["session_date"] for label in labels})
    min_windows = int(config.get("probability.calibration.min_independent_windows", 60))
    min_days = int(config.get("probability.calibration.min_effective_days", 20))
    gate_reasons: list[str] = []
    if n < min_windows:
        gate_reasons.append(f"independent_windows {n} < {min_windows}")
    if days < min_days:
        gate_reasons.append(f"effective_days {days} < {min_days}")
    payload = {
        "ticker": ticker,
        "as_of": to_utc_iso(as_of or now_utc()),
        "geometry_hash": geometry.geometry_hash,
        "horizon_bars": geometry.horizon_bars,
        "sl_bp": geometry.sl_bp,
        "tp_bp": geometry.tp_bp,
        "adjustment_epoch": epoch if epoch is not None else 0,
        "source_history_hash": source_history_hash(ticker, completed, epoch),
        "valid_windows": valid,
        "independent_windows": n,
        "distinct_days": days,
        "raw_counts": {name: counts[name] for name in OUTCOMES},
        "probabilities": probabilities,
        "excluded": dict(sorted(excluded.items())),
        "entry_blocked": bool(gate_reasons),
        "gate_reasons": gate_reasons,
    }
    return BaseRateSnapshot(**payload).to_payload()


def _unlabelable(forecast_id: str, session_date: str, epoch: int,
                 reason: str) -> dict[str, Any]:
    return ForecastLabel(forecast_id=forecast_id, session_date=session_date,
                         adjustment_epoch=epoch, unlabelable=True,
                         reason=reason).to_payload()


def label_forecast(forecast_id: str, forecast: Mapping[str, Any], bars: Iterable[Bar],
                   *, config: Any, calendar: MarketCalendar | None = None) -> dict[str, Any]:
    """Label one stored forecast from the first post-forecast same-session window.

    Returns a validated ForecastLabel payload; structurally impossible paths
    (cross-close, halt/missing bar, split epoch, insufficient data) become an
    unlabelable label with a stable reason, never a silent None.
    """
    calendar = calendar or MarketCalendar()
    as_of = parse_utc(str(forecast["as_of"]))
    horizon = int(forecast["horizon_bars"])
    epoch = int(forecast.get("adjustment_epoch", 0))
    session_date = str(forecast.get("session_date") or to_et(as_of).date().isoformat())
    completed = sorted((bar for bar in bars if bar.completed), key=lambda bar: bar.end)
    prior = [bar for bar in completed if bar.end <= as_of]
    path = [bar for bar in completed if bar.end > as_of]
    if not prior:
        return _unlabelable(forecast_id, session_date, epoch, "no_prior_bar")
    candidates = prior[-1:] + path
    reason = _window_reason(
        candidates, 0, horizon, calendar=calendar,
        period_minutes=int(config.get("probability.bar_minutes", 15)),
        epoch=epoch, exclude_regimes=(), config=config)
    if reason is not None:
        return _unlabelable(forecast_id, session_date, epoch, reason)
    window = candidates[:horizon + 1]
    cost_snapshot = forecast.get("cost_snapshot") or {}
    if not cost_snapshot:
        from .geometry import cost_snapshot_from_config
        cost_snapshot = cost_snapshot_from_config(config)
    measurements = window_measurements(
        window, sl_bp=float(forecast["sl_bp"]), tp_bp=float(forecast["tp_bp"]),
        cost_snapshot=cost_snapshot)
    payload = {
        "forecast_id": forecast_id,
        "session_date": measurements["session_date"],
        "adjustment_epoch": measurements["adjustment_epoch"],
        "outcome": measurements["outcome"],
        "direction": measurements["direction"],
        "return_pct": measurements["return_pct"],
        "mfe": measurements["mfe"],
        "mae": measurements["mae"],
        "realized_r": measurements["realized_r"],
        "ambiguous": measurements["ambiguous"],
        "gap_through": measurements["gap_through"],
        "effective_fill_price": measurements["fill_price"],
        "unlabelable": False,
        "reason": None,
    }
    return ForecastLabel(**payload).to_payload()


# -- horizon availability measurement (plan S3 task 6) -------------------------


def measure_horizons(bars_by_ticker: Mapping[str, Iterable[Bar]], config: Any, *,
                     horizons: Iterable[int] = (2, 4),
                     calendar: MarketCalendar | None = None,
                     now: datetime | None = None) -> dict[str, Any]:
    """2-bar vs 4-bar availability + cost clearance over stored history."""
    calendar = calendar or MarketCalendar()
    period = int(config.get("probability.bar_minutes", 15))
    rows = []
    for horizon in horizons:
        per_ticker: dict[str, dict[str, Any]] = {}
        total_windows = 0
        total_days: set[str] = set()
        accepted = 0
        for ticker, bars in sorted(bars_by_ticker.items()):
            completed = [bar for bar in bars if bar.completed]
            try:
                geometry = build_geometry(completed, config, horizon_bars=horizon)
            except GeometryError as exc:
                per_ticker[ticker] = {"status": "cost_floor_rejected", "reason": str(exc)}
                continue
            if geometry is None:
                per_ticker[ticker] = {"status": "no_atr"}
                continue
            accepted += 1
            selected, excluded, valid, _ = select_windows(
                completed, horizon_bars=horizon, config=config, calendar=calendar)
            days = {_session_date(window[0]).isoformat() for window in selected}
            total_windows += len(selected)
            total_days |= days
            per_ticker[ticker] = {
                "status": "measured", "sl_bp": geometry.sl_bp,
                "tp_bp": geometry.tp_bp, "valid_windows": valid,
                "independent_windows": len(selected), "distinct_days": len(days),
                "excluded": dict(sorted(excluded.items())),
            }
        rows.append({
            "horizon_bars": horizon, "horizon_minutes": horizon * period,
            "tickers_measured": len(per_ticker), "tickers_accepted": accepted,
            "independent_windows": total_windows, "distinct_days": len(total_days),
            "tickers": per_ticker,
        })
    return {"generated_at": to_utc_iso(now or now_utc()),
            "history_bars_cap": int(config.get("probability.history_bars", 370)),
            "min_independent_windows": int(
                config.get("probability.calibration.min_independent_windows", 60)),
            "min_effective_days": int(
                config.get("probability.calibration.min_effective_days", 20)),
            "horizons": rows}


def horizon_recommendation(measurement: Mapping[str, Any]) -> str:
    rows = measurement.get("horizons", [])
    if not rows or all(row["independent_windows"] == 0 for row in rows):
        statuses = [info["status"] for row in rows
                    for info in row.get("tickers", {}).values()]
        if statuses and all(status == "cost_floor_rejected" for status in statuses):
            return ("every measured ticker is rejected by the §6.2 cost floor: no "
                    "window can be labelled until the stop clears max all-in cost / "
                    "stop distance above max_cost_r. Widen the stop or lower costs; "
                    "this is a cost-floor blocker, not a cold start.")
        return ("insufficient stored history: no valid windows yet. Keep the configured "
                "horizon; base-rate gates block entries until enough sessions accumulate "
                "(expected cold-start behaviour, not a bug).")
    min_windows = measurement.get("min_independent_windows", 60)
    min_days = measurement.get("min_effective_days", 20)
    ready = [row for row in rows
             if row["independent_windows"] >= min_windows and row["distinct_days"] >= min_days]
    pool = ready or rows
    best = sorted(pool, key=lambda row: (row["independent_windows"],
                                         row["horizon_bars"]), reverse=True)[0]
    clearing = sum(
        1 for info in best.get("tickers", {}).values()
        if info.get("status") == "measured"
        and info.get("independent_windows", 0) >= min_windows
        and info.get("distinct_days", 0) >= min_days)
    if clearing == 0:
        return (f"horizon {best['horizon_bars']} bars ({best['horizon_minutes']}m) has the "
                f"most independent windows ({best['independent_windows']}) over "
                f"{best['distinct_days']} days but does not clear the per-ticker "
                f"base-rate gates (aggregate totals only; no ticker reaches min "
                f"{min_windows} windows / {min_days} days).")
    gate = "clears" if best in ready else "does not yet clear"
    return (f"horizon {best['horizon_bars']} bars ({best['horizon_minutes']}m) has the most "
            f"independent windows ({best['independent_windows']}) over "
            f"{best['distinct_days']} days and {gate} the base-rate gates "
            f"(min {min_windows} windows / {min_days} days).")


def write_horizon_report(measurement: Mapping[str, Any], path: str | Path) -> None:
    """Write the S3 horizon recommendation document."""
    lines = [
        "# S19 horizon measurement — 2-bar vs 4-bar (PRD §6.1, plan S3)",
        "",
        f"Generated: {measurement['generated_at']}",
        "",
        f"History cap: {measurement['history_bars_cap']} bars. Base-rate gates: "
        f"min {measurement['min_independent_windows']} independent windows / "
        f"{measurement['min_effective_days']} distinct days.",
        "",
        "| Horizon | Tickers | Accepted (cost floor) | Independent windows | Days |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in measurement["horizons"]:
        lines.append(f"| {row['horizon_bars']} bars ({row['horizon_minutes']}m) | "
                     f"{row['tickers_measured']} | {row['tickers_accepted']} | "
                     f"{row['independent_windows']} | {row['distinct_days']} |")
    lines += ["", f"**Recommendation:** {horizon_recommendation(measurement)}", ""]
    for row in measurement["horizons"]:
        lines += [f"## {row['horizon_bars']}-bar detail", "",
                  "| Ticker | Status | Valid windows | Independent | Days | Stop / target (bp) | Excluded |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for ticker, info in row["tickers"].items():
            if info["status"] != "measured":
                lines.append(f"| {ticker} | {info['status']} | - | - | - | - | "
                             f"{info.get('reason', '')} |")
                continue
            excluded = ", ".join(f"{k}:{v}" for k, v in info["excluded"].items()) or "-"
            lines.append(f"| {ticker} | measured | {info['valid_windows']} | "
                         f"{info['independent_windows']} | {info['distinct_days']} | "
                         f"{info['sl_bp']:.1f} / {info['tp_bp']:.1f} | {excluded} |")
        lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")
