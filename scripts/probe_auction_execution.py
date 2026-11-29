"""Measure the cost of approximating auction fills with near-auction market orders.

The overnight-carry research assumes buys at the official close and sells at the
official open. The contest paper account only supports limit/market orders, so
the fallback is a market buy around 15:55 and a market sell around 09:35. This
probe compares the two execution schedules on the last ~60 sessions of 5-minute
bars for QQQ and SPY. It cannot validate 1999-2025; it only bounds the recent
timing cost.

Usage:
    uv run python scripts/probe_auction_execution.py
"""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = REPO_ROOT / "data" / "research" / "execution-probe.json"
ET = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0 (research; contact: local)"}


def fetch_5m(sym: str) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           f"?range=60d&interval=5m&includePrePost=false&events=div%2Csplits")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode())
    res = payload["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(res["timestamp"]):
        o, c = q["open"][i], q["close"][i]
        if o is None or c is None:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ET)
        bars.append((dt.date(), dt.strftime("%H:%M"), float(o), float(c)))
    sessions: dict = {}
    for day, hhmm, op, cl in bars:
        sessions.setdefault(day, {})[hhmm] = (op, cl)
    return sessions


def fetch_1m(sym: str, start, end) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           f"?period1={int(start.timestamp())}&period2={int(end.timestamp())}"
           f"&interval=1m&includePrePost=false&events=div%2Csplits")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode())
    res = payload["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    sessions: dict = {}
    for i, ts in enumerate(res["timestamp"]):
        o, c = q["open"][i], q["close"][i]
        if o is None or c is None:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ET)
        sessions.setdefault(dt.date(), {})[dt.strftime("%H:%M")] = (float(o), float(c))
    return sessions


def fetch_daily(sym: str) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           f"?range=3mo&interval=1d&events=div%2Csplits")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode())
    res = payload["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(res["timestamp"]):
        o, c = q["open"][i], q["close"][i]
        if o is None or c is None:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ET)
        out[dt.date()] = (float(o), float(c))
    return out


def main() -> int:
    report = {"source": "yahoo 5m, last 60 sessions, 2026 only", "symbols": {}}
    for sym in ("QQQ", "SPY"):
        sessions = fetch_5m(sym)
        days = sorted(sessions)
        rows = []
        for i in range(len(days) - 1):
            d0, d1 = days[i], days[i + 1]
            s0, s1 = sessions[d0], sessions[d1]
            if not all(k in s0 for k in ("15:55",)) or "15:55" not in s0:
                continue
            if not all(k in s1 for k in ("09:30", "09:35")):
                continue
            p1555 = s0["15:55"][0]
            o930 = s1["09:30"][0]
            c935 = s1["09:35"][1]
            official = o930 / s0[max(s0)][1] - 1.0
            fallback = c935 / p1555 - 1.0
            rows.append({"buy_date": str(d0), "overnight_official_bp": official * 1e4,
                         "overnight_fallback_bp": fallback * 1e4,
                         "diff_bp": (fallback - official) * 1e4})
        diffs = np.array([r["diff_bp"] for r in rows])
        entry = []
        exit_ = []
        for day in days:
            s = sessions[day]
            if "15:55" in s and max(s) in s:
                entry.append((s[max(s)][1] / s["15:55"][0] - 1.0) * 1e4)
            if "09:30" in s and "09:35" in s:
                exit_.append((s["09:35"][1] / s["09:30"][0] - 1.0) * 1e4)
        entry = np.array(entry)
        exit_ = np.array(exit_)
        report["symbols"][sym] = {
            "nights": len(rows),
            "fallback_minus_official_bp": {
                "mean": float(diffs.mean()),
                "t": float(diffs.mean() / (diffs.std(ddof=1) / np.sqrt(len(diffs)))),
                "p10": float(np.percentile(diffs, 10)),
                "p50": float(np.percentile(diffs, 50)),
                "p90": float(np.percentile(diffs, 90)),
            },
            "entry_drift_1555_to_close_bp": {
                "mean": float(entry.mean()),
                "t": float(entry.mean() / (entry.std(ddof=1) / np.sqrt(len(entry)))),
                "n": int(len(entry)),
            },
            "exit_drift_open_to_0935_bp": {
                "mean": float(exit_.mean()),
                "t": float(exit_.mean() / (exit_.std(ddof=1) / np.sqrt(len(exit_)))),
                "n": int(len(exit_)),
            },
            "rows": rows,
        }
        print(f"{sym}: {len(rows)} nights | fallback - official "
              f"{diffs.mean():+.2f}bp (t={report['symbols'][sym]['fallback_minus_official_bp']['t']:+.2f}) "
              f"| 15:55->close {entry.mean():+.2f}bp | open->09:35 {exit_.mean():+.2f}bp")

    minute = {"source": "yahoo 1m, four 7-day windows ending today, 2026 only",
              "symbols": {}}
    now = datetime.now(timezone.utc)
    for sym in ("QQQ", "SPY"):
        daily = fetch_daily(sym)
        merged: dict = {}
        for k in range(4):
            end = now - timedelta(days=7 * k)
            merged.update(fetch_1m(sym, end - timedelta(days=7), end))
        days = sorted(merged)
        rows = []
        for i in range(len(days) - 1):
            d0, d1 = days[i], days[i + 1]
            if (d1 - d0).days > 4 or d0 not in daily or d1 not in daily:
                continue
            if any(d0 < d < d1 for d in daily):
                continue
            s0, s1 = merged[d0], merged[d1]
            if not all(k in s0 for k in ("15:58", "15:59")):
                continue
            if not all(k in s1 for k in ("09:30", "09:31", "09:34")):
                continue
            entry = s0["15:59"][1]
            official = daily[d1][0] / daily[d0][1] - 1.0
            row = {"buy_date": str(d0), "sell_date": str(d1),
                   "entry_gain_bp": (daily[d0][1] / entry - 1.0) * 1e4,
                   "diff_0931_bp": (s1["09:30"][1] / entry - 1.0 - official) * 1e4,
                   "diff_0932_bp": (s1["09:31"][1] / entry - 1.0 - official) * 1e4,
                   "diff_0935_bp": (s1["09:34"][1] / entry - 1.0 - official) * 1e4}
            rows.append(row)
        out = {"sessions": len(rows), "rows": rows}
        if rows:
            for k in ("entry_gain_bp", "diff_0931_bp", "diff_0932_bp", "diff_0935_bp"):
                x = np.array([r[k] for r in rows])
                out[k] = {"mean": float(x.mean()),
                          "t": float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))),
                          "p10": float(np.percentile(x, 10)),
                          "p90": float(np.percentile(x, 90))}
        minute["symbols"][sym] = out
        if rows:
            print(f"{sym} 1m: {len(rows)} nights | entry 15:59 vs close "
                  f"{out['entry_gain_bp']['mean']:+.2f}bp | fallback-official "
                  f"09:31 {out['diff_0931_bp']['mean']:+.2f}bp "
                  f"09:32 {out['diff_0932_bp']['mean']:+.2f}bp "
                  f"09:35 {out['diff_0935_bp']['mean']:+.2f}bp")
    report["one_minute"] = minute
    OUT_PATH.write_text(json.dumps(report, indent=2))
    print(f"wrote {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
