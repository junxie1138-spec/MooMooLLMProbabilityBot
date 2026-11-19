"""S5 — scoped calibration: fit scope, independence, day-clustered bootstrap,
drift, objective policy (implementation plan v2 S5, PRD §9)."""

import random
from datetime import date, datetime, timedelta

import pytest

from moomoo_bot.clock import UTC, to_utc_iso
from moomoo_bot.probability import calibration as calib
from moomoo_bot.probability.calibration import (
    FitScope,
    calibrate,
    day_clustered_bootstrap,
    drift_report,
    fit_weight,
    objective_report,
    page_hinkley,
    refit_due,
    reliability,
    select_rows,
    store_fit,
    walk_forward_skill,
)
from moomoo_bot.store.schemas import CalibrationFit
from helpers import config_with, store

BASE = {"target_first": 0.40, "stop_first": 0.35, "neither": 0.25}
SCOPE = dict(question="long_bracket", forecaster_version="v1", horizon_bars=4,
             geometry_hash="geom-1", screen_hash="screen-1")


def scope(**kw) -> FitScope:
    values = dict(SCOPE)
    values.update(kw)
    return FitScope(**values)


def make_rows(*, days: int = 25, per_day: int = 4, skill: float = 0.0,
              anti: float = 0.0, seed: int = 3, ticker: str = "NVDA",
              day_start: date = date(2026, 10, 1), **scope_overrides):
    rng = random.Random(seed)
    rows = []
    for day_index in range(days):
        session = (day_start + timedelta(days=day_index)).isoformat()
        for i in range(per_day):
            outcome = rng.choices(list(BASE), weights=list(BASE.values()))[0]
            model = {name: (1 - skill) * BASE[name]
                     + skill * (1.0 if name == outcome else 0.0) for name in BASE}
            if anti:
                wrong = next(name for name in BASE if name != outcome)
                model = {name: (1 - anti) * BASE[name]
                         + anti * (1.0 if name == wrong else 0.0) for name in BASE}
            row = {
                "ticker": ticker,
                "timestamp": day_index * 86400 + 34_200 + i * 900,
                "horizon_seconds": 900,
                "outcome": outcome,
                "model": model,
                "base": dict(BASE),
                "session_date": session,
                "adjustment_epoch": 0,
                "basket": "high_vol",
                "regime": "midday",
                "session_bucket": "regular",
                **SCOPE,
            }
            row.update(scope_overrides)
            rows.append(row)
    return rows


# -- scope + independence ------------------------------------------------------

def test_fit_scope_hash_is_stable_and_scope_sensitive():
    base_scope = scope()
    assert base_scope.hash == scope().hash
    assert base_scope.hash != scope(screen_hash="screen-2").hash
    assert base_scope.hash != scope(geometry_hash="geom-2").hash
    assert base_scope.hash != scope(forecaster_version="v2").hash


def test_select_rows_filters_scope_leakage_epoch_and_overlap():
    rows = make_rows(days=3, per_day=4, skill=0.5)
    foreign = [dict(rows[0], screen_hash="screen-2"),
               dict(rows[1], geometry_hash="geom-2")]
    overlapping = dict(rows[0], timestamp=rows[0]["timestamp"] + 300)  # inside horizon
    leaked = dict(rows[0], timestamp=231_000, horizon_seconds=3_600)
    old_epoch = dict(rows[0], adjustment_epoch=1)
    selected = select_rows(rows + foreign + [overlapping, leaked, old_epoch], scope(),
                           as_of_ts=2 * 86400 + 60_000, epoch=0)
    assert all(row.get("screen_hash") in (None, "screen-1") for row in selected)
    assert all(row.get("geometry_hash") in (None, "geom-1") for row in selected)
    assert all(row.get("adjustment_epoch") in (None, 0) for row in selected)
    assert all(float(row["timestamp"]) + float(row["horizon_seconds"]) <= 2 * 86400 + 60_000
               for row in selected)
    # per-ticker non-overlap: 4 rows/day at 900s spacing with a 900s horizon
    assert len(selected) == 12


def test_epoch_filter_drops_a_unique_foreign_epoch_row():
    # A foreign-epoch row with a unique timestamp can only be removed by the
    # epoch filter itself, not by per-ticker thinning.
    rows = make_rows(days=3, per_day=4, skill=0.5)
    foreign = dict(rows[0], timestamp=float(rows[0]["timestamp"]) - 3600,
                   adjustment_epoch=1)
    kept = select_rows(rows + [foreign], scope(), epoch=0)
    assert foreign["timestamp"] not in {float(row["timestamp"]) for row in kept}
    kept_any = select_rows(rows + [foreign], scope(), epoch=None)
    assert foreign["timestamp"] in {float(row["timestamp"]) for row in kept_any}


def test_scope_change_resets_pooling():
    rows = make_rows(days=10, per_day=4, skill=0.6, screen_hash="screen-1")
    rows += make_rows(days=10, per_day=4, skill=0.6, seed=9, screen_hash="screen-2")
    one = select_rows(rows, scope())
    two = select_rows(rows, scope(screen_hash="screen-2"))
    assert len(one) == 40 and len(two) == 40
    assert all(row["screen_hash"] == "screen-1" for row in one)
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    report_one = calibrate(rows, scope=scope(), config=cfg)
    report_two = calibrate(rows, scope=scope(screen_hash="screen-2"), config=cfg)
    assert report_one["fit"]["scope_hash"] != report_two["fit"]["scope_hash"]
    assert report_one["selected_rows"] == report_two["selected_rows"] == 40


# -- weight fitting ------------------------------------------------------------

def test_no_skill_model_drives_weight_to_zero():
    rows = make_rows(skill=0.0)
    report = fit_weight(rows, min_independent_windows=10)
    assert report["fitted"] is True
    assert report["weight"] == 0.0
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert calibrated["fit"]["w_model"] == 0.0
    assert calibrated["fit"]["model_weight_zero"] is True
    assert calibrated["objective"]["blocked"] is True


def test_known_skill_recovers_expected_weight_and_beats_base():
    rows = make_rows(skill=0.9)
    report = fit_weight(rows, min_independent_windows=10)
    assert report["fitted"] is True
    assert report["weight"] >= 0.8
    assert report["brier_blend"] <= report["brier_base"]
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert calibrated["fitted"] is True
    assert calibrated["walk_forward"]["skill_vs_base"] > 0
    assert calibrated["objective"]["blocked"] is False
    fit = CalibrationFit(**calibrated["fit"])
    fit.validate()
    assert fit.weight_ci is not None and 0 <= fit.weight_ci[0] <= fit.weight_ci[1] <= 1


def test_insufficient_windows_keeps_prior_weight_and_reports_gates():
    rows = make_rows(days=2, per_day=2, skill=0.9)
    report = fit_weight(rows, min_independent_windows=60, prior_weight=0.5)
    assert report["fitted"] is False and report["weight"] == 0.5
    cfg = config_with(probability__calibration__min_independent_windows=60)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert calibrated["fitted"] is False
    assert any("independent_windows" in reason for reason in calibrated["gate_reasons"])
    assert calibrated["fit"]["w_model"] == 0.5


def test_effective_days_gate_overrides_a_passing_window_fit():
    rows = make_rows(days=2, per_day=6, skill=0.9)  # 12 windows over 2 days
    cfg = config_with(probability__calibration__min_independent_windows=1,
                      probability__calibration__min_effective_days=20)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert calibrated["fitted"] is False
    assert calibrated["fit"]["w_model"] == 0.5  # prior_w, not the fitted weight
    assert calibrated["fit"]["weight_ci"] is None
    assert any("effective_days" in reason for reason in calibrated["gate_reasons"])
    assert not any("independent_windows" in reason
                   for reason in calibrated["gate_reasons"])


def test_calibrate_defaults_as_of_to_now_and_blocks_unended_horizons():
    now = datetime(2026, 11, 16, 17, 0, tzinfo=UTC)
    rows = make_rows(days=1, per_day=2, skill=0.5)
    ended = dict(rows[0], timestamp=now.timestamp() - 3600.0)
    pending = dict(rows[1], timestamp=now.timestamp() - 60.0)
    cfg = config_with(probability__calibration__min_independent_windows=1,
                      probability__calibration__min_effective_days=1)
    assert calibrate([pending], scope=scope(), config=cfg,
                     now=now)["selected_rows"] == 0
    assert calibrate([ended], scope=scope(), config=cfg,
                     now=now)["selected_rows"] == 1


def test_day_clustered_bootstrap_is_deterministic_and_bounded():
    rows = make_rows(days=20, per_day=3, skill=0.7)
    first = day_clustered_bootstrap(rows, samples=60, seed=11)
    second = day_clustered_bootstrap(rows, samples=60, seed=11)
    assert first == second
    assert first is not None and 0 <= first[0] <= first[1] <= 1
    two_days = day_clustered_bootstrap(make_rows(days=2, per_day=4, skill=0.7),
                                       samples=40, seed=3)
    assert two_days is not None and two_days[0] <= two_days[1]
    assert day_clustered_bootstrap(rows[:3], samples=10) is None  # one day only
    # Resampled days keep their multiplicity: a day drawn twice counts twice.
    by_day: dict[str, list[dict]] = {}
    for row in rows:
        by_day.setdefault(row["session_date"], []).append(row)
    days = sorted(by_day)
    rng = random.Random(5)
    for _ in range(25):
        sample = [row for _ in range(len(days))
                  for row in by_day[days[rng.randrange(len(days))]]]
        assert calib._fit_weight_core(sample)["n"] == len(rows)


def test_fit_weight_core_keeps_duplicate_day_multiplicity():
    day_one = make_rows(days=1, per_day=4, skill=0.9, seed=1)
    day_two = make_rows(days=1, per_day=4, anti=0.9, seed=2,
                        day_start=date(2026, 10, 2))
    for row in day_two:
        row["timestamp"] = float(row["timestamp"]) + 86400
    plain = calib._fit_weight_core(day_one + day_two)
    doubled = calib._fit_weight_core(
        day_one + day_two + [dict(row) for row in day_one])
    assert plain["n"] == 8
    assert doubled["n"] == 12  # the duplicated day contributes twice
    assert doubled["weight"] > plain["weight"]  # the doubled day pulls the fit
    assert doubled["brier_blend"] != plain["brier_blend"]


def test_day_clustered_bootstrap_resamples_keep_every_drawn_row():
    rows = make_rows(days=20, per_day=4, skill=0.7)
    by_day: dict[str, list[dict]] = {}
    for row in rows:
        by_day.setdefault(row["session_date"], []).append(row)
    days = sorted(by_day)
    rng = random.Random(5)
    for _ in range(100):
        sample = [row for _ in range(len(days))
                  for row in by_day[days[rng.randrange(len(days))]]]
        # Pre-fix thinning dropped byte-identical duplicate draws, so most
        # resamples collapsed under the window gate and injected prior_w.
        assert calib._fit_weight_core(sample)["n"] == 80


# -- drift + objective ---------------------------------------------------------

def test_page_hinkley_detects_an_upward_shift():
    clean = page_hinkley([-0.05] * 80)
    assert clean["drifted"] is False
    level = page_hinkley([0.1] * 80)  # sustained model-worse-than-base level
    assert level["drifted"] is True
    drifted = page_hinkley([-0.05] * 40 + [0.3] * 40)
    assert drifted["drifted"] is True


def test_page_hinkley_residual_sign_positive_drifts_negative_stays_clean():
    positive = page_hinkley([0.5] * 20, delta=0.02, threshold=0.5)
    assert positive["drifted"] is True
    negative = page_hinkley([-0.5] * 80, delta=0.02, threshold=0.5)
    assert negative["drifted"] is False


def test_drift_actions_map_to_base_pause_and_alert():
    rows = make_rows(days=20, per_day=4, anti=0.9)
    base = drift_report(rows, scope=scope(), action="base")
    assert base["status"] == "base" and base["model_weight_zero"] is True
    pause = drift_report(rows, scope=scope(), action="pause")
    assert pause["status"] == "pause" and pause["entries_blocked"] is True
    alert = drift_report(rows, scope=scope(), action="alert")
    assert alert["status"] == "alert"
    assert alert["model_weight_zero"] is False and alert["entries_blocked"] is False
    clean = drift_report(make_rows(skill=0.9), scope=scope(), action="base")
    assert clean["status"] == "ok"


def test_unscoped_drift_pool_cannot_bypass_the_configured_action():
    rows = make_rows(days=5, per_day=1, anti=0.9)
    for row in rows:
        row.pop("geometry_hash", None)  # pool can no longer be scoped to geom-1
    pause = drift_report(rows, scope=scope(), action="pause")
    assert pause["status"] == "pause" and pause["entries_blocked"] is True
    assert pause["unscoped"]["drifted"] is True
    assert pause["current"]["drifted"] is False
    base = drift_report(rows, scope=scope(), action="base")
    assert base["status"] == "base" and base["model_weight_zero"] is True


def test_unknown_drift_action_fails_closed_to_pause():
    rows = make_rows(days=20, per_day=4, anti=0.9)
    report = drift_report(rows, scope=scope(), action="pasue")  # typo
    assert report["status"] == "pause"
    assert report["entries_blocked"] is True


def test_drift_only_pauses_the_current_geometry():
    rows = make_rows(days=20, per_day=4, anti=0.9)  # drifted under geom-1
    report = drift_report(rows, scope=scope(geometry_hash="geom-new"), action="pause")
    assert report["status"] == "ok"
    assert report["geometries"]["geom-1"]["drifted"] is True


def test_drift_base_action_zeroes_the_fitted_weight():
    rows = make_rows(days=20, per_day=4, anti=0.9)
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2,
                      probability__calibration__drift_action="base")
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert calibrated["fit"]["w_model"] == 0.0
    assert calibrated["fit"]["model_weight_zero"] is True


def test_objective_policy_states_zero_weight_explicitly():
    cfg = config_with(probability__calibration__objective="base_rate")
    report = objective_report({"objective": "base_rate", "w_model": 0.0}, cfg)
    assert report["blocked"] is False and "weight zero" in report["note"]
    cfg = config_with(probability__calibration__objective="llm_skill")
    assert objective_report({"objective": "llm_skill", "w_model": 0.0}, cfg)["blocked"]
    assert not objective_report({"objective": "llm_skill", "w_model": 0.4}, cfg)["blocked"]


# -- reporting -----------------------------------------------------------------

def test_reliability_and_breakdowns_cover_every_outcome_and_group():
    rows = make_rows(skill=0.5)
    report = reliability(rows, bins=5)
    for name in BASE:
        assert name in report
        assert sum(bucket["n"] for bucket in report[name]) == len(rows)
        for bucket in report[name]:
            assert 0 <= bucket["mean_predicted"] <= 1
            assert 0 <= bucket["observed"] <= 1

    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    assert set(calibrated["by_ticker"]) == {"NVDA"}
    assert set(calibrated["by_basket"]) == {"high_vol"}
    assert set(calibrated["by_regime"]) == {"midday"}
    assert set(calibrated["by_session"]) == {"regular"}
    assert calibrated["by_ticker"]["NVDA"]["effective_days"] == 25


def test_refit_gate_requires_interval_and_new_labels():
    now = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    cfg = config_with(probability__calibration__refit_seconds=900,
                      probability__calibration__min_new_labels=20)
    assert refit_due(None, 1, now, cfg) is True
    assert refit_due(now - timedelta(seconds=899), 100, now, cfg) is False
    assert refit_due(now - timedelta(seconds=900), 19, now, cfg) is False
    assert refit_due(now - timedelta(seconds=900), 20, now, cfg) is True


def test_calibration_fit_persists_and_round_trips():
    st = store()
    rows = make_rows(skill=0.6)
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    calibrated = calibrate(rows, scope=scope(), config=cfg)
    rid = store_fit(st, calibrated["fit"])
    record = st.get(rid)
    assert record.type == "calibration_fit"
    assert record.subject == scope().hash
    assert record.payload == calibrated["fit"]
    st.close()


def test_day_clustered_bootstrap_scores_resamples_without_thinning(monkeypatch):
    rows = make_rows(days=3, per_day=4)

    def forbidden(*args, **kwargs):
        raise AssertionError("bootstrap must not call fit_weight (it re-thins)")

    monkeypatch.setattr(calib, "fit_weight", forbidden)
    ci = day_clustered_bootstrap(rows, samples=20)
    assert ci is not None and ci[0] <= ci[1]
