"""shadow-v1 regressions: post-decision entry, pre-entry barrier exclusion,
timeout payoffs, cost accounting, and lineage deduplication.

The source store is a temp file written once with the real EvidenceStore and
then read only through ShadowSource (sqlite mode=ro), matching the operator
path.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from moomoo_bot.bars import bar_record_id, bar_to_payload
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.probability.shadow import (
    BAR_ENTRY,
    QUOTE_ENTRY,
    ShadowParams,
    ShadowSource,
    TimeoutEstimate,
    TimeoutIndex,
    collect_decisions,
    measure_decision,
    render_markdown,
    run_shadow_report,
)
from moomoo_bot.store.store import EvidenceStore

from helpers import bar, config_with, session_bars

DAY = datetime(2026, 11, 16, tzinfo=ET)          # Monday, full session
SESSION = "2026-11-16"
RANK_END = datetime(2026, 11, 16, 10, 30, tzinfo=ET)
SWEEP = datetime(2026, 11, 16, 10, 30, 5, tzinfo=ET)
READY = datetime(2026, 11, 16, 10, 36, tzinfo=ET)   # forecast persisted (lower bound)
QUOTE_AT = datetime(2026, 11, 16, 10, 36, 15, tzinfo=ET)
PARTIAL_END = datetime(2026, 11, 16, 10, 45, tzinfo=ET)  # bar containing the quote
PATH_START = datetime(2026, 11, 16, 10, 45, tzinfo=ET)   # first full bar after quote

FLAT = {"open_": 100.0, "close": 100.0, "high": 100.2, "low": 99.8}


class FixedIndex:
    """Timeout estimate stub for label/cost tests (index behaviour is tested
    separately against real bars)."""

    def __init__(self, mean_gross_bp: float = 0.0, samples: int = 40):
        self._value = TimeoutEstimate(
            mean_gross_bp=mean_gross_bp, samples=samples, source="ticker",
            horizon_bars=4, covered_until="2026-11-13T20:45:00.000000+00:00")

    def estimate(self, *_args, **_kwargs) -> TimeoutEstimate:
        return self._value


def _bars(ticker: str = "JNJ", updates: dict[str, dict] | None = None):
    updates = updates or {}
    out = []
    for item in session_bars(ticker, DAY):
        key = item.end.astimezone(ET).strftime("%H:%M")
        out.append(bar(ticker, item.end, **updates[key])
                   if key in updates else item)
    return out


def _append_bars(st: EvidenceStore, ticker: str, bars) -> None:
    for item in bars:
        st.append("bar", bar_to_payload(item, autype=1), producer="bar_recorder",
                  effective_at=item.end, recorded_at=item.end, subject=ticker,
                  id=bar_record_id(ticker, item.end, 1))


def _payload(ticker: str = "JNJ", *, as_of: datetime = READY,
             action: str = "no-action", gates=()) -> dict:
    return {
        "ticker": ticker,
        "as_of": to_utc_iso(as_of),
        "rank": 1,
        "percentile": 0.99,
        "basket": "high_vol",
        "session_date": SESSION,
        "leaderboard_row": {"bar_end": to_utc_iso(RANK_END)},
        "sl_bp": 100.0,
        "tp_bp": 150.0,
        "horizon_bars": 4,
        "horizon_minutes": 60,
        "reward_risk": 1.5,
        "adjustment_epoch": 0,
        "cost_snapshot": {"entry_bp": 5.5, "target_exit_bp": 2.0,
                          "stop_exit_bp": 10.0, "time_exit_bp": 4.0,
                          "source": "configured"},
        "parsed_answers": {"long_bracket": {
            "probs": {"target_first": 0.40, "stop_first": 0.30, "neither": 0.30}}},
        "base_rates": {"probabilities": {
            "target_first": 0.40, "stop_first": 0.30, "neither": 0.30}},
        "calibration_weights": {"w_model": 0.5},
        "ev_raw_r": 0.0,
        "ev_base_r": 0.0,
        "ev_calibrated_r": 0.0,
        "gate_trace": list(gates),
        "action": action,
    }


def _write_decision(path: Path, bars, *, ticker: str = "JNJ",
                    quote_price: float | None = 100.0,
                    as_of: datetime = READY, sweep: datetime = SWEEP) -> None:
    st = EvidenceStore(path)
    try:
        _append_bars(st, ticker, bars)
        if quote_price is not None:
            st.append(
                "quote",
                {"source": "moomoo_quote", "tickers": [ticker],
                 "event_type": "quote", "is_official": True,
                 "title": f"{ticker} quote", "price": quote_price,
                 "volume": 1000.0, "quote_type": "unknown", "normalized": ""},
                producer="portfolio_state", effective_at=QUOTE_AT,
                recorded_at=QUOTE_AT, subject=ticker)
        initial_id = st.append(
            "forecast", _payload(ticker, as_of=as_of),
            producer="probability_forecaster", subject=ticker,
            recorded_at=as_of, effective_at=as_of)
        st.append(
            "forecast",
            {**_payload(ticker, as_of=as_of), "action": "no-action",
             "gate_trace": [{"gate": "min_edge", "passed": False,
                             "reason": "edge below floor"}]},
            producer="probability_policy", subject=ticker,
            recorded_at=sweep, effective_at=sweep, supersedes=initial_id)
    finally:
        st.close()


def _measure(path: Path, *, index=None):
    source = ShadowSource(path)
    try:
        collected = collect_decisions(source, start=SESSION, end=SESSION)
        assert len(collected["decisions"]) == 1
        return measure_decision(
            source, collected["decisions"][0], config=config_with(),
            calendar=MarketCalendar(),
            params=ShadowParams(min_timeout_samples=1),
            index=index or FixedIndex())
    finally:
        source.close()


# -- entry timing ---------------------------------------------------------------


def test_quote_entry_starts_after_the_partial_bar(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    _write_decision(path, _bars(updates={
        "11:00": FLAT, "11:15": FLAT, "11:30": FLAT, "11:45": FLAT}))
    row = _measure(path)
    assert row["entry"]["status"] == "ok"
    assert row["entry"]["source"] == QUOTE_ENTRY
    assert row["entry"]["price"] == 100.0
    assert row["entry"]["observed_at"] == to_utc_iso(QUOTE_AT)
    # the quote lands inside the 10:30-10:45 bar; the outcome path may not use
    # that bar's highs/lows, so it starts at the next full bar
    assert row["entry"]["partial_bar"]["bar_end"] == to_utc_iso(PARTIAL_END)
    assert row["entry"]["path_start"] == to_utc_iso(PATH_START)
    assert row["label"]["status"] == "scored"
    assert row["label"]["path"][0]["start"] == to_utc_iso(PATH_START)
    assert row["timeline"]["decision_ready_at"] == to_utc_iso(READY)
    assert row["timeline"]["sweep_started_at"] == to_utc_iso(SWEEP)
    assert row["timeline"]["ranking_bar_end"] == to_utc_iso(RANK_END)
    assert "policy_record_recorded_at_precedes_forecast_completion" \
        in row["timeline"]["notes"]
    # the shipped labeler would have entered at the pre-decision 10:30 close
    legacy = row["old"]["legacy_entry"]
    assert legacy["bar_end"] == to_utc_iso(RANK_END)
    assert legacy["minutes_before_ready"] == 6.0


def test_barrier_touched_before_entry_is_excluded(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    # quote at 10:36:15 sits inside this bar; its low already crossed a
    # 99.0 stop (100bp under the entry), but that happened before entry
    _write_decision(path, _bars(updates={
        "10:45": {"open_": 100.0, "close": 100.0, "high": 100.4, "low": 90.0},
        "11:00": FLAT, "11:15": FLAT, "11:30": FLAT, "11:45": FLAT}))
    row = _measure(path)
    barrier = row["entry"]["pre_entry_barrier"]
    assert barrier["bar_end"] == to_utc_iso(PARTIAL_END)
    assert barrier["low"] == 90.0
    assert barrier["stop_level"] == pytest.approx(99.0)
    assert barrier["stop_touched_before_entry"] is True
    assert barrier["target_touched_before_entry"] is False
    assert barrier["excluded_from_outcome"] is True
    # excluding that bar is what keeps the label a timeout instead of a stop
    assert row["label"]["outcome"] == "neither"
    assert row["label"]["exit_price"] == 100.0


def test_missing_quote_falls_back_to_the_next_bar_open(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    _write_decision(path, _bars(updates={
        "11:00": {"open_": 100.25, "close": 100.25, "high": 100.4, "low": 100.1},
        "11:15": FLAT, "11:30": FLAT, "11:45": FLAT}), quote_price=None)
    row = _measure(path)
    assert row["entry"]["status"] == "ok"
    assert row["entry"]["source"] == BAR_ENTRY
    assert row["entry"]["price"] == 100.25
    assert row["entry"]["observed_at"] == to_utc_iso(PATH_START)
    assert row["entry"]["delay_seconds"] == 540.0  # 10:36 -> 10:45
    assert row["label"]["path"][0]["start"] == to_utc_iso(PATH_START)
    # timeout exits at the horizon close, measured from the bar-open entry
    assert row["label"]["outcome"] == "neither"
    assert row["label"]["exit_price"] == 100.0
    assert row["label"]["gross_bp"] == pytest.approx(-24.9377, abs=1e-3)


def test_insufficient_pre_close_time_is_unscorable(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    late = datetime(2026, 11, 16, 15, 20, tzinfo=ET)
    _write_decision(path, _bars(), quote_price=None,
                    as_of=late, sweep=datetime(2026, 11, 16, 15, 15, 5, tzinfo=ET))
    row = _measure(path)
    assert row["entry"]["status"] == "ok"
    assert row["entry"]["source"] == BAR_ENTRY
    assert row["label"]["status"] == "unscorable"
    assert row["label"]["reason"] == "insufficient_pre_close_time"
    assert row["shadow_ev"] is None


# -- timeout and costs ----------------------------------------------------------


def test_timeout_positive_exits_at_the_horizon_price(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    _write_decision(path, _bars(updates={
        "11:00": FLAT, "11:15": FLAT, "11:30": FLAT,
        "11:45": {"open_": 100.0, "close": 101.0, "high": 101.0, "low": 100.0}}))
    row = _measure(path)
    assert row["label"]["outcome"] == "neither"
    assert row["label"]["exit_price"] == 101.0
    assert row["label"]["gross_bp"] == pytest.approx(100.0)
    # entry 5.5 + time exit 4.0, charged once
    assert row["label"]["cost_bp"] == pytest.approx(9.5)
    assert row["label"]["realized_r"] == pytest.approx(0.905)


def test_timeout_negative_exits_at_the_horizon_price(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    # low stays above the 99.0 stop, so this is a timeout, not a stop
    _write_decision(path, _bars(updates={
        "11:00": FLAT, "11:15": FLAT, "11:30": FLAT,
        "11:45": {"open_": 100.0, "close": 99.2, "high": 100.0, "low": 99.1}}))
    row = _measure(path)
    assert row["label"]["outcome"] == "neither"
    assert row["label"]["exit_price"] == 99.2
    assert row["label"]["gross_bp"] == pytest.approx(-80.0)
    assert row["label"]["cost_bp"] == pytest.approx(9.5)
    assert row["label"]["realized_r"] == pytest.approx(-0.895)


@pytest.mark.parametrize("updates,outcome,cost,r", [
    ({"11:00": {"open_": 100.0, "close": 101.6, "high": 101.6, "low": 100.0},
      "11:15": FLAT, "11:30": FLAT, "11:45": FLAT},
     "target_first", 7.5, 1.425),
    ({"11:00": {"open_": 100.0, "close": 99.5, "high": 100.0, "low": 98.9},
      "11:15": FLAT, "11:30": FLAT, "11:45": FLAT},
     "stop_first", 15.5, -1.155),
])
def test_cost_accounting_per_outcome(tmp_path, updates, outcome, cost, r):
    path = tmp_path / "evidence.sqlite3"
    _write_decision(path, _bars(updates=updates))
    row = _measure(path)
    label = row["label"]
    assert label["outcome"] == outcome
    assert label["cost_bp"] == pytest.approx(cost)
    assert label["realized_r"] == pytest.approx(r)
    # no spread is charged twice: target gross is exactly tp_bp, stop exactly -sl_bp
    assert label["gross_bp"] == pytest.approx(150.0 if outcome == "target_first" else -100.0)


def test_shadow_ev_prices_the_timeout_at_its_horizon_return(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    _write_decision(path, _bars(updates={
        "11:00": FLAT, "11:15": FLAT, "11:30": FLAT, "11:45": FLAT}))
    row = _measure(path, index=FixedIndex(mean_gross_bp=25.0, samples=40))
    shadow = row["shadow_ev"]
    assert shadow["payoffs_bp"]["timeout_bp"] == pytest.approx(15.5)
    assert shadow["payoffs_bp"]["old_timeout_bp"] == pytest.approx(-9.5)
    # 0.4*142.5 + 0.3*(-115.5) + 0.3*15.5 = 27.0bp = 0.27R on a 100bp stop
    assert shadow["ev_calibrated_r"] == pytest.approx(0.27)
    assert shadow["timeout"]["source"] == "ticker"
    assert shadow["timeout"]["samples"] == 40
    # the current policy's stored EV stays available for comparison
    assert row["old"]["ev_calibrated_r"] == 0.0


def test_timeout_estimate_never_uses_the_cases_own_window(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    st = EvidenceStore(path)
    try:
        # flat Friday: every selected window has a zero timeout return
        prior = session_bars("JNJ", datetime(2026, 11, 13, tzinfo=ET),
                             step=0.0, wiggle=0.0)
        _append_bars(st, "JNJ", prior)
        # decision day drifts up; its windows all close after readiness at 10:36
        today = session_bars("JNJ", DAY, step=0.5, wiggle=0.0001)
        _append_bars(st, "JNJ", today)
    finally:
        st.close()
    source = ShadowSource(path)
    try:
        index = TimeoutIndex(source, config_with(), MarketCalendar(),
                             ShadowParams(min_timeout_samples=1))
        estimate = index.estimate("JNJ", READY, 4, 100.0, 150.0)
    finally:
        source.close()
    assert estimate is not None
    assert estimate.source == "ticker"
    assert estimate.samples == 6              # the six prior-day windows
    assert estimate.mean_gross_bp == pytest.approx(0.0)
    assert estimate.covered_until < to_utc_iso(READY)


# -- lineage and report ---------------------------------------------------------


def test_initial_forecast_and_policy_record_count_as_one_decision(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    st = EvidenceStore(path)
    try:
        for ticker in ("JNJ", "AAPL"):
            initial_id = st.append("forecast", _payload(ticker),
                                   producer="probability_forecaster",
                                   subject=ticker, recorded_at=RANK_END,
                                   effective_at=RANK_END)
            st.append("forecast", {**_payload(ticker), "action": "no-action"},
                      producer="probability_policy", subject=ticker,
                      recorded_at=SWEEP, effective_at=SWEEP,
                      supersedes=initial_id)
        # a third initial forecast without a policy record is pending, not a
        # second decision
        st.append("forecast", _payload("MSFT"),
                  producer="probability_forecaster", subject="MSFT",
                  recorded_at=RANK_END, effective_at=RANK_END)
    finally:
        st.close()

    source = ShadowSource(path)
    try:
        collected = collect_decisions(source, start=SESSION, end=SESSION)
    finally:
        source.close()
    assert collected["initial_count"] == 3
    assert collected["policy_count"] == 2
    assert collected["pending"] == 1
    assert collected["orphan_policies"] == 0
    assert [row.ticker for row in collected["decisions"]] == ["AAPL", "JNJ"]

    report = run_shadow_report(
        store_path=path, config=config_with(), start=SESSION, end=SESSION)
    assert report["summary"]["decisions"] == 2
    assert report["summary"]["initial_forecast_records"] == 3
    assert report["summary"]["policy_records"] == 2
    assert report["summary"]["pending_without_policy_record"] == 1
    markdown = render_markdown(report)
    assert "3 initial forecast records and 2 policy records collapse to 2" in markdown
