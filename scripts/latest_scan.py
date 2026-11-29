"""Read-only latest directional scan (handoff command).

Prints the newest persisted `directional_scan`: status, eligible/scored/
executable counts, the best long and short with their probabilities, support,
gross/cost/net bp, the first blocking reason, the selected intent and the latest
decision/trade state. It never opens a broker session, never runs a tick and
never writes to the store: SQLite is opened with `mode=ro`.

Distinguishable states: NO_SCAN, INSUFFICIENT_HISTORY, NO_EDGE,
SHORT_UNAVAILABLE, RISK_BLOCK, ALLOCATION_NO_TRADE, ALLOCATION_REJECTED,
EXECUTION_REJECTED (plus ENTRY_SUBMITTED).

Usage (PowerShell, from the repo root):
    .venv\\Scripts\\python.exe scripts\\latest_scan.py
    .venv\\Scripts\\python.exe scripts\\latest_scan.py --json
    .venv\\Scripts\\python.exe scripts\\latest_scan.py --scan-id dirscan-...
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

STATUS_MEANING = {
    "ENTRY_SUBMITTED": "a qualifying order was submitted for this scan",
    "NO_SCAN": "no scan could run (no completed bar, exchange closed or the "
               "horizon/exit buffer does not fit before close or cutoff)",
    "INSUFFICIENT_HISTORY": "no candidate had enough pooled prior-session history",
    "NO_EDGE": "no permitted side's net EV cleared the entry buffer",
    "SHORT_UNAVAILABLE": "the best theoretical side was a short and short "
                         "execution is not verified; longs did not clear",
    "RISK_BLOCK": "an account or risk gate blocked every candidate",
    "ALLOCATION_NO_TRADE": "the portfolio allocator reviewed the only "
                           "gate-passing candidate and chose no trade",
    "ALLOCATION_REJECTED": "the portfolio allocator timed out, errored or "
                           "returned invalid output; the candidate was not "
                           "submitted",
    "EXECUTION_REJECTED": "a candidate passed the scan but the validator or "
                          "paper broker rejected the submission",
}


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _latest_scan(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload FROM records WHERE type='directional_scan' "
        "AND id NOT IN (SELECT supersedes FROM records "
        "               WHERE supersedes IS NOT NULL) "
        "ORDER BY recorded_at DESC, seq DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else None


def _current_states(conn: sqlite3.Connection, scan: dict[str, Any]) -> dict[str, Any]:
    """Latest decision and trade rows after the scan was written."""
    intent = scan.get("selected_intent") or {}
    out: dict[str, Any] = {"decision": None, "trade": None, "attempts": []}
    ticker = intent.get("ticker")
    if ticker:
        row = conn.execute(
            "SELECT payload FROM records WHERE type='entry_decision' AND subject=? "
            "AND id NOT IN (SELECT supersedes FROM records "
            "               WHERE supersedes IS NOT NULL) "
            "ORDER BY recorded_at DESC, seq DESC LIMIT 1", (ticker,)).fetchone()
        if row:
            payload = json.loads(row[0])
            out["decision"] = {key: payload.get(key) for key in (
                "decision_id", "status", "broker_outcome", "quantity",
                "authorized_quantity", "trade_id", "client_order_id",
                "validation_reasons", "detail", "allocation_id",
                "allocation_reasons", "allocation", "horizon_bars",
                "deadline")}
    trade_id = intent.get("trade_id")
    if trade_id:
        row = conn.execute(
            "SELECT payload FROM records WHERE type='trade' AND subject=? "
            "AND id NOT IN (SELECT supersedes FROM records "
            "               WHERE supersedes IS NOT NULL) "
            "ORDER BY recorded_at DESC, seq DESC LIMIT 1", (trade_id,)).fetchone()
        if row:
            payload = json.loads(row[0])
            out["trade"] = {key: payload.get(key) for key in (
                "trade_id", "state", "filled_quantity", "entry_price",
                "exit_price", "exit_reason", "realized_pnl", "fees")}
    for attempt in scan.get("attempts") or []:
        out["attempts"].append({key: attempt.get(key) for key in (
            "ticker", "side", "decision_id", "allocation_id", "horizon_bars",
            "outcome", "submitted", "filled", "unknown", "quantity", "detail")})
    return out


def _prob(value: Any) -> str:
    return "-" if value is None else f"{float(value) * 100:.1f}%"


def _bp(value: Any) -> str:
    return "-" if value is None else f"{float(value):+.1f}bp"


def _side_line(label: str, best: dict[str, Any] | None) -> str:
    if not best:
        return f"  {label}: none scored"
    probabilities = best.get("probabilities") or {}
    return (f"  {label}: {best.get('ticker')} "
            f"P(up)={_prob(probabilities.get('p_up'))} "
            f"P(down)={_prob(probabilities.get('p_down'))} "
            f"P(flat)={_prob(probabilities.get('p_flat'))} "
            f"P(net profit)={_prob(best.get('p_net_profit'))} "
            f"gross={_bp(best.get('gross_bp'))} cost={_bp(best.get('cost_bp'))} "
            f"net={_bp(best.get('ev_net_bp'))} "
            f"supported={bool(best.get('supported'))} "
            f"windows={best.get('windows')} sessions={best.get('sessions')} "
            f"fallback={best.get('fallback')} "
            f"permitted={best.get('permitted', True)}"
            + ("" if best.get("supported") else
               f" reason={best.get('reason') or best.get('permission_reason') or '-'}"))


def _row_line(row: dict[str, Any]) -> str:
    probabilities = row.get("probabilities") or {}
    long_side = row.get("long") or {}
    short_side = row.get("short") or {}

    def pct(key: str) -> str:
        value = probabilities.get(key)
        return "-" if value is None else f"{float(value) * 100:.1f}"

    return (f"  {str(row.get('ticker')):<6} {str(row.get('basket') or '-'):<9} "
            f"rank={str(row.get('rank')):<4} "
            f"estimate={str(row.get('estimate_status')):<11} "
            f"up={pct('p_up'):>5} down={pct('p_down'):>5} flat={pct('p_flat'):>5} "
            f"long={_bp(long_side.get('ev_net_bp')):>9} "
            f"({'y' if long_side.get('supported') else 'n'}) "
            f"short={_bp(short_side.get('ev_net_bp')):>9} "
            f"({'y' if short_side.get('supported') else 'n'})"
            + (f"  blocking={row.get('first_blocking')}"
               if row.get("first_blocking") else "")
            + (f"  note={row.get('reason')}" if row.get("reason") else ""))


def render(scan: dict[str, Any], current: dict[str, Any]) -> str:
    status = str(scan.get("status") or "UNKNOWN")
    counts = scan.get("counts") or {}
    gates = scan.get("gates") or {}
    failed = {name: value for name, value in gates.items() if value != "passed"}
    lines = [
        f"Latest directional scan: {status}",
        f"  meaning: {STATUS_MEANING.get(status, 'unrecognized status')}",
        f"  scan_id={scan.get('scan_id')}  session={scan.get('session_date')}",
        f"  bar_end={scan.get('bar_end')}  as_of={scan.get('as_of')}  "
        f"deadline={scan.get('deadline')}  side={scan.get('side') or '-'}",
        f"  strategy={scan.get('strategy_version')} model={scan.get('model_version')}"
        f"  config={str(scan.get('config_hash') or '')[:12]}",
        "  contest_cutoff_et="
        + (str(scan.get("contest_cutoff_et") or "MISSING (entries fail closed)")),
    ]
    provenance = scan.get("basket_provenance") or {}
    if provenance:
        lines.append(
            "  directional universe: "
            f"enabled={','.join(provenance.get('enabled') or []) or 'none'} "
            f"configured={','.join(provenance.get('configured') or []) or 'none'} "
            f"ignored={','.join(provenance.get('ignored') or []) or 'none'} "
            f"types={','.join(provenance.get('instrument_types') or []) or 'none'} "
            f"baskets_hash={str(provenance.get('baskets_hash') or '')[:12]}")
    lines += [
        f"  counts: universe={counts.get('universe', 0)} "
        f"eligible={counts.get('eligible', 0)} scored={counts.get('scored', 0)} "
        f"insufficient={counts.get('insufficient_history', 0)} "
        f"executable={counts.get('executable', 0)} "
        f"long={counts.get('long_executable', 0)} "
        f"short={counts.get('short_executable', 0)} "
        f"short_blocked={counts.get('short_blocked', 0)} "
        f"attempted={counts.get('entries_attempted', 0)} "
        f"submitted={counts.get('submitted', 0)} filled={counts.get('filled', 0)}",
        f"  first blocking reason: {scan.get('first_blocking_reason') or 'none'}",
        "  failed gates: "
        + (", ".join(f"{name}>{value}" for name, value in failed.items()) or "none"),
        _side_line("best long ", scan.get("best_long")),
        _side_line("best short", scan.get("best_short")),
    ]
    intent = scan.get("selected_intent")
    if intent:
        lines.append(
            "  selected intent: "
            f"{intent.get('ticker')} {intent.get('side')} "
            f"decision={intent.get('decision_id')} "
            f"allocation={intent.get('allocation_id')} "
            f"horizon={intent.get('horizon_bars')} "
            f"trade={intent.get('trade_id')} "
            f"order={intent.get('client_order_id')} "
            f"outcome={intent.get('outcome') or intent.get('status')} "
            f"submitted={intent.get('submitted')} filled={intent.get('filled')} "
            f"unknown={intent.get('unknown')}")
    else:
        lines.append("  selected intent: none")
    for attempt in current.get("attempts") or []:
        lines.append(
            f"  attempt: {attempt.get('ticker')} {attempt.get('side')} "
            f"outcome={attempt.get('outcome')} submitted={attempt.get('submitted')} "
            f"filled={attempt.get('filled')} unknown={attempt.get('unknown')} "
            f"qty={attempt.get('quantity')} {attempt.get('detail') or ''}".rstrip())
    if current.get("decision"):
        lines.append("  latest decision: " + json.dumps(
            current["decision"], sort_keys=True, default=str))
    if current.get("trade"):
        lines.append("  latest trade: " + json.dumps(
            current["trade"], sort_keys=True, default=str))
    rows = scan.get("rows") or []
    if rows:
        lines.append("  rows (all eligible names):")
        for row in sorted(rows, key=lambda item: (
                str(item.get("basket")),
                item.get("rank") if item.get("rank") is not None else 10**9)):
            lines.append(_row_line(row))
    fit = scan.get("fit") or {}
    if fit:
        lines.append(f"  fit: training_bars={fit.get('training_bars')} "
                     f"pool={fit.get('pool')} cutoff={fit.get('cutoff')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only view of the latest directional scan")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "config.yaml"))
    parser.add_argument("--store", default=None,
                        help="evidence store path (default: store.path from config)")
    parser.add_argument("--scan-id", default=None,
                        help="show one scan id instead of the newest")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(REPO_ROOT / "src"))
    from moomoo_bot.config import ConfigManager  # noqa: E402

    config = ConfigManager(args.config).current()
    path = Path(args.store) if args.store else \
        REPO_ROOT / config.get("store.path", "data/evidence.sqlite3")
    if not path.exists():
        print(f"NO_SCAN: evidence store not found at {path}")
        return 1
    conn = _connect(path)
    try:
        if args.scan_id:
            row = conn.execute(
                "SELECT payload FROM records WHERE type='directional_scan' "
                "AND id=?", (args.scan_id,)).fetchone()
            scan = json.loads(row[0]) if row else None
        else:
            scan = _latest_scan(conn)
        if scan is None:
            print(f"NO_SCAN: no directional scan recorded in {path} yet "
                  "(the runtime writes one per 15-minute bar close)")
            return 0
        current = _current_states(conn, scan)
    finally:
        conn.close()
    if args.json:
        print(json.dumps({"scan": scan, "current": current},
                         indent=2, sort_keys=True, default=str))
    else:
        print(render(scan, current))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
