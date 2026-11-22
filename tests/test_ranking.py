"""P4 tests: composite, smoothing, within-basket rank, persistence, the hole a
blocked top-5 name leaves, and the read-only store-backed view.

The stub feature source below is deliberately monotonic in one knob so the
expected composite is hand-computable against the SHIPPED config numbers:

    high_vol conformity(s) = 75s + 25     momentum(s) = 50s + 46
    composite(s) = .455*conf + .545*mom = 61.375s + 36.445  (news is not weighted)
"""

from __future__ import annotations

import importlib.util
import json
from dataclasses import replace
from datetime import timedelta

import pytest
import yaml

from helpers import (DAY, REPO_ROOT, Clock, add_news, bar, config_with, fake_session,
                     real_config, session_bars, store)
from moomoo_bot.bars import BarRecorder
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.types import AccountInfo, InstrumentInfo, Quote
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import parse_utc, to_utc_iso
from moomoo_bot.features import IntradayFeatures
from moomoo_bot.operator import TelegramNotifier
from moomoo_bot.portfolio import PortfolioSnapshot
from moomoo_bot.ranking import (COMPONENTS, Leaderboard, composite, consecutive_top,
                                format_table, latest_rows, smooth, summary)
from moomoo_bot.scoring import NewsVelocity
from moomoo_bot.store.store import EvidenceStore

NOW = DAY.replace(hour=11, minute=15)  # midday regime, bars already complete

BASKETS = {
    "version": 1,
    "baskets": {
        "broad_etf": {"label": "ETFs", "tickers": ["SPY", "QQQ"]},
        "high_vol": {"label": "Growth",
                     "tickers": ["NVDA", "AMD", "TSLA", "MU", "GOOGL", "AVGO", "PLTR"]},
        "leveraged": {"label": "Leveraged", "tickers": ["TQQQ"]},
    },
    "labels": {
        "SPY": {"sector": "broad_market", "theme": "us_large_cap"},
        "QQQ": {"sector": "broad_market", "theme": "us_tech"},
        "NVDA": {"sector": "semiconductors", "theme": "ai_hardware"},
        "AMD": {"sector": "semiconductors", "theme": "ai_hardware"},
        "MU": {"sector": "semiconductors", "theme": "memory"},
        "AVGO": {"sector": "semiconductors", "theme": "ai_hardware"},
        "TSLA": {"sector": "consumer_discretionary", "theme": "ev"},
        "GOOGL": {"sector": "communication_services", "theme": "mega_cap_tech"},
        "PLTR": {"sector": "technology", "theme": "ai_software"},
        "TQQQ": {"sector": "leveraged", "theme": "nasdaq_3x"},
    },
    "etf_holdings": {
        "SPY": {"as_of": "2026-11-16", "coverage": 0.30,
                "weights": {"NVDA": 0.07, "AMD": 0.02}},
    },
}

STRENGTH = {"NVDA": 0.95, "AMD": 0.85, "TSLA": 0.75, "MU": 0.65, "GOOGL": 0.55,
            "AVGO": 0.45, "PLTR": 0.35, "SPY": 0.50, "QQQ": 0.30, "TQQQ": 0.90}
ORDER = ["NVDA", "AMD", "TSLA", "MU", "GOOGL", "AVGO", "PLTR"]
ETFS = {"SPY", "QQQ", "TQQQ"}


def composite_of(s: float) -> float:
    return 61.375 * s + 36.445


class StubFeatures:
    """IntradayFeatures.compute's payload shape, driven by one strength knob."""

    def __init__(self, strengths: dict[str, float] | None = None, bar_end=NOW):
        self.strengths = dict(STRENGTH if strengths is None else strengths)
        self.bar_end = bar_end

    def for_ticker(self, ticker: str, *, now=None, limit: int = 400) -> dict:
        now = now or self.bar_end
        s = self.strengths.get(ticker, 0.5)
        features = {
            "atr": 1.0, "atr_pct": 0.006 + s * 0.019, "vwap": 100.0,
            "vwap_distance_atr": s * 2.0, "vwap_adherence": 0.3 + s * 0.5,
            "rvol": 1.0 + s * 1.5,
            "roc": {"1": s * 0.01, "2": s * 0.01, "3": s * 0.01},
            "vol_profile": {}, "last_close": 100.0, "bar_volume": 1_000_000.0,
            "session_bar_count": 3,
        }
        return {"ticker": ticker, "as_of": to_utc_iso(now),
                "bar_end": to_utc_iso(self.bar_end),
                "session_date": self.bar_end.date().isoformat(), "regime": "midday",
                "features": features, "degraded": [],
                "inputs": {"bar_count": 3, "session_bar_count": 3, "atr_window": 14,
                           "adjusted_source": "kline_autype"}}


class Env:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def make_snapshot(tickers, now, *, prices=None):
    prices = prices or {}
    return PortfolioSnapshot(
        as_of=now, state_version=1,
        account=AccountInfo(cash=100_000.0, equity=100_000.0,
                            buying_power=100_000.0, market_val=0.0),
        positions=(), open_orders=(),
        quotes={t: Quote(t, prices.get(t, 100.0), 1_000_000.0, now) for t in tickers},
        instruments={t: InstrumentInfo(t, "etf" if t in ETFS else "stock", 1e10,
                                       "NORMAL", False, 1, now) for t in tickers})


def seed_bars(recorder, tickers, now, *, volume=1_000_000.0):
    for ticker in tickers:
        recorder.record(ticker, [bar(ticker, now - timedelta(minutes=15 * i),
                                     close=100.0, volume=volume) for i in (2, 1, 0)],
                        now=now)


def make_env(tmp_path, *, cfg=None, baskets=None, strengths=None, now=NOW,
             real_features=False, path=None, seed=True):
    st = EvidenceStore(path) if path is not None else store()
    cfg = cfg or config_with()
    bpath = tmp_path / "baskets.yaml"
    bpath.write_text(yaml.safe_dump(baskets or BASKETS, sort_keys=False), encoding="utf-8")
    manager = BasketManager(bpath)
    clock = Clock(now)
    session, fake = fake_session(FakeBroker(now=clock))
    recorder = BarRecorder(st, session, cfg, MarketCalendar(), now=clock)
    tickers = manager.current().tickers()
    if seed:
        seed_bars(recorder, tickers, clock())
    features = (IntradayFeatures(cfg, recorder, now=clock) if real_features
                else StubFeatures(strengths, bar_end=clock()))
    alerts: list[str] = []
    board = Leaderboard(st, cfg, manager, recorder, features,
                        NewsVelocity(st, cfg, now=clock), now=clock, alert=alerts.append)
    return Env(store=st, config=cfg, baskets=manager, clock=clock, recorder=recorder,
               features=features, leaderboard=board, alerts=alerts, tickers=tickers,
               snapshot=make_snapshot(tickers, clock()), fake=fake, path=path)


def advance(env, minutes=15):
    now = env.clock.advance(minutes=minutes)
    for ticker in env.tickers:
        env.recorder.record(ticker, [bar(ticker, now, close=100.0, volume=1_000_000.0)],
                            now=now)
    if isinstance(env.features, StubFeatures):
        env.features.bar_end = now
    env.snapshot = make_snapshot(env.tickers, now)
    return now


def refresh(env, **kw):
    kw.setdefault("snapshot", env.snapshot)
    return env.leaderboard.refresh(**kw)


def by_ticker(rows):
    return {r.ticker: r for r in rows}


def cli_module():
    spec = importlib.util.spec_from_file_location(
        "leaderboard_cli", REPO_ROOT / "scripts" / "leaderboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- pure composite / smoothing / persistence helpers -------------------------


def test_composite_renormalizes_over_the_components_that_scored():
    raw, used, missing = composite({"conformity": 80.0, "news": None, "momentum": 40.0},
                                   "high_vol", real_config())
    assert missing == ["news"]
    assert used == {"conformity": 0.455, "momentum": 0.545}
    assert raw == pytest.approx((80 * 0.455 + 40 * 0.545) / 1.0)


def test_composite_is_none_when_nothing_scored():
    raw, used, missing = composite(dict.fromkeys(COMPONENTS), "high_vol", real_config())
    assert raw is None and used == {}
    assert missing == list(COMPONENTS)


def test_zero_weight_component_is_dropped_not_averaged_in():
    cfg = config_with(leaderboard__weights__high_vol__news=0.0)
    raw, used, missing = composite({"conformity": 80.0, "news": 100.0, "momentum": 40.0},
                                   "high_vol", cfg)
    assert missing == [] and "news" not in used
    assert raw == pytest.approx((80 * 0.455 + 40 * 0.545) / 1.0)


def test_smooth_median_and_ema():
    values = [72.925, 49.3, 62.8]
    assert smooth(values) == pytest.approx(62.8)
    assert smooth(values, method="ema", alpha=0.5) == pytest.approx(61.95625)
    assert smooth([]) is None
    assert smooth([5.0]) == 5.0


def test_consecutive_top_breaks_at_the_first_miss():
    prior = [{"top_n": True}, {"top_n": False}, {"top_n": True}]
    assert consecutive_top(prior, True) == 2
    assert consecutive_top(prior, False) == 0
    assert consecutive_top([], True) == 1
    assert consecutive_top([{"top_n": True}] * 4, True) == 5


# -- ranking ------------------------------------------------------------------


def test_ranks_and_percentiles_are_within_basket(tmp_path):
    env = make_env(tmp_path)
    rows = refresh(env)
    growth = sorted([r for r in rows if r.basket == "high_vol"], key=lambda r: r.rank)
    assert [r.ticker for r in growth] == ORDER
    assert [r.rank for r in growth] == list(range(1, 8))
    assert growth[0].percentile == 100.0 and growth[-1].percentile == 0.0
    etfs = [r for r in rows if r.basket == "broad_etf"]
    assert sorted(r.rank for r in etfs) == [1, 2]
    # the ETF pair is ranked against itself, never against the growth names
    assert sorted(r.percentile for r in etfs) == [0.0, 100.0]
    assert all(r.regime == "midday" for r in rows if r.score is not None)


def test_only_the_top_five_are_flagged(tmp_path):
    rows = refresh(make_env(tmp_path))
    assert sorted(r.ticker for r in rows if r.top_n) == sorted(
        ORDER[:5] + ["SPY", "QQQ", "TQQQ"])
    tail = by_ticker(rows)
    assert tail["AVGO"].rank == 6 and not tail["AVGO"].top_n
    assert tail["PLTR"].rank == 7 and not tail["PLTR"].top_n


def test_first_bar_is_not_entry_ready(tmp_path):
    env = make_env(tmp_path)
    rows = refresh(env)
    assert all(r.persistence == 1 for r in rows if r.top_n)
    assert not any(r.entry_ready for r in rows)
    assert all("smoothing_window" in r.degraded for r in rows if r.score is not None)


def test_two_consecutive_bars_make_the_top_five_entry_ready(tmp_path):
    env = make_env(tmp_path)
    refresh(env)
    advance(env)
    rows = refresh(env)
    ready = [r for r in rows if r.entry_ready]
    assert sorted(r.ticker for r in ready) == sorted(ORDER[:5] + ["SPY", "QQQ", "TQQQ"])
    assert all(r.persistence == 2 for r in ready)
    assert all(not r.blocked and r.eligible for r in ready)


def test_streak_resets_when_a_name_leaves_the_top_five(tmp_path):
    # window 1 isolates persistence from smoothing lag
    env = make_env(tmp_path, cfg=config_with(leaderboard__smoothing__bars=1))
    refresh(env)
    advance(env)
    env.features.strengths["NVDA"] = 0.0
    rows = refresh(env)
    assert by_ticker(rows)["NVDA"].rank == 7
    assert by_ticker(rows)["NVDA"].persistence == 0
    advance(env)
    env.features.strengths["NVDA"] = 0.95
    rows = refresh(env)
    nvda = by_ticker(rows)["NVDA"]
    assert nvda.rank == 1 and nvda.top_n
    assert nvda.persistence == 1 and not nvda.entry_ready


def test_blocked_top_five_leaves_a_hole(tmp_path):
    # five scored names: the blocked one keeps its slot, so only four are ready
    baskets = {**BASKETS, "baskets": {**BASKETS["baskets"],
                                      "high_vol": {"tickers": ORDER[:5]}}}
    env = make_env(tmp_path, baskets=baskets)
    add_news(env.store, "NVDA warns on guidance", ticker="NVDA", source="sec_filing",
             sentiment="bearish", now=env.clock())
    refresh(env)
    advance(env)
    rows = by_ticker(refresh(env))
    assert rows["NVDA"].blocked and rows["NVDA"].block_reason == "negative news block"
    assert rows["NVDA"].top_n and rows["NVDA"].rank is not None
    assert not rows["NVDA"].entry_ready
    ready = sorted(r.ticker for r in rows.values()
                   if r.entry_ready and r.basket == "high_vol")
    assert ready == sorted(ORDER[1:5])
    assert len(ready) == 4  # blocked capacity stays cash, it is not handed down


def test_rank_six_is_never_promoted_into_a_blocked_slot(tmp_path):
    # the leveraged profile is stubbed: with a non-zero ceiling these names score
    # and rank, but every one of them is blocked from entry
    baskets = {**BASKETS, "baskets": {
        **BASKETS["baskets"],
        "leveraged": {"tickers": ["TQQQ", "SOXL", "UPRO", "SPXL", "TNA", "LABU"]}}}
    env = make_env(tmp_path, baskets=baskets,
                   cfg=config_with(leaderboard__ceilings__leveraged=0.10,
                                   leaderboard__conformity_profiles__leveraged={
                                       "stub": True}))
    refresh(env)
    advance(env)
    rows = [r for r in refresh(env) if r.basket == "leveraged"]
    assert len(rows) == 6
    assert all(r.blocked and r.block_reason == "basket disabled" for r in rows)
    assert all(r.score is not None and r.rank is not None for r in rows)
    assert sorted(r.rank for r in rows if r.top_n) == [1, 2, 3, 4, 5]
    assert not any(r.entry_ready for r in rows)
    sixth = [r for r in rows if r.rank == 6][0]
    assert not sixth.top_n and sixth.persistence == 0


def test_ineligible_name_has_no_score_and_consumes_no_rank(tmp_path):
    env = make_env(tmp_path)
    info = {k: v for k, v in env.snapshot.instruments.items() if k != "AMD"}
    rows = by_ticker(refresh(env, snapshot=replace(env.snapshot, instruments=info)))
    amd = rows["AMD"]
    assert not amd.eligible and amd.eligibility_reason == "instrument metadata unavailable"
    assert amd.score is None and amd.raw_score is None
    assert amd.rank is None and amd.percentile is None and not amd.top_n
    assert amd.components == {} and amd.degraded == ["ineligible"]
    growth = sorted([r for r in rows.values() if r.basket == "high_vol" and r.rank],
                    key=lambda r: r.rank)
    assert [r.ticker for r in growth] == ["NVDA", "TSLA", "MU", "GOOGL", "AVGO", "PLTR"]


def test_leveraged_basket_is_disabled_by_ceiling_zero(tmp_path):
    rows = by_ticker(refresh(make_env(
        tmp_path, cfg=config_with(leaderboard__ceilings__leveraged=0.0))))
    tqqq = rows["TQQQ"]
    assert not tqqq.eligible
    assert tqqq.eligibility_reason == "basket disabled (ceiling 0)"
    assert tqqq.score is None and tqqq.rank is None


def test_stale_bar_fails_the_gate(tmp_path):
    env = make_env(tmp_path)
    env.clock.advance(minutes=30)  # no new bar: the last close is now 30m old
    rows = by_ticker(env.leaderboard.refresh(snapshot=make_snapshot(env.tickers, env.clock())))
    nvda = rows["NVDA"]
    assert not nvda.eligible and nvda.eligibility_reason.startswith("bar stale")
    assert nvda.score is None and nvda.bar_age_seconds == pytest.approx(1800.0)


def test_wide_spread_fails_the_gate_and_is_reported(tmp_path):
    env = make_env(tmp_path)
    rows = by_ticker(refresh(env, spreads={"NVDA": 40.0}))
    nvda = rows["NVDA"]
    assert not nvda.eligible and nvda.eligibility_reason.startswith("spread 40.0bps")
    assert nvda.spread_bps == 40.0 and nvda.score is None
    assert rows["AMD"].eligible and rows["AMD"].spread_bps is None


def test_score_age_and_liquidity_are_on_every_row(tmp_path):
    env = make_env(tmp_path)
    row = by_ticker(refresh(env))["NVDA"]
    assert row.score_age_seconds == pytest.approx(0.0)
    assert row.bar_age_seconds == pytest.approx(0.0)
    assert parse_utc(row.bar_end) == env.clock()
    assert row.addv_usd == pytest.approx(3 * 1_000_000.0 * 100.0)
    assert row.sector == "semiconductors" and row.theme == "ai_hardware"
    assert row.cost_bps == pytest.approx(
        2 * float(env.config.get("execution.cost_model.slippage_bps", 0.0)))
    advance(env)
    env.clock.advance(minutes=5)
    row = by_ticker(env.leaderboard.refresh(snapshot=env.snapshot))["NVDA"]
    assert row.score_age_seconds == pytest.approx(300.0)


def test_three_bar_median_smoothing(tmp_path):
    env = make_env(tmp_path)
    for i, strength in enumerate((0.9, 0.2, 0.6)):
        if i:
            advance(env)
        env.features.strengths["NVDA"] = strength
        rows = by_ticker(refresh(env))
    nvda = rows["NVDA"]
    assert nvda.raw_score == pytest.approx(composite_of(0.6))
    assert nvda.score == pytest.approx(composite_of(0.6))  # median(91.6825, 48.72, 73.27)
    assert "smoothing_window" not in nvda.degraded


def test_ema_smoothing_is_config_selectable(tmp_path):
    env = make_env(tmp_path, cfg=config_with(leaderboard__smoothing__method="ema"))
    for i, strength in enumerate((0.9, 0.2, 0.6)):
        if i:
            advance(env)
        env.features.strengths["NVDA"] = strength
        rows = by_ticker(refresh(env))
    nvda = rows["NVDA"]
    assert nvda.score == pytest.approx(71.735625)
    assert nvda.raw_score == pytest.approx(composite_of(0.6))


def test_no_composite_when_every_weight_is_zero(tmp_path):
    env = make_env(tmp_path, cfg=config_with(
        leaderboard__weights__high_vol={"conformity": 0.0, "news": 0.0, "momentum": 0.0}))
    nvda = by_ticker(refresh(env))["NVDA"]
    assert nvda.eligible
    assert nvda.raw_score is None and nvda.score is None and nvda.rank is None
    assert "no_composite" in nvda.degraded
    assert nvda.detail["composite"] == {"raw": None, "weights": {}, "missing": []}


def test_primary_basket_is_the_first_in_config_order(tmp_path):
    baskets = {**BASKETS, "baskets": {
        "broad_etf": {"tickers": ["SPY", "QQQ", "NVDA"]},
        "high_vol": {"tickers": ORDER}, "leveraged": {"tickers": ["TQQQ"]}}}
    env = make_env(tmp_path, baskets=baskets)
    rows = refresh(env)
    assert len([r for r in rows if r.ticker == "NVDA"]) == 1
    nvda = by_ticker(rows)["NVDA"]
    assert nvda.basket == "broad_etf"
    assert sorted(r.rank for r in rows if r.basket == "broad_etf") == [1, 2, 3]
    assert sorted(r.rank for r in rows if r.basket == "high_vol") == [1, 2, 3, 4, 5, 6]


# -- persistence --------------------------------------------------------------


def test_snapshot_is_persisted_with_its_bar_link(tmp_path):
    env = make_env(tmp_path)
    rows = refresh(env)
    nvda = by_ticker(rows)["NVDA"]
    rec = env.store.latest("leaderboard_snapshot", "NVDA")
    assert rec.payload == nvda.as_dict()
    assert rec.producer == "leaderboard"
    assert rec.effective_at == env.clock()
    bar_id = env.recorder.record_id("NVDA", env.clock())
    assert bar_id is not None
    assert {"rel": "bar", "id": bar_id} in rec.links
    assert env.store.get(bar_id) is not None
    assert rec.payload["detail"]["features"]["atr_pct"] == pytest.approx(0.006 + 0.95 * 0.019)


def test_snapshot_bar_link_uses_the_newest_adjustment_epoch(tmp_path):
    env = make_env(tmp_path, seed=False)
    now = env.clock()
    for ticker in env.tickers:
        env.recorder.record(
            ticker,
            [replace(bar(ticker, now - timedelta(minutes=15 * i), close=100.0),
                     adjustment_epoch=1) for i in (2, 1, 0)],
            now=now)
    rows = refresh(env)
    nvda = by_ticker(rows)["NVDA"]
    rec = env.store.latest("leaderboard_snapshot", "NVDA")
    links = [link for link in rec.links if link["rel"] == "bar"]
    assert len(links) == 1
    linked = env.store.get(links[0]["id"])
    assert linked is not None
    assert linked.payload["adjustment_epoch"] == 1
    assert links[0]["id"] == env.recorder.record_id("NVDA", parse_utc(nvda.bar_end))


def test_same_bar_refresh_supersedes_without_double_counting(tmp_path):
    env = make_env(tmp_path)
    refresh(env)
    rows = by_ticker(refresh(env))
    assert rows["NVDA"].persistence == 1
    assert len(env.store.query(type="leaderboard_snapshot", subject="NVDA")) == 1
    chain = env.store.history("leaderboard_snapshot", "NVDA")
    assert len(chain) == 2
    assert chain[-1].supersedes == chain[0].id


def test_restart_keeps_the_streak(tmp_path):
    env = make_env(tmp_path)
    refresh(env)
    advance(env)
    refresh(env)
    advance(env)
    revived = Leaderboard(env.store, env.config, env.baskets, env.recorder, env.features,
                          NewsVelocity(env.store, env.config, now=env.clock),
                          now=env.clock)
    rows = by_ticker(revived.refresh(snapshot=env.snapshot))
    assert rows["NVDA"].persistence == 3 and rows["NVDA"].entry_ready


def test_latest_rows_reads_the_store_without_recomputing(tmp_path):
    env = make_env(tmp_path)
    rows = refresh(env)
    read_back = latest_rows(env.store)
    assert sorted(read_back, key=lambda r: r.ticker) == sorted(rows, key=lambda r: r.ticker)
    assert [r.ticker for r in latest_rows(env.store, ["NVDA"])] == ["NVDA"]
    assert latest_rows(env.store, ["NVDA"], as_of=env.clock() - timedelta(hours=1)) == []
    assert latest_rows(store()) == []


def test_one_alert_per_refresh(tmp_path):
    env = make_env(tmp_path)
    refresh(env)
    assert len(env.alerts) == 1
    assert env.alerts[0].startswith("leaderboard ")
    assert "high_vol:" in env.alerts[0] and "ready=-" in env.alerts[0]
    advance(env)
    refresh(env)
    assert len(env.alerts) == 2 and "ready=" in env.alerts[1]


def test_notifications_can_be_switched_off(tmp_path):
    env = make_env(tmp_path, cfg=config_with(leaderboard__view__notify_on_check=False))
    refresh(env)
    assert env.alerts == []


def test_summary_reaches_the_operator_notifier(tmp_path):
    env = make_env(tmp_path)
    sent: list[str] = []
    notifier = TelegramNotifier(config_with(notifications__telegram_enabled=True),
                                send=sent.append, now=env.clock)
    board = Leaderboard(env.store, env.config, env.baskets, env.recorder, env.features,
                        NewsVelocity(env.store, env.config, now=env.clock), now=env.clock,
                        alert=lambda msg: notifier.notify(msg, "leaderboard"))
    board.refresh(snapshot=env.snapshot)
    assert len(sent) == 1
    assert sent[0].startswith("[leaderboard]")
    assert "high_vol:" in sent[0] and "ready=-" in sent[0]


# -- read-only view -----------------------------------------------------------


def test_summary_reports_ranks_ready_and_blocked(tmp_path):
    baskets = {**BASKETS, "baskets": {**BASKETS["baskets"],
                                      "high_vol": {"tickers": ORDER[:5]}}}
    env = make_env(tmp_path, baskets=baskets)
    add_news(env.store, "NVDA warns on guidance", ticker="NVDA", source="sec_filing",
             sentiment="bearish", now=env.clock())
    refresh(env)
    advance(env)
    text = summary(refresh(env), now=env.clock())
    assert "NVDA#" in text and "blocked=NVDA" in text
    assert "ready=AMD,GOOGL,MU,TSLA" in text
    assert "leveraged: TQQQ#1" in text and "ready=TQQQ" in text
    assert "ineligible" not in text
    assert summary([]) == "leaderboard  — empty"


def test_table_shows_every_audit_column(tmp_path):
    env = make_env(tmp_path)
    refresh(env)
    advance(env)
    refresh(env)
    rows = latest_rows(env.store)
    table = format_table(rows)
    assert "TICKER" in table and "PCTL" in table and "C/N/M" in table
    assert "NVDA" in table and "high_vol" in table and "semiconductors" in table
    nvda_line = [ln for ln in table.splitlines() if ln.startswith("NVDA")][0]
    assert "ready" in nvda_line
    tqqq_line = [ln for ln in table.splitlines() if ln.startswith("TQQQ")][0]
    assert "ready" in tqqq_line and "leveraged" in tqqq_line
    assert format_table(rows, limit=2).endswith("... 8 more rows")


def test_cluster_column_is_filled_from_the_correlation_map(tmp_path):
    env = make_env(tmp_path)
    rows = by_ticker(refresh(env, clusters={"NVDA": "semis_ai", "AMD": "semis_ai"}))
    assert rows["NVDA"].cluster == "semis_ai"
    assert rows["TSLA"].cluster is None
    assert "semis_ai" in format_table(list(rows.values()))


def test_cli_prints_the_persisted_table(tmp_path, capsys):
    path = tmp_path / "evidence.sqlite3"
    env = make_env(tmp_path, path=path)
    refresh(env)
    env.store.close()
    cli = cli_module()
    assert cli.main(["--store", str(path)]) == 0
    out = capsys.readouterr().out
    assert "NVDA" in out and "TICKER" in out
    assert cli.main(["--store", str(path), "--basket", "high_vol", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {r["basket"] for r in payload} == {"high_vol"}
    assert cli.main(["--store", str(path), "--ticker", "NVDA", "--summary"]) == 0
    assert "NVDA#1" in capsys.readouterr().out
    assert cli.main(["--store", str(path), "--rows", "1"]) == 0
    assert "... 9 more rows" in capsys.readouterr().out


def test_cli_on_an_empty_store_says_so(tmp_path, capsys):
    empty = tmp_path / "empty.sqlite3"
    EvidenceStore(empty).close()
    assert cli_module().main(["--store", str(empty)]) == 0
    assert "no leaderboard snapshots" in capsys.readouterr().out


# -- end to end on the real feature engine ------------------------------------


def test_real_features_and_bars_produce_a_ranked_board(tmp_path):
    env = make_env(tmp_path, real_features=True, seed=False,
                   now=DAY.replace(hour=16, minute=0))
    for i, ticker in enumerate(env.tickers):
        env.recorder.record(ticker, session_bars(ticker, DAY, start=100.0 + i,
                                                 step=0.05 * (i + 1)), now=env.clock())
    rows = refresh(env)
    scored = [r for r in rows if r.score is not None]
    assert len(scored) == 10  # TQQQ included since the leveraged basket is enabled
    assert all(r.rank is not None and r.percentile is not None for r in scored)
    assert all(r.detail["features"]["session_bar_count"] == 26 for r in scored)
    assert all(r.regime == "close" for r in scored)
    assert all(r.bar_age_seconds == pytest.approx(0.0) for r in scored)
    growth = sorted([r for r in scored if r.basket == "high_vol"], key=lambda r: r.rank)
    assert [r.rank for r in growth] == list(range(1, 8))
    assert env.store.latest("leaderboard_snapshot", "NVDA").payload["detail"]["features"]["vwap"] > 0