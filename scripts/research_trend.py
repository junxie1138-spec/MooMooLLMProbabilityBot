"""Trend-gate research on index ETFs (1999-2026).

Rule under test: hold the ETF at the close while its close is above an
N-day SMA, hold cash otherwise. Signals use data available at the signal
close; returns are earned from the next close onward (no look-ahead).

Costs are charged per side (entry 5.5bp, exit 2.0bp) using the same cost
model as the bracket engine. Cash earns nothing (conservative).

Usage:
    uv run python scripts/research_trend.py
    uv run python scripts/research_trend.py --dir data/research/etf-yahoo-full
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = REPO_ROOT / "data" / "research" / "etf-yahoo-full"
OUT_PATH = REPO_ROOT / "data" / "research" / "trend-results.json"
ENTRY_BP, EXIT_BP = 5.5, 2.0
BOOT_REPS, BOOT_BLOCK = 2000, 21


def load(sym: str, root: Path) -> dict[date, float]:
    rows = json.loads((root / f"{sym}.json").read_text())
    out: dict[date, float] = {}
    for row in rows:
        ts = row.get("time_key")
        close = row.get("close")
        if ts and close:
            out[datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date()] = float(close)
    return out


def sma(values: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    for i in range(n - 1, len(values)):
        window = values[i - n + 1:i + 1]
        if np.isfinite(window).all():
            out[i] = window.mean()
    return out


def run_rule(px: np.ndarray, ret: np.ndarray, sma_days: int, *,
             enter_mult: float = 1.0, exit_mult: float = 1.0,
             confirm: int = 0) -> tuple[np.ndarray, np.ndarray]:
    n = len(px)
    line = sma(px, sma_days)
    weights = np.zeros(n)
    pos, above, below = 0.0, 0, 0
    for i in range(sma_days, n):
        if not np.isfinite(line[i]):
            weights[i] = pos
            continue
        if px[i] > line[i] * enter_mult:
            above += 1
            below = 0
        elif px[i] < line[i] * exit_mult:
            below += 1
            above = 0
        else:
            above = below = 0
        if pos == 0.0 and above >= confirm + 1:
            pos = 1.0
        elif pos == 1.0 and below >= confirm + 1:
            pos = 0.0
        weights[i] = pos
    held = np.r_[0.0, weights[:-1]]
    gross = np.nan_to_num(held * ret, nan=0.0)
    change = weights - held
    cost = np.where(change > 0, ENTRY_BP, np.where(change < 0, EXIT_BP, 0.0)) / 1e4
    return gross - cost, weights


def stats(net: np.ndarray, weights: np.ndarray, days: list[date],
          mask: np.ndarray) -> dict:
    idx = np.where(mask & np.isfinite(net))[0]
    r = net[idx]
    curve = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(curve)
    monthly: dict[tuple[int, int], list[float]] = {}
    for i in idx:
        monthly.setdefault((days[i].year, days[i].month), []).append(net[i])
    m = np.array([np.prod(1.0 + np.array(v)) - 1.0 for v in monthly.values()])
    wins, losses = m[m > 0], m[m < 0]
    switches = int(np.sum(np.abs(np.diff(weights[idx])) > 0))
    return {
        "n_days": int(len(r)),
        "ann_pct": float(curve[-1] ** (252 / len(r)) - 1.0) * 100,
        "vol_pct": float(np.std(r, ddof=1) * np.sqrt(252)) * 100,
        "sharpe": float(np.mean(r) / np.std(r, ddof=1) * np.sqrt(252)),
        "max_dd_pct": float((curve / peak - 1.0).min()) * 100,
        "exposure_pct": float(np.mean(weights[idx])) * 100,
        "switches": switches,
        "months": int(len(m)),
        "month_hit_pct": float(np.mean(m > 0)) * 100,
        "month_pf": float(np.sum(wins) / -np.sum(losses)) if losses.size else None,
        "worst_month_pct": float(m.min()) * 100,
    }


def conditional(px: np.ndarray, ret: np.ndarray, sma_days: int,
                days: list[date]) -> dict:
    line = sma(px, sma_days)
    buckets: dict[str, list[float]] = {"above": [], "below": []}
    hits: dict[str, list[bool]] = {"above": [], "below": []}
    for i in range(sma_days, len(px) - 1):
        if not np.isfinite(line[i]) or not np.isfinite(ret[i + 1]):
            continue
        key = "above" if px[i] > line[i] else "below"
        buckets[key].append(ret[i + 1])
        hits[key].append(ret[i + 1] > 0)
    out = {}
    for key, vals in buckets.items():
        v = np.array(vals)
        out[key] = {
            "n": int(v.size),
            "mean_bp": float(np.mean(v) * 1e4),
            "median_bp": float(np.median(v) * 1e4),
            "up_hit_pct": float(np.mean(hits[key]) * 100),
            "std_bp": float(np.std(v, ddof=1) * 1e4),
        }
    return out


def block_bootstrap(x: np.ndarray, reps: int = BOOT_REPS,
                    block: int = BOOT_BLOCK) -> np.ndarray:
    rng = np.random.default_rng(7)
    n = len(x)
    out = np.empty(reps)
    for k in range(reps):
        idx: list[int] = []
        while len(idx) < n:
            start = int(rng.integers(0, n - block))
            idx.extend(range(start, start + block))
        out[k] = np.mean(x[np.array(idx[:n])])
    return out


def sharpe_diff_ci(strat: np.ndarray, bench: np.ndarray,
                   reps: int = BOOT_REPS, block: int = BOOT_BLOCK) -> tuple[float, float]:
    rng = np.random.default_rng(11)
    n = len(strat)
    diffs = np.empty(reps)
    for k in range(reps):
        idx: list[int] = []
        while len(idx) < n:
            start = int(rng.integers(0, n - block))
            idx.extend(range(start, start + block))
        ii = np.array(idx[:n])
        s, b = strat[ii], bench[ii]
        diffs[k] = (np.mean(s) / np.std(s) * np.sqrt(252)
                    - np.mean(b) / np.std(b) * np.sqrt(252))
    return float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))


def windows(days: list[date]) -> dict[str, np.ndarray]:
    d = np.array(days)
    mask = {
        "full": d >= date(1999, 1, 1),
        "dotcom_1999_2004": (d >= date(1999, 1, 1)) & (d < date(2005, 1, 1)),
        "design_2005_2014": (d >= date(2005, 1, 1)) & (d < date(2015, 1, 1)),
        "valid_2015_2026": d >= date(2015, 1, 1),
        "gfc_2007_2009": (d >= date(2007, 1, 1)) & (d < date(2010, 1, 1)),
    }
    for m in mask.values():
        m[0] = False
    return mask


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="trend-gate research")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    opts = parser.parse_args(argv)

    raw = {sym: load(sym, opts.dir) for sym in ("QQQ", "SPY")}
    days = sorted(set(raw["QQQ"]) & set(raw["SPY"]))
    close = {s: np.array([raw[s][d] for d in days]) for s in raw}
    ret = {s: np.r_[np.nan, close[s][1:] / close[s][:-1] - 1.0] for s in raw}
    mask = windows(days)
    print(f"days={len(days)} {days[0]}..{days[-1]}")

    report: dict = {"meta": {"days": len(days), "start": str(days[0]),
                            "end": str(days[-1]),
                            "entry_bp": ENTRY_BP, "exit_bp": EXIT_BP},
                    "plateau": {}, "rules": {}, "benchmarks": {},
                    "conditional": {}, "bootstrap": {}, "per_year": {}}

    print("\n=== plateau (net, exact per-side costs) ===")
    for sym in ("QQQ", "SPY"):
        report["plateau"][sym] = {}
        for n in (100, 125, 150, 175, 200, 225, 250):
            net, w = run_rule(close[sym], ret[sym], n)
            report["plateau"][sym][n] = {
                win: stats(net, w, days, m) for win, m in mask.items()}
            full = report["plateau"][sym][n]["full"]
            val = report["plateau"][sym][n]["valid_2015_2026"]
            print(f"{sym} SMA{n:<3} full ann={full['ann_pct']:+6.1f}% "
                  f"shp={full['sharpe']:4.2f} dd={full['max_dd_pct']:6.1f}% | "
                  f"valid ann={val['ann_pct']:+6.1f}% shp={val['sharpe']:4.2f} "
                  f"dd={val['max_dd_pct']:6.1f}%")

    print("\n=== chosen rules ===")
    chosen = {"QQQ": 150, "SPY": 200}
    for sym, n in chosen.items():
        net, w = run_rule(close[sym], ret[sym], n)
        report["rules"][f"{sym}_SMA{n}"] = {
            win: stats(net, w, days, m) for win, m in mask.items()}
        for win in ("full", "dotcom_1999_2004", "design_2005_2014",
                    "valid_2015_2026", "gfc_2007_2009"):
            s = report["rules"][f"{sym}_SMA{n}"][win]
            print(f"{sym} SMA{n} {win:<18} ann={s['ann_pct']:+6.1f}% "
                  f"shp={s['sharpe']:4.2f} dd={s['max_dd_pct']:6.1f}% "
                  f"hit={s['month_hit_pct']:4.1f}% pf={s['month_pf'] or 0:4.2f} "
                  f"expo={s['exposure_pct']:4.0f}%")
        report["conditional"][sym] = conditional(close[sym], ret[sym], n, days)
        mask_full = mask["full"]
        strat = net[mask_full]
        bench = np.nan_to_num(ret[sym][mask_full])
        excess = strat - bench
        boot = block_bootstrap(excess)
        lo, hi = sharpe_diff_ci(strat, bench)
        report["bootstrap"][sym] = {
            "excess_mean_bp": float(np.mean(excess) * 1e4),
            "excess_ci_low_bp": float(np.percentile(boot, 2.5) * 1e4),
            "excess_ci_high_bp": float(np.percentile(boot, 97.5) * 1e4),
            "sharpe_diff": float(np.mean(strat) / np.std(strat) * np.sqrt(252)
                                 - np.mean(bench) / np.std(bench) * np.sqrt(252)),
            "sharpe_diff_ci": [lo, hi],
        }
        print(f"  bootstrap {sym}: excess {np.mean(excess)*1e4:+.2f}bp/day "
              f"CI [{np.percentile(boot,2.5)*1e4:+.2f},{np.percentile(boot,97.5)*1e4:+.2f}] "
              f"sharpe diff {report['bootstrap'][sym]['sharpe_diff']:+.2f} "
              f"CI [{lo:+.2f},{hi:+.2f}]")
        yearly: dict[int, float] = {}
        for i in np.where(mask_full & np.isfinite(net))[0]:
            yearly.setdefault(days[i].year, []).append(net[i])
        report["per_year"][sym] = {
            str(y): float(np.prod(1 + np.array(v)) - 1) * 100
            for y, v in sorted(yearly.items())}
        print("  per-year:", " ".join(
            f"{y}:{v:+.0f}%" for y, v in report["per_year"][sym].items()))

    print("\n=== benchmarks ===")
    for sym in ("QQQ", "SPY"):
        bench = np.nan_to_num(ret[sym])
        report["benchmarks"][sym] = {
            win: stats(bench, np.ones(len(days)), days, m) for win, m in mask.items()}
        f = report["benchmarks"][sym]["full"]
        v = report["benchmarks"][sym]["valid_2015_2026"]
        d = report["benchmarks"][sym]["dotcom_1999_2004"]
        print(f"{sym} buyhold full ann={f['ann_pct']:+6.1f}% shp={f['sharpe']:4.2f} "
              f"dd={f['max_dd_pct']:6.1f}% | 1999-04 ann={d['ann_pct']:+6.1f}% "
              f"dd={d['max_dd_pct']:6.1f}% | valid ann={v['ann_pct']:+6.1f}% "
              f"shp={v['sharpe']:4.2f} dd={v['max_dd_pct']:6.1f}%")

    print("\n=== hysteresis (QQQ SMA150, full window) ===")
    for label, kw in (("exit_at_98.5pct", dict(exit_mult=0.985)),
                      ("enter_at_101pct", dict(enter_mult=1.010)),
                      ("2day_confirm", dict(confirm=1)),
                      ("2day_confirm_1.5pct_band",
                       dict(confirm=1, enter_mult=1.015, exit_mult=0.985))):
        net, w = run_rule(close["QQQ"], ret["QQQ"], 150, **kw)
        s = stats(net, w, days, mask["full"])
        report.setdefault("hysteresis", {})[label] = s
        print(f"{label:<26} ann={s['ann_pct']:+6.1f}% shp={s['sharpe']:4.2f} "
              f"dd={s['max_dd_pct']:6.1f}% hit={s['month_hit_pct']:4.1f}%")

    OUT_PATH.write_text(json.dumps(report, indent=2))
    print(f"\nwrote {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
