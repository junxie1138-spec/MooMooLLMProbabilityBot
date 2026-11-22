"""P3 tests: conformity direction flips, news velocity (10 copies = 1 catalyst,
quality/confidence gates, negative-news block), momentum agreement gate."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import Mock

import pytest

from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.risk import RiskEngine, aggregate_risk
from moomoo_bot.scoring import (
    NewsVelocity,
    clamp,
    cluster_items,
    conformity_score,
    fit,
    momentum_score,
    normalize_group,
    percentile_rank,
    score_components,
    signed_unit,
    source_quality,
    weighted_mean,
)
from moomoo_bot.store.schemas import provenance_key

from helpers import DAY, add_news, config_with, real_config, store

T = "NVDA"
NOW = DAY.replace(hour=11, minute=15)  # midday regime
CFG = real_config()


@pytest.fixture
def st():
    s = store()
    yield s
    s.close()


def velocity(st, config=None, sink=None, now=NOW):
    return NewsVelocity(st, config or CFG, now=lambda: now, risk_sink=sink)


# -- normalization -------------------------------------------------------------


def test_fit_low_and_high_are_opposite_directions():
    low = {"prefer": "low", "low": 0.001, "high": 0.006}
    high = {"prefer": "high", "low": 0.006, "high": 0.025}
    assert fit(0.001, low) == 1.0
    assert fit(0.006, low) == 0.0
    assert fit(0.020, low) == 0.0
    assert fit(0.006, high) == 0.0
    assert fit(0.025, high) == 1.0
    assert fit(0.0035, low) == pytest.approx(0.5)
    assert fit(0.0155, high) == pytest.approx(0.5)


def test_fit_band_tolerates_only_the_configured_distance():
    spec = {"prefer": "band", "low": 0.8, "high": 1.3, "tolerance": 0.5}
    assert fit(1.0, spec) == 1.0
    assert fit(0.8, spec) == 1.0 and fit(1.3, spec) == 1.0
    # span 0.5, tolerance 0.5 => 0.25 of grace on each side
    assert fit(0.675, spec) == pytest.approx(0.5)
    assert fit(1.425, spec) == pytest.approx(0.5)
    assert fit(0.55, spec) == 0.0
    assert fit(0.30, spec) == 0.0
    assert fit(1.55, spec) == 0.0
    assert fit(1.80, spec) == 0.0


def test_fit_none_is_never_a_zero_or_a_one():
    assert fit(None, {"prefer": "high", "low": 0.0, "high": 1.0}) is None


def test_fit_degenerate_boundaries_and_unknown_direction():
    point = {"prefer": "band", "low": 1.0, "high": 1.0}
    assert fit(1.0, point) == 1.0
    assert fit(0.5, point) == 0.0
    assert fit(0.5, {"prefer": "low", "low": 1.0, "high": 1.0}) == 1.0
    assert fit(1.5, {"prefer": "low", "low": 1.0, "high": 1.0}) == 0.0
    assert fit(1.0, {"prefer": "high", "low": 1.0, "high": 1.0}) == 1.0
    with pytest.raises(ValueError):
        fit(0.5, {"prefer": "sideways", "low": 0.0, "high": 1.0})


def test_signed_unit_and_clamp():
    assert signed_unit(0.010, 0.010) == 1.0
    assert signed_unit(-0.010, 0.010) == 0.0
    assert signed_unit(0.005, 0.010) == pytest.approx(0.75)
    assert signed_unit(0.05, 0.010) == 1.0  # clamped, never extrapolated
    assert signed_unit(1.0, 0.0) == 0.5
    assert clamp(5.0, -1.0, 1.0) == 1.0


def test_weighted_mean_renormalizes_over_present_parts():
    assert weighted_mean([(1.0, 0.4), (0.0, 0.6)]) == pytest.approx(0.4)
    assert weighted_mean([(1.0, 0.4)]) == pytest.approx(1.0)
    assert weighted_mean([]) is None
    assert weighted_mean([(1.0, 0.0)]) is None


def test_percentile_and_group_normalization():
    assert percentile_rank(10.0, []) == 0.5
    assert percentile_rank(10.0, [1.0, 2.0, 3.0]) == 1.0
    assert percentile_rank(2.0, [1.0, 3.0]) == pytest.approx(0.5)
    assert percentile_rank(2.0, [2.0, 2.0]) == pytest.approx(0.5)
    group = normalize_group({"A": 10.0, "B": 5.0, "C": 1.0, "D": None})
    assert group["A"] == pytest.approx(100.0)
    assert group["B"] == pytest.approx(50.0)
    assert group["C"] == pytest.approx(0.0)
    assert group["D"] is None  # unscored stays unscored, never ranked last
    assert normalize_group({"A": 3.0})["A"] == pytest.approx(50.0)


# -- conformity ----------------------------------------------------------------


def test_high_atr_is_a_fit_for_high_vol_and_a_misfit_for_broad_etf():
    features = {"atr_pct": 0.020, "vwap_adherence": 0.55, "rvol": 2.0}
    hot = conformity_score(features, "high_vol", CFG)
    etf = conformity_score(features, "broad_etf", CFG)
    assert hot.components["atr_pct"]["fit"] == pytest.approx((0.020 - 0.006) / 0.019)
    assert etf.components["atr_pct"]["fit"] == 0.0
    assert hot.score > etf.score
    assert hot.components["rvol"]["fit"] == pytest.approx((2.0 - 1.0) / 1.5)
    assert etf.components["rvol"]["fit"] == 0.0  # outside the band + tolerance


def test_low_atr_flips_the_direction_back():
    features = {"atr_pct": 0.0010, "vwap_adherence": 0.85, "rvol": 1.0}
    etf = conformity_score(features, "broad_etf", CFG)
    hot = conformity_score(features, "high_vol", CFG)
    assert etf.components["atr_pct"]["fit"] == pytest.approx(1.0)
    assert hot.components["atr_pct"]["fit"] == 0.0
    assert etf.score > hot.score
    assert etf.components["rvol"]["fit"] == 1.0  # inside the ETF band


def test_low_vol_profile_scores_the_middle_ground():
    features = {"atr_pct": 0.004, "vwap_adherence": 0.7, "rvol": 1.1}
    scores = {b: conformity_score(features, b, CFG).score
              for b in ("broad_etf", "low_vol", "high_vol")}
    assert scores["broad_etf"] > scores["high_vol"]
    assert all(0.0 <= s <= 100.0 for s in scores.values())


def test_leveraged_profile_scores_the_shipped_band():
    out = conformity_score({"atr_pct": 0.05, "rvol": 9.0}, "leveraged", CFG)
    assert not out.disabled and out.score is not None
    assert 0.0 <= out.score <= 100.0


def test_stub_profile_is_disabled_with_no_score():
    cfg = config_with(leaderboard__conformity_profiles__leveraged={"stub": True})
    out = conformity_score({"atr_pct": 0.05, "rvol": 9.0}, "leveraged", cfg)
    assert out.disabled and out.score is None
    assert out.degraded == ["basket_disabled"]


def test_unknown_basket_has_no_profile():
    out = conformity_score({"atr_pct": 0.01}, "meme", CFG)
    assert out.score is None and not out.disabled
    assert out.degraded == ["no_conformity_profile"]


def test_degraded_factor_is_dropped_and_weights_renormalize():
    features = {"atr_pct": 0.020, "vwap_adherence": 0.55, "rvol": None}
    out = conformity_score(features, "high_vol", CFG)
    assert "rvol" in out.degraded
    assert "rvol" not in out.components
    # high_vol wants adherence inside 0.30–0.80, so 0.55 is a perfect fit
    expected = (0.40 * ((0.020 - 0.006) / 0.019) + 0.25 * 1.0) / 0.65 * 100
    assert out.score == pytest.approx(expected)


def test_no_usable_factor_means_no_score_not_zero():
    out = conformity_score({}, "high_vol", CFG)
    assert out.score is None
    assert "no_conformity_features" in out.degraded
    assert set(out.degraded) >= {"atr_pct", "vwap_adherence", "rvol"}


def test_conformity_profile_is_config_driven():
    cfg = config_with(leaderboard__conformity_profiles__high_vol__atr_pct={
        "weight": 1.0, "prefer": "low", "low": 0.001, "high": 0.006})
    out = conformity_score({"atr_pct": 0.020}, "high_vol", cfg)
    assert out.components["atr_pct"]["fit"] == 0.0  # the profile flipped, not the code
    assert out.score == pytest.approx(0.0)


# -- momentum ------------------------------------------------------------------


def bull_features():
    return {"roc": {"1": 0.01, "2": 0.01, "3": 0.01},
            "vwap_distance_atr": 2.0, "vwap_adherence": 1.0}


def test_momentum_full_scale_both_ways():
    assert momentum_score(bull_features(), None, CFG).score == pytest.approx(100.0)
    bear = {"roc": {"1": -0.01, "2": -0.01, "3": -0.01},
            "vwap_distance_atr": -2.0, "vwap_adherence": 0.0}
    assert momentum_score(bear, None, CFG).score == pytest.approx(0.0)


def test_momentum_known_value():
    features = {"roc": {"1": 0.005, "2": 0.0, "3": -0.005},
                "vwap_distance_atr": 1.0, "vwap_adherence": 0.5}
    out = momentum_score(features, None, CFG)
    roc_unit = (0.75 + 0.5 + 0.25) / 3
    expected = (0.45 * roc_unit + 0.35 * 0.75 + 0.20 * 0.5) * 100
    assert out.score == pytest.approx(expected)
    assert not out.gated


def test_agreement_gate_withholds_confirmation_for_positive_news():
    # recent bounce is strong, but price is still 1.5 ATR below VWAP
    features = {"roc": {"1": 0.02, "2": 0.02, "3": 0.02},
                "vwap_distance_atr": -1.5, "vwap_adherence": 0.9}
    ungated = momentum_score(features, None, CFG)
    assert ungated.score == pytest.approx(67.375)
    gated = momentum_score(features, 0.8, CFG)
    assert gated.gated and gated.gate_reason == "positive_news_price_below_vwap"
    assert gated.score == pytest.approx(50.0)
    assert gated.components["pre_gate_score"] == pytest.approx(67.375)


def test_agreement_gate_is_symmetric_for_negative_news():
    features = {"roc": {"1": 0.02, "2": 0.02, "3": 0.02},
                "vwap_distance_atr": 1.5, "vwap_adherence": 0.9}
    gated = momentum_score(features, -0.8, CFG)
    assert gated.gated and gated.gate_reason == "negative_news_price_above_vwap"
    assert gated.score == pytest.approx(50.0)


def test_no_gate_when_news_is_neutral_absent_or_close_to_vwap():
    features = {"roc": {"1": 0.02, "2": 0.02, "3": 0.02},
                "vwap_distance_atr": -1.5, "vwap_adherence": 0.9}
    for net in (None, 0.0):
        assert not momentum_score(features, net, CFG).gated
    mild = dict(features, vwap_distance_atr=-0.5)
    assert not momentum_score(mild, 0.8, CFG).gated


def test_gate_never_raises_a_weak_score():
    features = {"roc": {"1": -0.02, "2": -0.02, "3": -0.02},
                "vwap_distance_atr": -1.5, "vwap_adherence": 0.1}
    out = momentum_score(features, 0.8, CFG)
    assert out.gated
    assert out.score < 50.0
    assert out.score == pytest.approx(out.components["pre_gate_score"])


def test_gate_threshold_is_config_driven():
    cfg = config_with(leaderboard__momentum__agreement_gate_atr=2.0,
                      leaderboard__momentum__agreement_neutral_score=40)
    features = {"roc": {"1": 0.02}, "vwap_distance_atr": -1.5, "vwap_adherence": 0.9}
    assert not momentum_score(features, 0.8, cfg).gated
    features["vwap_distance_atr"] = -2.5
    out = momentum_score(features, 0.8, cfg)
    assert out.gated and out.score == pytest.approx(40.0)


def test_momentum_missing_components_renormalize():
    out = momentum_score({"vwap_adherence": 0.8}, None, CFG)
    assert out.score == pytest.approx(80.0)
    assert set(out.degraded) == {"roc", "vwap_distance_atr"}
    empty = momentum_score({}, None, CFG)
    assert empty.score is None and "no_momentum_features" in empty.degraded


def test_momentum_partial_roc_windows_use_what_exists():
    out = momentum_score({"roc": {"1": 0.01, "2": None, "3": None}}, None, CFG)
    assert out.score == pytest.approx(100.0)  # roc alone at full scale
    assert "roc" not in out.degraded


# -- news velocity -------------------------------------------------------------


def test_no_news_is_neutral_and_flagged(st):
    out = velocity(st).for_ticker(T)
    assert out.score == pytest.approx(50.0)
    assert out.net == 0.0 and not out.blocked
    assert out.degraded == ["no_news_items"]
    assert out.catalysts == []


def test_single_bullish_catalyst_known_value(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", source="news")
    out = velocity(st).for_ticker(T)
    # sign 1 x novelty 1 x decay 1 x quality 0.6 x confidence 1 = 0.6
    assert out.net == pytest.approx(0.6)
    assert out.score == pytest.approx(80.0)
    assert len(out.catalysts) == 1
    assert out.catalysts[0]["copies"] == 1
    assert out.degraded == []


def test_ten_copies_of_one_headline_are_one_catalyst(st):
    title = "NVDA wins a large hyperscaler supply agreement"
    for i in range(10):
        add_news(st, title, source="news", seq=i)
    out = velocity(st).for_ticker(T)
    single = store()
    try:
        add_news(single, title, source="news")
        reference = velocity(single).for_ticker(T)
    finally:
        single.close()
    assert len(out.catalysts) == 1
    assert out.catalysts[0]["copies"] == 10
    assert out.score == pytest.approx(reference.score)
    assert out.net == pytest.approx(0.6)


def test_two_distinct_catalysts_add_and_clamp(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", source="news")
    add_news(st, "NVDA raises full-year revenue guidance above consensus", source="news")
    out = velocity(st).for_ticker(T)
    assert len(out.catalysts) == 2
    assert out.net == pytest.approx(1.0)  # 1.2 clamped
    assert out.score == pytest.approx(100.0)


def test_bearish_catalyst_subtracts(st):
    add_news(st, "NVDA loses its largest customer to a competitor", sentiment="bearish")
    out = velocity(st).for_ticker(T)
    assert out.net == pytest.approx(-0.6)
    assert out.score == pytest.approx(20.0)
    assert not out.blocked  # -0.6 is above the -0.7 block threshold


def test_decay_halves_the_catalyst_every_half_life(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", age_hours=6.0)
    out = velocity(st).for_ticker(T)
    assert out.catalysts[0]["decay"] == pytest.approx(0.5)
    assert out.net == pytest.approx(0.3)
    assert out.score == pytest.approx(65.0)


def test_items_outside_the_window_are_ignored(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", age_hours=13.0)
    out = velocity(st).for_ticker(T)
    assert out.degraded == ["no_news_items"]
    assert out.score == pytest.approx(50.0)


def test_other_tickers_news_does_not_leak(st):
    add_news(st, "AMD wins a large hyperscaler supply agreement", ticker="AMD")
    out = velocity(st).for_ticker(T)
    assert out.catalysts == [] and out.score == pytest.approx(50.0)


def test_abstain_and_irrelevant_readings_are_not_catalysts(st):
    add_news(st, "NVDA mentioned in a market wrap", abstain=True, seq=1)
    add_news(st, "NVDA price target reiterated by a blog", relevant=False, seq=2)
    out = velocity(st).for_ticker(T)
    assert out.catalysts == []
    assert "no_interpretations" in out.degraded
    assert out.score == pytest.approx(50.0)


def test_latest_usable_reading_of_an_item_wins(st):
    item_id, _ = add_news(st, "NVDA guidance under review", sentiment="bullish",
                          age_hours=1.0, seq=1)
    later_id = st.append(
        "interpretation",
        {"ticker": T, "relevant": True, "sentiment": "bearish", "category": "guidance",
         "thesis_impact": "contradicts", "importance": 0.9, "supporting_evidence": [],
         "uncertainty": 0.0, "abstain": False, "reasoning_summary": "",
         "source_item_id": item_id, "extraction_id": None, "source": "news"},
        producer="interpretation_worker", effective_at=NOW, recorded_at=NOW,
        subject=item_id)
    out = velocity(st).for_ticker(T)
    assert out.catalysts[0]["sentiment"] == "bearish"
    assert out.catalysts[0]["interpretation_id"] == later_id
    assert out.net == pytest.approx(-0.6 * 0.5 ** (1.0 / 6.0))


def test_uninterpreted_items_are_flagged_not_scored(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", seq=1)
    eff = NOW - timedelta(hours=1)
    st.append("feed_item",
              {"source": "news", "tickers": [T], "title": "NVDA unrelated second story",
               "text": "NVDA unrelated second story", "normalized": "NVDA unrelated second story",
               "event_type": "news", "is_official": False, "url": ""},
              producer="feed:news", effective_at=eff, recorded_at=eff, subject="uninterpreted")
    out = velocity(st).for_ticker(T)
    assert "uninterpreted_items" in out.degraded
    assert len(out.catalysts) == 1


def test_low_quality_source_can_only_subtract(st):
    add_news(st, "NVDA to the moon according to a forum post", source="reddit")
    bull = velocity(st).for_ticker(T)
    assert bull.net == pytest.approx(0.0)  # +0.25 withheld
    assert bull.score == pytest.approx(50.0)
    assert bull.risk_net == pytest.approx(0.0)
    assert bull.catalysts[0]["trusted"] is False

    bear_st = store()
    try:
        add_news(bear_st, "NVDA to the moon according to a forum post", source="reddit",
                 sentiment="bearish")
        bear = velocity(bear_st).for_ticker(T)
    finally:
        bear_st.close()
    assert bear.net == pytest.approx(-0.25)  # subtraction still allowed
    assert bear.score == pytest.approx(37.5)
    assert not bear.blocked and bear.risk_net == pytest.approx(0.0)


def test_low_confidence_reading_can_only_subtract(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", uncertainty=0.8)
    out = velocity(st).for_ticker(T)
    assert out.catalysts[0]["confidence"] == pytest.approx(0.2)
    assert out.net == pytest.approx(0.0)
    assert out.score == pytest.approx(50.0)
    assert not out.blocked


def test_source_quality_reads_the_existing_config_table(st):
    assert source_quality("sec_filing", CFG) == pytest.approx(1.0)
    assert source_quality("news", CFG) == pytest.approx(0.6)
    assert source_quality("reddit", CFG) == pytest.approx(0.25)
    assert source_quality("brand_new_wire", CFG) == pytest.approx(0.4)  # unknown fallback


def test_cluster_items_novelty_matches_the_trigger_rule(st):
    title = "NVDA wins a large hyperscaler supply agreement"
    for i in range(4):
        add_news(st, title, seq=i)
    add_news(st, "NVDA raises full-year revenue guidance above consensus", seq=9)
    items = st.query(type="feed_item", limit=100)
    clusters = cluster_items(items, 0.6)
    assert len(clusters) == 2
    copies = next(members for _, members in clusters if len(members) == 4)
    assert copies[0][1] == pytest.approx(1.0)
    assert all(novelty == pytest.approx(0.0) for _, novelty in copies[1:])


# -- negative-news block through the real RiskEngine ---------------------------


def risk_engine(st, config=None, now=NOW):
    # only the observe/resolve provenance machinery is exercised here, so the
    # portfolio and execution collaborators are never touched
    return RiskEngine(st, config or CFG, Mock(), MarketCalendar(), Mock(), now=lambda: now)


def test_strong_negative_news_blocks_new_longs(st):
    engine = risk_engine(st)
    add_news(st, "NVDA discloses an accounting investigation", source="sec_filing",
             sentiment="bearish")
    out = velocity(st, sink=engine).for_ticker(T)
    assert out.net == pytest.approx(-1.0)
    assert out.risk_net == pytest.approx(-1.0)
    assert out.blocked
    prov = provenance_key(T, "news_severity", "leaderboard_news")
    obs = [r for r in st.query(type="risk_observation", subject=T, limit=100)
           if r.payload["provenance"] == prov]
    assert len(obs) == 1
    assert obs[0].payload["severity"] == pytest.approx(1.0)
    assert obs[0].payload["risk_type"] == "news_severity"
    assert set(out.evidence_ids) <= set(obs[0].payload["evidence_ids"])
    # the observation carries the full severity; risk's own single-provenance
    # cap is what bounds the aggregate, and it still reaches reduce tier
    cap = float(CFG.get("risk.risk_single_cap", 0.6))
    R, scores = aggregate_risk(st, T, NOW, CFG)
    assert R == pytest.approx(cap)
    assert scores[prov]["max_severity"] == pytest.approx(1.0)
    assert R >= float(CFG.get("risk.tier_reduce", 0.60))


def test_block_decays_on_the_risk_half_life(st):
    engine = risk_engine(st)
    add_news(st, "NVDA discloses an accounting investigation", source="sec_filing",
             sentiment="bearish")
    velocity(st, sink=engine).for_ticker(T)
    prov = provenance_key(T, "news_severity", "leaderboard_news")
    later = NOW + timedelta(hours=6)
    cap = float(CFG.get("risk.risk_single_cap", 0.6))
    R, scores = aggregate_risk(st, T, later, CFG)
    assert scores[prov]["score"] == pytest.approx(cap * 0.5)
    assert R == pytest.approx(cap * 0.5)


def test_block_is_not_re_observed_every_bar(st):
    engine = risk_engine(st)
    add_news(st, "NVDA discloses an accounting investigation", source="sec_filing",
             sentiment="bearish")
    for _ in range(3):
        assert velocity(st, sink=engine).for_ticker(T).blocked
    prov = provenance_key(T, "news_severity", "leaderboard_news")
    obs = [r for r in st.query(type="risk_observation", subject=T, limit=100)
           if r.payload["provenance"] == prov]
    assert len(obs) == 1  # repeating would refresh last_seen and freeze decay


def test_block_re_observes_on_a_material_severity_change(st):
    cfg = config_with(leaderboard__news__block_severity=0.5)
    engine = risk_engine(st, cfg)
    add_news(st, "NVDA discloses an accounting investigation", sentiment="bearish", seq=1)
    first = velocity(st, cfg, sink=engine).for_ticker(T)
    assert first.blocked and first.risk_net == pytest.approx(-0.6)
    add_news(st, "NVDA guidance withdrawn after customer cancellations",
             sentiment="bearish", seq=2)
    second = velocity(st, cfg, sink=engine).for_ticker(T)
    assert second.risk_net == pytest.approx(-1.0)
    prov = provenance_key(T, "news_severity", "leaderboard_news")
    obs = [r for r in st.query(type="risk_observation", subject=T, limit=100)
           if r.payload["provenance"] == prov]
    assert len(obs) == 2
    assert max(r.payload["severity"] for r in obs) == pytest.approx(1.0)


def test_block_lifts_when_the_news_recovers(st):
    engine = risk_engine(st)
    add_news(st, "NVDA discloses an accounting investigation", source="sec_filing",
             sentiment="bearish", seq=1)
    assert velocity(st, sink=engine).for_ticker(T).blocked
    add_news(st, "NVDA investigation closed with no findings", source="sec_filing",
             sentiment="bullish", seq=2)
    out = velocity(st, sink=engine).for_ticker(T)
    assert out.net == pytest.approx(0.0)
    assert not out.blocked
    prov = provenance_key(T, "news_severity", "leaderboard_news")
    res = [r for r in st.query(type="risk_resolution", subject=T, limit=100)
           if r.payload["provenance"] == prov]
    assert len(res) == 1
    R, _ = aggregate_risk(st, T, NOW, CFG)
    assert R == pytest.approx(0.0)
    # a resolved block stays resolved on the next bar
    velocity(st, sink=engine).for_ticker(T)
    assert len(st.query(type="risk_resolution", subject=T, limit=100)) == 1


def test_untrusted_negative_news_never_blocks(st):
    engine = risk_engine(st)
    add_news(st, "NVDA is finished according to a forum post", source="reddit",
             sentiment="bearish")
    out = velocity(st, sink=engine).for_ticker(T)
    assert out.net < 0 and not out.blocked
    assert st.query(type="risk_observation", subject=T, limit=100) == []


def test_read_only_mode_reports_the_block_without_a_sink(st):
    add_news(st, "NVDA discloses an accounting investigation", source="sec_filing",
             sentiment="bearish")
    out = velocity(st).for_ticker(T)
    assert out.blocked
    assert st.query(type="risk_observation", subject=T, limit=100) == []


# -- component composition -----------------------------------------------------


def intraday_payload(features=None, degraded=None):
    return {"ticker": T, "as_of": to_utc_iso(NOW), "bar_end": to_utc_iso(NOW),
            "session_date": DAY.date().isoformat(), "regime": "midday",
            "features": features if features is not None else bull_features(),
            "degraded": degraded or [], "inputs": {"bar_count": 10}}


def test_score_components_composes_all_three(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", source="news")
    news = velocity(st).for_ticker(T)
    out = score_components(T, "high_vol", intraday_payload(), news, CFG)
    assert out.basket == "high_vol" and out.regime == "midday"
    assert out.news == pytest.approx(80.0)
    assert out.momentum == pytest.approx(100.0)
    assert 0.0 <= out.conformity <= 100.0
    assert not out.news_blocked and not out.basket_disabled
    assert out.detail["news"]["catalysts"][0]["copies"] == 1
    assert out.detail["features"]["vwap_adherence"] == 1.0


def test_score_components_namespaces_degraded_and_absent_news():
    payload = intraday_payload({"vwap_adherence": 0.5}, ["rvol"])
    out = score_components(T, "high_vol", payload, None, CFG)
    assert out.news is None
    assert "news:absent" in out.degraded
    assert "features:rvol" in out.degraded
    assert "conformity:atr_pct" in out.degraded
    assert "momentum:roc" in out.degraded
    assert out.momentum == pytest.approx(50.0)


def test_disabled_basket_carries_through_components():
    cfg = config_with(leaderboard__conformity_profiles__leveraged={"stub": True})
    out = score_components("TQQQ", "leveraged", intraday_payload(), None, cfg)
    assert out.basket_disabled and out.conformity is None
    assert "conformity:basket_disabled" in out.degraded


def test_component_payload_is_json_native(st):
    add_news(st, "NVDA wins a large hyperscaler supply agreement", source="news")
    news = velocity(st).for_ticker(T)
    out = score_components(T, "high_vol", intraday_payload(), news, CFG)
    rid = st.append("leaderboard_snapshot", out.as_dict(), producer="test",
                    effective_at=NOW, subject=T)
    assert json.loads(json.dumps(st.get(rid).payload)) == out.as_dict()


def test_relevance_floor_default_keeps_legacy_any_nonzero(st):
    add_news(st, "NVDA datacenter GPU demand", relevant=0.01)
    out = velocity(st).for_ticker(T)
    assert len(out.catalysts) == 1  # legacy truthiness: any non-zero relevance counted


def test_zero_and_legacy_false_relevance_are_excluded(st):
    add_news(st, "NVDA zero relevance", relevant=0.0)
    add_news(st, "NVDA legacy false", relevant=False, seq=1)
    assert velocity(st).for_ticker(T).catalysts == []


def test_configured_relevance_floor_filters_weak_readings(st):
    cfg = config_with(leaderboard__news__min_relevance=0.3)
    add_news(st, "NVDA faint whisper", relevant=0.2)
    add_news(st, "NVDA record datacenter revenue", relevant=0.9, seq=1)
    out = velocity(st, cfg).for_ticker(T)
    assert len(out.catalysts) == 1
    assert out.catalysts[0]["title"] == "NVDA record datacenter revenue"


def test_legacy_boolean_true_clears_a_configured_floor(st):
    cfg = config_with(leaderboard__news__min_relevance=0.3)
    add_news(st, "NVDA legacy true reading", relevant=True)
    assert len(velocity(st, cfg).for_ticker(T).catalysts) == 1  # true reads as 1.0