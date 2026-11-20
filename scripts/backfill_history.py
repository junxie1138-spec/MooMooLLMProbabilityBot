"""Load older regular-session bars into the evidence store.

The broker's history endpoint returns at most 370 bars per call (~15-16
sessions), which is short of the 20-session base-rate gate. This script asks
the read-only sweeper for pages ending before the earliest stored bar and
records them through BarRecorder, so re-runs are idempotent.

Broker access is only through scripts/localagentsweeper.py (pinned, read-only).
The evidence store is written locally and the live bot may keep running.

Usage:
    uv run python scripts/backfill_history.py
    uv run python scripts/backfill_history.py --tickers NVDA,SPY --target-days 21
    uv run python scripts/backfill_history.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.bars import BarRecorder  # noqa: E402
from moomoo_bot.broker.moomoo_mcp import (  # noqa: E402
    MoomooMCPClient, _num, _opt_num, _pick,
)
from moomoo_bot.broker.types import Bar  # noqa: E402
from moomoo_bot.calendar import MarketCalendar  # noqa: E402
from moomoo_bot.clock import now_utc, to_et  # noqa: E402
from moomoo_bot.config import ConfigManager  # noqa: E402
from moomoo_bot.store.store import EvidenceStore  # noqa: E402

SWEEPER = REPO_ROOT / "scripts" / "localagentsweeper.py"
KLINE_15M = MoomooMCPClient.KLINE_15M
BAR_MINUTES = MoomooMCPClient.BAR_MINUTES
PAGE_BARS = 370


def parse_rows(rows: list[dict], ticker: str) -> list[Bar]:
    """Same field mapping as MoomooMcpSession._bars_from_rows."""
    now = now_utc()
    by_end: dict[datetime, Bar] = {}
    for row in rows:
        ts_ms = _opt_num(row.get("time_key"))
        close = _num(_pick(row, "close_price", "close"), None)
        if not ts_ms or close is None or close <= 0:
            continue
        end = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
        by_end[end] = Bar(
            ticker=ticker, start=end - timedelta(minutes=BAR_MINUTES), end=end,
            open=_num(_pick(row, "open_price", "open"), close),
            high=_num(_pick(row, "high_price", "high"), close),
            low=_num(_pick(row, "low_price", "low"), close),
            close=close, volume=_num(row.get("volume")),
            turnover=_num(row.get("turnover")), completed=end <= now,
            period_minutes=BAR_MINUTES)
    return [by_end[end] for end in sorted(by_end)]


def fetch_page(ticker: str, end: date, *, autype: int, extended_time: int,
               config_path: str | None = None) -> list[Bar]:
    args = {
        "symbol": ticker if ticker.startswith("US.") else f"US.{ticker}",
        "end": end.isoformat(), "num": PAGE_BARS, "ktype": KLINE_15M,
        "autype": autype, "extended_time": extended_time,
    }
    cmd = [sys.executable, str(SWEEPER)]
    if config_path:
        cmd += ["--config", str(Path(config_path).resolve())]
    cmd += ["quote_history_kline", json.dumps(args)]
    try:
        proc = subprocess.run(
            cmd, cwd=REPO_ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"history request timed out after {exc.timeout}s") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"sweeper exit {proc.returncode}")
    payload = json.loads(proc.stdout)
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    return parse_rows((data or {}).get("kline_list") or [], ticker)


def stored_days(recorder: BarRecorder, ticker: str
                ) -> tuple[set[date], datetime | None]:
    bars = recorder.completed(ticker, limit=100_000)
    return ({to_et(bar.end).date() for bar in bars},
            min((bar.end for bar in bars), default=None))


def open_store(path: Path) -> EvidenceStore:
    store = EvidenceStore(path)
    # The live bot writes concurrently; make our writer wait instead of failing.
    store._db.execute("PRAGMA busy_timeout=30000")
    return store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="backfill older 15m bars")
    parser.add_argument("--store", type=Path,
                        help="store path (default: config store.path)")
    parser.add_argument("--config", help="config path for the store and sweeper")
    parser.add_argument("--tickers",
                        help="comma-separated; default: every ticker with stored bars")
    parser.add_argument("--target-days", type=int, default=20,
                        help="distinct stored sessions to reach (default 20)")
    parser.add_argument("--max-pages", type=int, default=3,
                        help="older 370-bar pages per ticker (default 3)")
    parser.add_argument("--pause", type=float, default=0.5,
                        help="seconds between broker calls (default 0.5)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the plan without fetching or writing")
    opts = parser.parse_args(argv)
    if opts.target_days < 1 or opts.max_pages < 1:
        parser.error("--target-days and --max-pages must be positive")

    cfg = (ConfigManager(opts.config) if opts.config else ConfigManager()).current()
    path = opts.store or REPO_ROOT / cfg.get("store.path", "data/evidence.sqlite3")
    if not path.exists():
        parser.error(f"store not found: {path}")
    store = open_store(path)
    try:
        # record() never touches the broker session; fetches go through the sweeper.
        recorder = BarRecorder(store, None, cfg, MarketCalendar())
        if opts.tickers:
            tickers = [name.strip().upper() for name in opts.tickers.split(",")
                       if name.strip()]
        else:
            tickers = sorted({rec.subject for rec in
                              store.query(type="bar", limit=1_000_000)
                              if rec.subject})
        if not tickers:
            print("no stored bars; pass --tickers explicitly", file=sys.stderr)
            return 2

        failures = 0
        short = 0
        for ticker in tickers:
            days, earliest = stored_days(recorder, ticker)
            before = len(days)
            if before >= opts.target_days:
                print(f"{ticker}: {before} sessions - already at target")
                continue
            start = to_et(earliest).date() if earliest else to_et(now_utc()).date()
            if opts.dry_run:
                print(f"{ticker}: {before} sessions - would page backward from {start}")
                continue
            added = 0
            cursor = start
            for page_no in range(opts.max_pages):
                if len(days) >= opts.target_days:
                    break
                end = cursor - timedelta(days=1)
                try:
                    page = fetch_page(ticker, end, autype=recorder.autype,
                                      extended_time=recorder.extended_time,
                                      config_path=opts.config)
                except (RuntimeError, json.JSONDecodeError) as exc:
                    print(f"{ticker}: fetch failed ({exc})", file=sys.stderr)
                    failures += 1
                    break
                if not page:
                    print(f"{ticker}: no bars before {end}")
                    break
                added += len(recorder.record(ticker, page, now=now_utc()))
                days, _ = stored_days(recorder, ticker)
                cursor = min(to_et(bar.end).date() for bar in page)
                if page_no + 1 < opts.max_pages and len(days) < opts.target_days:
                    time.sleep(max(0.0, opts.pause))
            after = len(days)
            print(f"{ticker}: {before} -> {after} sessions ({added} bars added)")
            if after < opts.target_days:
                short += 1
        print(f"target {opts.target_days} sessions; failures={failures} short={short}")
        return 1 if failures or short else 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
