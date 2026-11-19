"""Scoped Brier calibration, day-clustered bootstrap, drift, and the objective
policy (PRD §9, plan S5).

Rows are already labelled forecasts. Each row carries the forecast's ticker,
start timestamp, horizon, outcome, raw/base probability vectors, session date,
adjustment epoch, and — for real pools — the fit-scope keys. Independence is
per ticker: a row starting before the prior kept horizon ends is dropped.
Cross-sectional rows from the same day are never independent evidence for
confidence intervals, so the bootstrap resamples days, not rows.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..clock import UTC, now_utc, to_utc_iso
from ..store.schemas import CalibrationFit
from .policy import OUTCOMES, blend_probabilities
from .hashes import fit_scope_hash

FIT_SCOPE_KEYS = ("question", "forecaster_version", "horizon_bars",
                  "geometry_hash", "screen_hash")


def independent_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    next_free: dict[str, float] = {}
    for row in sorted(rows, key=lambda item: float(item["timestamp"])):
        ticker = str(row["ticker"])
        timestamp = float(row["timestamp"])
        if timestamp < next_free.get(ticker, float("-inf")):
            continue
        kept.append(row)
        next_free[ticker] = timestamp + float(row["horizon_seconds"])
    return kept


def _brier(probabilities: Mapping[str, float], outcome: str) -> float:
    return sum((probabilities[name] - (1.0 if name == outcome else 0.0)) ** 2
               for name in OUTCOMES)


def _row_day(row: Mapping[str, Any]) -> str:
    session = row.get("session_date")
    if session:
        return str(session)
    return datetime.fromtimestamp(float(row["timestamp"]), tz=UTC).date().isoformat()


@dataclass(frozen=True)
class FitScope:
    """§9.2 — a screen/geometry/version change starts a new pooling scope."""

    question: str
    forecaster_version: str
    horizon_bars: int
    geometry_hash: str
    screen_hash: str

    @property
    def hash(self) -> str:
        return fit_scope_hash(
            question=self.question, forecaster_version=self.forecaster_version,
            horizon_bars=self.horizon_bars, geometry_hash=self.geometry_hash,
            screen_hash=self.screen_hash)

    def as_dict(self) -> dict[str, Any]:
        return {"question": self.question,
                "forecaster_version": self.forecaster_version,
                "horizon_bars": self.horizon_bars,
                "geometry_hash": self.geometry_hash,
                "screen_hash": self.screen_hash,
                "scope_hash": self.hash}


def select_rows(rows: Iterable[dict[str, Any]], scope: FitScope, *,
                as_of_ts: float | None = None, epoch: int | None = None,
                ) -> list[dict[str, Any]]:
    """Scope filter + no-leakage + no-cross-epoch, then per-ticker thinning.

    A row that does not carry a scope key is kept (synthetic/legacy pools); a
    row that carries one must match. No un-ended horizon may enter a fit, and
    rows from another adjustment epoch never pool with this one.
    """
    kept: list[dict[str, Any]] = []
    for row in rows:
        if any(row.get(key) not in (None, getattr(scope, key))
               for key in FIT_SCOPE_KEYS):
            continue
        if as_of_ts is not None and (
                float(row["timestamp"]) + float(row["horizon_seconds"]) > as_of_ts):
            continue
        if epoch is not None and row.get("adjustment_epoch") not in (None, epoch):
            continue
        kept.append(row)
    return independent_rows(kept)


def _fit_weight_core(rows: list[dict[str, Any]], *,
                     grid_steps: int = 100) -> dict[str, Any]:
    """Brier-optimal weight over pre-thinned, non-empty rows (no fit gates)."""
    days = {_row_day(row) for row in rows}

    def score(weight: float) -> float:
        return sum(_brier(blend_probabilities(row["model"], row["base"], weight),
                          row["outcome"]) for row in rows) / len(rows)

    model_score = sum(_brier(row["model"], row["outcome"]) for row in rows) / len(rows)
    base_score = sum(_brier(row["base"], row["outcome"]) for row in rows) / len(rows)
    best = min((i / grid_steps for i in range(grid_steps + 1)), key=score)
    return {
        "fitted": True,
        "weight": best,
        "n": len(rows),
        "effective_days": len(days),
        "brier_model": model_score,
        "brier_base": base_score,
        "brier_blend": score(best),
        "model_skill_vs_base": (1 - model_score / base_score) if base_score else None,
        "best_weight": best,
    }


def fit_weight(rows: Iterable[dict[str, Any]], *, min_independent_windows: int = 60,
               prior_weight: float = 0.5, grid_steps: int = 100) -> dict[str, Any]:
    """Fit one model weight against base rates, retaining raw diagnostics."""
    independent = independent_rows(rows)
    if not independent:
        return {"fitted": False, "weight": prior_weight, "n": 0,
                "brier_model": None, "brier_base": None, "brier_blend": None}
    if len(independent) < min_independent_windows:
        days = {_row_day(row) for row in independent}
        model_score = sum(_brier(row["model"], row["outcome"])
                          for row in independent) / len(independent)
        base_score = sum(_brier(row["base"], row["outcome"])
                         for row in independent) / len(independent)
        return {"fitted": False, "weight": prior_weight, "n": len(independent),
                "effective_days": len(days), "brier_model": model_score,
                "brier_base": base_score,
                "brier_blend": sum(_brier(
                    blend_probabilities(row["model"], row["base"], prior_weight),
                    row["outcome"]) for row in independent) / len(independent),
                "best_weight": prior_weight}
    return _fit_weight_core(independent, grid_steps=grid_steps)


def day_clustered_bootstrap(rows: list[dict[str, Any]], *, samples: int = 400,
                            seed: int = 7,
                            grid_steps: int = 100) -> list[float] | None:
    """95% CI for the fitted weight by resampling whole trading days.

    Rows that share a day are one evidence cluster (five tickers in one tape
    are not five independent observations). Resampled days are scored as-is:
    duplicated draws keep their multiplicity and no fit gate applies inside
    the bootstrap.
    """
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_day[_row_day(row)].append(row)
    days = sorted(by_day)
    if len(days) < 2:
        return None
    rng = random.Random(seed)
    weights: list[float] = []
    for _ in range(max(1, int(samples))):
        sample: list[dict[str, Any]] = []
        for _ in range(len(days)):
            sample.extend(by_day[days[rng.randrange(len(days))]])
        weights.append(_fit_weight_core(sample, grid_steps=grid_steps)["weight"])
    weights.sort()
    low = weights[int(0.025 * (len(weights) - 1))]
    high = weights[int(0.975 * (len(weights) - 1))]
    return [low, high]


def reliability(rows: Iterable[dict[str, Any]], *, bins: int = 10,
                field: str = "model") -> dict[str, list[dict[str, Any]]]:
    """Reliability by question outcome: predicted bin vs realized frequency."""
    buckets: dict[str, list[list[tuple[float, float]]]] = {
        name: [[] for _ in range(bins)] for name in OUTCOMES}
    for row in rows:
        probabilities = row.get(field) or {}
        for name in OUTCOMES:
            probability = float(probabilities[name])
            index = min(bins - 1, max(0, int(probability * bins)))
            buckets[name][index].append(
                (probability, 1.0 if row["outcome"] == name else 0.0))
    out: dict[str, list[dict[str, Any]]] = {}
    for name, groups in buckets.items():
        entries = []
        for index, pairs in enumerate(groups):
            if not pairs:
                continue
            entries.append({
                "bin": index,
                "n": len(pairs),
                "mean_predicted": sum(p for p, _ in pairs) / len(pairs),
                "observed": sum(y for _, y in pairs) / len(pairs),
            })
        out[name] = entries
    return out


def brier_breakdown(rows: Iterable[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    """Per-group Brier report (ticker/basket/regime/session bucket)."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[str(row.get(key, "unknown"))].append(row)
    out: dict[str, dict[str, Any]] = {}
    for name, group in sorted(groups.items()):
        out[name] = {
            "n": len(group),
            "brier_model": sum(_brier(row["model"], row["outcome"])
                               for row in group) / len(group),
            "brier_base": sum(_brier(row["base"], row["outcome"])
                              for row in group) / len(group),
            "effective_days": len({_row_day(row) for row in group}),
        }
    return out


def walk_forward_skill(rows: Iterable[dict[str, Any]], *, prior_weight: float = 0.5,
                       grid_steps: int = 50) -> dict[str, Any]:
    """Expanding-window walk-forward: fit on prior days, score the next day."""
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_day[_row_day(row)].append(row)
    days = sorted(by_day)
    results: list[dict[str, Any]] = []
    for index in range(1, len(days)):
        train = [row for day in days[:index] for row in by_day[day]]
        test = by_day[days[index]]
        report = fit_weight(train, min_independent_windows=1,
                            prior_weight=prior_weight, grid_steps=grid_steps)
        weight = report["weight"] if report["fitted"] else prior_weight
        results.append({
            "day": days[index],
            "n": len(test),
            "brier_model": sum(_brier(row["model"], row["outcome"])
                               for row in test) / len(test),
            "brier_base": sum(_brier(row["base"], row["outcome"])
                              for row in test) / len(test),
            "brier_blended": sum(_brier(blend_probabilities(
                row["model"], row["base"], weight), row["outcome"])
                                 for row in test) / len(test),
        })
    if not results:
        return {"days": [], "skill_vs_base": None}
    base_mean = sum(entry["brier_base"] for entry in results) / len(results)
    blend_mean = sum(entry["brier_blended"] for entry in results) / len(results)
    return {"days": results,
            "skill_vs_base": (1 - blend_mean / base_mean) if base_mean else None}


def page_hinkley(values: Iterable[float], *, delta: float = 0.02,
                 threshold: float = 0.5) -> dict[str, Any]:
    """One-sided upward Page-Hinkley on per-label residuals, measured against
    zero: a positive residual means the model is worse than the base rate. A
    sustained positive level fires; noise around a negative level does not.
    `delta` is the tolerated drift per observation."""
    sample = list(values)
    if not sample:
        return {"statistic": 0.0, "drifted": False, "n": 0}
    total = 0.0
    minimum = 0.0
    statistic = 0.0
    for value in sample:
        total += value - delta
        minimum = min(minimum, total)
        statistic = max(statistic, total - minimum)
    return {"statistic": statistic, "drifted": statistic > threshold, "n": len(sample)}


def drift_report(rows: Iterable[dict[str, Any]], *, scope: FitScope,
                 action: str = "base", delta: float = 0.02,
                 threshold: float = 0.5) -> dict[str, Any]:
    """Geometry-stratified drift. Older geometries are reported but never
    pooled with the current one; the current geometry and the unscoped pool
    (rows without a geometry) can both halt trading."""
    if action not in ("base", "pause", "alert"):
        action = "pause"  # an unknown action fails closed
    residuals: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        residual = _brier(row["model"], row["outcome"]) - _brier(row["base"], row["outcome"])
        geometry = str(row.get("geometry_hash") or "unscoped")
        residuals[geometry].append(residual)
    statuses = {geometry: page_hinkley(values, delta=delta, threshold=threshold)
                for geometry, values in residuals.items()}
    current = statuses.get(scope.geometry_hash, {"statistic": 0.0, "drifted": False})
    unscoped = statuses.get("unscoped", {"statistic": 0.0, "drifted": False})
    drifted = bool(current["drifted"]) or bool(unscoped["drifted"])
    status = "ok"
    model_weight_zero = False
    entries_blocked = False
    if drifted:
        if action == "base":
            status = "base"
            model_weight_zero = True
        elif action == "pause":
            status = "pause"
            entries_blocked = True
        else:
            status = "alert"
    return {"status": status, "geometries": statuses,
            "current": current, "unscoped": unscoped,
            "model_weight_zero": model_weight_zero,
            "entries_blocked": entries_blocked}


def refit_due(last_fitted_at: datetime | None, labels_since: int, now: datetime,
              config: Any) -> bool:
    """Rolling refit gate: both the interval and the new-label minimum must pass."""
    if last_fitted_at is None:
        return labels_since > 0
    elapsed = (now - last_fitted_at).total_seconds()
    return (elapsed >= float(config.get("probability.calibration.refit_seconds", 900))
            and labels_since >= int(config.get("probability.calibration.min_new_labels", 20)))


def calibrate(rows: Iterable[dict[str, Any]], *, scope: FitScope, config: Any,
              as_of: float | None = None, epoch: int | None = None,
              now: datetime | None = None) -> dict[str, Any]:
    """One scoped fit + evaluation report. Returns the CalibrationFit payload
    plus reliability, walk-forward, breakdowns, drift, and the objective note."""
    now = now or now_utc()
    as_of = as_of if as_of is not None else now.timestamp()
    selected = select_rows(rows, scope, as_of_ts=as_of, epoch=epoch)
    min_windows = int(config.get("probability.calibration.min_independent_windows", 60))
    min_days = int(config.get("probability.calibration.min_effective_days", 20))
    prior_w = float(config.get("probability.calibration.prior_w", 0.5))
    objective = str(config.get("probability.calibration.objective", "llm_skill"))
    action = str(config.get("probability.calibration.drift_action", "base"))
    bootstrap = str(config.get("probability.calibration.bootstrap", "day_clustered"))
    samples = int(config.get("probability.calibration.bootstrap_samples", 400))
    grid_steps = 100
    fit = fit_weight(selected, min_independent_windows=min_windows,
                     prior_weight=prior_w, grid_steps=grid_steps)
    days = len({_row_day(row) for row in selected})
    gate_reasons: list[str] = []
    if not fit["fitted"]:
        gate_reasons.append(f"independent_windows {fit['n']} < {min_windows}")
    if days < min_days:
        gate_reasons.append(f"effective_days {days} < {min_days}")
        fit = {**fit, "fitted": False, "weight": prior_w, "best_weight": prior_w}
    weight = float(fit["weight"])
    weight_ci = None
    if fit["fitted"] and bootstrap == "day_clustered":
        weight_ci = day_clustered_bootstrap(
            selected, samples=samples, grid_steps=grid_steps)
    drift = drift_report(selected, scope=scope, action=action)
    if drift["model_weight_zero"]:
        weight = 0.0
    fitted_at = now
    payload = CalibrationFit(
        question=scope.question, forecaster_version=scope.forecaster_version,
        horizon_bars=scope.horizon_bars, geometry_hash=scope.geometry_hash,
        screen_hash=scope.screen_hash, scope_hash=scope.hash,
        fitted_at=to_utc_iso(fitted_at), objective=objective, w_model=weight,
        prior_w=prior_w, n_windows=len(selected), effective_days=days,
        brier_model=fit["brier_model"], brier_base=fit["brier_base"],
        brier_blended=fit["brier_blend"], weight_ci=weight_ci,
        model_weight_zero=weight == 0.0,
    ).to_payload()
    return {
        "fit": payload,
        "fitted": fit["fitted"],
        "selected_rows": len(selected),
        "gate_reasons": gate_reasons,
        "reliability": reliability(selected),
        "walk_forward": walk_forward_skill(selected, prior_weight=prior_w),
        "drift": drift,
        "by_ticker": brier_breakdown(selected, "ticker"),
        "by_basket": brier_breakdown(selected, "basket"),
        "by_regime": brier_breakdown(selected, "regime"),
        "by_session": brier_breakdown(selected, "session_bucket"),
        "objective": objective_report(payload, config),
    }


def objective_report(fit: Mapping[str, Any], config: Any) -> dict[str, Any]:
    """§9.5 — make the product objective explicit, including zero weight."""
    objective = str(fit.get("objective")
                    or config.get("probability.calibration.objective", "llm_skill"))
    minimum = float(config.get("probability.calibration.min_model_contribution_r", 0.02))
    if objective == "base_rate":
        return {"objective": objective,
                "blocked": False,
                "note": "base-rate mode: entries may pass with model weight zero; "
                        "the report states this explicitly"}
    if float(fit.get("w_model", 0.0)) == 0.0 or fit.get("model_weight_zero"):
        return {"objective": objective,
                "blocked": True,
                "note": "llm_skill mode cannot be satisfied with model weight zero — "
                        "base-rate-only entries must not pass"}
    return {"objective": objective, "blocked": False,
            "min_model_contribution_r": minimum}


def store_fit(store, payload: Mapping[str, Any], *, recorded_at: datetime | None = None) -> str:
    """Persist one fitted scope as a calibration_fit record (audit history)."""
    return store.append("calibration_fit", dict(payload), producer="calibration",
                        subject=str(payload["scope_hash"]), recorded_at=recorded_at)
