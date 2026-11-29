"""Shadow-v1 operator report: what each decision would have earned at a price
observed after it was ready (PRD §7 measurement, read-only).

Opens the evidence store with sqlite mode=ro, replays post-decision entries and
fixed brackets, and writes JSON + Markdown to data/shadow/ (gitignored derived
output). No orders, no config or store writes.

Usage:
    uv run python scripts/shadow_report.py --start 2026-11-19 --end 2026-11-24
    uv run python scripts/shadow_report.py --store data/evidence.sqlite3 \
        --start 2026-11-19 --end 2026-11-24 --example JNJ
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moomoo_bot.config import ConfigManager  # noqa: E402
from moomoo_bot.probability.shadow import (  # noqa: E402
    ShadowParams,
    run_shadow_report,
    write_shadow_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default=str(REPO_ROOT / "data" / "evidence.sqlite3"))
    parser.add_argument("--start", default="2026-11-19")
    parser.add_argument("--end", default="2026-11-24")
    parser.add_argument("--out-dir", default=str(REPO_ROOT / "data" / "shadow"))
    parser.add_argument("--example", default=None,
                        help="ticker for the worked decision (default: best evidence)")
    parser.add_argument("--min-timeout-samples", type=int, default=10)
    parser.add_argument("--max-quote-delay-seconds", type=float, default=120.0)
    args = parser.parse_args()

    params = ShadowParams(
        min_timeout_samples=args.min_timeout_samples,
        max_quote_delay_seconds=args.max_quote_delay_seconds)
    report = run_shadow_report(
        store_path=args.store, config=ConfigManager().current(),
        start=args.start, end=args.end, params=params,
        example_ticker=args.example)
    json_path, md_path = write_shadow_report(report, args.out_dir)

    summary = report["summary"]
    coverage = report["coverage"]
    comparison = report["comparison"]
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    print(f"decisions {summary['decisions']} "
          f"(initial {summary['initial_forecast_records']} + policy "
          f"{summary['policy_records']} records), scored {summary['scored']}, "
          f"unscorable {summary['unscorable']}")
    print(f"entries: quote {summary['quote_entries']}, "
          f"bar-open {summary['bar_open_entries']}, "
          f"legacy labels scored {summary['old_labels_scored']}")
    print(f"coverage lost to stricter timing: "
          f"{coverage['old_scored_but_shadow_unscorable']} old-scored now "
          f"unscorable; {coverage['shadow_scored_but_old_unscorable_or_missing']} "
          "shadow-scored without a usable legacy label")
    print(f"matched EV n={comparison['matched_for_ev']}: old "
          f"{comparison['old_ev_calibrated']['mean']} R vs shadow "
          f"{comparison['shadow_ev_calibrated']['mean']} R; matched R "
          f"n={comparison['matched_for_r']}: old "
          f"{comparison['old_realized_r']['mean']} R vs shadow "
          f"{comparison['shadow_realized_r']['mean']} R")
    worked = report.get("worked")
    if worked:
        print(f"worked decision: {worked['ticker']} {worked['session_date']} "
              f"(ready {worked['timeline']['decision_ready_at']}, entry "
              f"{worked['entry'].get('source')} at {worked['entry'].get('price')}, "
              f"exit {worked['label'].get('outcome')} at "
              f"{worked['label'].get('exit_price')}, "
              f"{worked['label'].get('realized_r')} R)")
    else:
        print("worked decision: none (no scored decisions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
