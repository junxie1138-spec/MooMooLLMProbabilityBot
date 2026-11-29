"""Daily-horizon research on 3+ years of daily bars (data/research/daily/*.json).

Long-only families, close-based execution, 7.5bp roundtrip cost per holding
period (5.5 entry + 2 exit). Design = earliest 70% of sessions, validation =
latest 30%; report both plus per-year breakdown.

Writes data/research/daily-results.json.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
DAILY = Path(os.environ.get("RESEARCH_DAILY_DIR", REPO / "data" / "research" / "daily"))
ROUNDTRIP_BP = 7.5


def load() -> tuple[list[str], list[date], dict[str, dict[str, np.ndarray]]]:
    files = sorted(DAILY.glob("*.json"))
    raw: dict[str, list[dict]] = {}
    dates: set[date] = set()
    for path in files:
        name = path.stem
        rows = json.loads(path.read_text())
        parsed = []
        for r in rows:
            if not r.get("time_key"):
                continue
            day = datetime.fromtimestamp(r["time_key"] / 1000.0, tz=timezone.utc)
            parsed.append((day.date(), r))
            dates.add(day.date())
        raw[name] = parsed
    names = sorted(raw)
    ordered = sorted(dates)
    idx = {d: i for i, d in enumerate(ordered)}
    data: dict[str, dict[str, np.ndarray]] = {}
    for name in names:
        series = {k: np.full(len(ordered), np.nan) for k in ("open", "high", "low", "close", "volume")}
        for day, r in raw[name]:
            i = idx[day]
            for k in series:
                v = r.get(k)
                if v is not None:
                    series[k][i] = float(v)
        data[name] = series
    return names, ordered, data


def stats(returns: list[float], dates: list[date]) -> dict:
    r = np.array(returns)
    if len(r) == 0:
        return {"n": 0}
    wins = r[r > 0]
    losses = r[r < 0]
    rng = np.random.default_rng(11)
    boot = [np.mean(rng.choice(r, len(r), replace=True)) for _ in range(4000)]
    lo, hi = np.percentile(boot, [2.5, 97.5])
    curve = np.cumprod(1 + r)
    peaks = np.maximum.accumulate(curve)
    max_dd = float((curve / peaks - 1).min())
    return {
        "n": len(r),
        "mean_bp": float(r.mean() * 1e4),
        "ci_lo_bp": float(lo * 1e4),
        "ci_hi_bp": float(hi * 1e4),
        "win_pct": float(100 * len(wins) / len(r)),
        "avg_win_bp": float(wins.mean() * 1e4) if len(wins) else 0.0,
        "avg_loss_bp": float(losses.mean() * 1e4) if len(losses) else 0.0,
        "pf": float(wins.sum() / -losses.sum()) if len(losses) else float("inf"),
        "sharpe": float(r.mean() / r.std() * np.sqrt(252)) if r.std() > 0 else 0.0,
        "ann_bp": float(r.mean() * 252 * 1e4),
        "max_dd": max_dd,
    }


def report(name: str, rows: list[tuple[date, float]], split: date) -> dict:
    design = [r for d, r in rows if d < split]
    valid = [r for d, r in rows if d >= split]
    out = {"family": name,
           "design": stats(design, []),
           "valid": stats(valid, [])}
    by_year: dict[str, list[float]] = {}
    for d, r in rows:
        by_year.setdefault(str(d.year), []).append(r)
    out["by_year"] = {y: stats(v, []) for y, v in sorted(by_year.items())}
    return out


def main() -> int:
    names, days, data = load()
    print(f"tickers={len(names)} days={len(days)} {days[0]}..{days[-1]}")
    split = days[int(len(days) * 0.7)]
    print(f"design < {split} <= validation")

    closes = np.array([data[n]["close"] for n in names])
    opens = np.array([data[n]["open"] for n in names])
    results = []

    # D1 trend: long SPY (and QQQ separately) while close > SMA200
    for bench in ("SPY", "QQQ"):
        if bench not in data:
            continue
        c = data[bench]["close"]
        sma = np.full_like(c, np.nan)
        for i in range(len(c)):
            if i >= 199 and np.isfinite(c[i - 199:i + 1]).all():
                sma[i] = c[i - 199:i + 1].mean()
        rows = []
        prev = 0.0
        for i in range(200, len(c) - 1):
            pos = 1.0 if np.isfinite(sma[i]) and c[i] > sma[i] else 0.0
            r = c[i + 1] / c[i] - 1
            cost = ROUNDTRIP_BP / 1e4 * abs(pos - prev)
            rows.append((days[i + 1], pos * r - cost))
            prev = pos
        results.append(report(f"trend200_{bench}", rows, split))
        results[-1]["exposure"] = float(np.mean([1.0 if (np.isfinite(sma[i]) and c[i] > sma[i]) else 0.0
                                                 for i in range(200, len(c) - 1)]))

    # D2 cross-sectional 5-day reversal: long bottom decile, 1-day hold
    rows = []
    for i in range(6, len(days) - 1):
        r5 = closes[:, i] / closes[:, i - 5] - 1
        valid = np.isfinite(r5)
        if valid.sum() < 10:
            continue
        thresh = np.nanpercentile(r5, 10)
        picks = valid & (r5 <= thresh)
        day_r = closes[picks, i + 1] / closes[picks, i] - 1
        rows.append((days[i + 1], float(np.nanmean(day_r)) - ROUNDTRIP_BP / 1e4))
    results.append(report("xs_reversal_5d_1d", rows, split))

    # D3 cross-sectional 60-day momentum: top decile, 5-day rebalance
    rows = []
    current: set[int] = set()
    for i in range(61, len(days) - 1):
        r60 = closes[:, i] / closes[:, i - 60] - 1
        valid = np.isfinite(r60)
        if valid.sum() < 10:
            continue
        if (i - 61) % 5 == 0:
            thresh = np.nanpercentile(r60, 90)
            current = set(np.where(valid & (r60 >= thresh))[0].tolist())
        if not current:
            continue
        picks = sorted(current)
        day_r = closes[picks, i + 1] / closes[picks, i] - 1
        turnover = 0.0 if (i - 61) % 5 else 1.0
        rows.append((days[i + 1], float(np.nanmean(day_r)) - ROUNDTRIP_BP / 1e4 * turnover * 2))
    results.append(report("xs_momentum_60d_5d", rows, split))

    # D4 overnight long every day (SPY, then equal-weight universe)
    for label, matrix in (("SPY", closes[[names.index('SPY')]] if 'SPY' in names else None),
                          ("universe", closes)):
        if matrix is None:
            continue
        rows = []
        for i in range(len(days) - 1):
            on = opens[:, i + 1] / matrix[:, i] - 1
            rows.append((days[i + 1], float(np.nanmean(on)) - ROUNDTRIP_BP / 1e4))
        results.append(report(f"overnight_{label}", rows, split))

    # D5 overnight after a down day
    rows = []
    for i in range(1, len(days) - 1):
        prev = closes[:, i] / closes[:, i - 1] - 1
        mask = prev < -0.005
        if mask.sum() == 0:
            continue
        on = opens[mask, i + 1] / closes[mask, i] - 1
        rows.append((days[i + 1], float(np.nanmean(on)) - ROUNDTRIP_BP / 1e4))
    results.append(report("overnight_after_down", rows, split))

    # D6 intraday long every day
    rows = []
    for i in range(len(days) - 1):
        intr = closes[:, i + 1] / opens[:, i + 1] - 1
        rows.append((days[i + 1], float(np.nanmean(intr)) - ROUNDTRIP_BP / 1e4))
    results.append(report("intraday_universe", rows, split))

    # D6b benchmark: SPY buy & hold
    if "SPY" in names:
        j = names.index("SPY")
        rows = [(days[i + 1], closes[j, i + 1] / closes[j, i] - 1)
                for i in range(len(days) - 1)]
        results.append(report("benchmark_SPY", rows, split))

    # D6c overnight after own bottom-decile day; and its intraday decomposition
    rets = np.full_like(closes, np.nan)
    rets[:, 1:] = closes[:, 1:] / closes[:, :-1] - 1
    on_rows, oc_rows, val_rows = [], [], []
    for i in range(62, len(days) - 1):
        picks = []
        for j in range(len(names)):
            window = rets[j, i - 60:i]
            window = window[np.isfinite(window)]
            if len(window) < 30 or not np.isfinite(rets[j, i]):
                continue
            if rets[j, i] <= np.percentile(window, 10):
                picks.append(j)
        if not picks:
            continue
        overnight = opens[picks, i + 1] / closes[picks, i] - 1
        intraday = closes[picks, i + 1] / opens[picks, i + 1] - 1
        on_rows.append((days[i + 1], float(np.nanmean(overnight)) - ROUNDTRIP_BP / 1e4))
        oc_rows.append((days[i + 1], float(np.nanmean(intraday)) - ROUNDTRIP_BP / 1e4))
        val_rows.append((days[i + 1], float(np.nanmean(closes[picks, i + 1] / closes[picks, i] - 1))
                         - ROUNDTRIP_BP / 1e4))
    results.append(report("overnight_after_loss_decile", on_rows, split))
    results.append(report("next_intraday_after_loss_decile", oc_rows, split))
    results.append(report("cc_after_loss_decile", val_rows, split))

    # D6d overnight after a market down day (SPY < -0.5%)
    if "SPY" in names:
        j = names.index("SPY")
        rows = []
        for i in range(1, len(days) - 1):
            if not np.isfinite(rets[j, i]) or rets[j, i] > -0.005:
                continue
            on = opens[:, i + 1] / closes[:, i] - 1
            rows.append((days[i + 1], float(np.nanmean(on)) - ROUNDTRIP_BP / 1e4))
        results.append(report("overnight_after_market_down", rows, split))

    # D7 per-ticker 1-day reversal: bottom-decile day return, buy close, exit next close
    rows = []
    rets = np.full_like(closes, np.nan)
    rets[:, 1:] = closes[:, 1:] / closes[:, :-1] - 1
    for i in range(61, len(days) - 1):
        picks = []
        for j in range(len(names)):
            window = rets[j, i - 60:i]
            window = window[np.isfinite(window)]
            if len(window) < 30 or not np.isfinite(rets[j, i]):
                continue
            if rets[j, i] <= np.percentile(window, 10):
                picks.append(j)
        if not picks:
            continue
        fwd = closes[picks, i + 1] / closes[picks, i] - 1
        rows.append((days[i + 1], float(np.nanmean(fwd)) - ROUNDTRIP_BP / 1e4))
    results.append(report("own_reversal_1d", rows, split))

    # D8 gap continuation: buy intraday when open gaps up > 0.3%
    rows = []
    for i in range(len(days) - 1):
        gap = opens[:, i + 1] / closes[:, i] - 1
        mask = gap > 0.003
        if mask.sum() == 0:
            continue
        intr = closes[mask, i + 1] / opens[mask, i + 1] - 1
        rows.append((days[i + 1], float(np.nanmean(intr)) - ROUNDTRIP_BP / 1e4))
    results.append(report("gap_up_continuation", rows, split))

    out = REPO / "data" / "research" / "daily-results.json"
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"wrote {out}\n")

    header = f"{'family':<24}{'dn':>6}{'dEV':>8}{'dCI':>8}{'vn':>6}{'vEV':>8}{'vCI':>8}{'vwin':>6}{'vpf':>6}{'vshp':>6}"
    print(header)
    for r in results:
        d, v = r["design"], r["valid"]
        print(f"{r['family']:<24}{d.get('n',0):>6}{d.get('mean_bp',0):>8.2f}"
              f"{d.get('ci_lo_bp',0):>8.2f}{v.get('n',0):>6}{v.get('mean_bp',0):>8.2f}"
              f"{v.get('ci_lo_bp',0):>8.2f}{v.get('win_pct',0):>6.1f}"
              f"{v.get('pf',0):>6.2f}{v.get('sharpe',0):>6.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
