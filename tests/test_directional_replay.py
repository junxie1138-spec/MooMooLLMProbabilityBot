"""Read-only handoff tools: latest scan and chronological directional replay."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path

from helpers import DAY, config_with, session_bars
from moomoo_bot.bars import bar_record_id, bar_to_payload
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.probability.replay_directional import (DirectionalReplay,
                                                       load_bars_read_only)
from moomoo_bot.store.store import EvidenceStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CALENDAR = MarketCalendar()
PRICES = {"NVDA": 100.0, "AMD": 120.0, "SPY": 500.0}


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prior_sessions(today, count: int = 12):
    out = []
    day = today - timedelta(days=1)
    while len(out) < count:
        if CALENDAR.is_trading_day(day):
            out.append(day)
        day -= timedelta(days=1)
    return list(reversed(out))


def _config():
    return config_with(
        strategy__engine="probability",
        probability__enabled=True,
        orchestrator__research_cycle__enabled=False,
        universe__tickers=sorted(PRICES),
        probability__directional__contest_cutoff_et="15:30",
    )


def _scan(**overrides):
    payload = {
        "scan_id": "dirscan-test",
        "as_of": to_utc_iso(DAY.replace(hour=10, minute=45)),
        "session_date": "2026-11-16",
        "bar_end": to_utc_iso(DAY.replace(hour=10, minute=45)),
        "entry_bar_start": to_utc_iso(DAY.replace(hour=10, minute=45)),
        "deadline": to_utc_iso(DAY.replace(hour=11, minute=45)),
        "strategy_version": "directional-v1",
        "model_version": "directional-hist-v1",
        "config_hash": "deadbeefdeadbeef",
        "basket_provenance": {
            "baskets_hash": "cafebabecafebabe",
            "configured": ["low_vol", "high_vol", "broad_etf", "leveraged"],
            "enabled": ["low_vol", "high_vol", "broad_etf"],
            "ignored": ["leveraged"],
            "members": {"broad_etf": ["SPY"], "high_vol": ["NVDA", "AMD"]},
            "instrument_types": ["stock", "etf"],
            "distribution_families": {"low_vol": "stock", "high_vol": "stock",
                                      "broad_etf": "broad_etf"},
            "inverse_etfs": ["SQQQ"],
        },
        "status": "NO_EDGE",
        "first_blocking_reason": "ev_buffer: EV net 3.0 bp vs buffer 5.0 bp",
        "contest_cutoff_et": "15:30",
        "counts": {"universe": 3, "eligible": 2, "scored": 2,
                   "insufficient_history": 0, "executable": 0,
                   "short_blocked": 0, "entries_attempted": 0,
                   "submitted": 0, "filled": 0},
        "gates": {"exchange_open": "passed", "ev_buffer": "failed"},
        "rows": [
            {"ticker": "NVDA", "basket": "high_vol", "rank": 1,
             "estimate_status": "OK",
             "probabilities": {"p_up": 0.55, "p_down": 0.20, "p_flat": 0.25},
             "long": {"supported": False, "ev_net_bp": 3.0,
                      "ev_gross_bp": 10.0, "cost_bp": 7.0, "windows": 72,
                      "sessions": 12, "p_net_profit": 0.51},
             "short": {"supported": False, "ev_net_bp": None,
                       "ev_gross_bp": 1.0, "cost_bp": 7.0, "windows": 72,
                       "sessions": 12, "p_net_profit": 0.45},
             "gates": {"ev_buffer": "failed"},
             "first_blocking": "ev_buffer: EV net 3.0 bp vs buffer 5.0 bp",
             "reason": ""},
            {"ticker": "SPY", "basket": "broad_etf", "rank": 1,
             "estimate_status": "OK",
             "probabilities": {"p_up": 0.52, "p_down": 0.23, "p_flat": 0.25},
             "long": {"supported": True, "ev_net_bp": 24.0,
                      "ev_gross_bp": 33.5, "cost_bp": 9.5, "windows": 72,
                      "sessions": 12, "p_net_profit": 0.57},
             "short": {"supported": False, "ev_net_bp": None,
                       "ev_gross_bp": -33.0, "cost_bp": 9.5, "windows": 72,
                       "sessions": 12, "p_net_profit": 0.4},
             "gates": {"instrument_eligible": "passed", "inverse_etf": "passed"},
             "first_blocking": "exposure: weight after add",
             "reason": ""},
        ],
        "best_long": {"ticker": "NVDA", "supported": False, "ev_net_bp": 3.0,
                      "gross_bp": 10.0, "cost_bp": 7.0, "p_net_profit": 0.51,
                      "windows": 72, "sessions": 12,
                      "probabilities": {"p_up": 0.55, "p_down": 0.20,
                                        "p_flat": 0.25},
                      "fallback": "root", "reason": ""},
        "best_short": None,
        "selected_intent": None,
        "attempts": [],
        "fit": {"training_bars": 900, "pool": 3,
                "cutoff": to_utc_iso(DAY.replace(hour=10, minute=45))},
    }
    payload.update(overrides)
    return payload


def test_latest_scan_is_read_only_and_distinguishes_status(tmp_path, capsys):
    script = _load_script("latest_scan")
    empty_path = tmp_path / "empty.sqlite3"
    empty = EvidenceStore(str(empty_path))
    empty.close()
    assert script.main(["--store", str(empty_path)]) == 0
    assert "NO_SCAN" in capsys.readouterr().out

    path = tmp_path / "scan.sqlite3"
    st = EvidenceStore(str(path))
    st.append("directional_scan", _scan(), producer="test", subject="2026-11-16",
              effective_at=DAY.replace(hour=10, minute=45),
              recorded_at=DAY.replace(hour=10, minute=45), id="dirscan-test")
    st.close()
    size = path.stat().st_size

    assert script.main(["--store", str(path)]) == 0
    out = capsys.readouterr().out
    assert "Latest directional scan: NO_EDGE" in out
    assert "no permitted side's net EV cleared" in out
    assert "best long : NVDA" in out
    assert "first blocking reason: ev_buffer" in out
    assert "NVDA" in out and "insufficient=0" in out
    assert "SPY" in out and "broad_etf" in out
    assert "enabled=low_vol,high_vol,broad_etf" in out
    assert "ignored=leveraged" in out
    assert "types=stock,etf" in out
    assert path.stat().st_size == size  # read-only: no writes at all

    assert script.main(["--store", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scan"]["status"] == "NO_EDGE"
    assert payload["current"]["decision"] is None


def test_read_only_bar_loader_round_trips_recorded_bars(tmp_path):
    path = tmp_path / "bars.sqlite3"
    st = EvidenceStore(str(path))
    bars = session_bars("NVDA", DAY)
    for record in bars:
        st.append("bar", bar_to_payload(record, autype=1), producer="test",
                  subject="NVDA", effective_at=record.end, recorded_at=record.end,
                  id=bar_record_id("NVDA", record.end, 1))
    st.close()
    loaded = load_bars_read_only(path, ["NVDA"])
    assert len(loaded["NVDA"]) == len(bars)
    assert loaded["NVDA"][-1].end == bars[-1].end
    assert [bar.close for bar in loaded["NVDA"]] == [bar.close for bar in bars]


def test_replay_reports_simulated_fills_baselines_and_no_clean_holdout():
    sessions = _prior_sessions(DAY.date(), 12)
    bars = {}
    for ticker, price in PRICES.items():
        series = []
        for day in sessions:
            stamp = DAY.replace(year=day.year, month=day.month, day=day.day)
            series += session_bars(ticker, stamp, start=price, step=0.08,
                                   wiggle=0.002)
        series += session_bars(ticker, DAY, start=price, step=0.08, wiggle=0.002)
        bars[ticker] = series

    replay = DirectionalReplay(
        bars, config=_config(),
        instruments={"SPY": {"instrument_type": "etf"}})
    try:
        report = replay.run()
        scans = [record.payload for record in replay.replay.store.query(
            type="directional_scan", limit=100_000)]
    finally:
        replay.close()

    assert report["engine"] == "directional"
    assert report["bars"] > 0
    assert report["scans"]["scans"] > 0
    assert sum(report["scans"]["status_counts"].values()) == report["scans"]["scans"]
    assert report["scans"]["eligible_rows"] > 0
    assert report["scans"]["scored_rows"] > 0
    assert report["brier"]["n"] >= 1  # prior history exists for the last sessions
    # The real baskets.yaml classifies the recorded SPY bars as broad_etf, so the
    # replay scans an ETF row next to the stocks, with family-filtered history.
    assert any(
        row.get("ticker") == "SPY" and row.get("basket") == "broad_etf"
        and row.get("estimate_status") == "OK"
        for scan in scans for row in (scan.get("rows") or []))
    provenance = scans[-1]["basket_provenance"]
    assert "broad_etf" in provenance["enabled"]
    assert "leveraged" in provenance["configured"]
    assert "leveraged" in provenance["ignored"]
    assert provenance["instrument_types"] == ["stock", "etf"]
    assert report["execution_model"]["broker_connected"] is False
    assert report["execution_model"]["broker_fills"] == 0
    assert report["baselines"]["cash"]["return_pct"] == 0.0
    assert report["baselines"]["market_only"]["available"] is True
    assert report["baselines"]["top_ranked_longs"]["assumption"]
    assert report["holdout"]["declared"] is False
    assert "no clean holdout declared" in report["holdout"]["note"]
    assert report["segments"]["all"]["scans"]["scans"] == report["scans"]["scans"]
    assert "simulated" in report["limitation"]
    # Simulated P&L is derived from the runtime's managed trades only; a replay
    # without broker access cannot claim a broker fill.
    assert report["trades"]["total"] >= report["trades"]["closed"]
