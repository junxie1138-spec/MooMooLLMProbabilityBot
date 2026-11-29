"""P6 tests: the sizing arithmetic, every cap in the stack, the percentile bands,
and the hand-off into the EXISTING competition wall.

Hand-computable numbers with the shipped config (risk_per_name 0.0035, ATR x2,
max_target 0.08, multipliers 1.25/1.00/0.75/0, slippage 5bps, edge capture 0.5):

    price 100, ATR 4  -> stop 0.08 -> base 0.04375
        p95 x1.25 = 0.0546875   p75 x1.00 = 0.04375   p50 x0.75 = 0.0328125
    price 100, ATR 1  -> stop 0.02 -> base 0.175    -> x1.25 clipped to 0.08
    atr_pct 0.04      -> edge 200bps, cost 10bps (no spread) -> 1.5x = 15bps
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import moomoo_bot.broker.fake as fake_mod
from helpers import BASKETS_PATH, DAY, Clock, config_with, real_config, store
from moomoo_bot.baskets import BasketManager
from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.correlation import cluster_factors, look_through_weights
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.sizing import (ADD_FLOOR_PERCENTILE, EXIT_REVIEW_PERCENTILE,
                               SizingContext, base_weight, basket_capacity,
                               edge_clears_cost, expected_edge_bps, headrooms,
                               rank_multiplier, size_position, stop_distance_pct)
from moomoo_bot.validation import ProposalValidator
from test_correlation import evidence_item, proposal, set_active

CFG = real_config()
BASKET_MGR = BasketManager(BASKETS_PATH)
BASKETS = BASKET_MGR.current()
HIGH_VOL = ("NVDA", "AMD", "TSLA", "MU", "GOOGL")
NOW = DAY.replace(hour=11, minute=15)


def ctx(**over) -> SizingContext:
    """A clean, fully funded, rank-1 name with a 4% ATR: nothing binds but the
    single-name cap, so each test can turn on exactly one constraint."""
    base = dict(ticker="NVDA", basket="high_vol", equity=100_000.0, cash=100_000.0,
                price=100.0, atr=4.0, atr_pct=0.04, percentile=95.0, rank=1,
                entry_ready=True, basket_members=HIGH_VOL, basket_ceiling=0.15)
    base.update(over)
    return SizingContext(**base)


# -- rank multiplier ----------------------------------------------------------


@pytest.mark.parametrize("percentile,expected", [
    (None, 0.0), (39.9, 0.0), (40.0, 0.75), (69.9, 0.75),
    (70.0, 1.00), (89.9, 1.00), (90.0, 1.25), (100.0, 1.25)])
def test_rank_multiplier_band_edges(percentile, expected):
    assert rank_multiplier(percentile, CFG) == pytest.approx(expected)


def test_rank_multiplier_table_is_config_driven():
    snap = config_with(leaderboard__sizing__rank_multipliers={
        "p90": 2.0, "p70": 1.5, "p40": 0.5, "below_p40": 0.1})
    assert rank_multiplier(95.0, snap) == 2.0
    assert rank_multiplier(50.0, snap) == 0.5
    assert rank_multiplier(10.0, snap) == 0.1


def test_missing_multiplier_table_never_leverages_up():
    snap = config_with(leaderboard__sizing__rank_multipliers={})
    assert rank_multiplier(99.0, snap) == 0.0


# -- stop distance and base weight --------------------------------------------


def test_stop_distance_is_atr_multiple_over_price():
    assert stop_distance_pct(4.0, 100.0, CFG) == pytest.approx(0.08)
    assert stop_distance_pct(1.0, 100.0, CFG) == pytest.approx(0.02)
    assert stop_distance_pct(4.0, 200.0, CFG) == pytest.approx(0.04)


@pytest.mark.parametrize("atr,price", [(None, 100.0), (0.0, 100.0), (-1.0, 100.0),
                                       (4.0, 0.0), (4.0, -5.0)])
def test_no_measurable_range_means_no_stop(atr, price):
    assert stop_distance_pct(atr, price, CFG) is None
    assert base_weight(atr, price, CFG) is None


def test_base_weight_loses_exactly_risk_per_name_at_the_stop():
    # 0.0035 / 0.08 = 0.04375: a 4.375% position stopped 8% away loses 0.35%
    assert base_weight(4.0, 100.0, CFG) == pytest.approx(0.04375)
    assert base_weight(4.0, 100.0, CFG) * stop_distance_pct(4.0, 100.0, CFG) == \
        pytest.approx(0.0035)


def test_base_weight_scales_inversely_with_volatility():
    quiet = base_weight(2.0, 100.0, CFG)
    loud = base_weight(8.0, 100.0, CFG)
    assert quiet == pytest.approx(0.0875)
    assert loud == pytest.approx(0.021875)
    assert quiet == pytest.approx(4 * loud)


def test_risk_per_name_and_stop_multiple_are_config_driven():
    snap = config_with(leaderboard__sizing__risk_per_name_pct=0.007,
                       leaderboard__sizing__atr_stop_multiple=1.0)
    assert base_weight(4.0, 100.0, snap) == pytest.approx(0.007 / 0.04)


# -- expected edge vs cost ----------------------------------------------------


def test_expected_edge_is_atr_fraction_times_capture():
    assert expected_edge_bps(0.04, CFG) == pytest.approx(200.0)
    assert expected_edge_bps(0.001, CFG) == pytest.approx(5.0)


@pytest.mark.parametrize("atr_pct", [None, 0.0, -0.01])
def test_unknown_edge_is_not_a_free_trade(atr_pct):
    assert expected_edge_bps(atr_pct, CFG) is None
    assert not edge_clears_cost(None, 0.0, CFG)


def test_edge_must_clear_one_and_a_half_times_cost():
    assert edge_clears_cost(200.0, 10.0, CFG)
    assert edge_clears_cost(15.0, 10.0, CFG)      # exactly at the ratio
    assert not edge_clears_cost(14.9, 10.0, CFG)
    assert edge_clears_cost(0.0, 0.0, CFG)        # zero cost, zero edge: no hurdle


def test_cost_reserve_is_spread_plus_both_legs_of_slippage():
    decision = size_position(ctx(spread_bps=25.0), CFG)
    assert decision.cost_bps == pytest.approx(35.0)   # 25 + 2*5
    assert size_position(ctx(), CFG).cost_bps == pytest.approx(10.0)


# -- headrooms ----------------------------------------------------------------


def test_default_headrooms_are_the_shipped_caps():
    rooms = headrooms(ctx(), CFG)
    assert rooms["single_name"] == pytest.approx(0.08)
    assert rooms["bot_position"] == pytest.approx(0.25)
    assert rooms["cash_floor"] == pytest.approx(0.75)   # all cash, 25% floor
    assert rooms["total_gross"] == pytest.approx(0.75)  # 75% maximum invested
    assert rooms["basket"] == pytest.approx(0.15)
    assert "sector" not in rooms and "cluster" not in rooms


def test_group_headrooms_subtract_the_names_own_current_weight():
    rooms = headrooms(ctx(current_weight=0.05, effective_weights={"NVDA": 0.05, "AMD": 0.06},
                          cluster="semis", cluster_members=("NVDA", "AMD"),
                          sector="semiconductors", sector_members=("NVDA", "AMD", "MU")), CFG)
    assert rooms["single_name"] == pytest.approx(0.03)
    assert rooms["basket"] == pytest.approx(0.15 - 0.11)
    assert rooms["cluster"] == pytest.approx(0.10 - 0.11)          # already over
    assert rooms["cluster_basket"] == pytest.approx(0.09 - 0.11)
    assert rooms["sector"] == pytest.approx(0.25 - 0.11)


def test_singleton_groups_add_no_concentration_cap():
    rooms = headrooms(ctx(cluster="solo", cluster_members=("NVDA",),
                          sector="semiconductors", sector_members=("NVDA",)), CFG)
    assert "cluster" not in rooms and "sector" not in rooms


def test_cluster_basket_cap_is_a_fraction_of_the_basket_ceiling():
    rooms = headrooms(ctx(cluster="semis", cluster_members=("NVDA", "AMD"),
                          effective_weights={"AMD": 0.06}), CFG)
    assert rooms["cluster_basket"] == pytest.approx(0.60 * 0.15 - 0.06)
    assert rooms["cluster"] == pytest.approx(0.10 - 0.06)


def test_cluster_members_outside_the_basket_still_bind_the_nav_cap():
    rooms = headrooms(ctx(cluster="semis", cluster_members=("NVDA", "AMD", "MU"),
                          basket_members=("NVDA", "AMD"),
                          effective_weights={"AMD": 0.02, "MU": 0.06}), CFG)
    assert rooms["cluster"] == pytest.approx(0.10 - 0.08)
    assert rooms["cluster_basket"] == pytest.approx(0.09 - 0.02)   # MU is not in-basket
    assert rooms["basket"] == pytest.approx(0.15 - 0.02)


def test_cash_floor_headroom_goes_negative_below_the_floor():
    assert headrooms(ctx(cash=27_000.0), CFG)["cash_floor"] == pytest.approx(0.02)
    assert headrooms(ctx(cash=25_000.0), CFG)["cash_floor"] == pytest.approx(0.0)
    assert headrooms(ctx(cash=10_000.0), CFG)["cash_floor"] == pytest.approx(-0.15)


def test_zero_equity_has_no_cash_headroom():
    assert headrooms(ctx(equity=0.0, cash=0.0), CFG)["cash_floor"] == pytest.approx(-0.25)


def test_total_gross_room_counts_direct_exposure_only():
    direct = {"SPY": 0.40, "QQQ": 0.20, "NVDA": 0.05}
    rooms = headrooms(ctx(gross_weight=0.65, current_weight=0.05,
                          effective_weights=direct), CFG)
    assert rooms["total_gross"] == pytest.approx(0.10)
    # look-through would double count the ETFs; direct weights are authoritative
    assert headrooms(ctx(gross_weight=0.65, current_weight=0.05,
                         effective_weights=look_through_weights(direct, BASKETS)),
                     CFG)["total_gross"] == pytest.approx(0.10)


def test_duplicate_basket_members_are_counted_once():
    rooms = headrooms(ctx(basket_members=("NVDA", "AMD", "AMD"),
                          effective_weights={"AMD": 0.06}), CFG)
    assert rooms["basket"] == pytest.approx(0.09)


# -- the happy path and the target ceiling ------------------------------------


def test_rank_confirmed_entry_buys_the_volatility_target():
    decision = size_position(ctx(), CFG)
    assert decision.action == "buy"
    assert decision.target_weight == pytest.approx(0.0546875)
    assert decision.base_weight == pytest.approx(0.04375)
    assert decision.multiplier == pytest.approx(1.25)
    assert decision.binding is None
    assert decision.delta_weight == pytest.approx(0.0546875)
    assert decision.edge_bps == pytest.approx(200.0)


def test_max_target_weight_clips_a_quiet_name():
    decision = size_position(ctx(atr=1.0, atr_pct=0.01), CFG)
    assert decision.base_weight == pytest.approx(0.175)
    assert decision.target_weight == pytest.approx(0.08)   # not 0.21875
    assert decision.action == "buy"


def test_rank_multiplier_changes_the_size_between_bands():
    high = size_position(ctx(percentile=95.0), CFG)
    mid = size_position(ctx(percentile=75.0), CFG)
    assert high.target_weight == pytest.approx(0.0546875)
    assert mid.target_weight == pytest.approx(0.04375)
    assert high.target_weight > mid.target_weight


def test_reapplying_the_same_target_is_idempotent():
    first = size_position(ctx(), CFG)
    again = size_position(ctx(current_weight=first.target_weight,
                              effective_weights={"NVDA": first.target_weight}), CFG)
    assert again.action == "hold" and again.target_weight == first.target_weight
    assert again.delta_weight == 0.0


# -- each cap binds in turn ---------------------------------------------------


def test_single_name_cap_binds_and_is_named():
    # the shipped single-name cap equals max_target_weight, so it only binds
    # when it is tightened (or when look-through inflates the effective weight)
    tight = config_with(leaderboard__caps__single_name_pct=0.03)
    decision = size_position(ctx(), tight)
    assert decision.action == "buy"
    assert decision.target_weight == pytest.approx(0.03)
    assert decision.binding == "single_name"


def test_single_name_cap_does_not_bind_below_the_target():
    decision = size_position(ctx(current_weight=0.05, effective_weights={"NVDA": 0.05}), CFG)
    assert decision.target_weight == pytest.approx(0.0546875)   # still under the 8% cap
    assert decision.binding is None


def test_cluster_nav_cap_binds_and_is_named():
    decision = size_position(ctx(cluster="semis", cluster_members=("NVDA", "AMD", "MU"),
                                 basket_members=("NVDA", "AMD"),
                                 effective_weights={"AMD": 0.02, "MU": 0.06}), CFG)
    assert decision.target_weight == pytest.approx(0.02)
    assert decision.binding == "cluster"


def test_cluster_basket_cap_binds_and_is_named():
    decision = size_position(ctx(cluster="semis", cluster_members=("NVDA", "AMD"),
                                 effective_weights={"AMD": 0.06}), CFG)
    assert decision.target_weight == pytest.approx(0.03)
    assert decision.binding == "cluster_basket"


def test_sector_cap_binds_and_is_named():
    decision = size_position(ctx(sector="semiconductors",
                                 sector_members=("NVDA", "AMD", "MU", "INTC"),
                                 basket_members=("NVDA", "TSLA"),
                                 effective_weights={"AMD": 0.10, "MU": 0.08, "INTC": 0.05}), CFG)
    assert decision.target_weight == pytest.approx(0.02)
    assert decision.binding == "sector"


def test_basket_ceiling_binds_and_is_named():
    decision = size_position(ctx(effective_weights={"AMD": 0.06, "TSLA": 0.05}), CFG)
    assert decision.target_weight == pytest.approx(0.04)
    assert decision.binding == "basket"


def test_cash_floor_binds_and_is_named():
    decision = size_position(ctx(cash=27_000.0), CFG)
    assert decision.target_weight == pytest.approx(0.02)
    assert decision.binding == "cash_floor"


def test_disabled_basket_ceiling_leaves_no_room():
    decision = size_position(ctx(basket="leveraged", basket_ceiling=0.0,
                                 basket_members=("TQQQ", "NVDA")), CFG)
    assert decision.action == "skip" and decision.target_weight == 0.0
    assert decision.binding == "basket"


def test_exhausted_cash_floor_stops_new_risk():
    decision = size_position(ctx(cash=10_000.0), CFG)
    assert decision.action == "skip" and decision.target_weight == 0.0
    assert decision.binding == "cash_floor"
    assert "cash_floor" in decision.reason


def test_the_tightest_cap_wins_when_several_bind():
    decision = size_position(ctx(cash=26_000.0,                       # room 0.01
                                 effective_weights={"AMD": 0.06},     # basket room 0.09
                                 cluster="semis", cluster_members=("NVDA", "AMD")), CFG)
    assert decision.binding == "cash_floor"
    assert decision.target_weight == pytest.approx(0.01)


# -- look-through -------------------------------------------------------------


def test_etf_look_through_tightens_the_single_name_room():
    direct = {"NVDA": 0.02, "SPY": 0.35}
    effective = look_through_weights(direct, BASKETS)
    assert effective["NVDA"] == pytest.approx(0.02 + 0.35 * 0.075)
    assert effective["SPY"] == pytest.approx(0.35)          # the ETF keeps its own weight
    decision = size_position(ctx(current_weight=0.02, effective_weights=effective), CFG)
    assert decision.binding == "single_name"
    assert decision.target_weight == pytest.approx(0.02 + (0.08 - effective["NVDA"]))
    # the resulting EFFECTIVE exposure sits exactly on the cap, never above it
    assert decision.target_weight + 0.35 * 0.075 == pytest.approx(0.08)


def test_without_look_through_the_same_name_sizes_larger():
    direct = {"NVDA": 0.02, "SPY": 0.35}
    plain = size_position(ctx(current_weight=0.02, effective_weights=direct), CFG)
    through = size_position(ctx(current_weight=0.02,
                                effective_weights=look_through_weights(direct, BASKETS)), CFG)
    assert plain.target_weight == pytest.approx(0.0546875) and plain.binding is None
    assert through.target_weight < plain.target_weight


def test_look_through_counts_a_name_held_via_two_etfs_once_per_basket():
    direct = {"SPY": 0.20, "QQQ": 0.10}
    effective = look_through_weights(direct, BASKETS)
    nvda = effective["NVDA"]
    assert nvda == pytest.approx(0.20 * BASKETS.holdings("SPY")["NVDA"]
                                 + 0.10 * BASKETS.holdings("QQQ")["NVDA"])
    rooms = headrooms(ctx(current_weight=0.0, effective_weights=effective), CFG)
    assert rooms["single_name"] == pytest.approx(0.08 - nvda)


def test_unmodeled_etf_residual_is_never_attributed():
    effective = look_through_weights({"SPY": 0.30}, BASKETS)
    assert sum(effective.values()) == pytest.approx(0.30 + 0.30 * BASKETS.holdings_coverage("SPY"))
    assert sum(effective.values()) < 0.60      # the 62.5% unmodeled residual stays unattributed


# -- percentile bands ---------------------------------------------------------


def test_hold_reduce_band_reduces_an_overweight_holding():
    decision = size_position(ctx(percentile=50.0, current_weight=0.06,
                                 effective_weights={"NVDA": 0.06}), CFG)
    assert decision.action == "reduce"
    assert decision.target_weight == pytest.approx(0.0328125)
    assert decision.multiplier == pytest.approx(0.75)


def test_hold_reduce_band_never_adds_to_a_holding():
    decision = size_position(ctx(percentile=50.0, current_weight=0.02,
                                 effective_weights={"NVDA": 0.02}), CFG)
    assert decision.action == "hold" and decision.target_weight == pytest.approx(0.02)


def test_hold_reduce_band_opens_no_new_position():
    decision = size_position(ctx(percentile=50.0), CFG)
    assert decision.action == "skip" and decision.target_weight == 0.0
    assert "hold/reduce" in decision.reason


def test_below_the_exit_review_percentile_a_holding_is_flagged_not_sold():
    decision = size_position(ctx(percentile=30.0, current_weight=0.05,
                                 effective_weights={"NVDA": 0.05}), CFG)
    assert decision.action == "exit_review"
    assert decision.target_weight == pytest.approx(0.05)   # the risk tiers decide the exit
    assert decision.delta_weight == 0.0
    assert "below 40" in decision.reason


def test_below_the_exit_review_percentile_an_unheld_name_is_skipped():
    decision = size_position(ctx(percentile=30.0), CFG)
    assert decision.action == "skip" and decision.target_weight == 0.0


def test_unscored_name_is_skipped():
    decision = size_position(ctx(percentile=None), CFG)
    assert decision.action == "skip" and "unscored" in decision.reason


def test_band_constants_match_the_multiplier_table():
    assert ADD_FLOOR_PERCENTILE == 70.0 and EXIT_REVIEW_PERCENTILE == 40.0
    assert rank_multiplier(EXIT_REVIEW_PERCENTILE, CFG) > 0.0
    assert rank_multiplier(EXIT_REVIEW_PERCENTILE - 0.1, CFG) == 0.0


# -- gates carried over from the leaderboard ----------------------------------


def test_ineligible_name_is_skipped_with_the_gate_reason():
    decision = size_position(ctx(eligible=False, eligibility_reason="price below $1"), CFG)
    assert decision.action == "skip" and "price below $1" in decision.reason


def test_blocked_name_is_skipped_with_the_block_reason():
    decision = size_position(ctx(blocked=True, block_reason="spread 40.0bps"), CFG)
    assert decision.action == "skip" and "spread 40.0bps" in decision.reason


def test_blocked_holding_is_held_not_liquidated():
    decision = size_position(ctx(blocked=True, block_reason="basket disabled",
                                 current_weight=0.04, effective_weights={"NVDA": 0.04}), CFG)
    assert decision.action == "hold" and decision.target_weight == pytest.approx(0.04)


def test_a_blocked_holding_below_the_review_band_still_gets_an_exit_review():
    decision = size_position(ctx(blocked=True, percentile=20.0, current_weight=0.04,
                                 effective_weights={"NVDA": 0.04}), CFG)
    assert decision.action == "exit_review"   # blocking entries never suppresses an exit


def test_not_entry_ready_name_is_skipped():
    decision = size_position(ctx(entry_ready=False), CFG)
    assert decision.action == "skip" and "entry-ready" in decision.reason


def test_rank_six_is_never_sized_even_when_ready():
    # entry_ready is the leaderboard's verdict; a rank-6 row is never ready
    decision = size_position(ctx(rank=6, entry_ready=False), CFG)
    assert decision.action == "skip"


# -- edge and notional gates --------------------------------------------------


def test_thin_edge_does_not_pay_for_the_trade():
    decision = size_position(ctx(atr_pct=0.001), CFG)   # edge 5bps vs 15bps hurdle
    assert decision.action == "skip"
    assert "expected edge 5.0bps" in decision.reason


def test_wide_spread_raises_the_hurdle():
    tight = size_position(ctx(atr_pct=0.004, spread_bps=0.0), CFG)
    wide = size_position(ctx(atr_pct=0.004, spread_bps=25.0), CFG)
    assert tight.action == "buy"      # edge 20bps >= 1.5 * 10
    assert wide.action == "skip"      # edge 20bps <  1.5 * 35


def test_unknown_edge_blocks_the_trade():
    decision = size_position(ctx(atr_pct=None), CFG)
    assert decision.action == "skip" and "expected edge unknown" in decision.reason


def test_no_atr_means_no_defensible_stop():
    decision = size_position(ctx(atr=None), CFG)
    assert decision.action == "skip" and "ATR" in decision.reason


def test_dust_delta_below_min_notional_is_not_traded():
    decision = size_position(ctx(equity=500.0, cash=500.0), CFG)
    assert decision.action == "skip" and "min trade notional" in decision.reason


def test_dust_reduce_on_a_small_holding_is_not_traded():
    decision = size_position(ctx(equity=1000.0, cash=1000.0, percentile=50.0,
                                 current_weight=0.05, effective_weights={"NVDA": 0.05}), CFG)
    assert decision.action == "hold" and decision.target_weight == pytest.approx(0.05)
    assert "min trade notional" in decision.reason


# -- invariant 5: caps limit adding, never reducing ---------------------------


def test_negative_headroom_never_blocks_a_reduce():
    decision = size_position(ctx(cash=10_000.0,              # cash floor already breached
                                 current_weight=0.06, effective_weights={"NVDA": 0.06}), CFG)
    assert decision.action == "reduce"
    assert decision.target_weight == pytest.approx(0.0546875)   # not clamped up to 0.06
    assert decision.binding is None


def test_an_over_cap_holding_is_trimmed_toward_target_not_blocked():
    decision = size_position(ctx(current_weight=0.20, effective_weights={"NVDA": 0.20}), CFG)
    assert decision.headrooms["single_name"] < 0
    assert decision.action == "reduce"                      # negative room never blocks a trim
    assert decision.target_weight == pytest.approx(0.0546875)


def test_cluster_over_cap_still_allows_a_reduce():
    decision = size_position(ctx(percentile=50.0, current_weight=0.07,
                                 cluster="semis", cluster_members=("NVDA", "AMD"),
                                 effective_weights={"NVDA": 0.07, "AMD": 0.08}), CFG)
    assert decision.headrooms["cluster"] < 0
    assert decision.action == "reduce"
    assert decision.target_weight == pytest.approx(0.0328125)


def test_target_weight_is_never_negative_and_never_above_the_bot_cap():
    for percentile in (0.0, 39.0, 50.0, 70.0, 95.0):
        for current in (0.0, 0.02, 0.09, 0.30):
            decision = size_position(ctx(percentile=percentile, current_weight=current,
                                         effective_weights={"NVDA": current}), CFG)
            # an existing over-cap holding may be held or trimmed, never grown
            assert 0.0 <= decision.target_weight <= max(0.08, current) + 1e-9
            assert decision.action in {"buy", "reduce", "hold", "exit_review", "skip"}
            if decision.action == "buy":
                assert decision.target_weight > current
            if decision.action in {"hold", "exit_review", "skip"}:
                assert decision.target_weight == pytest.approx(current)


def test_decision_serializes_for_the_audit_log():
    payload = size_position(ctx(), CFG).as_dict()
    assert payload["ticker"] == "NVDA" and payload["action"] == "buy"
    assert payload["headrooms"]["single_name"] == pytest.approx(0.08)
    assert not any(k.startswith("_") for k in payload)
    assert "delta_weight" not in payload      # a property, not a stored field


# -- basket capacity ----------------------------------------------------------


def row(ticker, basket, rank, ready):
    return SimpleNamespace(ticker=ticker, basket=basket, rank=rank, entry_ready=ready)


def test_basket_capacity_counts_only_ready_top_five():
    rows = [row("NVDA", "high_vol", 1, True), row("AMD", "high_vol", 2, True),
            row("TSLA", "high_vol", 3, False), row("MU", "high_vol", 6, True),
            row("SPY", "broad_etf", 1, True), row("QQQ", "broad_etf", 2, True)]
    assert basket_capacity(rows, CFG) == {"high_vol": 2, "broad_etf": 2}


def test_blocked_capacity_stays_cash_rather_than_going_to_rank_six():
    rows = [row("NVDA", "high_vol", 1, True), row("AMD", "high_vol", 2, False),
            row("TSLA", "high_vol", 3, False), row("MU", "high_vol", 4, False),
            row("GOOGL", "high_vol", 5, False), row("AVGO", "high_vol", 6, False)]
    capacity = basket_capacity(rows, CFG)
    assert capacity == {"high_vol": 1}      # four slots stay in cash, rank 6 gets nothing
    assert size_position(ctx(rank=6, entry_ready=False, ticker="AVGO"), CFG).action == "skip"


def test_empty_basket_has_no_capacity():
    assert basket_capacity([], CFG) == {}


# -- hand-off into the existing competition wall ------------------------------


def wall_env(monkeypatch, *, cash=100_000.0, config=None, tickers=("NVDA", "AMD", "TSLA")):
    st = store()
    clock = Clock(NOW)
    monkeypatch.setattr(fake_mod, "now_utc", clock)
    fake = FakeBroker(cash=cash, now=clock,
                      prices={"NVDA": 100.0, "AMD": 120.0, "TSLA": 240.0, "SPY": 500.0})
    session = BrokerSession(fake, rate_limiter=RateLimiter(
        {"order": (10_000, 1.0), "quote": (10_000, 1.0)}), sleep=lambda _: None)
    session.connect()
    portfolio = PortfolioState(session, st, tickers=list(tickers), stale_seconds=60, now=clock)
    portfolio.refresh()
    snap_cfg = config or config_with(
        probability__directional__contest_cutoff_et="15:30")
    validator = ProposalValidator(st, snap_cfg, portfolio, MarketCalendar(), now=clock,
                                  extra_factors=lambda: cluster_factors(st, snap_cfg, BASKET_MGR))
    set_active(st, clock, snap_cfg, portfolio)
    eid = evidence_item(st, clock)
    return SimpleNamespace(store=st, clock=clock, fake=fake, portfolio=portfolio,
                           validator=validator, config=snap_cfg, eid=eid)


def sized_ctx(env, **over):
    snap = env.portfolio.snapshot()
    quote = snap.quotes.get("NVDA")
    base = dict(equity=snap.account.equity, cash=snap.account.cash,
                price=quote.price if quote else 100.0)
    base.update(over)
    return ctx(**base)


def test_sized_target_is_accepted_by_the_existing_validator(monkeypatch):
    env = wall_env(monkeypatch)
    decision = size_position(sized_ctx(env), CFG)
    assert decision.action == "buy"
    result = env.validator.validate(proposal("NVDA", decision.target_weight, env.eid),
                                    "d1", env.clock())
    assert result.approved, result.reasons
    order = result.orders[0]
    assert order["side"] == "buy"
    assert order["notional"] <= decision.target_weight * 100_000.0
    assert order["notional"] > decision.target_weight * 100_000.0 - 100.0


def test_whole_share_rounding_never_creates_a_duplicate_order(monkeypatch):
    env = wall_env(monkeypatch)
    decision = size_position(sized_ctx(env), CFG)
    order = env.validator.size_order("NVDA", decision.target_weight, env.portfolio.snapshot())
    assert order is not None and order["side"] == "buy"
    assert order["quantity"] == 54.0            # floor(0.0546875 * 100k / $100)
    env.fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=order["quantity"],
                                       order_type="market", client_order_id="sized-1"))
    env.portfolio.refresh()
    held = env.portfolio.snapshot().positions[0].market_val / 100_000.0
    again = size_position(sized_ctx(env, current_weight=held,
                                    effective_weights={"NVDA": held}), CFG)
    # the whole-share remainder is under one share: size_order must not re-buy
    assert again.delta_weight * 100_000.0 < 100.0
    assert env.validator.size_order("NVDA", again.target_weight,
                                    env.portfolio.snapshot()) is None


def test_the_daily_loss_stop_overrules_a_sized_buy(monkeypatch):
    env = wall_env(monkeypatch)
    first = size_position(sized_ctx(env), CFG)
    assert env.validator.validate(proposal("NVDA", first.target_weight, env.eid),
                                  "d1", env.clock()).approved   # baseline 100k
    env.fake._cash = 96_000.0                                   # 4% loss > 3% stop
    env.portfolio.refresh()
    decision = size_position(sized_ctx(env), CFG)
    assert decision.action == "buy"                             # sizing still wants the trade
    blocked = env.validator.validate(proposal("NVDA", decision.target_weight, env.eid),
                                     "d2", env.clock())
    assert not blocked.approved and any("daily loss" in r for r in blocked.reasons)


def test_the_kill_switch_overrules_a_sized_buy(monkeypatch):
    env = wall_env(monkeypatch, config=config_with(
        probability__directional__contest_cutoff_et="15:30",
        risk__daily_loss_stop_pct=0.5))
    assert env.validator.validate(proposal("NVDA", 0.05, env.eid), "d1", env.clock()).approved
    env.fake._cash = 89_000.0                                   # 11% drawdown
    env.portfolio.refresh()
    decision = size_position(sized_ctx(env), CFG)
    assert decision.action == "buy"
    blocked = env.validator.validate(proposal("NVDA", decision.target_weight, env.eid),
                                     "d2", env.clock())
    assert not blocked.approved and any("kill switch" in r for r in blocked.reasons)


def test_a_sized_exit_is_never_blocked_by_the_wall(monkeypatch):
    env = wall_env(monkeypatch)
    env.fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=60.0,
                                       order_type="market", client_order_id="seed-nvda"))
    env.fake._cash = 10_000.0                 # cash floor breached, buying power gone
    env.portfolio.refresh()
    decision = size_position(sized_ctx(env, percentile=50.0, current_weight=0.06,
                                       effective_weights={"NVDA": 0.06}), CFG)
    assert decision.action == "reduce"
    result = env.validator.validate(proposal("NVDA", decision.target_weight, env.eid,
                                             action="sell"), "d1", env.clock())
    assert result.approved, result.reasons
    assert result.orders[0]["side"] == "sell"


def test_competition_single_stock_cap_is_the_outer_bound(monkeypatch):
    # bot caps relaxed past the competition's 40%: the wall must still bind
    loose = config_with(probability__directional__contest_cutoff_et="15:30",
                        leaderboard__caps__single_name_pct=0.60,
                        leaderboard__sizing__max_target_weight=0.60,
                        leaderboard__ceilings__high_vol=0.60,
                        risk__max_position_pct=0.60)
    env = wall_env(monkeypatch, config=loose)
    decision = size_position(sized_ctx(env, atr=1.0, atr_pct=0.01, basket_ceiling=0.60), loose)
    assert decision.target_weight == pytest.approx(0.21875)
    assert env.validator.validate(proposal("NVDA", decision.target_weight, env.eid),
                                  "d1", env.clock()).approved   # 21.9% < 40%
    bigger = size_position(sized_ctx(env, atr=0.5, atr_pct=0.005, basket_ceiling=0.60), loose)
    assert bigger.target_weight == pytest.approx(0.4375)   # 0.0035/0.01 x 1.25
    rejected = env.validator.validate(proposal("NVDA", bigger.target_weight, env.eid),
                                      "d2", env.clock())
    assert not rejected.approved
    assert any("40" in r for r in rejected.reasons), rejected.reasons