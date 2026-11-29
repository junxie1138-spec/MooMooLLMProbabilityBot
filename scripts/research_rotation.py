"""ETF rotation research (survivorship-free, 2005-2026).

Pre-registered families:
- eq_sectors: 11 US sector ETFs, ranks by 12-1 momentum, top K, absolute
  filter (score > 0 else cash);
- eq_global: 11 sectors + 10 country ETFs, same;
- multi_asset: sectors + countries + TLT/IEF/GLD/DBC/VNQ, same (risk-off
  assets can be picked by the same rule);
- variants: top K in {2,3,5}, score in {6m, 12-1}, filter on/off, monthly.

Execution: weights decided at month-end close, applied from the next session;
7.5bp one-way per dollar traded at each rebalance; daily marking at closes.
Design = 2005-2014, validation = 2015-2026 (plus full-sample).
Writes data/research/rotation-results.json.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
DIR = REPO / "data" / "research" / "etf-yahoo"
COST = 7.5 / 1e4

SECTORS = ["XLK", "XLV", "XLF", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLRE", "XLC"]
COUNTRIES = ["EFA", "EEM", "EWJ", "EWG", "EWU", "EWA", "EWC", "EWZ", "INDA", "FXI"]
RISK_OFF = ["TLT", "IEF", "GLD", "DBC", "VNQ"]
UNIVERSES = {
    "eq_sectors": SECTORS,
    "eq_global": SECTORS + COUNTRIES,
    "multi_asset": SECTORS + COUNTRIES + RISK_OFF,
}


def load(symbols: list[str]) -> list[date, dict]:
    data = {}
    dates = set()
    for sym in symbols:
        path = DIR / f"{sym}.json"
        rows = json.loads(path.read_text())
        series = {}
        for r in rows:
            if not r.get("time_key"):
                continue
            d = datetime.fromtimestamp(r["time_key"] / 1000.0, tz=timezone.utc).date()
            series[d] = float(r["close"])
            dates.add(d)
        data[sym] = series
    days = sorted(dates)
    return days, data


def matrix(symbols, days, data):
    return np.array([[data[s].get(d, np.nan) for d in days] for s in symbols])


def month_ends(days: list[date]) -> list[int]:
    out = []
    for i in range(len(days)):
        if i == len(days) - 1 or days[i + 1].month != days[i].month:
            out.append(i)
    return out


def run(symbols, days, close, *, top_k=3, lookback=252, skip=21,
        absolute=True, rebalance_idx=None, cost=COST):
    n = len(symbols)
    weights = np.zeros(n)
    daily = []
    turnovers = []
    for i in range(lookback + 1, len(days)):
        r = np.nan_to_num(close[:, i] / close[:, i - 1] - 1, nan=0.0)
        port = float(np.dot(weights, r))
        cost_today = 0.0
        if i in rebalance_idx:
            score = close[:, i - skip] / close[:, i - lookback] - 1
            eligible = (np.isfinite(score) & np.isfinite(close[:, i - lookback])
                        & (close[:, i - lookback] > 0))
            if absolute:
                eligible &= score > 0
            picks = np.argsort(np.where(eligible, score, -np.inf))[::-1][:top_k]
            picks = [j for j in picks if eligible[j]]
            target = np.zeros(n)
            if picks:
                target[picks] = 1.0 / len(picks)
            turnover = float(np.abs(target - weights).sum())
            cost_today = cost * turnover
            turnovers.append(turnover)
            weights = target
        daily.append((days[i], port - cost_today))
    return daily, turnovers


def stats(rows):
    r = np.array([x[1] for x in rows])
    if len(r) < 20:
        return {"n": 0}
    curve = np.cumprod(1 + r)
    peaks = np.maximum.accumulate(curve)
    monthly = []
    cur = 1.0
    last_month = rows[0][0].month
    for d, x in rows:
        if d.month != last_month:
            monthly.append(cur - 1)
            cur = 1.0
            last_month = d.month
        cur *= 1 + x
    monthly.append(cur - 1)
    m = np.array(monthly)
    wins, losses = m[m > 0], m[m < 0]
    return {
        "n_days": len(r),
        "ann": float(curve[-1] ** (252 / len(r)) - 1),
        "vol": float(r.std() * np.sqrt(252)),
        "sharpe": float(r.mean() / r.std() * np.sqrt(252)),
        "max_dd": float((curve / peaks - 1).min()),
        "monthly_n": len(m),
        "monthly_hit": float(100 * len(wins) / len(m)),
        "monthly_pf": float(wins.sum() / -losses.sum()) if len(losses) else float("inf"),
        "worst_month": float(m.min()),
        "best_month": float(m.max()),
    }


def main() -> int:
    days, data = load(sorted({s for u in UNIVERSES.values() for s in u} | {"SPY", "QQQ", "IWM"}))
    results = []
    for uni_name, symbols in UNIVERSES.items():
        close = matrix(symbols, days, data)
        me = set(month_ends(days))
        for top_k in (2, 3, 5):
            for lookback, label in ((126, "6m"), (252, "12m")):
                for absolute in (True, False):
                    key = f"{uni_name}|top{top_k}|{label}|abs{int(absolute)}"
                    daily, turnovers = run(symbols, days, close, top_k=top_k,
                                          lookback=lookback, absolute=absolute,
                                          rebalance_idx=me)
                    res = {"family": key, "turnover_yr": float(np.sum(turnovers) * (12 / max(1, len(turnovers))))}
                    for split_name, lo, hi in (("full", date(2005, 1, 1), date(2026, 12, 31)),
                                               ("design", date(2005, 1, 1), date(2015, 1, 1)),
                                               ("valid", date(2015, 1, 1), date(2026, 12, 31))):
                        res[split_name] = stats([(d, r) for d, r in daily if lo <= d < hi])
                    results.append(res)
                    print(f"{key:<34} full {res['full']['ann']:+7.1%} shp {res['full']['sharpe']:.2f} "
                          f"dd {res['full']['max_dd']:6.1%} | design {res['design']['ann']:+7.1%} "
                          f"| valid {res['valid']['ann']:+7.1%} shp {res['valid']['sharpe']:.2f} "
                          f"dd {res['valid']['max_dd']:6.1%} hit {res['valid']['monthly_hit']:.0f}% "
                          f"turn {res['turnover_yr']:.1f}x", flush=True)

    # benchmarks
    for bench in ("SPY", "QQQ", "IWM"):
        full_days, data_b = load([bench])
        close_b = matrix([bench], full_days, data_b)
        daily = [(full_days[i], float(close_b[0, i] / close_b[0, i - 1] - 1))
                 for i in range(1, len(full_days))]
        res = {"family": f"bench_{bench}"}
        for split_name, lo, hi in (("full", date(2005, 1, 1), date(2026, 12, 31)),
                                   ("design", date(2005, 1, 1), date(2015, 1, 1)),
                                   ("valid", date(2015, 1, 1), date(2026, 12, 31))):
            res[split_name] = stats([(d, r) for d, r in daily if lo <= d < hi])
        results.append(res)
        print(f"{res['family']:<34} full {res['full']['ann']:+7.1%} shp {res['full']['sharpe']:.2f} "
              f"dd {res['full']['max_dd']:6.1%} | design {res['design']['ann']:+7.1%} "
              f"| valid {res['valid']['ann']:+7.1%} shp {res['valid']['sharpe']:.2f} "
              f"dd {res['valid']['max_dd']:6.1%}", flush=True)

    out = REPO / "data" / "research" / "rotation-results.json"
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
