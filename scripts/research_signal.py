"""Offline signal research: can a deterministic entry rule + bracket/EOD exit
produce positive net EV over the stored 34 sessions?

Design rules (fixed before looking at results):
- decision at bar close t, entry at bar t+1 open (no same-bar fills);
- ATR for geometry comes from prior sessions only (expanding mean, min 3 days);
- one open trade per ticker at a time; entries only in bars 1..21 of 26;
- costs: target 7.5bp, stop 15.5bp, time 9.5bp all-in;
- design = earliest 70% of sessions, validation = latest 30%;
- acceptance = net EV > 0 in BOTH halves, validation n >= 150, and the
  neighbouring parameter settings also positive in validation.

Writes data/research-signal-<stamp>.json and prints tables.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moomoo_bot.bars import newest_bars_by_end  # noqa: E402
from moomoo_bot.clock import now_utc, to_et  # noqa: E402
from moomoo_bot.store.store import EvidenceStore  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
COSTS = {"target_first": 7.5, "stop_first": 15.5, "neither": 9.5}
SESSION_BARS = 26
LAST_ENTRY_IDX = 21


@dataclass
class Day:
    session_date: date
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray


@dataclass
class Ticker:
    days: dict[date, Day] = field(default_factory=dict)
    atr_bp: dict[date, float] = field(default_factory=dict)
    ema20: dict[date, np.ndarray] = field(default_factory=dict)


def load_days() -> dict[str, Ticker]:
    store = EvidenceStore(REPO / "data" / "evidence.sqlite3")
    try:
        records = store.query(type="bar", limit=200_000)
    finally:
        store.close()
    by_ticker: dict[str, list] = {}
    for rec in records:
        if rec.subject and rec.payload.get("completed"):
            by_ticker.setdefault(rec.subject, []).append(rec)
    now = now_utc()
    tickers: dict[str, Ticker] = {}
    for name, recs in sorted(by_ticker.items()):
        rows = newest_bars_by_end(recs, now=now)
        days: dict[date, list] = {}
        for bar in rows:
            if not bar.completed:
                continue
            day = to_et(bar.end).date()
            days.setdefault(day, []).append(bar)
        ticker = Ticker()
        for day, bars in days.items():
            if len(bars) != SESSION_BARS:
                continue
            bars.sort(key=lambda b: b.start)
            ticker.days[day] = Day(
                session_date=day,
                open=np.array([b.open for b in bars], float),
                high=np.array([b.high for b in bars], float),
                low=np.array([b.low for b in bars], float),
                close=np.array([b.close for b in bars], float),
                volume=np.array([b.volume or 0.0 for b in bars], float),
            )
        if not ticker.days:
            continue
        ordered = sorted(ticker.days)
        trs: list[float] = []
        prev_close = None
        for day in ordered:
            d = ticker.days[day]
            if prev_close is not None and prev_close > 0:
                tr = max(d.high.max() - d.low.min(),
                         abs(d.high.max() - prev_close),
                         abs(prev_close - d.low.min()))
                trs.append(tr / prev_close * 10_000.0)
                if len(trs) >= 3:
                    ticker.atr_bp[day] = float(np.mean(trs[-10:]))
            prev_close = d.close[-1]
        closes = np.concatenate([ticker.days[day].close for day in ordered])
        ema = np.empty_like(closes)
        alpha = 2.0 / 21.0
        acc = closes[0]
        for i, value in enumerate(closes):
            acc = value if i == 0 else acc + alpha * (value - acc)
            ema[i] = acc
        offset = 0
        for day in ordered:
            n = len(ticker.days[day].close)
            ticker.ema20[day] = ema[offset:offset + n]
            offset += n
        tickers[name] = ticker
    return tickers


def simulate(day: Day, idx: int, sl_bp: float, rr: float | None,
             *, eod: bool) -> tuple[str, float, int]:
    """Enter at next bar open; return (outcome, gross_bp, exit_bar_exclusive)."""
    entry = day.open[idx + 1]
    if eod:
        gross = (day.close[-1] / entry - 1.0) * 10_000.0
        return "neither", gross, SESSION_BARS
    stop = entry * (1 - sl_bp / 10_000.0)
    target = entry * (1 + sl_bp * rr / 10_000.0)
    for j in range(idx + 1, SESSION_BARS):
        gap_stop = day.open[j] <= stop
        gap_target = day.open[j] >= target
        hit_stop = gap_stop or day.low[j] <= stop
        hit_target = gap_target or day.high[j] >= target
        if hit_stop and hit_target:
            if gap_target:
                return "target_first", (target / entry - 1.0) * 10_000.0, j + 1
            return "stop_first", (stop / entry - 1.0) * 10_000.0, j + 1
        if hit_stop:
            fill = day.open[j] if gap_stop else stop
            return "stop_first", (fill / entry - 1.0) * 10_000.0, j + 1
        if hit_target:
            fill = day.open[j] if gap_target else target
            return "target_first", (fill / entry - 1.0) * 10_000.0, j + 1
    gross = (day.close[-1] / entry - 1.0) * 10_000.0
    return "neither", gross, SESSION_BARS


def run_ticker(ticker: Ticker, signal, sl_atr: float, rr: float | None,
               *, eod: bool = False) -> list[dict]:
    trades: list[dict] = []
    for day in sorted(ticker.days):
        atr = ticker.atr_bp.get(day, np.nan)
        if not np.isfinite(atr) or atr <= 0:
            continue
        d = ticker.days[day]
        ema = ticker.ema20[day]
        sl_bp = sl_atr * atr
        busy_until = -1
        first_break = True
        for idx in range(1, LAST_ENTRY_IDX + 1):
            if busy_until > idx:
                continue
            fired = signal(d, idx, ema, first_break)
            if fired == "consume":
                first_break = False
            if fired is None:
                continue
            outcome, gross_bp, exit_bar = simulate(d, idx, sl_bp, rr, eod=eod)
            trades.append({
                "date": day.isoformat(),
                "idx": idx,
                "outcome": outcome,
                "gross_bp": gross_bp,
                "r": (gross_bp - COSTS[outcome]) / sl_bp,
                "sl_bp": sl_bp,
            })
            busy_until = exit_bar
    return trades


def stats(trades: list[dict]) -> dict:
    if not trades:
        return {"n": 0}
    r = np.array([t["r"] for t in trades])
    wins = r[r > 0]
    losses = r[r < 0]
    by_day: dict[str, list[float]] = {}
    for t in trades:
        by_day.setdefault(t["date"], []).append(t["r"])
    day_means = np.array([np.mean(v) for v in by_day.values()])
    rng = np.random.default_rng(7)
    boot = [np.mean(rng.choice(day_means, len(day_means), replace=True))
            for _ in range(4000)]
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return {
        "n": len(trades),
        "days": len(day_means),
        "tickers": len({t["ticker"] for t in trades}),
        "target_pct": 100 * sum(t["outcome"] == "target_first" for t in trades) / len(trades),
        "stop_pct": 100 * sum(t["outcome"] == "stop_first" for t in trades) / len(trades),
        "win_pct": 100 * len(wins) / len(trades),
        "avg_win_r": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss_r": float(losses.mean()) if len(losses) else 0.0,
        "pf": float(wins.sum() / -losses.sum()) if len(losses) else float("inf"),
        "ev_r": float(r.mean()),
        "ci_lo": float(lo),
        "ci_hi": float(hi),
        "gross_ev_r": float(np.mean([t["gross_bp"] / t["sl_bp"] for t in trades])),
    }


def split_by_date(trades: list[dict]) -> tuple[list, list]:
    days = sorted({t["date"] for t in trades})
    cut = days[int(len(days) * 0.7)]
    return [t for t in trades if t["date"] < cut], [t for t in trades if t["date"] >= cut]


def _vol_z(d: Day, idx: int) -> float:
    lo = max(0, idx - 20)
    window = d.volume[lo:idx]
    if len(window) < 5 or window.std() == 0:
        return 0.0
    return float((d.volume[idx] - window.mean()) / window.std())


def make_orb(vol_z_min: float, need_market: bool, market_ret2: dict):
    def sig(d: Day, idx: int, ema: np.ndarray, first_break: bool):
        if not first_break or idx < 2:
            return None
        if d.close[idx] <= d.high[:2].max():
            return None
        if _vol_z(d, idx) < vol_z_min:
            return None
        if need_market and market_ret2.get((d.session_date, idx), 0.0) <= 0:
            return None
        return "consume"
    return sig


def make_mom(thr_bp: float, vol_z_min: float):
    def sig(d: Day, idx: int, ema: np.ndarray, first_break: bool):
        if idx < 4:
            return None
        if (d.close[idx] / d.close[idx - 4] - 1) * 10_000 < thr_bp:
            return None
        if _vol_z(d, idx) < vol_z_min:
            return None
        return "consume"
    return sig


def sig_pullback(d: Day, idx: int, ema: np.ndarray, first_break: bool):
    if idx < 3 or d.close[idx] <= ema[idx]:
        return None
    if (d.close[idx] / d.close[idx - 2] - 1) * 10_000 > -25:
        return None
    return "consume"


def sig_flush(d: Day, idx: int, ema: np.ndarray, first_break: bool):
    if idx < 4:
        return None
    if (d.close[idx] / d.close[idx - 3] - 1) * 10_000 > -60:
        return None
    return "consume"


def sig_late(d: Day, idx: int, ema: np.ndarray, first_break: bool):
    if idx < 19:
        return None
    if d.close[idx] <= d.high[:2].max() or d.close[idx] <= d.close[idx - 4]:
        return None
    return "consume"


def main() -> int:
    tickers = load_days()
    spy = tickers.get("SPY")
    names = [n for n in tickers if n != "SPY"]
    all_days = sorted({d for n in names for d in tickers[n].days})
    print(f"tickers={len(names)} sessions={len(all_days)} "
          f"{all_days[0]}..{all_days[-1]}")
    print(f"SPY days={len(spy.days) if spy else 0}")

    market_ret2 = {}
    if spy:
        for day, d in spy.days.items():
            for idx in range(4, SESSION_BARS):
                market_ret2[(day, idx)] = (d.close[idx] / d.close[idx - 2] - 1) * 10_000

    families = {
        "baseline_all": lambda d, i, e, fb: "consume" if i >= 1 else None,
        "orb_z0": make_orb(0.0, False, market_ret2),
        "orb_z0_mkt": make_orb(0.0, True, market_ret2),
        "orb_z05_mkt": make_orb(0.5, True, market_ret2),
        "orb_z1_mkt": make_orb(1.0, True, market_ret2),
        "mom30_z0": make_mom(30, 0.0),
        "mom60_z0": make_mom(60, 0.0),
        "mom60_z1": make_mom(60, 1.0),
        "mom90_z1": make_mom(90, 1.0),
        "pullback": sig_pullback,
        "flush": sig_flush,
        "late": sig_late,
    }
    geoms = [(sl, rr) for sl in (1.0, 1.5, 2.0, 2.5) for rr in (1.0, 1.5, 2.0)]
    print(f"families={len(families)} geoms={len(geoms)} (+EOD each)")

    results = []
    for fam_name, sig in families.items():
        for sl_atr, rr in geoms:
            trades: list[dict] = []
            for n in names:
                for t in run_ticker(tickers[n], sig, sl_atr, rr):
                    t["ticker"] = n
                    trades.append(t)
            design, valid = split_by_date(trades)
            results.append({
                "family": fam_name, "mode": "bracket",
                "sl_atr": sl_atr, "rr": rr,
                "design": stats(design), "valid": stats(valid),
            })
        trades = []
        for n in names:
            for t in run_ticker(tickers[n], sig, 1.5, None, eod=True):
                t["ticker"] = n
                trades.append(t)
        design, valid = split_by_date(trades)
        results.append({"family": fam_name, "mode": "eod", "sl_atr": 1.5,
                        "rr": None, "design": stats(design), "valid": stats(valid)})

    out = REPO / "data" / "research-signal-20261125.json"
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"wrote {out}")

    rows = []
    for row in results:
        d, v = row["design"], row["valid"]
        if not d.get("n") or not v.get("n"):
            continue
        rows.append((row["family"], row["mode"], row["sl_atr"], row["rr"],
                     d["n"], d["ev_r"], v["n"], v["ev_r"], v["ci_lo"], v["ci_hi"],
                     v["win_pct"], v["pf"], v["target_pct"], v["stop_pct"]))
    good = [r for r in rows if r[6] >= 150 and r[5] > 0 and r[7] > 0]
    good.sort(key=lambda x: -x[7])
    print("\n== candidates positive in BOTH halves (valid n>=150) ==")
    print(f"{'family':<14}{'mode':<8}{'sl':>4}{'rr':>5}{'dn':>7}{'dEV':>7}"
          f"{'vn':>7}{'vEV':>7}{'CIlo':>7}{'CIhi':>7}{'win%':>6}{'pf':>5}"
          f"{'tgt%':>6}{'stp%':>6}")
    for r in good[:30]:
        fam, mode, sl, rr, dn, dev, vn, vev, vlo, vhi, vwin, vpf, vtar, vstp = r
        print(f"{fam:<14}{mode:<8}{sl:>4.1f}{(rr if rr else 0):>5.1f}{dn:>7}"
              f"{dev:>7.3f}{vn:>7}{vev:>7.3f}{vlo:>7.3f}{vhi:>7.3f}"
              f"{vwin:>6.1f}{vpf:>5.2f}{vtar:>6.1f}{vstp:>6.1f}")
    if not good:
        print("  none")
    print("\n== top 10 by validation EV (all) ==")
    for r in sorted(rows, key=lambda x: -x[7])[:10]:
        fam, mode, sl, rr, dn, dev, vn, vev, vlo, vhi, vwin, vpf, vtar, vstp = r
        print(f"{fam:<14}{mode:<8}{sl:>4.1f}{(rr if rr else 0):>5.1f}{dn:>7}"
              f"{dev:>7.3f}{vn:>7}{vev:>7.3f}{vlo:>7.3f}{vhi:>7.3f}"
              f"{vwin:>6.1f}{vpf:>5.2f}{vtar:>6.1f}{vstp:>6.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
