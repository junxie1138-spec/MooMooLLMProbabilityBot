"""Replay calibration (plan P8): compare the spec's unvalidated knobs on ONE
recorded path through the live scoring/risk code, and log every comparison.

"No parameter change ships without a logged replay comparison" — this script is
how that log is produced. It reads bars the runtime already persisted, runs each
candidate against the shipped baseline on identical data, and appends the report
(both config hashes + the exact changed keys) to data/replay-comparisons.jsonl.

It never connects to a broker, never writes to the live store, and never edits
config.yaml: adopting a candidate is a separate, deliberate config change.

Usage:
    python scripts/calibrate.py                          # every knob family
    python scripts/calibrate.py --knob correlation --knob threshold
    python scripts/calibrate.py --store data/evidence.sqlite3 --json
    python scripts/calibrate.py --synthetic              # labelled demo path
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.broker.types import Bar  # noqa: E402
from moomoo_bot.calendar import MarketCalendar  # noqa: E402
from moomoo_bot.clock import now_utc, to_et  # noqa: E402
from moomoo_bot.config import ConfigManager, ConfigSnapshot  # noqa: E402
from moomoo_bot.replay import (DEFAULT_COMPARISON_LOG, compare_configs,  # noqa: E402
                               recorded_bars, render_comparison)
from moomoo_bot.store.store import EvidenceStore  # noqa: E402

# The spec's unvalidated knobs (plan P8). Each candidate is compared against the
# shipped baseline on the same path; nothing here is adopted automatically.
KNOBS: dict[str, list[tuple[str, dict[str, object]]]] = {
    "correlation": [
        ("correlation window 60 -> 40 bars", {"leaderboard.correlation.window_bars": 40}),
        ("correlation window 60 -> 90 bars", {"leaderboard.correlation.window_bars": 90}),
    ],
    "threshold": [
        ("cluster threshold 0.70 -> 0.60", {"leaderboard.correlation.cluster_threshold": 0.60}),
        ("cluster threshold 0.70 -> 0.80", {"leaderboard.correlation.cluster_threshold": 0.80}),
    ],
    "multipliers": [
        ("flat rank multipliers (no p90 boost)",
         {"leaderboard.sizing.rank_multipliers": {"p90": 1.00, "p70": 1.00,
                                                  "p40": 0.75, "below_p40": 0.0}}),
        ("steeper rank multipliers (p90 1.5x)",
         {"leaderboard.sizing.rank_multipliers": {"p90": 1.50, "p70": 1.00,
                                                  "p40": 0.75, "below_p40": 0.0}}),
    ],
    "momentum": [
        ("ROC-only momentum (drop VWAP distance — redundancy check)",
         {"leaderboard.momentum.roc_weight": 0.80,
          "leaderboard.momentum.vwap_distance_weight": 0.0}),
    ],
    "weights": [
        ("high_vol weights: conformity 0.455 -> 0.55, momentum 0.545 -> 0.45",
         {"leaderboard.weights.high_vol": {"conformity": 0.55, "momentum": 0.45}}),
    ],
}


def with_changes(baseline: ConfigSnapshot, changes: dict[str, object]) -> ConfigSnapshot:
    values = deepcopy(baseline.values)
    for dotted, value in changes.items():
        node = values
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = deepcopy(value)
    return ConfigSnapshot(values)


class CalibrationTransport:
    """Deterministic stand-in for the decision agents.

    Knob calibration measures the DETERMINISTIC path — rank, percentile, sizing,
    caps, fills — which is where these knobs act. Exposure is anchored by
    sizing.py, never by the agent, so a fixed proposal isolates the knobs from
    LLM variance and makes two runs comparable. The proposal asks for more than
    the bot's own position cap, so only a leaderboard entry (re-anchored to the
    sized weight) can survive validation. No tokens are spent and no thesis
    quality is measured here.
    """

    def _proposal(self, context, ids):
        quote = context.get("quote") or {}
        features = (context.get("features") or {}).get("features") or {}
        price = quote.get("price") or features.get("last_close") or 1.0
        return {"action": "buy", "ticker": context.get("ticker", ""),
                "target_weight": 0.5, "thesis": "calibration: rank-confirmed entry",
                "thesis_evidence_ids": list(ids), "invalidation": "rank or momentum breaks",
                "horizon": "days", "confidence": 0.7, "cited_evidence_ids": list(ids),
                "reference_price": float(price)}

    def dispatch(self, role, task, context, timeout):
        if task in ("propose", "revise"):
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 0
        if task == "repair":
            return self._proposal(context, context.get("available_evidence_ids") or []), 0
        if task == "critique":
            return {"summary": "calibration stub", "missing_evidence_queries": []}, 0
        return {"view": "calibration stub"}, 0


def synthetic_path(days: int = 3) -> dict[str, list[Bar]]:
    """A deterministic demo path: a shared return component plus per-name
    idiosyncratic noise, so correlation varies instead of being 1 everywhere.

    TSLA loads 1.3 shared + 1.5 idio (rho ~0.65 vs the semis) and sits in a
    different sector, so the sector fallback cannot mask the cluster-threshold
    knob: at 0.60 it joins the cluster, at 0.70/0.80 it does not. Its momentum
    still ranks it second, so the difference reaches sizing instead of being
    filtered out by the percentile floor. Two thin sessions keep the names
    ineligible until a cluster can actually form.
    SYNTHETIC: it exercises the machinery, it is not evidence about real edge."""
    calendar = MarketCalendar()
    # ticker -> (start price, shared load, idio load, idio seed)
    names = {"NVDA": (100.0, 2.0, 0.0, 0), "TSLA": (240.0, 1.3, 1.5, 1),
             "AMD": (120.0, 1.0, 0.0, 0), "GOOGL": (170.0, 0.0, 0.9, 2),
             "META": (500.0, 0.0, 0.7, 3)}
    day = to_et(now_utc()).date()
    sessions = []
    while len(sessions) < days:
        if calendar.is_trading_day(day):
            sessions.append(calendar.local_session(day))
        day += timedelta(days=1)
    out: dict[str, list[Bar]] = {t: [] for t in names}
    for i, info in enumerate(sessions):
        stamp = info.open_dt().date().isoformat()
        shared_rng = random.Random(f"calibrate:{stamp}")
        shared = [shared_rng.uniform(-0.004, 0.008) for _ in range(40)]
        idio = {}
        for seed in (1, 2, 3):
            rng = random.Random(f"calibrate:{stamp}:{seed}")
            idio[seed] = [rng.uniform(-0.004, 0.008) for _ in range(40)]
        volume = 2_000_000.0 if i == len(sessions) - 1 else 1_000.0
        for ticker, (start, load, idio_load, seed) in names.items():
            price = out[ticker][-1].close if out[ticker] else start
            end = info.open_dt() + timedelta(minutes=15)
            for k in range(40):
                if end > info.close_dt():
                    break
                r = load * shared[k] + (idio_load * idio[seed][k] if idio_load else 0.0)
                open_ = price
                price = round(price * (1.0 + r), 4)
                out[ticker].append(Bar(
                    ticker=ticker, start=end - timedelta(minutes=15), end=end,
                    open=open_, high=round(max(open_, price) * 1.001, 4),
                    low=round(min(open_, price) * 0.999, 4), close=price,
                    volume=volume, turnover=volume * price, completed=True,
                    period_minutes=15))
                end += timedelta(minutes=15)
    return out


def main(argv: list[str] | None = None) -> int:
    # reports carry typographic dashes/minus signs; a legacy cp1252 console must
    # degrade to '?' rather than crash mid-run after the comparison was logged
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Logged replay comparison of the spec's knobs")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "config.yaml"))
    parser.add_argument("--store", default=None, help="evidence store with recorded bars")
    parser.add_argument("--log", default=str(DEFAULT_COMPARISON_LOG))
    parser.add_argument("--knob", action="append", default=None, choices=sorted(KNOBS),
                        help="run only these families (default: all)")
    parser.add_argument("--synthetic", action="store_true",
                        help="use a labelled synthetic path when nothing is recorded yet")
    parser.add_argument("--days", type=int, default=3, help="synthetic session count")
    parser.add_argument("--json", action="store_true", help="print the raw reports")
    args = parser.parse_args(argv)

    baseline = ConfigManager(args.config).current()
    path = Path(args.store) if args.store else REPO_ROOT / baseline.get(
        "store.path", "data/evidence.sqlite3")
    bars: dict[str, list[Bar]] = {}
    if path.exists():
        store = EvidenceStore(path)
        try:
            tickers = sorted({rec.subject for rec in store.query(type="bar", limit=100000)
                              if rec.subject})
            bars = recorded_bars(store, tickers)
        finally:
            store.close()
    label_prefix = ""
    if not bars:
        if not args.synthetic:
            print(f"no recorded bars in {path} — run the runtime first, or pass --synthetic "
                  "to exercise the comparison machinery on a labelled demo path")
            return 0
        bars = synthetic_path(args.days)
        label_prefix = "SYNTHETIC PATH (not evidence about real edge) — "
        print(f"no recorded bars in {path}; using a synthetic {args.days}-session path")

    families = args.knob or sorted(KNOBS)
    reports = []
    for family in families:
        for label, changes in KNOBS[family]:
            report = compare_configs(
                bars, baseline=baseline, candidate=with_changes(baseline, changes),
                label=label_prefix + label, log_path=args.log,
                transport=CalibrationTransport())
            reports.append(report)
            print()
            print(render_comparison(report))
    print(f"\n{len(reports)} comparisons appended to {args.log}")
    if args.json:
        print(json.dumps(reports, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())