"""Competition guardrails — Moomoo x Qoder AI Paper Trading Agent Challenge.

The competition's hard ceilings, checked on every entry: 200 executed orders
per day, 100 positions, <=40% single-stock exposure, US-listed stocks/ETFs/
options only, no sub-$1 stocks, no companies below $500m. The bot's own risk
limits are tighter; these are the outer wall, not tuning knobs.

No cap here ever blocks an exit. A rule that traps a losing position is worse
than the breach it prevents, and the bankroll cannot be reset or revived.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .broker.types import InstrumentInfo
from .calendar import MarketCalendar
from .clock import now_utc
from .config import ConfigSnapshot
from .portfolio import PortfolioSnapshot
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

# An order has "executed" once the broker accepted it. A rejected order, or an
# intent that never reached the broker, consumed no competition budget.
EXECUTED_ORDER_STATES = frozenset({"accepted", "partially_filled", "filled"})
TERMINAL_ORDER_STATES = frozenset({"filled", "cancelled", "rejected", "expired"})

INSTRUMENT_TYPES = ("stock", "etf", "option", "index", "warrant", "future", "unknown")


@dataclass(frozen=True)
class CompetitionRules:
    max_executed_orders_per_day: int = 200
    max_positions: int = 100
    max_single_stock_pct: float = 0.40
    eligible_types: tuple[str, ...] = ("stock", "etf")
    min_price: float = 1.0
    min_market_cap: float = 500_000_000.0
    instrument_stale_seconds: float = 3600.0
    initial_capital: float = 100_000.0

    @classmethod
    def from_config(cls, config: ConfigSnapshot) -> CompetitionRules:
        c = config.get("competition", {}) or {}
        return cls(
            max_executed_orders_per_day=int(c.get("max_executed_orders_per_day", 200)),
            max_positions=int(c.get("max_positions", 100)),
            max_single_stock_pct=float(c.get("max_single_stock_pct", 0.40)),
            eligible_types=tuple(c.get("eligible_types", ("stock", "etf"))),
            min_price=float(c.get("min_price", 1.0)),
            min_market_cap=float(c.get("min_market_cap", 500_000_000.0)),
            instrument_stale_seconds=float(c.get("instrument_stale_seconds", 3600.0)),
            initial_capital=float(config.get("universe.capital", 100_000.0)),
        )


def instrument_eligibility(info: InstrumentInfo | None, price: float,
                           rules: CompetitionRules, now: datetime) -> tuple[bool, str]:
    """Competition universe gate. Fails closed: unknown or stale metadata is a
    rejection, never a pass. `price` is the live quote, fresher than the
    snapshot's instrument row.
    """
    if info is None:
        return False, "instrument metadata unavailable"
    age = (now - info.timestamp).total_seconds()
    if age > rules.instrument_stale_seconds:
        return False, f"instrument metadata stale ({age:.0f}s)"
    if info.instrument_type not in rules.eligible_types:
        return False, (f"instrument type {info.instrument_type!r} not eligible "
                       f"(allowed: {', '.join(rules.eligible_types)})")
    if info.suspended or info.sec_status.upper() != "NORMAL":
        return False, f"instrument not tradable (sec_status={info.sec_status}, suspended={info.suspended})"
    if price < rules.min_price:
        return False, f"price {price:.2f} below the {rules.min_price:.2f} floor"
    if info.market_cap <= 0:
        return False, "market cap unknown"
    if info.market_cap < rules.min_market_cap:
        return False, (f"market cap {info.market_cap:,.0f} below the "
                       f"{rules.min_market_cap:,.0f} floor")
    return True, ""


class CompetitionGuard:
    """Store-derived competition caps. Counts come from the append-only ledger,
    never an in-memory tally, so a restart cannot reset them (§17.1)."""

    def __init__(self, store: EvidenceStore, calendar: MarketCalendar,
                 config: ConfigSnapshot, *,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._calendar = calendar
        self._now = now
        self._alert = alert
        self.rules = CompetitionRules.from_config(config)
        self._fee_per_order = float(config.get("execution.cost_model.fee_per_order", 0.0))
        self._slippage_bps = float(config.get("execution.cost_model.slippage_bps", 0.0))
        self._count_cache: tuple[Any, str, int] | None = None

    # -- daily executed-order budget -------------------------------------------

    def _first_executed_at(self, order_id: str) -> datetime | None:
        stamps = [t.recorded_at for t in
                  self._store.query(type="order_transition", subject=order_id, limit=10000)
                  if t.payload["to_state"] in EXECUTED_ORDER_STATES]
        return min(stamps) if stamps else None

    def executed_orders_today(self, now: datetime | None = None) -> int:
        """Orders the broker accepted during the current trading session. The
        session date comes from the acceptance instant, so an order queued
        overnight counts against the day it actually executes.
        """
        now = now if now is not None else self._now()
        day = self._calendar.trading_session_date(now)
        newest = self._store.query(type="order_transition", limit=1)
        marker = newest[0].id if newest else ""
        if self._count_cache is not None and self._count_cache[:2] == (day, marker):
            return self._count_cache[2]
        count = 0
        for rec in self._store.query(type="order", limit=100000):
            accepted_at = self._first_executed_at(rec.id)
            if (accepted_at is not None and accepted_at <= now
                    and self._calendar.trading_session_date(accepted_at) == day):
                count += 1
        self._count_cache = (day, marker, count)
        return count

    def order_budget_available(self, now: datetime | None = None) -> bool:
        return self.executed_orders_today(now) < self.rules.max_executed_orders_per_day

    # -- position cap -----------------------------------------------------------

    def _live_entry_tickers(self) -> set[str]:
        """Tickers with a non-terminal entry order resting at the broker. Those
        will open positions, so they count against the cap before they fill.
        Short entries are sells whose trade aggregate is a short trade."""
        short_trades = {rec.payload.get("trade_id")
                        for rec in self._store.query(type="trade", limit=10000)
                        if rec.payload.get("side") == "sell"}
        out: set[str] = set()
        for rec in self._store.query(type="order", limit=100000):
            side = rec.payload.get("side")
            if side != "buy" and not (side == "sell"
                                      and rec.payload.get("trade_id") in short_trades):
                continue
            transitions = self._store.query(type="order_transition", subject=rec.id, limit=10000)
            state = (transitions[0].payload["to_state"] if transitions
                     else rec.payload.get("initial_state", "created"))
            if state not in TERMINAL_ORDER_STATES:
                out.add(rec.payload.get("ticker") or "")
        out.discard("")
        return out

    def position_cap_breach(self, ticker: str, snapshot: PortfolioSnapshot) -> bool:
        """True when trading `ticker` would open a position beyond the cap.
        Adding to an existing holding opens no new position."""
        held = {p.ticker for p in snapshot.positions if p.quantity != 0}
        if ticker in held:
            return False
        return len(held | self._live_entry_tickers()) >= self.rules.max_positions

    # -- single-stock exposure ----------------------------------------------------

    def single_stock_weight(self, ticker: str, snapshot: PortfolioSnapshot,
                            extra_notional: float = 0.0) -> float:
        equity = snapshot.account.equity
        if equity <= 0:
            return 1.0
        pos = next((p for p in snapshot.positions if p.ticker == ticker), None)
        # absolute exposure: a short position uses just as much of the ceiling
        return ((abs(pos.market_val) if pos else 0.0) + extra_notional) / equity

    def single_stock_breach(self, ticker: str, snapshot: PortfolioSnapshot,
                            extra_notional: float = 0.0) -> bool:
        return (self.single_stock_weight(ticker, snapshot, extra_notional)
                > self.rules.max_single_stock_pct + 1e-9)

    def over_ceiling_holdings(self, snapshot: PortfolioSnapshot) -> list[tuple[str, float]]:
        """Holdings already above the ceiling through price drift. Blocking new
        buys does not cure these — the risk engine must reduce them."""
        return [(p.ticker, self.single_stock_weight(p.ticker, snapshot))
                for p in snapshot.positions
                if p.quantity != 0 and self.single_stock_breach(p.ticker, snapshot)]

    # -- simulator costs -----------------------------------------------------------

    def cost_reserve(self, notional: float) -> float:
        """Cash to hold back for simulator fees and slippage on one order."""
        return self._fee_per_order + notional * self._slippage_bps / 10_000.0