"""Offline dream-note benchmark CLI (manual, after the US close).

    python scripts/benchmark_dreaming.py run [--session YYYY-MM-DD]
        [--cutoff ISO] [--max-cases N] [--full-replay] [--out DIR]
        [--config PATH] [--secrets PATH] [--store PATH] [--results PATH] [--json]
    python scripts/benchmark_dreaming.py report [--session YYYY-MM-DD]
        [--out DIR] [--config PATH] [--results PATH] [--json]

`run` reuses each saved live forecast as one arm and makes at most one offline
counterfactual call per case; `report` only reads saved results. Neither starts
the runtime, takes the instance lock, touches the broker, writes trading
records, publishes dream memory, or updates calibration. Re-running a session
resumes: saved arms are reused and only labels/decisions are re-joined.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import time as dtime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.calendar import MarketCalendar  # noqa: E402
from moomoo_bot.clock import now_utc, parse_utc, to_et  # noqa: E402
from moomoo_bot.config import (DEFAULT_CONFIG_PATH, DEFAULT_SECRETS_PATH,  # noqa: E402
                               ConfigManager, Secrets)
from moomoo_bot.interpret import BudgetLedger, QcaClient  # noqa: E402
from moomoo_bot.probability.dream_benchmark import (  # noqa: E402
    BenchmarkError, ResultStore, run_session, write_exports)
from moomoo_bot.qca_transport import QcaTransport  # noqa: E402
from moomoo_bot.store.store import EvidenceStore  # noqa: E402


def _store_path(config, override: str | None) -> Path:
    if override:
        return Path(override)
    return REPO_ROOT / config.get("store.path", "data/evidence.sqlite3")


def _client_factory(config, secrets_path: str):
    def make() -> QcaClient:
        agent = config.get("agents.probability_forecaster", {}) or {}
        if not agent.get("agent_id") or not config.get("agents.environment_id"):
            raise BenchmarkError(
                "the QCA probability forecaster agent is retired, so the "
                "offline counterfactual arm can no longer dispatch; saved "
                "live arms and stored results remain reportable with `report`")
        api_key = Secrets(secrets_path).get("qoder_cloud.api_key")
        if not api_key:
            raise BenchmarkError("qoder_cloud.api_key missing from secrets")
        return QcaClient(QcaTransport(config, api_key), BudgetLedger(config),
                         retries=int(config.get("probability.forecaster.retries", 2)))
    return make


def _warn_market_hours() -> None:
    local = to_et(now_utc())
    if local.weekday() < 5 and dtime(9, 30) <= local.time() <= dtime(16, 0):
        print("warning: US market hours; this is a manual offline tool — prefer "
              "running after the close.", file=sys.stderr)


def _acquire_lock(results_path: str) -> Path | None:
    # shortcut: a crashed run leaves the lock file behind; delete it by hand
    # once no run is active. Upgrade to an OS advisory lock if that becomes noisy.
    lock = Path(str(results_path) + ".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        return None
    return lock


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Offline dream-note benchmark")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    common.add_argument("--secrets", default=str(DEFAULT_SECRETS_PATH))
    common.add_argument("--store", default=None)
    common.add_argument("--results", default="data/benchmark_results.sqlite3")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", parents=[common],
                         help="replay one session's forecasts offline")
    run.add_argument("--session", default=None, help="US session date (default today ET)")
    run.add_argument("--cutoff", default=None,
                     help="ISO timestamp; only forecasts recorded before it")
    run.add_argument("--max-cases", type=int, default=None,
                     help="deterministic cap chosen before any outcome is read")
    run.add_argument("--full-replay", action="store_true",
                     help="regenerate both arms offline under one config (tagged separately)")
    run.add_argument("--out", default="data/benchmarks")
    run.add_argument("--json", action="store_true")

    report = sub.add_parser("report", parents=[common],
                            help="regenerate summaries, charts and exports")
    report.add_argument("--session", default=None)
    report.add_argument("--out", default="data/benchmarks")
    report.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "run" and args.max_cases is not None and args.max_cases < 0:
        print("error: --max-cases must be >= 0")
        return 2
    config = ConfigManager(args.config).current()
    path = _store_path(config, args.store)
    if args.command == "run" and not path.exists():
        print(f"store not found: {path}")
        return 2
    if args.command == "report" and not Path(args.results).exists():
        print("no benchmark results stored")
        return 2
    results = ResultStore(args.results)
    store = EvidenceStore(path) if args.command == "run" else None
    calendar = MarketCalendar()
    lock: Path | None = None
    session = args.session or calendar.trading_session_date(now_utc()).isoformat()
    try:
        if args.command == "run":
            lock = _acquire_lock(args.results)
            if lock is None:
                print(f"error: {args.results}.lock exists; "
                      f"another benchmark run is active")
                return 2
            _warn_market_hours()
            cutoff = parse_utc(args.cutoff) if args.cutoff else None
            try:
                result = run_session(
                    store, config, results, session_date=session, cutoff=cutoff,
                    max_cases=args.max_cases, full_replay=args.full_replay,
                    client_factory=_client_factory(config, args.secrets),
                    calendar=calendar)
            except (BenchmarkError, ValueError) as exc:
                print(f"error: {exc}")
                return 2
            variant = result["variant"]
        else:
            variants = results.variants()
            if not variants:
                print("no benchmark results stored")
                return 2
            # Default to the variant holding the latest session, not the one a
            # label backfill touched last.
            variant = max(variants, key=lambda v: (
                (results.sessions(v) or [""])[-1], v))
            if args.session is None:
                sessions = results.sessions(variant)
                if not sessions:
                    print("no benchmark results stored")
                    return 2
                session = sessions[-1]
            elif results.run(variant, session) is None:
                print(f"no benchmark results for session {session}")
                return 2
        exports = write_exports(results, args.out, session_date=session,
                                variant=variant)
        if args.json:
            print(json.dumps(exports, indent=2, sort_keys=True, default=str))
        else:
            print(Path(exports["report_path"]).read_text(encoding="utf-8"))
            print(f"summary: {exports['summary_path']}")
            print(f"cases:   {exports['cases_path']}")
            print(f"charts:  {exports['decision_chart']} · {exports['forecast_chart']}")
        return 0
    finally:
        if lock is not None:
            lock.unlink(missing_ok=True)
        if store is not None:
            store.close()
        results.close()


if __name__ == "__main__":
    raise SystemExit(main())
