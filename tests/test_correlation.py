"""P5 tests: log returns, the min-obs gate, noisy-rho bands, cluster formation
and the sector fallback, ETF look-through without double counting, and the
hand-off into the EXISTING factor-cap wall in validation.py.
"""

from __future__ import annotations

import math
import random
import statistics
from datetime import timedelta
from types import SimpleNamespace

import pytest

import moomoo_bot.broker.fake as fake_mod
from helpers import (BASKETS_PATH, DAY, Clock, bar, config_with, entry_decision,
                     fake_session, real_config, store)
from moomoo_bot.bars import BarRecorder
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.correlation import (CorrelationEngine, PairCorrelation, aligned_returns,
                                    band_of, build_clusters, cluster_factors,
                                    group_exposure, latest_clusters, log_returns,
                                    look_through_weights, pair_correlation, pearson,
                                    shares_label)
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.validation import FactorGroup, ProposalValidator
from test_ranking import make_env as board_env, refresh as board_refresh

DAYS = [DAY + timedelta(days=i) for i in range(3)]  # Mon 16 .. Wed 18 Nov 2026
NOW = DAYS[-1].replace(hour=12, minute=15)
CAL = MarketCalendar()
CFG = real_config()


def base_returns(n=60, seed=3, scale=0.002):
    rng = random.Random(seed)
    return [rng.gauss(0.0, scale) for _ in range(n)]


def with_rho(base, rho, seed=11):
    """A series whose SAMPLE Pearson against `base` is exactly `rho`: the noise
    is orthogonalized against base and scaled to the same norm."""
    rng = random.Random(seed)
    noise = [rng.gauss(0.0, 1.0) for _ in base]
    mb, mn = statistics.fmean(base), statistics.fmean(noise)
    b = [x - mb for x in base]
    n = [x - mn for x in noise]
    dot = sum(x * y for x, y in zip(b, n))
    norm = sum(x * x for x in b)
    n = [y - dot / norm * x for x, y in zip(b, n)]
    scale = math.sqrt(norm) / math.sqrt(sum(y * y for y in n))
    k = math.sqrt(max(0.0, 1.0 - rho * rho))
    return [rho * x + k * y * scale for x, y in zip(b, n)]


def price_series(ticker, returns, *, start=100.0, days=DAYS):
    """Bars whose adjacent same-session log returns are exactly `returns`."""
    out = []
    price = start
    i = 0
    for day in days:
        info = CAL.local_session(day.date())
        end = info.open_dt() + timedelta(minutes=15)
        first = True
        while end <= info.close_dt() and (first or i < len(returns)):
            close = price if first else price * math.exp(returns[i])
            if not first:
                i += 1
            out.append(bar(ticker, end, close=close, open_=price, volume=1_000_000.0))
            price = close
            first = False
            end += timedelta(minutes=15)
        if i >= len(returns):
            break
    return out


class Env:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def make_env(*, cfg=None, now=NOW):
    st = store()
    cfg = cfg or config_with()
    baskets = BasketManager(BASKETS_PATH)
    clock = Clock(now)
    session, fake = fake_session(FakeBroker(now=clock))
    recorder = BarRecorder(st, session, cfg, CAL, now=clock)
    engine = CorrelationEngine(st, cfg, baskets, recorder, now=clock)
    return Env(store=st, config=cfg, baskets=baskets, clock=clock, recorder=recorder,
               engine=engine, fake=fake)


def record(env, ticker, returns, **kw):
    bars = price_series(ticker, returns, **kw)
    env.recorder.record(ticker, bars, now=env.clock())
    return bars


def pair(env, a, b):
    return pair_correlation(a, b, env.recorder.completed(a, now=env.clock()),
                            env.recorder.completed(b, now=env.clock()), env.config)


def evidence_item(st, clock, ticker="NVDA"):
    return st.append("feed_item", {
        "source": "news", "tickers": [ticker], "title": f"{ticker} news",
        "text": f"{ticker} earnings beat.", "normalized": f"{ticker} earnings beat.",
        "event_type": "news", "is_official": False},
        producer="test", recorded_at=clock() - timedelta(hours=1), subject=f"ev-{ticker}")


_ACTIVE = None


def set_active(store, clock, config, portfolio):
    global _ACTIVE
    _ACTIVE = SimpleNamespace(store=store, clock=clock, config=config,
                              portfolio=portfolio)


def trading_env(env, monkeypatch, tickers=("NVDA", "AMD")):
    """A live validator on the same store, wired to the persisted clusters."""
    clock = env.clock
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    fake = FakeBroker(cash=10_000.0, now=clock)
    session = BrokerSession(fake, rate_limiter=RateLimiter(
        {"order": (10_000, 1.0), "quote": (10_000, 1.0)}), sleep=lambda _: None)
    session.connect()
    portfolio = PortfolioState(session, env.store, tickers=list(tickers),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(
        env.store, env.config, portfolio, CAL, now=clock,
        extra_factors=lambda: cluster_factors(env.store, env.config, env.baskets))
    set_active(env.store, clock, env.config, portfolio)
    return fake, portfolio, validator


def seed_position(fake, portfolio, ticker, qty):
    fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                   order_type="market", client_order_id=f"seed-{ticker}"))
    portfolio.refresh()


def proposal(ticker, target, eid, action="buy"):
    out = {"action": action, "ticker": ticker, "target_weight": target,
           "thesis": "evidence-backed thesis", "thesis_evidence_ids": [eid],
           "invalidation": "guidance cut", "horizon": "weeks", "confidence": 0.7,
           "cited_evidence_ids": [eid]}
    if action == "buy" and _ACTIVE is not None:
        snapshot = _ACTIVE.portfolio.snapshot()
        quote = snapshot.quotes.get(ticker) if snapshot is not None else None
        out["directional_decision_id"] = entry_decision(
            _ACTIVE.store, _ACTIVE.clock, _ACTIVE.config, ticker, target,
            price=quote.price if quote is not None else 100.0)
    return out


# -- returns and Pearson ------------------------------------------------------


def test_log_returns_are_adjacent_same_session_only():
    bars = price_series("NVDA", base_returns(60))
    returns = log_returns(bars)
    assert len(returns) == 60
    # the first bar of each session has no return: the overnight gap is not one
    for day in DAYS:
        first = CAL.local_session(day.date()).open_dt() + timedelta(minutes=15)
        assert first not in returns
    assert returns[bars[1].end] == pytest.approx(math.log(bars[1].close / bars[0].close))


def test_a_missing_bar_breaks_the_return_chain():
    bars = price_series("NVDA", base_returns(10))
    hole = [b for i, b in enumerate(bars) if i != 5]
    returns = log_returns(hole)
    assert bars[5].end not in returns and bars[6].end not in returns
    assert len(returns) == len(log_returns(bars)) - 2


def test_pearson_rejects_constant_and_short_series():
    assert pearson([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
    assert pearson([1.0, 2.0, 3.0], [1.0, 1.0, 1.0]) is None
    assert pearson([], []) is None
    assert pearson([1.0], [2.0]) is None
    assert pearson([1.0, 2.0], [1.0, 2.0, 3.0]) is None
    assert pearson([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0)
    assert pearson([1.0, 2.0, 3.0], [3.0, 2.0, 1.0]) == pytest.approx(-1.0)


def test_alignment_pairs_only_shared_bar_ends():
    a = price_series("NVDA", base_returns(20))
    b = price_series("AMD", base_returns(20, seed=9))
    b_short = [x for i, x in enumerate(b) if i % 2 == 0]
    assert len(aligned_returns(a, b)) == 20
    assert len(aligned_returns(a, b_short)) == 0  # no adjacent pair survives


def test_the_rho_construction_is_exact():
    base = base_returns(60)
    for rho in (0.0, 0.55, 0.8, -0.9):
        assert pearson(base, with_rho(base, rho)) == pytest.approx(rho, abs=1e-9)


# -- bands and the min-obs gate -----------------------------------------------


def test_bands_follow_the_spec_cutoffs():
    assert band_of(None, CFG) == "unknown"
    assert band_of(0.49, CFG) == "low"
    assert band_of(0.50, CFG) == "mid"
    assert band_of(0.70, CFG) == "mid"
    assert band_of(0.71, CFG) == "high"
    assert band_of(0.85, CFG) == "high"
    assert band_of(0.86, CFG) == "near_duplicate"
    assert band_of(-0.9, CFG) == "low"


def test_min_obs_gate_makes_rho_unknown_not_low():
    env = make_env()
    base = base_returns(39)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.9))
    short = pair(env, "NVDA", "AMD")
    assert short.obs == 39 and short.rho is None and short.band == "unknown"

    edge = make_env()
    base = base_returns(40)  # exactly min_obs: the gate opens, it does not round up
    record(edge, "NVDA", base)
    record(edge, "AMD", with_rho(base, 0.9))
    full = pair(edge, "NVDA", "AMD")
    assert full.obs == 40 and full.rho == pytest.approx(0.9, abs=1e-6)
    assert full.band == "near_duplicate"


def test_window_keeps_only_the_most_recent_bars():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    assert pair(env, "NVDA", "AMD").obs == 60
    # a later session pushes the oldest returns out of the rolling window
    env.clock.now = (DAYS[-1] + timedelta(days=1)).replace(hour=16, minute=0)
    for ticker, seed in (("NVDA", 77), ("AMD", 78)):
        env.recorder.record(ticker, price_series(ticker, base_returns(20, seed=seed),
                                                 days=[DAYS[-1] + timedelta(days=1)]),
                            now=env.clock())
    p = pair(env, "NVDA", "AMD")
    assert p.obs == 60 and p.window == 60
    assert p.rho != pytest.approx(0.8, abs=1e-3)


# -- clusters -----------------------------------------------------------------


def test_high_rho_forms_a_cluster_and_an_independent_name_stays_out():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    record(env, "TSLA", base_returns(60, seed=101))
    snap = env.engine.compute(["NVDA", "AMD", "TSLA"])
    assert snap.clusters == {"NVDA": "AMD", "AMD": "AMD"}
    assert snap.members["AMD"] == ("AMD", "NVDA")
    assert snap.labels["AMD"] == "semiconductors"
    assert snap.rho("NVDA", "AMD") == pytest.approx(0.8, abs=1e-6)
    assert "TSLA" not in snap.clusters


def test_sector_fallback_links_a_mid_band_pair():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.55))
    record(env, "TSLA", with_rho(base, 0.55, seed=99))
    snap = env.engine.compute(["NVDA", "AMD", "TSLA"])
    assert snap.rho("NVDA", "AMD") == pytest.approx(0.55, abs=1e-6)
    assert snap.clusters.get("NVDA") == "AMD"      # shared semiconductors sector
    assert "TSLA" not in snap.clusters             # 0.55 but no shared label
    assert shares_label("NVDA", "AMD", env.baskets.current()) == "semiconductors"
    assert shares_label("NVDA", "TSLA", env.baskets.current()) is None


def test_sector_fallback_survives_a_rho_dip():
    baskets = BasketManager(BASKETS_PATH).current()
    tickers = ["NVDA", "AMD"]

    def at(rho, band):
        return [PairCorrelation("NVDA", "AMD", rho, 60, band, 60)]

    linked = {"NVDA": "AMD", "AMD": "AMD"}
    assert build_clusters(tickers, at(0.75, "high"), baskets, CFG)[0] == linked
    assert build_clusters(tickers, at(0.55, "mid"), baskets, CFG)[0] == linked
    assert build_clusters(tickers, at(0.45, "low"), baskets, CFG)[0] == {}


def test_unknown_rho_never_links_even_with_a_shared_sector():
    baskets = BasketManager(BASKETS_PATH).current()
    unknown = [PairCorrelation("NVDA", "AMD", None, 12, "unknown", 60)]
    assert build_clusters(["NVDA", "AMD"], unknown, baskets, CFG)[0] == {}


def test_near_duplicates_are_surfaced_for_sizing():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.95))
    snap = env.engine.compute(["NVDA", "AMD"])
    assert [p.band for p in snap.near_duplicates()] == ["near_duplicate"]
    assert snap.clusters["NVDA"] == "AMD"


def test_a_name_in_two_baskets_is_clustered_once():
    baskets = BasketManager(BASKETS_PATH).current()
    assert "NVDA" in baskets.baskets["high_vol"]
    pairs = [PairCorrelation("NVDA", "AMD", 0.9, 60, "near_duplicate", 60)]
    clusters, members, _ = build_clusters(["NVDA", "AMD", "NVDA"], pairs, baskets, CFG)
    assert members["AMD"] == ("AMD", "NVDA")
    assert len(clusters) == 2


def test_transitive_links_merge_into_one_cluster():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    record(env, "MU", with_rho(base, 0.75, seed=5))
    snap = env.engine.compute(["NVDA", "AMD", "MU"])
    assert set(snap.members) == {"AMD"}
    assert snap.members["AMD"] == ("AMD", "MU", "NVDA")


# -- ETF look-through ---------------------------------------------------------


def test_look_through_adds_direct_and_etf_exposure_once():
    baskets = BasketManager(BASKETS_PATH).current()
    direct = {"NVDA": 0.05, "SPY": 0.10}
    effective = look_through_weights(direct, baskets)
    spy_nvda = baskets.holdings("SPY")["NVDA"]
    assert effective["NVDA"] == pytest.approx(0.05 + 0.10 * spy_nvda)
    assert effective["SPY"] == 0.10                     # the ETF is its own instrument
    assert effective["AAPL"] == pytest.approx(0.10 * baskets.holdings("SPY")["AAPL"])
    assert group_exposure(["NVDA", "NVDA", "AAPL"], effective) == pytest.approx(
        effective["NVDA"] + effective["AAPL"])


def test_look_through_residual_is_never_attributed():
    baskets = BasketManager(BASKETS_PATH).current()
    direct = {"SPY": 0.20}
    effective = look_through_weights(direct, baskets)
    modeled = sum(baskets.holdings("SPY").values())
    assert modeled == pytest.approx(baskets.holdings_coverage("SPY"))
    assert modeled < 1.0
    added = sum(v for k, v in effective.items() if k != "SPY")
    assert added == pytest.approx(0.20 * modeled)
    assert effective["SPY"] == 0.20
    # the unmodeled 62.5% of the fund stays with the ETF, spread onto nobody
    assert sum(effective.values()) == pytest.approx(0.20 + added)


def test_look_through_can_be_switched_off():
    baskets = BasketManager(BASKETS_PATH).current()
    direct = {"NVDA": 0.05, "SPY": 0.10}
    assert look_through_weights(direct, baskets, enabled=False) == direct


def test_two_etfs_holding_one_name_accumulate():
    baskets = BasketManager(BASKETS_PATH).current()
    effective = look_through_weights({"SPY": 0.10, "QQQ": 0.10}, baskets)
    expected = 0.10 * baskets.holdings("SPY")["NVDA"] + 0.10 * baskets.holdings("QQQ")["NVDA"]
    assert effective["NVDA"] == pytest.approx(expected)


# -- persistence and the validation hand-off ----------------------------------


def test_refresh_persists_one_row_per_ticker_and_supersedes():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    snap = env.engine.refresh(["NVDA", "AMD"])
    rows = latest_clusters(env.store)
    assert set(rows) == {"NVDA", "AMD"}
    assert rows["NVDA"]["cluster"] == "AMD"
    assert rows["NVDA"]["cluster_members"] == ["AMD", "NVDA"]
    assert rows["NVDA"]["pairs"][0]["rho"] == pytest.approx(0.8, abs=1e-6)
    assert rows["NVDA"]["inputs"]["bar_count"] == 63
    env.engine.refresh(["NVDA", "AMD"])
    assert len(env.store.query(type="correlation_snapshot", subject="NVDA")) == 1
    assert len(env.store.history("correlation_snapshot", "NVDA")) == 2
    assert snap.as_of == rows["NVDA"]["as_of"]


def test_a_name_without_bars_degrades_instead_of_crashing():
    env = make_env()
    record(env, "NVDA", base_returns(60))
    snap = env.engine.compute(["NVDA", "AMD"])
    assert snap.pairs == ()
    assert "no_bars:AMD" in snap.degraded
    assert snap.clusters == {}


def test_cluster_factors_carry_the_bot_cap_not_the_static_one():
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    record(env, "MU", with_rho(base, 0.75, seed=5))
    env.engine.refresh(["NVDA", "AMD", "MU"])
    groups = {g.name: g for g in cluster_factors(env.store, env.config, env.baskets)}
    assert groups["cluster:AMD"].members == ("AMD", "MU", "NVDA")
    assert groups["cluster:AMD"].max_weight == pytest.approx(0.10)
    assert groups["sector:semiconductors"].max_weight == pytest.approx(0.25)
    assert isinstance(groups["cluster:AMD"], FactorGroup)


def test_dynamic_cluster_cap_binds_through_the_existing_wall(monkeypatch):
    env = make_env(cfg=config_with(probability__directional__contest_cutoff_et="15:30"))
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    env.engine.refresh(["NVDA", "AMD"])
    fake, portfolio, validator = trading_env(env, monkeypatch)
    eid = evidence_item(env.store, env.clock)
    seed_position(fake, portfolio, "AMD", 5.0)  # 5 x $120 = 6% of equity

    over = validator.validate(proposal("NVDA", 0.08, eid), "d1", env.clock())
    assert not over.approved
    assert any("cluster:AMD" in r and "10.0%" in r for r in over.reasons)
    # the static 40% factor cap would have allowed this: the bot cap binds first
    assert 0.06 + 0.08 < float(env.config.get("risk.max_factor_pct", 0.40))
    ok = validator.validate(proposal("NVDA", 0.04, eid), "d2", env.clock())
    assert ok.approved and ok.orders[0]["quantity"] == 4.0


def test_an_exit_is_never_blocked_by_a_cluster_cap(monkeypatch):
    env = make_env()
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.95))
    env.engine.refresh(["NVDA", "AMD"])
    fake, portfolio, validator = trading_env(env, monkeypatch)
    eid = evidence_item(env.store, env.clock)
    seed_position(fake, portfolio, "NVDA", 8.0)
    seed_position(fake, portfolio, "AMD", 5.0)
    result = validator.validate(proposal("NVDA", 0.0, eid, action="sell"), "d-exit", env.clock())
    assert result.approved and result.orders[0]["side"] == "sell"
    assert result.orders[0]["quantity"] == 8.0


def test_without_the_provider_only_the_static_groups_bind(monkeypatch):
    env = make_env(cfg=config_with(probability__directional__contest_cutoff_et="15:30"))
    base = base_returns(60)
    record(env, "NVDA", base)
    record(env, "AMD", with_rho(base, 0.8))
    env.engine.refresh(["NVDA", "AMD"])
    clock = env.clock
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    fake = FakeBroker(cash=10_000.0, now=clock)
    session = BrokerSession(fake, rate_limiter=RateLimiter(
        {"order": (10_000, 1.0), "quote": (10_000, 1.0)}), sleep=lambda _: None)
    session.connect()
    portfolio = PortfolioState(session, env.store, tickers=["NVDA", "AMD"],
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    plain = ProposalValidator(env.store, env.config, portfolio, CAL, now=clock)
    set_active(env.store, clock, env.config, portfolio)
    eid = evidence_item(env.store, clock)
    seed_position(fake, portfolio, "AMD", 5.0)
    assert plain.validate(proposal("NVDA", 0.08, eid), "d1", clock()).approved


def test_correlation_never_changes_a_leaderboard_score(tmp_path):
    env = board_env(tmp_path)
    plain = {r.ticker: r for r in board_refresh(env)}
    clustered = {r.ticker: r for r in board_refresh(
        env, clusters={"NVDA": "AMD", "AMD": "AMD", "MU": "AMD"})}
    for ticker, row in plain.items():
        other = clustered[ticker]
        assert (row.score, row.raw_score, row.rank, row.percentile) == (
            other.score, other.raw_score, other.rank, other.percentile)
    assert clustered["NVDA"].cluster == "AMD" and plain["NVDA"].cluster is None