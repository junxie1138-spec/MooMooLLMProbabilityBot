"""Measurement: control arm, attribution, exposure, statistical discipline,
digest (PRD §16, plan S15).

Deterministic and entirely outside the decision path. The VirtualBook places
no orders; it is priced from the same stored MooMoo quotes that price the live
book, so strategy − control is measured on identical days with identical fill
assumptions. Paper fills are optimistic (no slippage, often zero fees), so every
result is framed as an UPPER BOUND on edge, not an estimate (§16 limitation).
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .calendar import MarketCalendar
from .clock import ET, et_date, now_utc
from .config import ConfigSnapshot
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

Z_95 = 1.96


def _day_bounds(d: date) -> tuple[datetime, datetime]:
    """ET midnight to the next ET midnight (stored timestamps are UTC ISO)."""
    start = datetime(d.year, d.month, d.day, tzinfo=ET)
    return start, start + timedelta(days=1)


class VirtualBook:
    """§16.1 buy-and-hold control arm: same universe/capital/start date/fee
    model, whole-share rounding like the live book, priced from stored quotes.
    Places no orders. Optional SPY arm separates stock-picking from beta."""

    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 calendar: MarketCalendar, *,
                 tickers: list[str] | None = None,
                 capital: float | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._config = config
        self._calendar = calendar
        self._now = now
        self._tickers = list(tickers if tickers is not None
                             else config.get("universe.tickers", []))
        # the competition's $100k virtual stake; the control arm starts here and
        # is never topped up — there is no reset or revival of the bankroll
        self._capital = float(capital if capital is not None
                              else config.get("universe.capital", 100_000))
        self._shares: dict[str, float] = {}
        self._cash = self._capital
        self._start_date: date | None = None
        self.note: str | None = None  # annotation when the start close is missing

    def _close_on(self, ticker: str, d: date) -> float | None:
        # date-scoped so history older than the store's row cap stays visible
        since, until = _day_bounds(d)
        recs = [r for r in self._store.query(type="quote", subject=ticker, since=since,
                                             until=until, limit=100000)
                if self._calendar.is_regular_session(r.effective_at)]
        if not recs:
            return None
        return float(max(recs, key=lambda r: (r.effective_at, r.id)).payload["price"])

    def _first_close(self, ticker: str, start: date) -> tuple[date, float] | None:
        d = start
        for _ in range(366):
            if self._calendar.is_trading_day(d):
                price = self._close_on(ticker, d)
                if price is not None and price > 0:
                    return d, price
            d = self._calendar.next_trading_day(d)
        return None

    def initialize(self, start: date) -> None:
        self._start_date = start
        self._shares = {}
        self.note = None
        fee = (float(self._config.get("measurement.fee_per_trade", 0.0) or 0.0)
               if self._config.get("measurement.fee_model", "broker") == "broker" else 0.0)
        invested = 0.0
        fees_paid = 0.0
        per = self._capital / len(self._tickers) if self._tickers else 0.0
        for ticker in self._tickers:
            first = self._first_close(ticker, start)
            if first is None:
                self.note = f"no {ticker} regular-session close within a year of {start.isoformat()}"
                continue
            first_day, price = first
            if first_day != start and self.note is None:
                self.note = (f"control buys {first_day.isoformat()}: no regular-session "
                             f"close on {start.isoformat()}")
            qty = math.floor(per / price)  # whole shares, same as the live book
            if qty > 0:
                self._shares[ticker] = qty
                invested += qty * price
                fees_paid += fee
        self._cash = self._capital - invested - fees_paid

    def value_on(self, d: date) -> float:
        total = self._cash
        for ticker, qty in self._shares.items():
            price = self._close_on(ticker, d)
            if price is None:
                price = self._last_close_before(ticker, d)
            if price is not None:
                total += qty * price
        return total

    def _last_close_before(self, ticker: str, d: date) -> float | None:
        _, until = _day_bounds(d)
        recs = [r for r in self._store.query(type="quote", subject=ticker, until=until,
                                             limit=100000)
                if self._calendar.is_regular_session(r.effective_at)]
        if not recs:
            return None
        return float(max(recs, key=lambda r: (r.effective_at, r.id)).payload["price"])

    def daily_values(self, start: date, end: date) -> list[tuple[date, float]]:
        out = []
        d = start
        while d <= end:
            if self._calendar.is_trading_day(d):
                out.append((d, self.value_on(d)))
            d = self._calendar.next_trading_day(d)
        return out


def daily_returns(values: list[tuple[date, float]]) -> list[float]:
    out = []
    for (_, prev), (_, cur) in zip(values, values[1:]):
        if prev > 0:
            out.append(cur / prev - 1.0)
    return out


# -- attribution (§16.2) -----------------------------------------------------------

def _fill_for_decision(store: EvidenceStore, decision_id: str):
    for rec in store.query(type="order", limit=10000):
        if rec.payload.get("decision_id") != decision_id:
            continue
        transitions = store.query(type="order_transition", subject=rec.id, limit=10000)
        filled = [t for t in transitions if t.payload["to_state"] in ("filled", "partially_filled")]
        if filled:
            last = filled[0]
            return rec, last
    return None, None


def _price_at(store: EvidenceStore, calendar: MarketCalendar, ticker: str,
              when: datetime) -> float | None:
    recs = [r for r in store.query(type="quote", subject=ticker, until=when, limit=10000)
            if calendar.is_regular_session(r.effective_at)]
    if not recs:
        return None
    return float(max(recs, key=lambda r: (r.effective_at, r.id)).payload["price"])


def attribute_decision(store: EvidenceStore, calendar: MarketCalendar,
                       decision_id: str, *, end: datetime) -> dict[str, Any] | None:
    """Counterfactual 'keep what we had' over the holding interval: a buy's
    added shares vs holding cash, a sell's removed shares vs keeping them."""
    decision = store.get(decision_id)
    if decision is None or decision.type != "decision":
        return None
    order, fill = _fill_for_decision(store, decision_id)
    if order is None or fill is None:
        return None
    ticker = order.payload["ticker"]
    side = order.payload["side"]
    qty = float(fill.payload.get("filled_qty") or order.payload["quantity"])
    start_price = fill.payload.get("avg_fill_price")
    start_time = fill.recorded_at
    if not start_price:
        start_price = _price_at(store, calendar, ticker, start_time)
    end_price = _price_at(store, calendar, ticker, end)
    if start_price is None or end_price is None or qty <= 0:
        return None
    sign = 1.0 if side == "buy" else -1.0
    attribution = sign * qty * (end_price - float(start_price))
    trigger = decision.payload.get("trigger") or {}
    return {"decision_id": decision_id, "ticker": ticker, "side": side,
            "attribution": attribution, "lane": trigger.get("lane", "unknown"),
            "role": decision.producer, "kind": trigger.get("kind", "unknown"),
            "evidence_ids": list(decision.payload.get("evidence_ids", [])),
            "interval_start": start_time.isoformat(), "interval_end": end.isoformat()}


def aggregate_attribution(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_lane: dict[str, float] = {}
    by_role: dict[str, float] = {}
    for r in rows:
        by_lane[r["lane"]] = by_lane.get(r["lane"], 0.0) + r["attribution"]
        by_role[r["role"]] = by_role.get(r["role"], 0.0) + r["attribution"]
    ranked = sorted(rows, key=lambda r: r["attribution"])
    return {"total": sum(r["attribution"] for r in rows), "by_lane": by_lane,
            "by_role": by_role, "laggards": ranked[:3], "leaders": ranked[-3:][::-1]}


# -- exposure accounting (§16.3) -------------------------------------------------------

def exposure_accounting(store: EvidenceStore, calendar: MarketCalendar, *,
                        start: date | None = None,
                        end: date | None = None) -> dict[str, Any]:
    """From daily feature snapshots: time-in-cash, average position count,
    holding period, turnover, and gross exposure. A long-only system in cash
    during drawdowns can beat buy-and-hold without stock skill — the report
    makes that visible rather than flatter it."""
    latest: dict[date, dict[str, dict[str, Any]]] = {}
    since = _day_bounds(start)[0] if start else None
    until = _day_bounds(end)[1] if end else None
    for rec in store.query(type="feature_snapshot", since=since, until=until, limit=1000000):
        f = rec.payload.get("features")
        if not f or "gross_exposure" not in f:
            continue
        d = et_date(rec.effective_at)
        if (start is not None and d < start) or (end is not None and d > end):
            continue
        ticker = rec.payload.get("ticker") or rec.subject or "?"
        # newest-first: the first record kept per (day, ticker) is that day's latest
        latest.setdefault(d, {}).setdefault(ticker, f)
    if not latest:
        return {"days": 0, "time_in_cash": 0.0, "avg_position_count": 0.0,
                "avg_gross_exposure": 0.0, "avg_holding_period": None, "turnover": 0.0}
    days = sorted(latest)
    counts = [sum(1 for f in latest[d].values() if float(f.get("position_qty", 0.0)) > 0)
              for d in days]
    gross = [statistics.fmean(float(f.get("gross_exposure", 0.0))
                              for f in latest[d].values()) for d in days]
    equity = [max(float(f.get("equity", 0.0) or 0.0) for f in latest[d].values())
              for d in days]
    avg_equity = statistics.fmean(equity)
    holding, turnover = _holding_and_turnover(store, avg_equity, start=start, end=end)
    in_cash = sum(1 for g in gross if g <= 1e-9)
    return {"days": len(days), "time_in_cash": in_cash / len(days),
            "avg_position_count": statistics.fmean(counts),
            "avg_gross_exposure": statistics.fmean(gross),
            "avg_holding_period": holding, "turnover": turnover}


def _filled_orders(store: EvidenceStore, *, start: date | None,
                   end: date | None) -> list[tuple[datetime, str, str, float, float]]:
    fills = []
    for order in store.query(type="order", limit=100000):
        p = order.payload
        ticker, side = p.get("ticker"), p.get("side")
        if not ticker or side not in ("buy", "sell"):
            continue
        transitions = store.query(type="order_transition", subject=order.id, limit=1000)
        filled = [t for t in transitions
                  if t.payload.get("to_state") in ("filled", "partially_filled")]
        if not filled:
            continue
        when = filled[0].recorded_at
        if (start is not None and et_date(when) < start) or \
                (end is not None and et_date(when) > end):
            continue
        qty = float(filled[0].payload.get("filled_qty") or p.get("quantity") or 0.0)
        price = float(filled[0].payload.get("avg_fill_price") or 0.0)
        if qty > 0:
            fills.append((when, ticker, side, qty, price))
    return sorted(fills)


def _holding_and_turnover(store: EvidenceStore, avg_equity: float, *,
                          start: date | None,
                          end: date | None) -> tuple[float | None, float]:
    """Average holding period in days (FIFO lots closed by sells) and turnover
    = traded notional / average equity (§16.3)."""
    lots: dict[str, list[list[float]]] = {}
    held_seconds = sold = notional = 0.0
    for when, ticker, side, qty, price in _filled_orders(store, start=start, end=end):
        notional += qty * price
        if side == "buy":
            lots.setdefault(ticker, []).append([when.timestamp(), qty])
            continue
        queue = lots.setdefault(ticker, [])
        remaining = qty
        while remaining > 1e-9 and queue:
            lot = queue[0]
            take = min(lot[1], remaining)
            held_seconds += (when.timestamp() - lot[0]) * take
            sold += take
            lot[1] -= take
            remaining -= take
            if lot[1] <= 1e-9:
                queue.pop(0)
    holding = (held_seconds / sold / 86400.0) if sold > 0 else None
    turnover = (notional / avg_equity) if avg_equity > 0 else 0.0
    return holding, turnover


# -- statistical discipline (§16.4) -------------------------------------------------------

def sample_size_met(n_decisions: int, n_trading_days: int, config: ConfigSnapshot) -> bool:
    return (n_decisions >= int(config.get("measurement.min_decisions", 100))
            and n_trading_days >= int(config.get("measurement.min_trading_days", 60)))


conclusion_allowed = sample_size_met  # kept as an alias; it never decided the thesis


def returns_by_day(values: list[tuple[date, float]]) -> dict[date, float]:
    out: dict[date, float] = {}
    for (_, prev), (d, cur) in zip(values, values[1:]):
        if prev > 0:
            out[d] = cur / prev - 1.0
    return out


def strategy_minus_control(strategy: dict[date, float],
                           control: dict[date, float]) -> dict[str, Any]:
    """§16.1 identical days: pair returns by trading date, never by list index."""
    diffs = [strategy[d] - control[d] for d in sorted(set(strategy) & set(control))]
    n = len(diffs)
    if n == 0:
        return {"n": 0, "mean": 0.0, "ci_low": 0.0, "ci_high": 0.0, "width": 0.0,
                "statement": "no overlapping days — no comparison"}
    mean = statistics.fmean(diffs)
    if n < 2:
        return {"n": n, "mean": mean, "ci_low": mean, "ci_high": mean, "width": 0.0,
                "statement": "fewer than 2 days — no confidence interval"}
    se = statistics.pstdev(diffs) / math.sqrt(n)
    half = Z_95 * se
    return {"n": n, "mean": mean, "ci_low": mean - half, "ci_high": mean + half,
            "width": 2 * half,
            "statement": (f"strategy − control = {mean:+.4%}/day, 95% CI "
                          f"[{mean - half:+.4%}, {mean + half:+.4%}], width {2 * half:.4%} "
                          f"(upper bound on edge; paper fills are optimistic)")}


def write_analysis_plan(path: str | Path, config: ConfigSnapshot) -> Path:
    """§16.4: pre-register the analysis plan BEFORE results — which metric
    decides the thesis, which does not. With five correlated names and one
    quarter of data most differences sit inside noise: a power problem stated
    up front, not discovered at the end."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "# Pre-registered analysis plan (written before results)\n\n"
        "Primary metric (decides the edge thesis): strategy − control daily return,\n"
        "buy-and-hold of the same universe/capital/start date/fee model, with a 95% CI.\n"
        "The thesis is supported only if the CI lower bound is > 0 AND\n"
        f"min_decisions ({config.get('measurement.min_decisions', 100)}) and\n"
        f"min_trading_days ({config.get('measurement.min_trading_days', 60)}) are met.\n\n"
        "Secondary (descriptive, does NOT decide the thesis): vs SPY beta arm,\n"
        "attribution by lane/role, exposure accounting, token cost per decision.\n\n"
        "Known limitation: paper fills are optimistic (no slippage, often zero fees);\n"
        "every result is an UPPER BOUND on edge, not an estimate. With five correlated\n"
        "names, most differences will be inside noise — a power problem, not a code bug.\n"
    )
    path.write_text(text, encoding="utf-8")
    return path


# -- weekly digest (§16.5) ---------------------------------------------------------------

def _token_cost_per_decision(store: EvidenceStore, decisions) -> dict[str, int]:
    """Per-decision cycle usage from the orchestrator's linked agent_usage record
    (§12; decision records are immutable so usage is a linked record). Falls back
    to a decision.payload token_usage field, then to cited-interpretation usage
    charged to at most one decision."""
    out: dict[str, int] = {}
    claimed: set[str] = set()
    for decision in decisions:
        usage_rec = next((r for r in store.query(type="extraction", subject=decision.id, limit=100)
                          if r.payload.get("kind") == "agent_usage"), None)
        if usage_rec is not None:
            out[decision.id] = int(usage_rec.payload.get("token_usage", 0) or 0)
            continue
        usage = decision.payload.get("token_usage")
        if usage is not None:
            out[decision.id] = int(usage)
            continue
        total = 0
        for eid in decision.payload.get("evidence_ids", []):
            if eid in claimed:
                continue
            claimed.add(eid)
            rec = store.get(eid)
            if rec is not None and rec.type == "interpretation":
                total += int(rec.payload.get("token_usage", 0) or 0)
        out[decision.id] = total
    return out


def _probability_section(store: EvidenceStore, start: date | None,
                         end: date) -> dict[str, Any]:
    """Forecast skill / calibration / drift, kept separate from P&L attribution."""
    def in_window(rec) -> bool:
        day = et_date(rec.recorded_at)
        return (start is None or day >= start) and day <= end

    lineages: dict[Any, Any] = {}
    for rec in store.query(type="forecast", limit=100000):  # newest first
        if in_window(rec):
            key = (rec.subject, rec.payload.get("as_of"),
                   rec.payload.get("geometry_hash"))
            lineages.setdefault(key, rec)
    actions: dict[str, int] = {}
    for rec in lineages.values():
        action = str(rec.payload.get("action", "unknown"))
        actions[action] = actions.get(action, 0) + 1
    labels = [rec for rec in store.query(type="forecast_label", limit=100000)
              if in_window(rec)]
    outcomes = {"target_first": 0, "stop_first": 0, "neither": 0}
    unlabelable = 0
    realized: list[float] = []
    for rec in labels:
        payload = rec.payload
        if payload.get("unlabelable"):
            unlabelable += 1
            continue
        outcomes[payload.get("outcome")] = outcomes.get(payload.get("outcome"), 0) + 1
        if payload.get("realized_r") is not None:
            realized.append(float(payload["realized_r"]))
    calibration = None
    fits = [rec for rec in store.query(type="calibration_fit", limit=10000)
            if in_window(rec)]
    if fits:
        latest = fits[0].payload
        calibration = {key: latest.get(key) for key in (
            "scope_hash", "fitted_at", "objective", "w_model", "n_windows",
            "effective_days", "brier_model", "brier_base", "brier_blended",
            "weight_ci", "model_weight_zero")}
    drift = None
    for rec in store.query(type="extraction", limit=100000):
        if (in_window(rec)
                and rec.payload.get("kind") == "probability_drift"):
            drift = {key: rec.payload.get(key) for key in (
                "scope_hash", "status", "entries_blocked", "model_weight_zero")}
            break
    latest_trades: dict[str, Any] = {}
    for rec in store.query(type="trade", limit=100000):  # newest first
        trade_id = rec.payload.get("trade_id")
        if trade_id and in_window(rec) and trade_id not in latest_trades:
            latest_trades[trade_id] = rec.payload
    trades: dict[str, int] = {}
    for payload in latest_trades.values():
        state = str(payload.get("state", "unknown"))
        trades[state] = trades.get(state, 0) + 1
    closed_r = [float(p["realized_r"]) for p in latest_trades.values()
                if p.get("realized_r") is not None]
    from .dreaming.memory import memory_state
    dreaming = memory_state(store)
    last_run = next((rec for rec in store.query(type="dream_run", limit=100000)
                     if in_window(rec)), None)
    dreaming["last_run"] = None if last_run is None else {
        "status": last_run.payload.get("status"),
        "staged_version": last_run.payload.get("staged_version")}
    return {
        "forecasts": sum(actions.values()), "forecast_actions": actions,
        "labels": {"total": len(labels), "unlabelable": unlabelable,
                   "outcomes": outcomes},
        "label_mean_realized_r": (sum(realized) / len(realized)) if realized else None,
        "calibration": calibration, "drift": drift,
        "trades_by_state": trades,
        "trade_mean_realized_r": (sum(closed_r) / len(closed_r)) if closed_r else None,
        "dreaming": dreaming,
    }


def generate_digest(store: EvidenceStore, config: ConfigSnapshot,
                    calendar: MarketCalendar, *,
                    control: VirtualBook | None = None,
                    spy: VirtualBook | None = None,
                    start: date | None = None,
                    end: date | None = None,
                    now: Callable[[], datetime] = now_utc) -> dict[str, Any]:
    now_dt = now()
    end = end or et_date(now_dt)
    # §16.5: the report covers the window start..end, not all history
    decisions = [d for d in store.query(type="decision", limit=100000)
                 if (start is None or et_date(d.recorded_at) >= start)
                 and et_date(d.recorded_at) <= end]
    decision_ids = [d.id for d in decisions]
    by_lane: dict[str, int] = {}
    by_outcome: dict[str, int] = {}
    from .store.decision_log import current_state
    for d in decisions:
        lane = (d.payload.get("trigger") or {}).get("lane", "unknown")
        by_lane[lane] = by_lane.get(lane, 0) + 1
        state = current_state(store, d.id)
        by_outcome[state] = by_outcome.get(state, 0) + 1

    horizon = _day_bounds(end)[1]  # attribution prices up to the end of the end day
    attribution_rows = [r for r in (attribute_decision(store, calendar, did, end=horizon)
                                    for did in decision_ids) if r is not None]
    attribution = aggregate_attribution(attribution_rows)
    costs = _token_cost_per_decision(store, decisions)
    avg_cost = (sum(costs.values()) / len(costs)) if costs else 0.0

    risk_actions = []
    for rec in decisions:
        trigger = rec.payload.get("trigger") or {}
        if trigger.get("kind") in ("risk", "flatten", "kill") or rec.producer in ("risk_engine", "operator"):
            risk_actions.append({"decision_id": rec.id, "ticker": rec.payload.get("ticker"),
                                 "kind": trigger.get("kind"), "reason": trigger.get("reason")})

    trading_days = len({et_date(d.recorded_at) for d in decisions
                        if calendar.is_trading_day(et_date(d.recorded_at))})
    tickers = list(config.get("universe.tickers", []))
    comparison = None
    if control is not None and start is not None:
        comparison = strategy_minus_control(
            returns_by_day(_live_daily_values(store, calendar, start, end, tickers)),
            returns_by_day(control.daily_values(start, end)))
    spy_comparison = None
    if spy is not None and start is not None:
        spy_comparison = strategy_minus_control(
            returns_by_day(_live_daily_values(store, calendar, start, end, tickers)),
            returns_by_day(spy.daily_values(start, end)))

    sample_met = sample_size_met(len(decisions), trading_days, config)
    fee_model = config.get("measurement.fee_model", "broker")
    fee_per_trade = float(config.get("measurement.fee_per_trade", 0.0) or 0.0)
    ranked = sorted(attribution_rows, key=lambda r: r["attribution"])
    return {
        "generated_at": now_dt.isoformat(), "start": start.isoformat() if start else None,
        "end": end.isoformat(), "n_decisions": len(decisions), "trading_days": trading_days,
        "sample_size_met": sample_met, "conclusion_allowed": sample_met,
        "thesis_supported": bool(sample_met and comparison is not None
                                 and comparison["ci_low"] > 0),
        "decisions_by_lane": by_lane, "decisions_by_outcome": by_outcome,
        "attribution": attribution, "token_cost_per_decision_avg": avg_cost,
        "risk_actions": risk_actions,
        "best_3": ranked[-3:][::-1], "worst_3": ranked[:3],
        "vs_control": comparison, "vs_spy": spy_comparison,
        "exposure": exposure_accounting(store, calendar, start=start, end=end),
        "probability": _probability_section(store, start, end),
        "control_note": control.note if control is not None else None,
        "limitation": (f"paper fills optimistic — results are an upper bound on edge; "
                       f"control fee_model={fee_model}, fee_per_trade={fee_per_trade:g}"),
    }


def _live_daily_values(store: EvidenceStore, calendar: MarketCalendar,
                       start: date, end: date,
                       tickers: list[str] | None = None) -> list[tuple[date, float]]:
    """Live-book daily equity: the latest per-ticker feature snapshot of each
    day. equity_peak/equity_baseline records share the record type but carry no
    'features', so they are ignored; newest-first means first-seen is latest."""
    universe = set(tickers) if tickers is not None else None
    by_day: dict[date, float] = {}
    for rec in store.query(type="feature_snapshot", limit=1000000):
        features = rec.payload.get("features")
        if not features:
            continue
        ticker = rec.payload.get("ticker") or rec.subject
        if universe is not None and ticker not in universe:
            continue
        d = et_date(rec.effective_at)
        if start <= d <= end and features.get("equity") is not None:
            by_day.setdefault(d, float(features["equity"]))
    return [(d, by_day[d]) for d in sorted(by_day)]


def render_digest(digest: dict[str, Any]) -> str:
    lines = [
        f"Weekly digest — {digest['end']} (generated {digest['generated_at']})",
        f"Decisions: {digest['n_decisions']} over {digest['trading_days']} trading days; "
        f"sample_size_met={digest['sample_size_met']}, "
        f"thesis_supported={digest['thesis_supported']}",
        f"By lane: {digest['decisions_by_lane']}",
        f"By outcome: {digest['decisions_by_outcome']}",
        f"Avg token cost/decision: {digest['token_cost_per_decision_avg']:.0f}",
        f"Exposure: {digest['exposure']}",
    ]
    if digest.get("control_note"):
        lines.append("control note: " + digest["control_note"])
    if digest.get("vs_control"):
        lines.append("vs control: " + digest["vs_control"]["statement"])
    if digest.get("vs_spy"):
        lines.append("vs SPY: " + digest["vs_spy"]["statement"])
    lines.append(f"Attribution total: {digest['attribution']['total']:.2f} "
                 f"by lane {digest['attribution']['by_lane']}")
    if digest["risk_actions"]:
        lines.append(f"Risk actions ({len(digest['risk_actions'])}):")
        for r in digest["risk_actions"]:
            lines.append(f"  {r['ticker']} {r['kind']}: {r['reason']}")
    else:
        lines.append("Risk actions: 0")
    for r in digest["best_3"]:
        lines.append(f"  best: {r['ticker']} {r['side']} {r['attribution']:+.2f} "
                     f"({r['decision_id']}) evidence={r.get('evidence_ids', [])}")
    for r in digest["worst_3"]:
        lines.append(f"  worst: {r['ticker']} {r['side']} {r['attribution']:+.2f} "
                     f"({r['decision_id']}) evidence={r.get('evidence_ids', [])}")
    probability = digest.get("probability") or {}
    lines.append("Probability engine (separate from P&L attribution):")
    actions = probability.get("forecast_actions") or {}
    lines.append(f"  forecasts: {probability.get('forecasts', 0)} "
                 f"(buy {actions.get('buy', 0)}, no-action "
                 f"{actions.get('no-action', 0)}); trades by state "
                 f"{probability.get('trades_by_state', {})}")
    labels = probability.get("labels") or {}
    lines.append(f"  labels: {(labels.get('total', 0) - labels.get('unlabelable', 0))} "
                 f"labelled, {labels.get('unlabelable', 0)} unlabelable; outcomes "
                 f"{labels.get('outcomes', {})}")
    if probability.get("label_mean_realized_r") is not None:
        lines.append(f"  forecast mean realized R: "
                     f"{probability['label_mean_realized_r']:+.3f}")
    if probability.get("trade_mean_realized_r") is not None:
        lines.append(f"  closed trade mean realized R: "
                     f"{probability['trade_mean_realized_r']:+.3f}")
    calibration = probability.get("calibration")
    if calibration:
        lines.append(
            f"  calibration {calibration.get('scope_hash')}: w_model="
            f"{calibration.get('w_model')} (n={calibration.get('n_windows')}, "
            f"days={calibration.get('effective_days')}) brier model/base/blend="
            f"{calibration.get('brier_model')}/{calibration.get('brier_base')}/"
            f"{calibration.get('brier_blended')} ci={calibration.get('weight_ci')} "
            f"objective={calibration.get('objective')}")
    else:
        lines.append("  calibration: no fitted scope yet")
    drift = probability.get("drift")
    lines.append(f"  drift: {drift.get('status') if drift else 'none recorded'}")
    dream = probability.get("dreaming") or {}
    staged = dream.get("staged_version")
    last_run = dream.get("last_run") or {}
    active_version = dream.get("active_version")
    active_text = (f"active v{active_version}" if active_version is not None
                   else "no active version")
    lines.append(
        f"  dream memory: {dream.get('state', 'none')} "
        f"({active_text}, {dream.get('active_notes', 0)} notes"
        f"{'; staged v' + str(staged) if staged else ''}; last run "
        f"{last_run.get('status') or 'none'}; report-only unless its live flag is on)")
    lines.append(digest["limitation"])
    return "\n".join(lines)
