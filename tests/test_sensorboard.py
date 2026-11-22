"""§8 sensor board: metric block, registry reconcile, hysteresis, full/proxy.

The board is a read model: nothing here changes membership or scoring.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from helpers import config_with, fake_session, store
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.types import IndexSnapshot, PlateInfo, ScreenRow
from moomoo_bot.clock import ET, now_utc
from moomoo_bot.sensorboard.board import build_full
from moomoo_bot.sensorboard.metrics import group_metrics, selectable_plate
from moomoo_bot.sensorboard.regime import _state, compute_regime
from moomoo_bot.sensorboard.registry import (build_registry, latest_registry,
                                             load_taxonomy)
from moomoo_bot.sensorboard.service import SensorBoardService

NOW = datetime(2026, 11, 16, 16, 35, tzinfo=ET)


def row(ticker: str, **kw) -> ScreenRow:
    values = dict(price=100.0, market_cap=5e10, turnover_usd=5e8,
                  range_pct=10.0, change_1d_pct=1.0, change_5d_pct=2.0,
                  change_20d_pct=4.0, change_60d_pct=8.0, ma20=95.0,
                  turnover_rate_1d=1.0, turnover_rate_5d=5.0,
                  amplitude_1d_pct=2.0, stock_type="STOCK")
    values.update(kw)
    return ScreenRow(ticker=ticker, **values)


def snap(ticker: str, change_5d: float = 1.0) -> IndexSnapshot:
    return IndexSnapshot(ticker=ticker, last_price=100.0, timestamp=now_utc(),
                         change_pct=0.5, change_5d_pct=change_5d,
                         change_20d_pct=2.0, change_60d_pct=3.0,
                         ma_pct={20: 1.0})


@pytest.fixture
def config():
    return config_with(sensorboard__registry__min_plates=1,
                       sensorboard__screen__min_rows=2)


def test_no_60d_history_is_flagged_but_not_blocking():
    metrics = group_metrics([row("A", change_60d_pct=None), row("B"), row("C"),
                             row("D"), row("E")], expected=5)
    assert "no_60d_history" in metrics["data_quality_flags"]
    assert selectable_plate(metrics, min_tradable=3, monitor_only=False) is True
    assert selectable_plate(metrics, min_tradable=3, monitor_only=True) is False


def test_partial_breadth_and_thin_plates_are_not_selectable():
    partial = group_metrics([row("A"), row("B")], expected=5)
    assert partial["data_quality"] == "partial_breadth"
    assert selectable_plate(partial, min_tradable=3, monitor_only=False) is False
    thin = group_metrics([row("A"), row("B")], expected=None)
    assert thin["data_quality"] == "thin"


def test_missing_cap_and_missing_returns_are_flagged_not_zero():
    metrics = group_metrics([row("A", market_cap=None, change_5d_pct=None),
                             row("B", market_cap=None)], expected=2)
    assert "missing_cap" in metrics["data_quality_flags"]
    assert metrics["cap_weight_return_5"] is None
    assert metrics["rel_5d"] is None


def test_registry_reconciles_live_plates_with_taxonomy():
    taxonomy = load_taxonomy(config_with())
    live = [PlateInfo(code="US.LIST2015", plate_id="LIST2015", name="Semiconductors"),
            PlateInfo(code="US.LIST9999", plate_id="LIST9999", name="Brand New Plate")]
    payload = build_registry(
        live=live, members={"US.LIST2015": ["NVDA", "AMD"], "US.LIST9999": ["XYZ"]},
        taxonomy=taxonomy, prior=None, now=NOW)
    plates = {p["name"]: p for p in payload["plates"]}
    assert plates["Semiconductors"]["sector"] == "Technology"
    assert plates["Brand New Plate"]["sector"] == "Other"
    assert payload["ticker_sector"]["NVDA"] == "Technology"
    assert "XYZ" not in payload["ticker_sector"]
    assert "Semiconductors" not in payload["missing_live"]
    assert "Shell Companies" in [
        p["name"] for p in payload["plates"] if p["monitor_only"]]
    again = build_registry(
        live=live, members={"US.LIST2015": ["NVDA", "AMD"], "US.LIST9999": ["XYZ"]},
        taxonomy=taxonomy, prior=payload, now=NOW)
    assert again["removed"] == []


def test_regime_needs_history_and_holds_state_inside_exit_band():
    day_one = compute_regime(macros={"SPY": {"ret_5d": 1.0}, "TLT": {"ret_5d": -1.0},
                                     "HYG": {"ret_5d": 0.5}},
                             sectors={"Technology": {"rel_5d": 0.4}},
                             breadth=0.1, prior=None)
    assert day_one["label"] == "neutral"
    assert day_one["z"]["vol"] is None
    assert day_one["raw"]["vol"] is None  # no VIX leg is unknown, not zero
    assert _state(0.7, "risk_on", 1.0, 0.5) == "risk_on"
    assert _state(0.3, "risk_on", 1.0, 0.5) == "neutral"
    assert _state(-0.7, "risk_off", 1.0, 0.5) == "risk_off"


def test_breadth_axis_is_pool_share_above_ma20(config):
    rows = [row(f"A{i}", price=110.0, ma20=100.0) for i in range(100)]
    rows.append(row("B0", price=90.0, ma20=100.0))
    registry = {
        "registry_hash": "r",
        "ticker_sector": {**{f"A{i}": "Technology" for i in range(100)},
                          "B0": "Health Care"},
        "plates": [
            {"name": "TechPlate", "sector": "Technology", "members": [f"A{i}" for i in range(100)]},
            {"name": "HealthPlate", "sector": "Health Care", "members": ["B0"]},
        ],
    }
    screen = type("Screen", (), {"rows": tuple(rows), "pages": 1, "complete": True})()
    board = build_full(now=NOW, screen=screen, registry=registry, themes_cfg={},
                       etfs_cfg={}, snapshots=[snap("SPY")], prior=None, config=config)
    # 100 of 101 rows above MA20; sector-averaging would read 0.0 here
    assert board.payload["regime"]["raw"]["breadth"] == pytest.approx(
        2 * (100 / 101 - 0.5), abs=1e-3)


def _broker():
    session, fake = fake_session()
    fake.set_index_snapshot(snap("SPY", 2.0))
    fake.set_index_snapshot(snap("VIX", -1.0))
    fake.set_index_snapshot(snap("VIX3M", -0.5))
    fake.set_industry_plates(
        [PlateInfo(code="US.LIST2015", plate_id="LIST2015", name="Semiconductors")],
        {"US.LIST2015": ["NVDA", "AMD", "MU"]})
    fake.set_screen_rows([
        row("NVDA", change_5d_pct=5.0, turnover_usd=2e9),
        row("AMD", change_5d_pct=3.0, turnover_usd=1e9),
        row("MU", change_5d_pct=4.0, turnover_usd=8e8, change_60d_pct=None),
        row("SPY", change_5d_pct=2.0),
    ])
    return session, fake


def _baskets(tmp_path):
    path = tmp_path / "baskets.yaml"
    path.write_text("baskets:\n  broad_etf:\n    tickers: [SPY]\n", encoding="utf-8")
    return BasketManager(path)


def test_full_refresh_stores_a_board_and_proxy_carries_industries(tmp_path):
    session, _ = _broker()
    evidence = store()
    service = SensorBoardService(session, evidence, config_with(
        sensorboard__registry__min_plates=1, sensorboard__screen__min_rows=2),
        _baskets(tmp_path), now=lambda: NOW)
    board = service.refresh("full", now=NOW)
    assert board is not None
    payload = board.payload
    assert payload["mode"] == "full"
    assert payload["coverage"]["screen_rows"] == 4
    assert payload["industries"]["Semiconductors"]["n_reported"] == 3
    assert payload["sectors"]["Technology"]["n_reported"] == 3
    assert board.pool["NVDA"]["selectable"] is True
    stored = evidence.query(type="sensor_snapshot")
    assert stored[0].payload["board_hash"] == payload["board_hash"]

    proxy = service.refresh("proxy", now=NOW + timedelta(hours=1))
    assert proxy is not None
    assert proxy.payload["mode"] == "proxy"
    assert proxy.payload["industries"] == payload["industries"]
    assert proxy.payload["coverage"]["industries_stale_minutes"] == 60.0
    assert proxy.payload["coverage"]["screen_pages"] == 0
    assert proxy.payload["board_hash"] != payload["board_hash"]


def test_thin_screen_keeps_the_prior_board(tmp_path):
    session, _ = _broker()
    evidence = store()
    service = SensorBoardService(session, evidence, config_with(
        sensorboard__registry__min_plates=1, sensorboard__screen__min_rows=10),
        _baskets(tmp_path), now=lambda: NOW)
    assert service.refresh("full", now=NOW) is None
    assert evidence.query(type="sensor_snapshot") == []
    assert latest_registry(evidence) is not None  # registry still swept


def test_full_board_hash_is_stable_for_identical_inputs(config):
    registry = build_registry(
        live=[PlateInfo(code="US.LIST2015", plate_id="LIST2015", name="Semiconductors")],
        members={"US.LIST2015": ["NVDA", "AMD", "MU"]},
        taxonomy=load_taxonomy(config), prior=None, now=NOW)
    screen = type("Screen", (), {"rows": tuple([
        row("NVDA", change_5d_pct=5.0), row("AMD", change_5d_pct=3.0),
        row("MU", change_5d_pct=4.0)]), "pages": 1, "complete": True})()
    args = dict(now=NOW, screen=screen, registry=registry,
                themes_cfg={"ai": ("NVDA", "AMD")},
                etfs_cfg={}, snapshots=[snap("SPY", 2.0)], prior=None, config=config)
    assert build_full(**args).payload["board_hash"] == build_full(**args).payload["board_hash"]


def test_incomplete_registry_sweep_keeps_the_prior(tmp_path):
    session, _ = _broker()
    evidence = store()
    service = SensorBoardService(session, evidence, config_with(
        sensorboard__registry__min_plates=1, sensorboard__screen__min_rows=2),
        _baskets(tmp_path), now=lambda: NOW)
    assert service.refresh("full", now=NOW) is not None
    first = evidence.latest("plate_registry", "US").id
    assert service._sweep_registry(NOW + timedelta(hours=8)) is None
    assert evidence.latest("plate_registry", "US").id == first


def test_empty_membership_sweep_keeps_the_prior(tmp_path):
    session, fake = _broker()
    evidence = store()
    service = SensorBoardService(session, evidence, config_with(
        sensorboard__registry__min_plates=1, sensorboard__screen__min_rows=2),
        _baskets(tmp_path), now=lambda: NOW)
    assert service.refresh("full", now=NOW) is not None
    first = evidence.latest("plate_registry", "US").id
    fake.set_industry_plates(
        [PlateInfo(code="US.LIST2015", plate_id="LIST2015", name="Semiconductors")],
        {"US.LIST2015": []})
    assert service._sweep_registry(NOW + timedelta(hours=8)) is None
    assert evidence.latest("plate_registry", "US").id == first
