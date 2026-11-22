"""S1.5 hash contracts: baskets are a required screen-hash input (PRD §4.4)
and numeric normalization keeps int/float spellings of the same value in one
calibration scope."""

import pytest

from moomoo_bot.probability.hashes import fit_scope_hash, geometry_hash, screen_hash

GEOMETRY = dict(bracket_mode="atr", sl_bp=135.0, tp_bp=202.5, horizon_bars=4,
                horizon_minutes=60, reward_risk=1.5, geometry_version="equity-atr-v1")

SCREEN = dict(source="leaderboard", top_n=5, require_persistence=False, include_held=True,
              basket_priority=["broad_etf", "low_vol", "high_vol"],
              leaderboard_weights={"high_vol": {"conformity": 0.25, "news": 0.45}},
              eligibility={"max_spread_bps": 25, "min_addv_usd": 20000000},
              baskets={"high_vol": ["NVDA", "AMD"], "broad_etf": ["SPY"]})


def test_screen_hash_requires_baskets():
    without = {key: value for key, value in SCREEN.items() if key != "baskets"}
    with pytest.raises(TypeError):
        screen_hash(**without)


def test_geometry_hash_int_and_float_values_are_equivalent():
    ints = {**GEOMETRY, "sl_bp": 135, "tp_bp": 202, "reward_risk": 2}
    floats = {**GEOMETRY, "sl_bp": 135.0, "tp_bp": 202.0, "reward_risk": 2.0}
    assert ints["sl_bp"] == floats["sl_bp"] and ints["reward_risk"] == floats["reward_risk"]
    assert geometry_hash(**ints) == geometry_hash(**floats)


def test_screen_hash_nested_int_and_float_values_are_equivalent():
    ints = {**SCREEN, "top_n": 5,
            "eligibility": {"max_spread_bps": 25, "min_addv_usd": 20000000},
            "leaderboard_weights": {"high_vol": {"conformity": 0.25, "news": 1}}}
    floats = {**SCREEN, "top_n": 5.0,
              "eligibility": {"max_spread_bps": 25.0, "min_addv_usd": 20000000.0},
              "leaderboard_weights": {"high_vol": {"conformity": 0.25, "news": 1.0}}}
    assert screen_hash(**ints) == screen_hash(**floats)


def test_screen_hash_ignores_absent_allocation_and_tracks_active_overlay():
    legacy = screen_hash(**SCREEN)
    assert screen_hash(**SCREEN, candidate_allocation=None) == legacy
    assert screen_hash(**SCREEN, candidate_allocation={}) == legacy
    overlay = {"mode": "overlay", "version": "overlay-v1", "weights": {"rank": 0.4}}
    assert screen_hash(**SCREEN, candidate_allocation=overlay) != legacy
    assert screen_hash(**SCREEN, candidate_allocation=overlay) != screen_hash(
        **SCREEN, candidate_allocation={**overlay, "version": "overlay-v2"})


def test_bool_does_not_normalize_to_a_number():
    assert screen_hash(**SCREEN) != screen_hash(**{**SCREEN, "include_held": 1})


def test_universe_policy_is_the_scope_and_membership_is_not():
    policy = {"provider": "arrangement", "quota_version": 1,
              "baskets": ["broad_etf", "low_vol", "high_vol", "leveraged", "sector_etf"],
              "etf_whitelist_version": 1}
    with pytest.raises(TypeError):
        screen_hash(**SCREEN, universe_policy=policy)  # both inputs is ambiguous
    base = {key: value for key, value in SCREEN.items() if key != "baskets"}
    a = screen_hash(**base, universe_policy=policy)
    assert a == screen_hash(**base, universe_policy=dict(policy))
    assert a != screen_hash(**base, universe_policy={**policy, "quota_version": 2})


def test_hashes_are_stable_and_sensitive():
    assert geometry_hash(**GEOMETRY) == geometry_hash(**GEOMETRY)
    assert geometry_hash(**GEOMETRY) != geometry_hash(**{**GEOMETRY, "sl_bp": 140.0})
    assert screen_hash(**SCREEN) == screen_hash(**SCREEN)
    # dict insertion order never changes the hash
    assert screen_hash(**dict(reversed(list(SCREEN.items())))) == screen_hash(**SCREEN)
    assert screen_hash(**SCREEN) != screen_hash(**{**SCREEN, "top_n": 6})
    assert screen_hash(**SCREEN) != screen_hash(**{**SCREEN, "source": "all"})
    # basket definitions and priority order are scope inputs
    assert screen_hash(**SCREEN) != screen_hash(
        **{**SCREEN, "baskets": {"high_vol": ["NVDA"], "broad_etf": ["SPY"]}})
    assert screen_hash(**SCREEN) != screen_hash(
        **{**SCREEN, "basket_priority": list(reversed(SCREEN["basket_priority"]))})
    fit = dict(question="long_bracket", forecaster_version="v1", horizon_bars=4,
               geometry_hash=geometry_hash(**GEOMETRY), screen_hash=screen_hash(**SCREEN))
    assert fit_scope_hash(**fit) == fit_scope_hash(**fit)
    assert fit_scope_hash(**fit) != fit_scope_hash(**{**fit, "horizon_bars": 2})
    assert fit_scope_hash(**fit) != fit_scope_hash(**{**fit, "forecaster_version": "v2"})
