"""Read-only chronological replay of the directional strategy.

Runs the real runtime, estimator, validator and managed brackets over recorded
bars with a virtual clock and simulated `ReplayBroker` fills. Nothing connects
to a broker, QCA, or the live evidence store; recorded bars are read with
`mode=ro` and the runtime writes to an in-memory store.

A replay is a development check, not a deployment waiting period, a holdout by
itself, or evidence of profitability.

PowerShell, from the repo root (cutoff defaults to the configured value):
    .venv\\Scripts\\python.exe scripts\\replay_directional.py
    .venv\\Scripts\\python.exe scripts\\replay_directional.py --cutoff 15:45 --holdout-start 2026-11-20
    .venv\\Scripts\\python.exe scripts\\replay_directional.py --cutoff 15:45 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.config import ConfigManager  # noqa: E402
from moomoo_bot.probability.replay_directional import (  # noqa: E402
    DirectionalReplay, config_with_cutoff, load_bars_read_only, parse_when,
    render_report, store_tickers_read_only)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only directional replay over recorded bars")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "config.yaml"))
    parser.add_argument("--store", default=None,
                        help="evidence store path (default: store.path from config)")
    parser.add_argument("--ticker", action="append", default=None,
                        help="replay ticker (repeatable; default: every recorded ticker)")
    parser.add_argument("--start", default=None, help="first bar end (date or ISO)")
    parser.add_argument("--end", default=None, help="last bar end (date means end of day)")
    parser.add_argument("--cutoff", default=None,
                        help="contest cutoff HH:MM ET; required when the config key is empty")
    parser.add_argument("--holdout-start", default=None,
                        help="operator-declared first untouched session (YYYY-MM-DD)")
    parser.add_argument("--market", default="SPY", help="market-only baseline ticker")
    parser.add_argument("--capital", type=float, default=None)
    parser.add_argument("--spread-bps", type=float, default=None)
    parser.add_argument("--slippage-bps", type=float, default=None)
    parser.add_argument("--fee-per-order", type=float, default=None)
    parser.add_argument("--baseline-notional-pct", type=float, default=0.05)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    config = ConfigManager(args.config).current()
    configured_cutoff = str(
        config.get("probability.directional.contest_cutoff_et", "") or "")
    cutoff = args.cutoff or configured_cutoff
    if not cutoff:
        print("REFUSED: probability.directional.contest_cutoff_et is empty and "
              "--cutoff was not supplied. A replay will not invent an exit "
              "cutoff; pass --cutoff HH:MM (ET, exchange-local).")
        return 2
    if args.cutoff and configured_cutoff and args.cutoff != configured_cutoff:
        print(f"NOTE: replay cutoff {args.cutoff} differs from config "
              f"{configured_cutoff}; the shipped config still governs the live bot.")
    config = config_with_cutoff(config, cutoff)

    path = Path(args.store) if args.store else \
        REPO_ROOT / config.get("store.path", "data/evidence.sqlite3")
    try:
        tickers = [ticker for group in (args.ticker or [])
                   for ticker in group.split(",") if ticker] \
            or store_tickers_read_only(path)
    except FileNotFoundError as exc:
        print(f"REFUSED: {exc}")
        return 2
    if not tickers:
        print(f"REFUSED: no recorded bars in {path}")
        return 2
    start = parse_when(args.start)
    end = parse_when(args.end, end_of_day=True)
    bars = load_bars_read_only(path, tickers, end=end)
    bars = {ticker: series for ticker, series in bars.items() if series}
    if not bars:
        print(f"REFUSED: no completed recorded bars for {', '.join(tickers)} "
              f"before {end or 'now'}")
        return 2
    if args.market and args.market not in bars:
        try:
            bars.update(load_bars_read_only(path, [args.market], end=end))
        except FileNotFoundError:
            pass
        if args.market not in bars:
            print(f"NOTE: no recorded bars for market ticker {args.market}; "
                  "the market-only baseline will be unavailable.")

    replay = DirectionalReplay(
        bars, config=config, start_at=start, capital=args.capital,
        spread_bps=args.spread_bps, slippage_bps=args.slippage_bps,
        fee_per_order=args.fee_per_order)
    try:
        report = replay.run(
            holdout_start=(parse_when(args.holdout_start).date()
                           if args.holdout_start else None),
            market_ticker=args.market,
            baseline_notional_pct=args.baseline_notional_pct)
    finally:
        replay.close()
    print(json.dumps(report, indent=2, sort_keys=True, default=str)
          if args.json else render_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
