"""S19 horizon measurement — 2-bar vs 4-bar availability and cost clearance on
the stored 370-bar history (PRD §6.1, plan S3).

Reads completed `bar` records from the evidence store (one bar per end at its
newest adjustment epoch), measures non-overlapping same-session windows for
each candidate horizon, applies the ATR geometry + cost floor, and writes
docs/horizon-findings-v2.md (+ .json). With no stored bars the report states
the cold-start condition instead of guessing.

Usage:
    uv run python scripts/measure_horizon.py
    uv run python scripts/measure_horizon.py --store data/evidence.sqlite3
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moomoo_bot.bars import newest_bars_by_end  # noqa: E402
from moomoo_bot.clock import now_utc  # noqa: E402
from moomoo_bot.config import ConfigManager  # noqa: E402
from moomoo_bot.probability.labels import (  # noqa: E402
    measure_horizons, write_horizon_report)
from moomoo_bot.store.store import EvidenceStore  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_bars(store_path: Path):
    if not store_path.exists():
        return {}
    store = EvidenceStore(store_path)
    try:
        records = store.query(type="bar", limit=100_000)
    finally:
        store.close()
    by_ticker: dict[str, list] = {}
    for rec in records:
        if rec.subject:
            by_ticker.setdefault(rec.subject, []).append(rec)
    now = now_utc()
    return {ticker: newest_bars_by_end(recs, now=now)
            for ticker, recs in sorted(by_ticker.items())}


def main() -> int:
    config = ConfigManager().current()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default=str(REPO_ROOT / "data" / "evidence.sqlite3"))
    parser.add_argument("--out", default=str(REPO_ROOT / "docs" / "horizon-findings-v2.md"))
    parser.add_argument("--horizons", default="2,4")
    args = parser.parse_args()
    horizons = tuple(int(part) for part in args.horizons.split(",") if part.strip())
    bars = load_bars(Path(args.store))
    measurement = measure_horizons(bars, config, horizons=horizons)
    measurement["tickers_with_bars"] = len(bars)
    measurement["store"] = args.store
    out = Path(args.out)
    write_horizon_report(measurement, out)
    out.with_suffix(".json").write_text(json.dumps(measurement, indent=2) + "\n",
                                        encoding="utf-8")
    print(f"wrote {out} (tickers with bars: {len(bars)})")
    for row in measurement["horizons"]:
        print(f"  {row['horizon_bars']} bars: {row['tickers_accepted']}/"
              f"{row['tickers_measured']} accepted, "
              f"{row['independent_windows']} independent windows, "
              f"{row['distinct_days']} days")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
