"""S3 — ATR geometry, session-bounded windows, base rates, labeler, horizon
measurement (implementation plan v2 S3, PRD §5–§8)."""

from dataclasses import replace
from datetime import timedelta

import pytest

from moomoo_bot.clock import to_utc_iso
from moomoo_bot.probability.geometry import (
    GeometryError,
    all_in_costs,
    build_geometry,
    cost_floor_violation,
    multi_session_atr,
)
from moomoo_bot.probability.labels import (
    base_rate_snapshot,
    horizon_recommendation,
    label_forecast,
    long_bracket_outcome,
    measure_horizons,
    select_windows,
    window_measurements,
    write_horizon_report,
)
from helpers import DAY, HALF_DAY, bar, config_with, session_bars

NEXT_DAY = DAY + timedelta(days=1)

ZERO_COSTS = {"entry_bp": 0.0, "target_exit_bp": 0.0, "stop_exit_bp": 0.0,
              "time_exit_bp": 0.0, "source": "test"}
CONFIGURED_COSTS = {"entry_bp": 5.5, "target_exit_bp": 2.0, "stop_exit_bp": 10.0,
                    "time_exit_bp": 4.0, "source": "configured"}


def flat_session(ticker: str = "NVDA", day=DAY, *, close: float = 100.0,
                 high: float = 100.5, low: float = 99.5) -> list:
    return [bar(ticker, day.replace(hour=9, minute=45) + timedelta(minutes=15 * i),
                open_=close, close=close, high=high, low=low)
            for i in range(26)]


def two_session_bars() -> list:
    first = flat_session(close=100.0)
    second = flat_session(day=NEXT_DAY, close=101.0)
    return first + second


def forecast_payload(**kw):
    base = {"as_of": to_utc_iso(DAY.replace(hour=10, minute=45)),
            "session_date": "2026-11-16", "adjustment_epoch": 0,
            "horizon_bars": 1, "sl_bp": 100.0, "tp_bp": 200.0,
            "cost_snapshot": CONFIGURED_COSTS}
    base.update(kw)
    return base


# -- geometry ------------------------------------------------------------------

def test_multi_session_atr_never_bridges_the_overnight_gap():
    day1 = [bar("NVDA", DAY.replace(hour=15, minute=30), open_=100.0, close=100.0,
                high=101.0, low=99.0),
            bar("NVDA", DAY.replace(hour=15, minute=45), open_=100.0, close=100.0,
                high=101.0, low=99.0)]
    day2 = [bar("NVDA", NEXT_DAY.replace(hour=9, minute=45), open_=120.0, close=120.0,
                high=121.0, low=119.0),
            bar("NVDA", NEXT_DAY.replace(hour=10, minute=0), open_=120.0, close=120.0,
                high=121.0, low=119.0)]
    stats = multi_session_atr(day1 + day2, sessions=2)
    assert stats is not None
    # ranges are 2, 2, 2, 2 — the 21-point gap is not a true range
    assert stats["atr"] == pytest.approx(2.0)
    assert stats["sessions_used"] == 2
    assert stats["atr_pct"] == pytest.approx(100 * 2.0 / 120.0)


def test_multi_session_atr_requires_two_sessions_and_one_epoch():
    assert multi_session_atr(flat_session()) is None
    bars = two_session_bars()
    bars[3] = replace(bars[3], adjustment_epoch=1)
    assert multi_session_atr(bars) is None


def two_session_variant(high: float = 100.5, low: float = 99.5) -> list:
    return (flat_session(high=high, low=low)
            + flat_session(day=NEXT_DAY, close=101.0, high=high + 1.0, low=low + 1.0))


def test_build_geometry_clamps_stop_and_applies_reward_risk():
    cfg = config_with(probability__bracket__sl_atr=1.5,
                      probability__bracket__reward_risk=1.5,
                      probability__bracket__min_sl_bp=100,
                      probability__bracket__max_sl_bp=300,
                      probability__bracket__horizon_bars=4)
    normal = build_geometry(two_session_variant(), cfg)  # ATR 1.0 on ~101 -> ~148bp
    assert normal is not None
    assert 100.0 <= normal.sl_bp <= 300.0
    assert normal.tp_bp == pytest.approx(normal.sl_bp * 1.5)
    assert normal.horizon_bars == 4 and normal.horizon_minutes == 60
    assert normal.geometry_hash.startswith("geom-")

    tiny = build_geometry(two_session_variant(high=100.01, low=99.99), cfg)
    assert tiny is not None and tiny.sl_bp == pytest.approx(100.0)  # clamped up

    huge = build_geometry(two_session_variant(high=105.0, low=95.0), cfg)
    assert huge is not None and huge.sl_bp == pytest.approx(300.0)  # clamped down

    wider = build_geometry(two_session_variant(), config_with(
        probability__bracket__sl_atr=1.5, probability__bracket__reward_risk=2.0,
        probability__bracket__min_sl_bp=100, probability__bracket__max_sl_bp=300))
    assert wider is not None and wider.tp_bp == pytest.approx(wider.sl_bp * 2.0)
    assert wider.geometry_hash != normal.geometry_hash


def test_cost_floor_rejects_stops_below_all_in_friction():
    costs = all_in_costs(CONFIGURED_COSTS)
    assert costs == {"target": 7.5, "stop": 15.5, "time": 9.5}
    assert cost_floor_violation(300.0, CONFIGURED_COSTS, 0.20) is None
    assert cost_floor_violation(50.0, CONFIGURED_COSTS, 0.20) is not None

    cfg = config_with(probability__costs__entry_bp=50,
                      probability__costs__stop_exit_bp=100,
                      probability__costs__target_exit_bp=20,
                      probability__costs__time_exit_bp=40,
                      probability__bracket__max_cost_r=0.20,
                      probability__bracket__max_sl_bp=300)
    with pytest.raises(GeometryError, match="cost floor"):
        build_geometry(two_session_variant(), cfg)


# -- window selection ----------------------------------------------------------

def test_windows_exclude_overnight_halt_and_cross_epoch():
    cfg = config_with(probability__bar_minutes=15)
    day1 = flat_session()
    day2 = flat_session(day=NEXT_DAY, close=101.0)
    selected, excluded, valid, epoch = select_windows(
        day1[:-1] + day2, horizon_bars=4, config=cfg)
    assert selected
    for window in selected:  # no window may span two sessions
        assert (window[0].end.astimezone(DAY.tzinfo).date()
                == window[-1].end.astimezone(DAY.tzinfo).date())
    assert excluded["cross_close"] > 0

    # a missing bar inside the sequence is a halt/missing interval
    gapped = list(day1)
    del gapped[10]
    _, excluded, _, _ = select_windows(gapped, horizon_bars=4, config=cfg)
    assert excluded["non_contiguous"] > 0

    # mixing adjustment epochs rejects every affected window
    mixed = list(day1)
    mixed[5] = replace(mixed[5], adjustment_epoch=1)
    selected, excluded, _, epoch = select_windows(mixed, horizon_bars=1, config=cfg)
    assert epoch is None and not selected
    assert excluded["mixed_epochs"] > 0

    crossed = list(day1)
    crossed[5] = replace(crossed[5], adjustment_epoch=1)
    selected, excluded, _, epoch = select_windows(
        crossed, horizon_bars=1, config=cfg, epoch=0)
    assert excluded["cross_epoch"] > 0
    assert all(all(b.adjustment_epoch == 0 for b in window) for window in selected)


def test_windows_stop_at_the_half_day_and_regular_close():
    cfg = config_with(probability__bar_minutes=15)
    half = [bar("NVDA", HALF_DAY.replace(hour=12, minute=30) + timedelta(minutes=15 * i),
                close=100.0, open_=100.0, high=100.5, low=99.5)
            for i in range(3)]  # 12:30, 12:45, 13:00
    selected, excluded, _, _ = select_windows(half, horizon_bars=1, config=cfg)
    assert selected
    assert all(window[-1].end.hour <= 13 for window in selected)
    assert excluded["cross_close"] > 0

    late = flat_session()[-2:]  # 15:45, 16:00 — no 2-bar horizon fits
    selected, excluded, _, _ = select_windows(late, horizon_bars=2, config=cfg)
    assert not selected
    assert excluded["cross_close"] > 0


def test_excluded_regimes_are_honoured_only_when_configured():
    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=["open"])
    selected, excluded, _, _ = select_windows(flat_session(), horizon_bars=1, config=cfg)
    assert excluded["excluded_regime"] > 0
    assert all(w[0].start.hour >= 10 for w in selected)  # nothing in the open regime

    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=[])
    selected, excluded, _, _ = select_windows(flat_session(), horizon_bars=1, config=cfg)
    assert "excluded_regime" not in excluded and selected


# -- base rates ----------------------------------------------------------------

def test_base_rate_snapshot_counts_laplace_days_and_gates():
    geometry = build_geometry(two_session_bars(), config_with(
        probability__bracket__sl_atr=1.0, probability__bracket__reward_risk=1.0,
        probability__bracket__min_sl_bp=50, probability__bracket__max_sl_bp=300,
        probability__bracket__horizon_bars=1))
    assert geometry is not None
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    snapshot = base_rate_snapshot("NVDA", two_session_bars(), geometry, cfg)
    n = snapshot["independent_windows"]
    assert n > 0
    assert sum(snapshot["raw_counts"].values()) == n
    for name, probability in snapshot["probabilities"].items():
        assert probability == pytest.approx((snapshot["raw_counts"][name] + 1) / (n + 3))
    assert snapshot["distinct_days"] == 2
    assert snapshot["entry_blocked"] is (n < 10 or snapshot["distinct_days"] < 2)
    assert snapshot["source_history_hash"].startswith("hist-")

    blocked = base_rate_snapshot("NVDA", two_session_bars(), geometry, config_with())
    assert blocked["entry_blocked"] is True
    assert any("independent_windows" in reason for reason in blocked["gate_reasons"])


# -- labeler -------------------------------------------------------------------

def _entry_bar(close: float = 100.0):
    return bar("NVDA", DAY.replace(hour=10, minute=45), open_=close, close=close,
               high=close + 0.2, low=close - 0.2)


def test_label_forecast_gap_through_fills_at_the_open():
    forecast = forecast_payload()
    after = [_entry_bar(100.0),
             bar("NVDA", DAY.replace(hour=11, minute=0), open_=97.0, close=97.5,
                 high=98.0, low=96.5),
             bar("NVDA", DAY.replace(hour=11, minute=15), open_=97.5, close=97.5,
                 high=98.0, low=97.0)]
    label = label_forecast("f1", forecast, after, config=config_with())
    assert label["unlabelable"] is False
    assert label["outcome"] == "stop_first"
    assert label["gap_through"] is True
    assert label["effective_fill_price"] == pytest.approx(97.0)
    # realized R uses the open fill, not the stop level
    expected = ((97.0 / 100.0 - 1) * 10_000 - 15.5) / 100.0
    assert label["realized_r"] == pytest.approx(expected, abs=1e-6)


def test_label_forecast_same_bar_tie_is_stop_first_and_ambiguous():
    forecast = forecast_payload()
    tie = [_entry_bar(100.0),
           bar("NVDA", DAY.replace(hour=11, minute=0), open_=100.0, close=100.0,
               high=103.0, low=98.0),
           bar("NVDA", DAY.replace(hour=11, minute=15), open_=100.0, close=100.0,
               high=100.2, low=99.8)]
    label = label_forecast("f1", forecast, tie, config=config_with())
    assert label["outcome"] == "stop_first"
    assert label["ambiguous"] is True
    assert label["gap_through"] is False
    assert label["effective_fill_price"] == pytest.approx(99.0)


def test_label_forecast_target_realized_r_matches_the_cost_model():
    forecast = forecast_payload()
    target = [_entry_bar(100.0),
              bar("NVDA", DAY.replace(hour=11, minute=0), open_=100.0, close=102.0,
                  high=102.5, low=99.9),
              bar("NVDA", DAY.replace(hour=11, minute=15), open_=102.0, close=102.0,
                  high=102.2, low=101.8)]
    label = label_forecast("f1", forecast, target, config=config_with())
    assert label["outcome"] == "target_first"
    assert label["direction"] == "up"
    expected = (200.0 - 7.5) / 100.0  # RR - c_target/SL
    assert label["realized_r"] == pytest.approx(expected, abs=1e-6)


def test_label_forecast_records_unlabelable_reasons():
    cfg = config_with()
    missing_bar = [_entry_bar(100.0),
                   bar("NVDA", DAY.replace(hour=11, minute=0), close=100.0,
                       open_=100.0, high=100.2, low=99.8),
                   bar("NVDA", DAY.replace(hour=11, minute=30), close=100.0,
                       open_=100.0, high=100.2, low=99.8),
                   bar("NVDA", DAY.replace(hour=11, minute=45), close=100.0,
                       open_=100.0, high=100.2, low=99.8)]
    gap = label_forecast("f1", forecast_payload(horizon_bars=2), missing_bar, config=cfg)
    assert gap["unlabelable"] is True and gap["reason"] == "non_contiguous"

    wrong_epoch = [_entry_bar(100.0),
                   bar("NVDA", DAY.replace(hour=11, minute=0), close=100.0,
                       open_=100.0, high=100.2, low=99.8)]
    wrong_epoch = [wrong_epoch[0], replace(wrong_epoch[1], adjustment_epoch=2)]
    cross = label_forecast("f1", forecast_payload(), wrong_epoch, config=cfg)
    assert cross["unlabelable"] is True and cross["reason"] == "cross_epoch"

    late = label_forecast(
        "f1", forecast_payload(as_of=to_utc_iso(DAY.replace(hour=15, minute=30)),
                               session_date="2026-11-16", horizon_bars=4),
        [bar("NVDA", DAY.replace(hour=15, minute=30), close=100.0, open_=100.0,
             high=100.2, low=99.8),
         bar("NVDA", DAY.replace(hour=15, minute=45), close=100.0, open_=100.0,
             high=100.2, low=99.8)], config=cfg)
    assert late["unlabelable"] is True and late["reason"] == "cross_close"

    empty = label_forecast("f1", forecast_payload(), [], config=cfg)
    assert empty["unlabelable"] is True and empty["reason"] == "no_prior_bar"


# -- horizon measurement -------------------------------------------------------

def test_measure_horizons_reports_both_and_recommends(tmp_path):
    cfg = config_with(probability__calibration__min_independent_windows=10,
                      probability__calibration__min_effective_days=2)
    bars = {"NVDA": two_session_bars(), "AMD": two_session_bars()}
    measurement = measure_horizons(bars, cfg, horizons=(2, 4))
    assert [row["horizon_bars"] for row in measurement["horizons"]] == [2, 4]
    for row in measurement["horizons"]:
        assert row["tickers_measured"] == 2
        assert row["tickers_accepted"] == 2
        assert row["independent_windows"] > 0
    report = tmp_path / "horizon.md"
    write_horizon_report(measurement, report)
    text = report.read_text(encoding="utf-8")
    assert "Recommendation" in text and "2 bars (30m)" in text
    assert "insufficient stored history" not in horizon_recommendation(measurement)


def test_measure_horizons_cold_start_is_explicit():
    measurement = measure_horizons({}, config_with(), horizons=(2, 4))
    assert all(row["independent_windows"] == 0 for row in measurement["horizons"])
    assert "insufficient stored history" in horizon_recommendation(measurement)


# -- QA regressions (hunter findings F1, F8–F12, F14) --------------------------

def test_gap_through_target_tie_labels_target_first():
    up = [bar("NVDA", DAY.replace(hour=10, minute=45), open_=103.0, close=103.0,
              high=104.0, low=98.0)]
    outcome = long_bracket_outcome(up, 100.0, 100.0, 200.0)
    assert outcome["outcome"] == "target_first"
    assert outcome["ambiguous"] is False
    assert outcome["gap_through"] is True
    assert outcome["fill_price"] == pytest.approx(103.0)

    measured = window_measurements([_entry_bar(100.0)] + up, sl_bp=100.0, tp_bp=200.0,
                                   cost_snapshot=CONFIGURED_COSTS)
    assert measured["outcome"] == "target_first"
    assert measured["realized_r"] > 0

    down = [bar("NVDA", DAY.replace(hour=10, minute=45), open_=97.0, close=97.0,
                high=103.0, low=96.0)]
    outcome = long_bracket_outcome(down, 100.0, 100.0, 200.0)
    assert outcome["outcome"] == "stop_first"
    assert outcome["ambiguous"] is True
    assert outcome["gap_through"] is True
    assert outcome["fill_price"] == pytest.approx(97.0)

    measured = window_measurements([_entry_bar(100.0)] + down, sl_bp=100.0, tp_bp=200.0,
                                   cost_snapshot=CONFIGURED_COSTS)
    assert measured["outcome"] == "stop_first"
    assert measured["realized_r"] <= 0


def test_half_day_close_regime_override_excludes_the_final_hour():
    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=["close"])
    half = [bar("NVDA", HALF_DAY.replace(hour=12, minute=30) + timedelta(minutes=15 * i),
                close=100.0, open_=100.0, high=100.5, low=99.5)
            for i in range(3)]  # entries 12:15, 12:30, 12:45
    selected, excluded, _, _ = select_windows(half, horizon_bars=1, config=cfg)
    assert not selected
    assert excluded["excluded_regime"] > 0
    assert all(window[0].start.hour < 12 for window in selected)


def test_regular_close_regime_still_excludes_1500_entries():
    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=["close"])
    selected, excluded, _, _ = select_windows(flat_session(), horizon_bars=1, config=cfg)
    assert excluded["excluded_regime"] == 3  # 15:00, 15:15, 15:30 entries
    assert all(window[0].start.hour < 15 for window in selected)


def test_open_regime_exclusion_keeps_the_close_hour_selectable():
    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=["open"])
    selected, _, _, _ = select_windows(flat_session(), horizon_bars=1, config=cfg)
    starts = {window[0].start.strftime("%H:%M") for window in selected}
    assert {"15:00", "15:15"} <= starts  # the close override needs an explicit "close"


def test_select_windows_excludes_the_full_open_regime_bucket():
    cfg = config_with(probability__bar_minutes=15,
                      probability__labels__exclude_regimes=["open"])
    selected, excluded, _, _ = select_windows(flat_session()[:8], horizon_bars=1,
                                              config=cfg)
    assert excluded["excluded_regime"] == 4  # 09:30, 09:45, 10:00, 10:15 entries
    starts = {window[0].start.strftime("%H:%M") for window in selected}
    assert starts == {"10:30", "10:45", "11:00"}


def test_label_forecast_requires_a_prior_completed_bar():
    forecast = forecast_payload(as_of=to_utc_iso(DAY.replace(hour=10, minute=0)))
    after = [bar("NVDA", DAY.replace(hour=10, minute=15), close=100.0, open_=100.0,
                 high=100.2, low=99.8),
             bar("NVDA", DAY.replace(hour=10, minute=30), close=100.0, open_=100.0,
                 high=100.2, low=99.8)]
    label = label_forecast("f1", forecast, after, config=config_with())
    assert label["unlabelable"] is True
    assert label["reason"] == "no_prior_bar"
    assert label["outcome"] is None
    assert label["realized_r"] is None
    assert label["effective_fill_price"] is None


def test_select_windows_counts_every_start_and_overlap():
    cfg = config_with(probability__bar_minutes=15)
    selected, excluded, valid, _ = select_windows(flat_session(), horizon_bars=4,
                                                  config=cfg)
    assert [window[0].start.strftime("%H:%M") for window in selected] == [
        "09:30", "10:30", "11:30", "12:30", "13:30", "14:30"]
    assert valid > len(selected)
    assert excluded["overlap"] > 0

    geometry = build_geometry(two_session_bars(), config_with(
        probability__bracket__sl_atr=1.0, probability__bracket__reward_risk=1.0,
        probability__bracket__min_sl_bp=50, probability__bracket__max_sl_bp=300,
        probability__bracket__horizon_bars=4))
    snapshot = base_rate_snapshot("NVDA", two_session_bars(), geometry, cfg)
    assert snapshot["valid_windows"] >= snapshot["independent_windows"]


def test_base_rate_snapshot_as_of_bounds_the_sample():
    cfg = config_with(probability__bracket__sl_atr=1.0,
                      probability__bracket__reward_risk=1.0,
                      probability__bracket__min_sl_bp=50,
                      probability__bracket__max_sl_bp=300,
                      probability__bracket__horizon_bars=1)
    geometry = build_geometry(two_session_bars(), cfg)
    as_of = DAY.replace(hour=16, minute=0)
    bounded = base_rate_snapshot("NVDA", two_session_bars(), geometry, cfg, as_of=as_of)
    first_only = base_rate_snapshot("NVDA", flat_session(), geometry, cfg, as_of=as_of)
    full = base_rate_snapshot("NVDA", two_session_bars(), geometry, cfg)
    assert bounded["distinct_days"] == 1
    assert bounded["independent_windows"] == first_only["independent_windows"]
    assert bounded["source_history_hash"] == first_only["source_history_hash"]
    assert bounded["source_history_hash"] != full["source_history_hash"]


def test_select_windows_rejects_non_positive_horizons():
    for horizon in (0, -1):
        with pytest.raises(ValueError, match="horizon_bars"):
            select_windows(flat_session(), horizon_bars=horizon, config=config_with())


def test_base_rate_gates_are_inclusive_at_the_boundary():
    bracket = dict(probability__bracket__sl_atr=1.0,
                   probability__bracket__reward_risk=1.0,
                   probability__bracket__min_sl_bp=50,
                   probability__bracket__max_sl_bp=300,
                   probability__bracket__horizon_bars=1)
    geometry = build_geometry(two_session_bars(), config_with(**bracket))
    probe = base_rate_snapshot("NVDA", two_session_bars(), geometry, config_with())
    n, days = probe["independent_windows"], probe["distinct_days"]
    assert n > 0

    exact = base_rate_snapshot("NVDA", two_session_bars(), geometry, config_with(
        **bracket, probability__calibration__min_independent_windows=n,
        probability__calibration__min_effective_days=days))
    assert exact["entry_blocked"] is False
    assert exact["gate_reasons"] == []

    windows_blocked = base_rate_snapshot("NVDA", two_session_bars(), geometry, config_with(
        **bracket, probability__calibration__min_independent_windows=n + 1,
        probability__calibration__min_effective_days=days))
    assert windows_blocked["entry_blocked"] is True
    assert any("independent_windows" in reason
               for reason in windows_blocked["gate_reasons"])

    days_blocked = base_rate_snapshot("NVDA", two_session_bars(), geometry, config_with(
        **bracket, probability__calibration__min_independent_windows=n,
        probability__calibration__min_effective_days=days + 1))
    assert days_blocked["entry_blocked"] is True
    assert any("effective_days" in reason for reason in days_blocked["gate_reasons"])


def test_horizon_recommendation_requires_per_ticker_gates():
    cfg = config_with(probability__calibration__min_independent_windows=15,
                      probability__calibration__min_effective_days=1)
    measurement = measure_horizons(
        {"NVDA": two_session_bars(), "AMD": two_session_bars()}, cfg, horizons=(4,))
    row = measurement["horizons"][0]
    assert row["independent_windows"] >= 15  # aggregate "clears"
    assert all(info["independent_windows"] < 15 for info in row["tickers"].values())
    text = horizon_recommendation(measurement)
    assert "per-ticker" in text


def test_horizon_recommendation_reports_the_cost_floor_blocker():
    cfg = config_with(probability__costs__entry_bp=50,
                      probability__costs__stop_exit_bp=100,
                      probability__costs__target_exit_bp=20,
                      probability__costs__time_exit_bp=40,
                      probability__bracket__max_cost_r=0.20,
                      probability__bracket__max_sl_bp=300)
    measurement = measure_horizons({"NVDA": two_session_variant(),
                                    "AMD": two_session_variant()}, cfg, horizons=(2, 4))
    assert all(info["status"] == "cost_floor_rejected"
               for row in measurement["horizons"] for info in row["tickers"].values())
    text = horizon_recommendation(measurement)
    assert "cost floor" in text
    assert "cold-start" not in text
