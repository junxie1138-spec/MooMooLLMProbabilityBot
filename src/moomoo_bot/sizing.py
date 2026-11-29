"""Volatility sizing and the bot's own cap stack (plan P6).

    base = risk_per_name / stop_distance   (stop = ATR x multiple)
    -> x rank multiplier
    -> min(single-name, sector, cluster, look-through, basket, cash-floor room)
    -> TARGET WEIGHT handed to validation.size_order / validate

Nothing here submits an order. The competition wall, the simulator cost reserve,
the daily-loss stop and the kill switch stay the outer authority.

Two rules shape the arithmetic:
- caps limit ADDING, never reducing. A headroom below zero stops new risk; it
  can never block or force an exit (invariant 5).
- the bot's caps are tighter than the competition's and are applied first, so a
  proposal that reaches validate is already inside the bot's own limits.

Percentile bands: >=70th may add; 40th-70th hold/reduce only; <40th is an exit
REVIEW flagged for the existing risk tiers, not a forced sell.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from .config import ConfigSnapshot
from .correlation import group_exposure
from .eligibility import execution_cost_bps

# Band edges mirror the rank_multipliers keys (p90 / p70 / p40 / below_p40).
ADD_FLOOR_PERCENTILE = 70.0
EXIT_REVIEW_PERCENTILE = 40.0


@dataclass(frozen=True)
class SizingContext:
    """One name's sizing inputs, gathered by the caller from the leaderboard row,
    the portfolio snapshot and the persisted correlation state."""

    ticker: str
    basket: str
    equity: float
    cash: float
    price: float
    atr: float | None = None
    atr_pct: float | None = None
    percentile: float | None = None
    rank: int | None = None
    entry_ready: bool = False
    eligible: bool = True
    blocked: bool = False
    spread_bps: float | None = None
    current_weight: float = 0.0
    gross_weight: float = 0.0
    effective_weights: Mapping[str, float] = field(default_factory=dict)
    cluster: str | None = None
    cluster_members: tuple[str, ...] = ()
    sector: str | None = None
    sector_members: tuple[str, ...] = ()
    basket_members: tuple[str, ...] = ()
    basket_ceiling: float = 0.0
    eligibility_reason: str = ""
    block_reason: str = ""


@dataclass(frozen=True)
class SizingDecision:
    ticker: str
    action: str                     # buy | reduce | hold | exit_review | skip
    target_weight: float
    current_weight: float = 0.0
    base_weight: float | None = None
    multiplier: float = 0.0
    headrooms: dict[str, float] = field(default_factory=dict)
    binding: str | None = None      # the cap that limited the add, for the audit log
    edge_bps: float | None = None
    cost_bps: float = 0.0
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def delta_weight(self) -> float:
        return self.target_weight - self.current_weight


def rank_multiplier(percentile: float | None, config: ConfigSnapshot) -> float:
    table = config.get("leaderboard.sizing.rank_multipliers", {}) or {}
    if percentile is None:
        return 0.0
    for key, floor in (("p90", 90.0), ("p70", 70.0), ("p40", 40.0)):
        if percentile >= floor:
            return float(table.get(key, 0.0))
    return float(table.get("below_p40", 0.0))


def stop_distance_pct(atr: float | None, price: float, config: ConfigSnapshot) -> float | None:
    """Stop distance as a fraction of price. None when ATR is unknown or flat:
    a name with no measurable range has no defensible stop, so it is not sized."""
    if atr is None or atr <= 0 or price <= 0:
        return None
    multiple = float(config.get("leaderboard.sizing.atr_stop_multiple", 2.0))
    distance = multiple * atr / price
    return distance if distance > 0 else None


def base_weight(atr: float | None, price: float, config: ConfigSnapshot) -> float | None:
    """The weight whose ATR-stop loses exactly risk_per_name_pct of equity."""
    distance = stop_distance_pct(atr, price, config)
    if distance is None:
        return None
    risk = float(config.get("leaderboard.sizing.risk_per_name_pct", 0.0035))
    return risk / distance


def expected_edge_bps(atr_pct: float | None, config: ConfigSnapshot) -> float | None:
    if atr_pct is None or atr_pct <= 0:
        return None
    capture = float(config.get("leaderboard.sizing.edge_capture_fraction", 0.5))
    return float(atr_pct) * 10_000.0 * capture


def edge_clears_cost(edge_bps: float | None, cost_bps: float, config: ConfigSnapshot) -> bool:
    """An unknown edge is not a free trade: it fails the check."""
    if edge_bps is None:
        return False
    ratio = float(config.get("leaderboard.sizing.min_edge_ratio", 1.5))
    return edge_bps >= ratio * cost_bps


def headrooms(ctx: SizingContext, config: ConfigSnapshot) -> dict[str, float]:
    """Remaining room under each bot cap, in weight fractions. Look-through
    weights are used so an ETF's slice of a name counts against that name's
    single-name, sector, cluster and basket room exactly once."""
    caps = config.get("leaderboard.caps", {}) or {}
    weights = dict(ctx.effective_weights)
    weights.setdefault(ctx.ticker, ctx.current_weight)
    basket = tuple(dict.fromkeys(ctx.basket_members))

    def room(cap: float, members: Iterable[str]) -> float:
        # the name's own current weight is part of every group it belongs to
        return cap - group_exposure((ctx.ticker, *members), weights)

    cash_floor = float(config.get("leaderboard.cash.hard_floor_pct", 0.25))
    total_gross = float(caps.get("total_gross_pct", 1.0 - cash_floor))
    out: dict[str, float] = {
        "single_name": float(caps.get("single_name_pct", 0.08)) - weights.get(ctx.ticker, 0.0),
        "bot_position": float(config.get("risk.max_position_pct", 0.25)) - ctx.current_weight,
        # direct gross exposure; look-through weights would double count ETF
        # holdings and must not be used for the total-invested ceiling
        "total_gross": total_gross - ctx.gross_weight,
        "cash_floor": (ctx.cash / ctx.equity if ctx.equity > 0 else 0.0) - cash_floor,
        "basket": room(ctx.basket_ceiling, basket),
    }
    if ctx.sector and len(ctx.sector_members) > 1:
        out["sector"] = room(float(caps.get("sector_nav_pct", 0.25)), ctx.sector_members)
    if ctx.cluster and len(ctx.cluster_members) > 1:
        out["cluster"] = room(float(caps.get("cluster_nav_pct", 0.10)), ctx.cluster_members)
        out["cluster_basket"] = room(float(caps.get("cluster_basket_fraction", 0.60))
                                     * ctx.basket_ceiling,
                                     [t for t in ctx.cluster_members if t in basket])
    return out


def size_position(ctx: SizingContext, config: ConfigSnapshot) -> SizingDecision:
    """Pure. Returns the target weight and the reason, never an order."""
    cost = execution_cost_bps(ctx.spread_bps,
                              float(config.get("execution.cost_model.slippage_bps", 0.0)))
    edge = expected_edge_bps(ctx.atr_pct, config)
    multiplier = rank_multiplier(ctx.percentile, config)
    base = base_weight(ctx.atr, ctx.price, config)
    current = ctx.current_weight
    rooms = headrooms(ctx, config)

    def decision(action: str, target: float, reason: str,
                 binding: str | None = None) -> SizingDecision:
        return SizingDecision(ctx.ticker, action, target, current, base, multiplier,
                              rooms, binding, edge, cost, reason)

    def no_new_risk(reason: str, binding: str | None = None) -> SizingDecision:
        if current > 0:
            if ctx.percentile is not None and ctx.percentile < EXIT_REVIEW_PERCENTILE:
                return decision("exit_review", current, reason, binding)
            return decision("hold", current, reason, binding)
        return decision("skip", 0.0, reason, binding)

    if not ctx.eligible:
        return no_new_risk(f"ineligible: {ctx.eligibility_reason or 'gate failed'}")
    if ctx.blocked:
        return no_new_risk(f"blocked: {ctx.block_reason or 'entry block'}")
    if ctx.percentile is None:
        return no_new_risk("no percentile: unscored")
    if ctx.percentile < EXIT_REVIEW_PERCENTILE:
        return no_new_risk(f"percentile {ctx.percentile:.0f} below {EXIT_REVIEW_PERCENTILE:.0f}")
    if not ctx.entry_ready:
        return no_new_risk("not entry-ready (rank or persistence)")
    if base is None:
        return no_new_risk("no ATR stop distance")
    if not edge_clears_cost(edge, cost, config):
        ratio = float(config.get("leaderboard.sizing.min_edge_ratio", 1.5))
        edge_text = "unknown" if edge is None else f"{edge:.1f}bps"
        return no_new_risk(f"expected edge {edge_text} below {ratio:.1f}x cost {cost:.1f}bps")

    desired = min(base * multiplier,
                  float(config.get("leaderboard.sizing.max_target_weight", 0.08)))
    if ctx.percentile < ADD_FLOOR_PERCENTILE:
        if current <= 0:
            return decision("skip", 0.0,
                            f"percentile {ctx.percentile:.0f} is hold/reduce only: no add")
        desired = min(desired, current)  # 40th-70th: hold/reduce only
    binding = None
    if desired > current:
        room = min(rooms.values()) if rooms else 0.0
        binding = min(rooms, key=lambda k: rooms[k]) if rooms else None
        if room < desired - current:
            desired = current + max(0.0, room)
        else:
            binding = None
    target = max(0.0, desired)

    min_notional = float(config.get("risk.min_trade_notional", 50))
    if 0 < abs(target - current) * ctx.equity < min_notional:
        return no_new_risk("delta below min trade notional", binding)
    if target > current:
        return decision("buy", target, "rank-confirmed entry inside every bot cap", binding)
    if target < current:
        return decision("reduce", target, "target below current weight")
    return no_new_risk(f"no room under {binding}" if binding else "already at target", binding)


def basket_capacity(rows: Iterable[Any], config: ConfigSnapshot) -> dict[str, int]:
    """How many names per basket are actually entry-ready. Fewer than top_n is
    normal: blocked capacity stays cash, it is never handed to rank 6."""
    top_n = int(config.get("leaderboard.entry.top_n", 5))
    out: dict[str, int] = {}
    for row in rows:
        if row.entry_ready and row.rank is not None and row.rank <= top_n:
            out[row.basket] = out.get(row.basket, 0) + 1
    return out