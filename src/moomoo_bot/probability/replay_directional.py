"""Chronological, read-only replay of the deterministic directional strategy.

The real runtime, estimator, validator and managed brackets run over recorded
bars with a virtual clock and the `ReplayBroker` fill model. No broker session,
QCA path or live evidence store is touched: the runtime store is in-memory and
the recorded bars are read separately.

The report separates what the runtime did from what can be claimed:
  * simulated fills, never broker fills;
  * gross vs net P&L;
  * scan statuses and the first blocking reason for every flat;
  * directional Brier skill against a 50/50 baseline;
  * a cash arm, a market-only buy-and-hold arm and a simple top-ranked-long arm;
  * development sessions from an operator-declared untouched holdout.

A replay is a development check, not a deployment waiting period and not an
estimate of trading edge. The fill model has no intrabar path, queue position or
partial-fill timing.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..bars import newest_bars_by_end
from ..broker.types import Bar
from ..clock import ET, parse_utc, to_et, to_utc_iso
from ..config import ConfigSnapshot
from ..replay import BarReplay
from .directional import (STATUS_ALLOCATION_NO_TRADE, STATUS_ALLOCATION_REJECTED,
                          STATUS_ENTRY, STATUS_INSUFFICIENT, STATUS_NO_EDGE,
                          STATUS_NO_SCAN, STATUS_REJECTED, STATUS_RISK,
                          STATUS_SHORT)

READ_ALL = 100_000
STATUS_NAMES = (STATUS_ENTRY, STATUS_NO_SCAN, STATUS_INSUFFICIENT,
                STATUS_NO_EDGE, STATUS_SHORT, STATUS_RISK, STATUS_REJECTED,
                STATUS_ALLOCATION_NO_TRADE, STATUS_ALLOCATION_REJECTED)
LIMITATION = (
    "recorded bars replayed through the real runtime and estimator with simulated "
    "ReplayBroker fills; no live broker, no QCA path, no intrabar path, queue "
    "position or partial-fill timing; a replay is not evidence of profitability")


def _offline_http_get(*_args: Any, **_kwargs: Any) -> bytes:
    return b""


def load_bars_read_only(store_path: str | Path, tickers: Iterable[str], *,
                        end: datetime | None = None) -> dict[str, list[Bar]]:
    """Read recorded bars through an immutable SQLite connection.

    This function cannot append, update or create the store. The caller owns
    the ticker list; no discovery file or live session is consulted.
    """
    path = Path(store_path)
    if not path.exists():
        raise FileNotFoundError(f"evidence store not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        out: dict[str, list[Bar]] = {}
        for ticker in dict.fromkeys(str(t) for t in tickers if t):
            rows = conn.execute(
                "SELECT payload FROM records WHERE type='bar' AND subject=? "
                "ORDER BY recorded_at DESC, seq DESC", (ticker,)).fetchall()
            records = [SimpleNamespace(payload=json.loads(row[0])) for row in rows]
            bars = newest_bars_by_end(
                records, now=end or datetime.max.replace(tzinfo=ET))
            out[ticker] = bars
        return out
    finally:
        conn.close()


def store_tickers_read_only(store_path: str | Path) -> list[str]:
    """Tickers with any recorded bar, for an explicit replay scope."""
    path = Path(store_path)
    if not path.exists():
        raise FileNotFoundError(f"evidence store not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT subject FROM records WHERE type='bar' "
            "AND subject IS NOT NULL ORDER BY subject").fetchall()
        return [str(row[0]) for row in rows]
    finally:
        conn.close()


def _bars_by_start(bars: Sequence[Bar]) -> list[Bar]:
    return sorted(bars, key=lambda bar: (bar.start, bar.end))


def forward_window(bars: Sequence[Bar], boundary: datetime, horizon: int = 4
                   ) -> list[Bar] | None:
    """The first `horizon` full bars at/after the completed-bar boundary."""
    start = [bar for bar in _bars_by_start(bars)
             if bar.start >= boundary - timedelta(seconds=1)]
    if len(start) < horizon:
        return None
    return start[:horizon]


def forward_return_bp(bars: Sequence[Bar], boundary: datetime,
                      horizon: int = 4) -> float | None:
    """E = first full bar open after the boundary; C4 = fourth bar close."""
    window = forward_window(bars, boundary, horizon)
    if window is None or window[0].open <= 0:
        return None
    return 10_000.0 * (window[-1].close / window[0].open - 1.0)


def _scan_date(scan: Mapping[str, Any]) -> date | None:
    raw = scan.get("session_date")
    if raw:
        try:
            return date.fromisoformat(str(raw))
        except ValueError:
            pass
    for key in ("entry_bar_start", "bar_end", "as_of"):
        try:
            return to_et(parse_utc(str(scan[key]))).date()
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _scan_time(scan: Mapping[str, Any]) -> datetime:
    for key in ("entry_bar_start", "bar_end", "as_of"):
        try:
            return parse_utc(str(scan[key]))
        except (KeyError, TypeError, ValueError):
            continue
    return datetime.min.replace(tzinfo=ET)


def _trade_date(trade: Mapping[str, Any]) -> date | None:
    raw = trade.get("session_date")
    if raw:
        try:
            return date.fromisoformat(str(raw))
        except ValueError:
            pass
    return None


def _trade_metrics(trades: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    closed = [trade for trade in trades if trade.get("state") == "closed"]
    open_trades = [trade for trade in trades
                   if trade.get("state") in ("opening", "open", "closing",
                                             "error", "unknown")]
    gross = net = fees = 0.0
    priced = 0
    for trade in closed:
        realized = trade.get("realized_pnl")
        trade_fees = float(trade.get("fees") or 0.0)
        if realized is not None:
            net += float(realized)
            gross += float(realized) + trade_fees
            fees += trade_fees
            priced += 1
            continue
        entry = trade.get("entry_price")
        exit_price = trade.get("exit_price")
        quantity = float(trade.get("filled_quantity") or 0.0)
        if entry is not None and exit_price is not None and quantity > 0:
            trade_gross = (float(exit_price) - float(entry)) * quantity
            gross += trade_gross
            net += trade_gross - trade_fees
            fees += trade_fees
            priced += 1
    return {
        "total": len(trades),
        "closed": len(closed),
        "open": len(open_trades),
        "priced_closed": priced,
        "gross_pnl": gross,
        "net_pnl": net,
        "fees": fees,
        "exit_reasons": dict(Counter(
            str(trade.get("exit_reason")) for trade in closed
            if trade.get("exit_reason"))),
    }


def _brier(scans: Sequence[Mapping[str, Any]],
           bars: Mapping[str, Sequence[Bar]]) -> dict[str, Any]:
    """Binary up/down Brier skill for every scored row with a complete label.

    Flat four-bar outcomes are excluded from the directional score and counted
    separately. The baseline is an uninformative 50/50 prediction (Brier .25);
    the realized base-rate score is also shown, but it is in-sample and is not a
    substitute for a holdout.
    """
    samples: list[tuple[float, float, int]] = []
    flat = missing = 0
    for scan in scans:
        boundary = _scan_time(scan)
        for row in scan.get("rows") or []:
            if row.get("estimate_status") != "OK":
                continue
            probabilities = row.get("probabilities") or {}
            p_up = probabilities.get("p_up")
            p_down = probabilities.get("p_down")
            if p_up is None or p_down is None:
                continue
            ret = forward_return_bp(bars.get(row.get("ticker"), ()), boundary)
            if ret is None:
                missing += 1
                continue
            actual = 1 if ret > 0 else -1 if ret < 0 else 0
            if actual == 0:
                flat += 1
                continue
            samples.append((float(p_up), float(p_down), actual))
    n = len(samples)
    if n == 0:
        return {"n": 0, "flat": flat, "missing_label": missing,
                "model_up": None, "model_down": None, "model_mean": None,
                "baseline_0_5": 0.25, "base_rate_up": None,
                "base_rate_mean": None, "accuracy": None,
                "note": "no directional row had both probabilities and a complete "
                        "four-bar label"}
    sq_up = sum((p_up - (1.0 if actual > 0 else 0.0)) ** 2
                for p_up, _, actual in samples)
    sq_down = sum((p_down - (1.0 if actual < 0 else 0.0)) ** 2
                  for _, p_down, actual in samples)
    correct = sum(int((1 if p_up > p_down else -1) == actual)
                  for p_up, p_down, actual in samples)
    base_rate_up = sum(1 for _, _, actual in samples if actual > 0) / n
    return {
        "n": n,
        "flat": flat,
        "missing_label": missing,
        "model_up": sq_up / n,
        "model_down": sq_down / n,
        "model_mean": (sq_up + sq_down) / (2.0 * n),
        "baseline_0_5": 0.25,
        "base_rate_up": base_rate_up,
        "base_rate_mean": base_rate_up * (1.0 - base_rate_up),
        "accuracy": correct / n,
        "note": "binary up/down Brier; flat outcomes excluded; base rate is "
                "in-sample",
    }


def _equity_metrics(replay: BarReplay) -> dict[str, Any]:
    curve = sorted(replay.equity_curve.items())
    final = float(replay.broker.get_account().equity)
    returns: list[tuple[date, float]] = []
    previous = float(replay.capital)
    for day, current in curve:
        if previous > 0:
            returns.append((day, current / previous - 1.0))
        previous = float(current)
    worst = min(returns, key=lambda item: item[1]) if returns else None
    return {
        "final_equity": final,
        "return_pct": final / replay.capital - 1.0,
        "cash_return_pct": 0.0,
        "days": len(curve),
        "worst_day": ({"date": worst[0].isoformat(), "return_pct": worst[1]}
                      if worst else None),
        "note": (None if returns else
                 "no completed close-to-close day in the replay window"),
    }


def _market_baseline(bars: Mapping[str, Sequence[Bar]], ticker: str, *,
                     replay: BarReplay) -> dict[str, Any]:
    ordered = _bars_by_start(bars.get(ticker, ()))
    if not ordered or not replay.boundaries:
        return {"available": False, "ticker": ticker,
                "reason": f"no recorded bars for market ticker {ticker}"}
    first_boundary = replay.boundaries[0]
    last_boundary = replay.boundaries[-1]
    entry_close = replay.broker.close_at(ticker, first_boundary)
    exit_close = replay.broker.close_at(ticker, last_boundary)
    held = [bar for bar in ordered if first_boundary < bar.end <= last_boundary]
    if entry_close is None or exit_close is None or len(held) < 1:
        return {"available": False, "ticker": ticker,
                "reason": "market baseline window needs at least one held bar"}
    spread = float(replay.broker.spread_bps)
    slip = float(replay.broker.slippage_bps)
    fee = float(replay.broker.fee_per_order)
    entry = entry_close * (1.0 + spread / 20_000.0 + slip / 10_000.0)
    exit_price = exit_close * (1.0 - spread / 20_000.0 - slip / 10_000.0)
    gross_return = exit_close / entry_close - 1.0
    net_return = exit_price / entry - 1.0
    net_return -= (2.0 * fee / replay.capital) if replay.capital > 0 else 0.0
    return {
        "available": True,
        "ticker": ticker,
        "entry_at": to_utc_iso(first_boundary),
        "exit_at": to_utc_iso(last_boundary),
        "entry_price": entry,
        "exit_price": exit_price,
        "gross_return_pct": gross_return,
        "net_return_pct": net_return,
        "assumption": "buy the recorded close at the first replay boundary, hold "
                      "to the last replayed close; same spread/slippage/fees",
    }


def _top_ranked_baseline(scans: Sequence[Mapping[str, Any]],
                         bars: Mapping[str, Sequence[Bar]], *,
                         replay: BarReplay, notional_pct: float = 0.05
                         ) -> dict[str, Any]:
    """One-at-a-time top-ranked long, four-bar time exit, same fill model."""
    equity = float(replay.capital)
    open_until: datetime | None = None
    trades: list[dict[str, Any]] = []
    spread = float(replay.broker.spread_bps)
    slip = float(replay.broker.slippage_bps)
    fee = float(replay.broker.fee_per_order)
    for scan in sorted(scans, key=_scan_time):
        boundary = _scan_time(scan)
        if open_until is not None and boundary < open_until:
            continue
        rows = [row for row in scan.get("rows") or [] if row.get("rank") is not None]
        if not rows:
            continue
        row = min(rows, key=lambda item: (float(item["rank"]),
                                          str(item.get("ticker"))))
        ticker = row.get("ticker")
        window = forward_window(bars.get(ticker, ()), boundary, 4)
        reference = replay.broker.close_at(ticker, boundary)
        if window is None or reference is None or reference <= 0:
            continue
        entry = reference * (1.0 + spread / 20_000.0 + slip / 10_000.0)
        exit_price = window[-1].close * (1.0 - spread / 20_000.0 - slip / 10_000.0)
        quantity = math.floor(equity * notional_pct / entry)
        if quantity <= 0:
            continue
        gross = (exit_price - entry) * quantity
        fees = 2.0 * fee
        net = gross - fees
        equity += net
        trades.append({
            "ticker": ticker,
            "rank": row.get("rank"),
            "entry_at": to_utc_iso(boundary),
            "exit_at": to_utc_iso(window[-1].end),
            "quantity": quantity,
            "entry_price": entry,
            "exit_price": exit_price,
            "gross_pnl": gross,
            "fees": fees,
            "net_pnl": net,
        })
        open_until = window[-1].end
    return {
        "assumption": "one position at a time, top rank in each scan, "
                      "5% of current equity notional, four-bar time exit, "
                      "same spread/slippage/fees",
        "notional_pct": notional_pct,
        "trades": len(trades),
        "gross_pnl": sum(item["gross_pnl"] for item in trades),
        "fees": sum(item["fees"] for item in trades),
        "net_pnl": sum(item["net_pnl"] for item in trades),
        "return_pct": equity / replay.capital - 1.0 if replay.capital else None,
        "detail": trades[:50],
        "truncated_detail": max(0, len(trades) - 50),
    }


def _flat_reasons(scans: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for scan in scans:
        if scan.get("status") == STATUS_ENTRY:
            continue
        reason = scan.get("first_blocking_reason") or scan.get("reason") or "no reason"
        counts[f"{scan.get('status') or 'UNKNOWN'}: {reason}"] += 1
    return [{"reason": reason, "scans": count}
            for reason, count in counts.most_common()]


def _scan_metrics(scans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    statuses = Counter(str(scan.get("status") or "UNKNOWN") for scan in scans)
    status_counts = {name: statuses.get(name, 0) for name in STATUS_NAMES}
    for name, count in statuses.items():
        if name not in status_counts:
            status_counts[name] = count
    eligible = scored = execu = long_supported = short_supported = 0
    scans_with_support = 0
    attempted = submitted = filled = 0
    for scan in scans:
        counts = scan.get("counts") or {}
        eligible += int(counts.get("eligible") or 0)
        scored += int(counts.get("scored") or 0)
        execu += int(counts.get("executable") or 0)
        attempted += int(counts.get("entries_attempted") or 0)
        submitted += int(counts.get("submitted") or 0)
        filled += int(counts.get("filled") or 0)
        scan_supported = False
        for row in scan.get("rows") or []:
            long_stats = row.get("long") or {}
            short_stats = row.get("short") or {}
            if long_stats.get("supported"):
                long_supported += 1
                scan_supported = True
            if short_stats.get("supported"):
                short_supported += 1
                scan_supported = True
        scans_with_support += int(scan_supported)
    return {
        "scans": len(scans),
        "status_counts": status_counts,
        "scans_with_support": scans_with_support,
        "eligible_rows": eligible,
        "scored_rows": scored,
        "supported_long_rows": long_supported,
        "supported_short_rows": short_supported,
        "executable_rows": execu,
        "entries_attempted": attempted,
        "submitted": submitted,
        "filled": filled,
        "flat_reasons": _flat_reasons(scans),
    }


def _segment(scans: Sequence[Mapping[str, Any]],
             trades: Sequence[Mapping[str, Any]],
             bars: Mapping[str, Sequence[Bar]]) -> dict[str, Any]:
    return {"scans": _scan_metrics(scans),
            "trades": _trade_metrics(trades),
            "brier": _brier(scans, bars)}


def _fills(store) -> tuple[int, int]:
    """(simulated fill events, orders that reached a filled state)."""
    events = 0
    filled_orders = 0
    for order in store.query(type="order", limit=READ_ALL):
        transitions = store.query(type="order_transition", subject=order.id,
                                  limit=READ_ALL)
        hits = [transition for transition in transitions
                if transition.payload.get("to_state") in ("filled", "partially_filled")]
        events += len(hits)
        filled_orders += int(bool(hits))
    return events, filled_orders


class DirectionalReplay:
    """Drive the normal runtime over bars; never connects to a broker."""

    def __init__(self, bars: Mapping[str, Sequence[Bar]], *, config: ConfigSnapshot,
                 start_at: datetime | None = None, capital: float | None = None,
                 spread_bps: float | None = None,
                 slippage_bps: float | None = None,
                 fee_per_order: float | None = None,
                 baskets: Mapping[str, Iterable[str]] | None = None,
                 instruments: dict[str, dict] | None = None):
        self.bars = {ticker: list(series) for ticker, series in bars.items()
                     if series}
        self.replay = BarReplay(
            self.bars, config=config, start_at=start_at, capital=capital,
            spread_bps=spread_bps, slippage_bps=slippage_bps,
            fee_per_order=fee_per_order, baskets=baskets,
            instruments=instruments, http_get=_offline_http_get)
        self.config = self.replay.config

    def run(self, *, holdout_start: date | None = None,
            market_ticker: str = "SPY",
            baseline_notional_pct: float = 0.05) -> dict[str, Any]:
        self.replay.runtime.start()
        for boundary in self.replay.boundaries:
            self.replay.step(boundary)
        scans = [record.payload for record in self.replay.store.query(
            type="directional_scan", limit=READ_ALL)]
        scans.sort(key=_scan_time)
        trades = self.replay.runtime.brackets.trades()
        fills, filled_orders = _fills(self.replay.store)
        equity = _equity_metrics(self.replay)
        scan_metrics = _scan_metrics(scans)
        trade_metrics = _trade_metrics(trades)

        session_dates = sorted({day for day in
                                (_scan_date(scan) for scan in scans)
                                if day is not None})
        if holdout_start is None:
            holdout = {
                "declared": False,
                "start": None,
                "inspected_sessions": [day.isoformat() for day in session_dates],
                "untouched_sessions": [],
                "note": "no clean holdout declared: every replayed session is "
                        "development data and may have been inspected",
            }
            segments = {"all": _segment(scans, trades, self.bars)}
        else:
            development = [scan for scan in scans
                           if (_scan_date(scan) or date.min) < holdout_start]
            untreated = [scan for scan in scans
                         if (_scan_date(scan) or date.max) >= holdout_start]
            development_trades = [trade for trade in trades
                                  if (_trade_date(trade) or date.min) < holdout_start]
            untouched_trades = [trade for trade in trades
                                if (_trade_date(trade) or date.max) >= holdout_start]
            holdout = {
                "declared": True,
                "start": holdout_start.isoformat(),
                "inspected_sessions": [day.isoformat() for day in session_dates
                                       if day < holdout_start],
                "untouched_sessions": [day.isoformat() for day in session_dates
                                       if day >= holdout_start],
                "note": "holdout is operator-declared; the replay cannot prove "
                        "those bars were never inspected elsewhere",
            }
            segments = {
                "development": _segment(development, development_trades, self.bars),
                "holdout": _segment(untreated, untouched_trades, self.bars),
            }
        return {
            "engine": "directional",
            "config_hash": self.config.hash,
            "cutoff_et": self.config.get("probability.directional.contest_cutoff_et"),
            "start": to_utc_iso(self.replay.boundaries[0]),
            "end": to_utc_iso(self.replay.boundaries[-1]),
            "bars": len(self.replay.boundaries),
            "sessions": [day.isoformat() for day in session_dates],
            "capital": self.replay.capital,
            **equity,
            "scans": scan_metrics,
            "trades": trade_metrics,
            "brier": _brier(scans, self.bars),
            "baselines": {
                "cash": {"return_pct": 0.0},
                "market_only": _market_baseline(self.bars, market_ticker,
                                                replay=self.replay),
                "top_ranked_longs": _top_ranked_baseline(
                    scans, self.bars, replay=self.replay,
                    notional_pct=baseline_notional_pct),
            },
            "execution_model": {
                "source": "simulated ReplayBroker",
                "broker_connected": False,
                "simulated_fill_events": fills,
                "simulated_filled_orders": filled_orders,
                "broker_fills": 0,
                "spread_bps": float(self.replay.broker.spread_bps),
                "slippage_bps": float(self.replay.broker.slippage_bps),
                "fee_per_order": float(self.replay.broker.fee_per_order),
            },
            "holdout": holdout,
            "segments": segments,
            "limitation": LIMITATION,
        }

    def close(self) -> None:
        self.replay.close()


def render_report(report: Mapping[str, Any]) -> str:
    """ASCII-only summary for a Windows console."""
    scans = report["scans"]
    trades = report["trades"]
    brier = report["brier"]
    lines = [
        f"Directional replay - {report['bars']} bars, "
        f"{report['start']} .. {report['end']}",
        f"  cutoff: {report['cutoff_et'] or 'MISSING (entries fail closed)'}"
        f"   config: {report['config_hash'][:12]}",
        f"  scans: {scans['scans']}   statuses: "
        + ", ".join(f"{name}={count}"
                    for name, count in scans["status_counts"].items() if count),
        f"  rows: eligible={scans['eligible_rows']} scored={scans['scored_rows']} "
        f"supported_long={scans['supported_long_rows']} "
        f"supported_short={scans['supported_short_rows']} "
        f"executable={scans['executable_rows']}",
        f"  entries: attempted={scans['entries_attempted']} "
        f"submitted={scans['submitted']} filled={scans['filled']}",
        f"  trades: closed={trades['closed']} open={trades['open']} "
        f"gross=${trades['gross_pnl']:.2f} fees=${trades['fees']:.2f} "
        f"net=${trades['net_pnl']:.2f}",
        f"  equity: ${report['final_equity']:.2f} "
        f"({report['return_pct'] * 100:+.3f}%)   cash 0.000%",
    ]
    worst = report.get("worst_day")
    lines.append("  worst day: " + (
        f"{worst['date']} {worst['return_pct'] * 100:+.3f}%"
        if worst else "n/a (no complete day)"))
    if brier.get("n"):
        lines.append(
            f"  directional Brier: model={brier['model_mean']:.4f} "
            f"up={brier['model_up']:.4f} down={brier['model_down']:.4f} "
            f"vs 50/50={brier['baseline_0_5']:.4f} "
            f"(n={brier['n']}, flat excluded={brier['flat']}, "
            f"accuracy={brier['accuracy'] * 100:.1f}%)")
    else:
        lines.append("  directional Brier: n/a - " + str(brier.get("note")))
    baselines = report["baselines"]
    market = baselines["market_only"]
    lines.append(
        "  baselines: cash 0.000%"
        + (f"; {market['ticker']} buy-hold "
           f"{market['net_return_pct'] * 100:+.3f}%"
           if market.get("available") else
           f"; market n/a ({market.get('reason')})")
        + f"; top-ranked {baselines['top_ranked_longs']['return_pct'] * 100:+.3f}%"
        f" ({baselines['top_ranked_longs']['trades']} trades)")
    execution = report["execution_model"]
    lines.append(
        f"  fills: simulated events={execution['simulated_fill_events']} "
        f"orders={execution['simulated_filled_orders']} "
        f"broker={execution['broker_fills']} (no live broker connected)")
    holdout = report["holdout"]
    lines.append("  sessions: " + (
        f"holdout from {holdout['start']} - "
        f"inspected={len(holdout['inspected_sessions'])} "
        f"untouched={len(holdout['untouched_sessions'])}"
        if holdout["declared"] else
        "no clean holdout declared - all sessions may have been inspected"))
    if scans["flat_reasons"]:
        lines.append("  flats by reason:")
        for item in scans["flat_reasons"][:12]:
            lines.append(f"    {item['scans']:>4}x {item['reason']}")
    if report.get("segments"):
        lines.append("  segments:")
        for name, segment in report["segments"].items():
            lines.append(
                f"    {name}: scans={segment['scans']['scans']} "
                f"trades={segment['trades']['closed']} "
                f"net=${segment['trades']['net_pnl']:.2f} "
                f"brier={segment['brier']['model_mean']}")
    lines.append("  " + report["limitation"])
    return "\n".join(lines)


def config_with_cutoff(config: ConfigSnapshot, cutoff: str | None) -> ConfigSnapshot:
    """Replay-only assumption; the live validator still requires the config key.

    A replay may declare the cutoff the operator intends to configure, but the
    running bot itself still fails closed while the config value is empty.
    """
    values = deepcopy(config.values)
    if cutoff:
        values.setdefault("probability", {}).setdefault("directional", {})[
            "contest_cutoff_et"] = cutoff
    return ConfigSnapshot(values)


def parse_when(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = datetime.combine(date.fromisoformat(value), time.min)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ET)
    if end_of_day and parsed.hour == 0 and parsed.minute == 0:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    return parsed
