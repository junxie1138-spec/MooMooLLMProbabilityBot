"""Overnight carry research: hold QQQ close-to-open, gated by its 200-day SMA.

Signal (no look-ahead): gate is evaluated on a completed session's close and
applied with a one-session execution lag, so the decision is actionable before
the 15:50 MOC cutoff. Holding period is close -> next open (MOC buy, MOO sell).

Costs are charged per night held: round-trip cost / 1e4 subtracted from the
overnight return. The live bot's bracket cost model does not apply to auction
index-ETF executions, so the break-even is reported for 0-4bp round trips.

Usage:
    uv run python scripts/research_overnight.py
    uv run python scripts/research_overnight.py --dir data/research/etf-yahoo-full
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
OUT_PATH = REPO_ROOT / "data" / "research" / "overnight-results.json"
COSTS_BP = (0.0, 1.0, 2.0, 3.0, 4.0)
BOOT_REPS, BOOT_BLOCK = 2000, 21


def load(sym: str, root: Path) -> dict[date, tuple[float, float]]:
    rows = json.loads((root / f"{sym}.json").read_text())
    out: dict[date, tuple[float, float]] = {}
    for row in rows:
        ts, op, cl = row.get("time_key"), row.get("open"), row.get("close")
        if ts and op and cl:
            out[datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date()] = (
                float(op), float(cl))
    return out


def build(sym: str, root: Path, sma_days: int = 200) -> dict:
    raw = load(sym, root)
    days = sorted(raw)
    op = np.array([raw[d][0] for d in days])
    cl = np.array([raw[d][1] for d in days])
    overnight = np.r_[np.nan, op[1:] / cl[:-1] - 1.0]
    line = np.full(len(cl), np.nan)
    for i in range(sma_days - 1, len(cl)):
        window = cl[i - sma_days + 1:i + 1]
        if np.isfinite(window).all():
            line[i] = window.mean()
    gate = np.r_[np.nan, np.where(cl[:-1] > line[:-1], 1.0, 0.0)]
    gate_lag = np.r_[np.nan, gate[:-1]]
    return {"days": days, "open": op, "close": cl, "overnight": overnight,
            "sma": line, "gate": gate, "gate_lag": gate_lag}


def stats(net: np.ndarray, gate: np.ndarray, days: list[date],
          mask: np.ndarray) -> dict:
    idx = np.where(mask & np.isfinite(net))[0]
    r, g = net[idx], gate[idx]
    curve = np.r_[1.0, np.cumprod(1.0 + r)]
    peak = np.maximum.accumulate(curve)
    monthly: dict[tuple[int, int], list[float]] = {}
    for i in idx:
        monthly.setdefault((days[i].year, days[i].month), []).append(net[i])
    mv = np.array([np.prod(1.0 + np.array(v)) - 1.0 for v in monthly.values()])
    nights = r[g == 1]
    return {
        "n_days": int(len(idx)),
        "n_nights_held": int(len(nights)),
        "ann_pct": float(curve[-1] ** (252 / len(r)) - 1.0) * 100,
        "vol_pct": float(np.std(r, ddof=1) * np.sqrt(252)) * 100,
        "sharpe": float(np.mean(r) / np.std(r, ddof=1) * np.sqrt(252)),
        "max_dd_pct": float((curve / peak - 1.0).min()) * 100,
        "exposure_pct": float(np.mean(g)) * 100,
        "night_hit_pct": float(np.mean(nights > 0)) * 100,
        "mean_night_bp": float(np.mean(nights) * 1e4),
        "night_t": float(np.mean(nights)
                         / (np.std(nights, ddof=1) / np.sqrt(len(nights)))),
        "months": int(len(mv)),
        "month_hit_pct": float(np.mean(mv > 0)) * 100,
        "month_pf": float(np.sum(mv[mv > 0]) / -np.sum(mv[mv < 0])),
        "worst_month_pct": float(mv.min()) * 100,
        "best_month_pct": float(mv.max()) * 100,
        "switches": int(np.sum(np.abs(np.diff(g)) > 0)),
    }


def windows(days: list[date]) -> dict[str, np.ndarray]:
    d = np.array(days)
    mask = {
        "full": d >= date(1999, 1, 1),
        "dotcom_1999_2004": (d >= date(1999, 1, 1)) & (d < date(2005, 1, 1)),
        "design_2005_2014": (d >= date(2005, 1, 1)) & (d < date(2015, 1, 1)),
        "valid_2015_2026": d >= date(2015, 1, 1),
        "gfc_2007_2009": (d >= date(2007, 1, 1)) & (d < date(2010, 1, 1)),
        "y2020": (d >= date(2020, 1, 1)) & (d < date(2021, 1, 1)),
    }
    for m in mask.values():
        m[0] = False
    return mask


def block_bootstrap_mean(x: np.ndarray, reps: int = BOOT_REPS,
                         block: int = BOOT_BLOCK) -> tuple[float, float]:
    rng = np.random.default_rng(7)
    n = len(x)
    out = np.empty(reps)
    for k in range(reps):
        idx: list[int] = []
        while len(idx) < n:
            start = int(rng.integers(0, n - block))
            idx.extend(range(start, start + block))
        out[k] = np.mean(x[np.array(idx[:n])])
    return float(np.percentile(out, 2.5)), float(np.percentile(out, 97.5))


def sharpe(x: np.ndarray) -> float:
    return float(np.mean(x) / np.std(x, ddof=1) * np.sqrt(252))


def drawdown_episode(net: np.ndarray, gate: np.ndarray, days: list[date],
                     close: np.ndarray, mask: np.ndarray) -> dict:
    """Worst peak-to-trough episode and what the index did over the same span."""
    idx = np.where(mask & np.isfinite(net))[0]
    r = net[idx]
    curve = np.r_[1.0, np.cumprod(1.0 + r)]
    peak = np.maximum.accumulate(curve)
    dd = curve / peak - 1.0
    j = int(np.argmin(dd))
    k = j
    while k > 0 and curve[k] < peak[k] - 1e-12:
        k -= 1
    peak_i = int(idx[k - 1]) if k > 0 else int(idx[0])
    trough_i = int(idx[j - 1]) if j > 0 else int(idx[0])
    held = gate[idx[k:j]] == 1
    nights = r[k:j][held]
    return {
        "dd_pct": float(dd[j] * 100),
        "peak": str(days[peak_i]),
        "trough": str(days[trough_i]),
        "index_return_pct": float((close[trough_i] / close[peak_i] - 1.0) * 100),
        "exposure_pct": float(np.mean(gate[idx[k:j]]) * 100) if j > k else 0.0,
        "held_nights": int(held.sum()),
        "held_night_mean_bp": float(np.mean(nights) * 1e4) if len(nights) else 0.0,
        "held_night_t": (float(np.mean(nights)
                               / (np.std(nights, ddof=1) / np.sqrt(len(nights))))
                         if len(nights) > 2 else 0.0),
    }


def sharpe_diff_ci(gated: np.ndarray, ungated: np.ndarray,
                   reps: int = BOOT_REPS, block: int = BOOT_BLOCK) -> tuple[float, float]:
    rng = np.random.default_rng(11)
    n = len(gated)
    diffs = np.empty(reps)
    for k in range(reps):
        idx: list[int] = []
        while len(idx) < n:
            start = int(rng.integers(0, n - block))
            idx.extend(range(start, start + block))
        ii = np.array(idx[:n])
        diffs[k] = sharpe(gated[ii]) - sharpe(ungated[ii])
    return float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))


def verify_against_store(sym: str, root: Path) -> dict | None:
    """Compare stored 15-minute bars' overnight returns with Yahoo's."""
    store_path = REPO_ROOT / "data" / "evidence.sqlite3"
    if not store_path.exists():
        return None
    try:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from moomoo_bot.bars import newest_bars_by_end
        from moomoo_bot.clock import now_utc, to_et
        from moomoo_bot.store.store import EvidenceStore
    except Exception:
        return None
    store = EvidenceStore(store_path)
    try:
        records = store.query(type="bar", subject=sym, limit=200_000)
        bars = newest_bars_by_end(records, now=now_utc())
    finally:
        store.close()
    by_day: dict[date, list] = {}
    for bar in bars:
        if bar.completed:
            by_day.setdefault(to_et(bar.end).date(), []).append(bar)
    sessions = sorted(d for d, v in by_day.items() if len(v) >= 20)
    raw = load(sym, root)
    pairs = []
    for i in range(1, len(sessions)):
        d0, d1 = sessions[i - 1], sessions[i]
        if d0 not in raw or d1 not in raw:
            continue
        yd = sorted(raw)
        if yd.index(d1) - yd.index(d0) != 1:
            continue
        b0 = sorted(by_day[d0], key=lambda b: b.end)
        b1 = sorted(by_day[d1], key=lambda b: b.end)
        bot = b1[0].open / b0[-1].close - 1.0
        yh = raw[d1][0] / raw[d0][1] - 1.0
        pairs.append((bot, yh))
    if not pairs:
        return None
    diffs = np.array([a - b for a, b in pairs]) * 1e4
    return {"sessions": len(sessions), "pairs": len(pairs),
            "mean_diff_bp": float(diffs.mean()),
            "max_abs_diff_bp": float(np.abs(diffs).max()),
            "corr": float(np.corrcoef([a for a, _ in pairs],
                                      [b for _, b in pairs])[0, 1])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="overnight carry research")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    opts = parser.parse_args(argv)

    report: dict = {"meta": {"source": str(opts.dir), "costs_bp": list(COSTS_BP)},
                    "gross": {}, "ungated": {}, "gated_lag1": {}, "plateau": {},
                    "benchmarks": {}, "bootstrap": {}, "per_year": {},
                    "per_year_ungated": {},
                    "tails": {}, "store_check": {}, "drawdown": {}}

    print(f"days source: {opts.dir}")
    for sym in ("QQQ", "SPY"):
        data = build(sym, opts.dir)
        days = data["days"]
        mask = windows(days)
        on = data["overnight"]
        gate = data["gate_lag"]
        full = mask["full"]
        gross = on[full]
        gross = gross[np.isfinite(gross)]
        report["gross"][sym] = {
            "n": int(len(gross)),
            "mean_bp": float(gross.mean() * 1e4),
            "median_bp": float(np.median(gross) * 1e4),
            "std_bp": float(np.std(gross, ddof=1) * 1e4),
            "t": float(gross.mean() / (np.std(gross, ddof=1) / np.sqrt(len(gross)))),
            "up_hit_pct": float(np.mean(gross > 0) * 100),
            "skew": float(np.mean(((gross - gross.mean()) / gross.std()) ** 3)),
            "worst_night_pct": float(gross.min() * 100),
            "best_night_pct": float(gross.max() * 100),
        }
        print(f"\n{sym} overnight gross: mean={gross.mean()*1e4:+.2f}bp "
              f"t={report['gross'][sym]['t']:.2f} hit={np.mean(gross>0)*100:.1f}%")

        for cost in COSTS_BP:
            ungated = on - cost / 1e4
            gated = on * gate - cost / 1e4 * gate
            report["ungated"][f"{sym}_c{cost:g}"] = {
                w: stats(ungated, np.ones(len(days)), days, m)
                for w, m in mask.items()}
            report["gated_lag1"][f"{sym}_c{cost:g}"] = {
                w: stats(gated, gate, days, m) for w, m in mask.items()}

        key = f"{sym}_c2"
        for w in ("full", "design_2005_2014", "valid_2015_2026"):
            u = report["ungated"][key][w]
            g = report["gated_lag1"][key][w]
            print(f"  c2 {w:<18} ungated ann={u['ann_pct']:+6.1f}% shp={u['sharpe']:4.2f} "
                  f"dd={u['max_dd_pct']:6.1f}% | gated ann={g['ann_pct']:+6.1f}% "
                  f"shp={g['sharpe']:4.2f} dd={g['max_dd_pct']:6.1f}% "
                  f"hit={g['month_hit_pct']:4.1f}% pf={g['month_pf']:4.2f}")

        for cost in COSTS_BP:
            print(f"  gated c{cost:<3g} full ann={report['gated_lag1'][f'{sym}_c{cost:g}']['full']['ann_pct']:+6.1f}% "
                  f"shp={report['gated_lag1'][f'{sym}_c{cost:g}']['full']['sharpe']:4.2f} "
                  f"valid shp={report['gated_lag1'][f'{sym}_c{cost:g}']['valid_2015_2026']['sharpe']:4.2f}")

        bench = np.nan_to_num(np.r_[np.nan, data["close"][1:] / data["close"][:-1] - 1.0])
        report["benchmarks"][sym] = {
            w: stats(bench, np.ones(len(days)), days, m) for w, m in mask.items()}
        b = report["benchmarks"][sym]
        print(f"  buyhold full ann={b['full']['ann_pct']:+6.1f}% shp={b['full']['sharpe']:4.2f} "
              f"dd={b['full']['max_dd_pct']:6.1f}% | valid ann="
              f"{b['valid_2015_2026']['ann_pct']:+6.1f}% shp={b['valid_2015_2026']['sharpe']:4.2f} "
              f"dd={b['valid_2015_2026']['max_dd_pct']:6.1f}%")

        net_gated = on * gate - 2.0 / 1e4 * gate
        net_ungated = on - 2.0 / 1e4
        idx = np.where(full & np.isfinite(net_gated))[0]
        lo, hi = block_bootstrap_mean(net_gated[idx])
        glo, ghi = sharpe_diff_ci(net_gated[idx], net_ungated[idx])
        report["bootstrap"][sym] = {
            "gated_mean_bp": float(np.mean(net_gated[idx]) * 1e4),
            "gated_mean_ci_bp": [lo * 1e4, hi * 1e4],
            "sharpe_gated": sharpe(net_gated[idx]),
            "sharpe_ungated": sharpe(net_ungated[idx]),
            "sharpe_diff_ci": [glo, ghi],
        }
        uidx = np.where(full & np.isfinite(net_ungated))[0]
        ulo, uhi = block_bootstrap_mean(net_ungated[uidx])
        report["bootstrap"][sym]["ungated_mean_bp"] = float(np.mean(net_ungated[uidx]) * 1e4)
        report["bootstrap"][sym]["ungated_mean_ci_bp"] = [ulo * 1e4, uhi * 1e4]
        print(f"  bootstrap ungated mean {np.mean(net_ungated[uidx])*1e4:+.2f}bp "
              f"CI [{ulo*1e4:+.2f},{uhi*1e4:+.2f}]")
        print(f"  bootstrap gated mean {np.mean(net_gated[idx])*1e4:+.2f}bp "
              f"CI [{lo*1e4:+.2f},{hi*1e4:+.2f}] sharpe diff "
              f"CI [{glo:+.2f},{ghi:+.2f}]")

        yearly: dict[int, float] = {}
        for i in idx:
            yearly.setdefault(days[i].year, []).append(net_gated[i])
        report["per_year"][sym] = {
            str(y): float(np.prod(1.0 + np.array(v)) - 1.0) * 100
            for y, v in sorted(yearly.items())}
        yearly_u: dict[int, float] = {}
        for i in uidx:
            yearly_u.setdefault(days[i].year, []).append(net_ungated[i])
        report["per_year_ungated"][sym] = {
            str(y): float(np.prod(1.0 + np.array(v)) - 1.0) * 100
            for y, v in sorted(yearly_u.items())}
        print("  per-year ungated:", " ".join(f"{y}:{v:+.0f}%"
                                             for y, v in report["per_year_ungated"][sym].items()))
        print("  per-year gated:  ", " ".join(f"{y}:{v:+.0f}%"
                                             for y, v in report["per_year"][sym].items()))

        held = net_gated[idx][gate[idx] == 1]
        report["tails"][sym] = {
            "gated_worst_nights_pct": [float(x * 100) for x in np.sort(held)[:5]],
            "gated_best_nights_pct": [float(x * 100) for x in np.sort(held)[-5:]],
            "gated_nights_below_minus_2pct": int(np.sum(held < -0.02)),
            "ungated_worst_nights_pct": [float(x * 100)
                                         for x in np.sort(net_ungated[uidx])[:5]],
            "ungated_best_nights_pct": [float(x * 100)
                                        for x in np.sort(net_ungated[uidx])[-5:]],
            "ungated_nights_below_minus_2pct": int(np.sum(net_ungated[uidx] < -0.02)),
        }

        report["store_check"][sym] = verify_against_store(sym, opts.dir)
        if report["store_check"][sym]:
            sc = report["store_check"][sym]
            print(f"  store cross-check: {sc['pairs']} nights, mean diff "
                  f"{sc['mean_diff_bp']:+.2f}bp, max {sc['max_abs_diff_bp']:.2f}bp, "
                  f"corr {sc['corr']:.4f}")

        report["drawdown"][sym] = {}
        for label, g in (("ungated", np.ones(len(days))), ("gated_lag1", gate)):
            series = on * g - 2.0 / 1e4 * g
            for win in ("full", "valid_2015_2026", "dotcom_1999_2004", "y2020"):
                ep = drawdown_episode(series, g, days, data["close"], mask[win])
                report["drawdown"][sym][f"{label}_{win}"] = ep
                print(f"  DD {label} {win}: {ep['dd_pct']:.1f}% "
                      f"{ep['peak']}..{ep['trough']} index={ep['index_return_pct']:+.1f}% "
                      f"held={ep['held_nights']} mean={ep['held_night_mean_bp']:+.1f}bp "
                      f"t={ep['held_night_t']:+.2f}")

    print("\n=== SMA plateau (gated lag1, 2bp) ===")
    for n in (150, 175, 200, 225, 250):
        data = build("QQQ", opts.dir, sma_days=n)
        days = data["days"]
        mask = windows(days)
        gate = data["gate_lag"]
        net = data["overnight"] * gate - 2.0 / 1e4 * gate
        report["plateau"][n] = {
            w: stats(net, gate, days, m)
            for w, m in mask.items() if w in ("full", "design_2005_2014", "valid_2015_2026")}
        s = report["plateau"][n]
        print(f"SMA{n}: full ann={s['full']['ann_pct']:+6.1f}% shp={s['full']['sharpe']:4.2f} "
              f"dd={s['full']['max_dd_pct']:6.1f}% | valid shp={s['valid_2015_2026']['sharpe']:4.2f} "
              f"dd={s['valid_2015_2026']['max_dd_pct']:6.1f}%")

    OUT_PATH.write_text(json.dumps(report, indent=2))
    print(f"\nwrote {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
