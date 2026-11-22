"""One-shot offline dream review CLI (manual, outside market hours).

    python scripts/dream.py run [--cutoff ISO] [--max-cases N] [--out DIR]
    python scripts/dream.py approve VERSION
    python scripts/dream.py disable [--reason TEXT]
    python scripts/dream.py rollback VERSION
    python scripts/dream.py status

A run reads completed forecasts and matured labels, calls the offline
``dream_reviewer`` QCA agent, validates/merges proposals, stages a memory
version, and writes a report. It never starts the runtime, never takes the
instance lock, never edits config.yaml, and never writes trading records.
Approving a staged version still does not inject notes unless
``probability.dreaming.live.enabled`` is separately set to true.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import time as dtime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.clock import now_utc, parse_utc, to_et  # noqa: E402
from moomoo_bot.config import (DEFAULT_CONFIG_PATH, DEFAULT_SECRETS_PATH,  # noqa: E402
                               ConfigManager, Secrets, flag_value)
from moomoo_bot.dreaming import DreamService  # noqa: E402
from moomoo_bot.dreaming.memory import DreamMemoryError  # noqa: E402
from moomoo_bot.interpret import BudgetLedger, QcaClient  # noqa: E402
from moomoo_bot.qca_transport import QcaTransport  # noqa: E402
from moomoo_bot.store.store import EvidenceStore  # noqa: E402


def _store_path(config_path: str, override: str | None) -> Path:
    if override:
        return Path(override)
    cfg = ConfigManager(config_path).current()
    return REPO_ROOT / cfg.get("store.path", "data/evidence.sqlite3")


def _client(config, secrets_path: str) -> QcaClient:
    if not flag_value(config.get("agents.dream_reviewer.enabled", False)):
        raise SystemExit(
            "dream review is disabled: register the dream_reviewer agent, set "
            "agents.dream_reviewer.agent_id, and set "
            "agents.dream_reviewer.enabled: true before running (read-only "
            "commands still work)")
    api_key = Secrets(secrets_path).get("qoder_cloud.api_key")
    if not api_key:
        raise SystemExit("qoder_cloud.api_key missing from secrets; cannot call the "
                         "dream reviewer (read-only commands still work)")
    return QcaClient(QcaTransport(config, api_key), BudgetLedger(config))


def _warn_market_hours() -> None:
    local = to_et(now_utc())
    if local.weekday() < 5 and dtime(9, 30) <= local.time() <= dtime(16, 0):
        print("warning: US market hours; this is a manual offline tool — prefer "
              "running after the close.", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Offline dream review (report-only)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--secrets", default=str(DEFAULT_SECRETS_PATH))
    parser.add_argument("--store", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="review completed forecasts and stage notes")
    run.add_argument("--cutoff", default=None,
                     help="ISO timestamp; only forecasts and labels recorded before it")
    run.add_argument("--max-cases", type=int, default=None)
    run.add_argument("--per-ticker-cap", type=int, default=None)
    run.add_argument("--batch-size", type=int, default=None)
    run.add_argument("--out", default=None, help="report directory override")
    run.add_argument("--json", action="store_true", help="print raw run result")

    approve = sub.add_parser("approve", help="activate a staged memory version")
    approve.add_argument("version", type=int)
    disable = sub.add_parser("disable", help="stop injecting notes (append-only)")
    disable.add_argument("--reason", default="operator disabled")
    rollback = sub.add_parser("rollback", help="restore an older memory version")
    rollback.add_argument("version", type=int)
    sub.add_parser("status", help="show memory versions and live flag")

    args = parser.parse_args(argv)
    cfg = ConfigManager(args.config).current()
    path = _store_path(args.config, args.store)
    if not path.exists():
        print(f"store not found: {path}")
        return 2
    store = EvidenceStore(path)
    service = DreamService(store, cfg, None, report_dir=getattr(args, "out", None))
    try:
        if args.command == "run":
            try:
                cutoff = parse_utc(args.cutoff) if args.cutoff else None
            except ValueError as exc:
                print(f"error: invalid --cutoff: {exc}")
                return 2
            _warn_market_hours()
            service = DreamService(store, cfg, _client(cfg, args.secrets),
                                   report_dir=args.out)
            result = service.run(cutoff=cutoff, max_cases=args.max_cases,
                                 per_ticker_cap=args.per_ticker_cap,
                                 batch_size=args.batch_size)
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else:
                print(result["report"])
                print()
                print(f"status: {result['status']} · run record {result['record_id']}"
                      f" · report: {result['report_path'] or 'not written'}")
                if result.get("staged_version"):
                    print(f"staged memory v{result['staged_version']} — inert until "
                          f"`python scripts/dream.py approve {result['staged_version']}`")
            return 0 if result["status"] != "failed" else 1
        if args.command == "approve":
            record = service.approve(args.version)
            print(json.dumps(record, indent=2, sort_keys=True, default=str))
            print("approved. Live injection still requires "
                  "probability.dreaming.live.enabled=true and a runtime restart.")
            return 0
        if args.command == "disable":
            record = service.disable(args.reason)
            print(json.dumps(record, indent=2, sort_keys=True, default=str))
            print("disabled. A running process keeps its preloaded memory snapshot "
                  "until it is restarted.")
            return 0
        if args.command == "rollback":
            record = service.rollback(args.version)
            print(json.dumps(record, indent=2, sort_keys=True, default=str))
            return 0
        print(json.dumps(service.status(), indent=2, sort_keys=True, default=str))
        return 0
    except DreamMemoryError as exc:
        print(f"error: {exc}")
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
