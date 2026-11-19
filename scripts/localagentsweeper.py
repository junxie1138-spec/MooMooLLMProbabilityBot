"""Read-only v2 evidence audit and pinned-paper broker probe for llmagentsweeper.

Probe mode calls the moomoo MCP proxy through the bot's pinned transport, but only
a whitelist of read-only tools. Trade tools (input/cancel/modify) are refused
outright, and every account-scoped call is forced onto broker.paper_acc_id —
this script cannot trade or touch another account.

Usage:
    uv run python scripts/localagentsweeper.py --list
    uv run python scripts/localagentsweeper.py sim_trade_position_list
    uv run python scripts/localagentsweeper.py sim_trade_history_order_list '{"start":"2026-11-18","end":"2026-11-18"}'
    uv run python scripts/localagentsweeper.py quote_stock_quote '{"code_list":["US.NVDA"]}'
    uv run python scripts/localagentsweeper.py --audit --since 2026-11-18T00:00:00Z --until 2026-11-19T00:00:00Z

Account-scoped calls get integer `market` (the broker rejects a missing/non-integer
one with ret_code -3/-5). History order queries translate `start`/`end` dates to
the microsecond epoch window the broker expects. Audit mode reads the evidence
store read-only; it makes no broker or agent calls.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.broker import BrokerError, MCPAuthRequired, build_transport  # noqa: E402
from moomoo_bot.config import ConfigManager, Secrets, research_cycle_enabled  # noqa: E402
from moomoo_bot.clock import parse_utc, to_utc_iso  # noqa: E402
from moomoo_bot.probability.hashes import fit_scope_hash  # noqa: E402
from moomoo_bot.probability.parser import validate_forecast  # noqa: E402
from moomoo_bot.store.schemas import (  # noqa: E402
    BaseRateSnapshot, CalibrationFit, Forecast, ForecastLabel, OrderIntent,
    Trade, TradeTransition,
)

READ_ONLY_TOOLS = frozenset({
    "sim_trade_account_list",
    "sim_trade_cash_info",
    "sim_trade_position_list",
    "sim_trade_history_order_list",
    "quote_stock_quote",
    "quote_market_snapshot",
    "quote_cur_kline",
    "quote_history_kline",
    "quote_order_book",
    "quote_market_state",
})


SCHEMAS = {
    "forecast": Forecast, "forecast_label": ForecastLabel,
    "base_rate_snapshot": BaseRateSnapshot, "calibration_fit": CalibrationFit,
    "trade": Trade, "trade_transition": TradeTransition, "order_intent": OrderIntent,
}
LIVE_TRADES = {"opening", "open", "closing", "error", "unknown"}
POLICY_GATES = {
    "parser", "forecast_valid", "ticker_match", "candidate_eligible",
    "no_open_bracket", "legacy_position_cutover", "fresh_quote_and_state",
    "no_unknown_orders", "operator_clear", "competition_caps", "session_window",
    "base_rates_valid", "geometry_match", "cost_floor", "drift_not_paused",
    "min_edge", "model_contribution", "direction_margin", "direction_consistency",
}
SCOPE_FIELDS = ("question", "forecaster_version", "horizon_bars", "geometry_hash", "screen_hash")


def audit_store(path: Path, *, since: datetime, until: datetime, config) -> dict:
    start, end = to_utc_iso(since), to_utc_iso(until)
    if since > until:
        raise ValueError("since must not be after until")
    # EvidenceStore's constructor writes schema/PRAGMAs; never use it in a sweeper.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        kinds = (*SCHEMAS, "order", "order_transition", "decision", "decision_transition", "extraction")
        rows = db.execute(
            f"SELECT * FROM records WHERE type IN ({','.join('?' for _ in kinds)}) "
            "AND recorded_at <= ? ORDER BY recorded_at, seq", (*kinds, end))
        records = [dict(row) for row in rows]
        for rec in records:
            rec["payload"] = json.loads(rec["payload"])
        return _audit_snapshot(db, records, start, end, config)


def _audit_snapshot(db, records: list[dict], start: str, end: str, config) -> dict:
    findings: list[dict] = []
    by_id = {r["id"]: r for r in records}
    superseded = {r["supersedes"] for r in records if r["supersedes"]}
    current = [r for r in records if r["id"] not in superseded]
    by_type = defaultdict(list)
    for rec in current:
        by_type[rec["type"]].append(rec)
    events = [r for r in records if start <= r["recorded_at"] <= end]
    transitions = defaultdict(list)
    for kind in ("order_transition", "trade_transition", "decision_transition"):
        for rec in by_type[kind]:
            transitions[rec["subject"]].append(rec)

    def finding(code, message, rec=None, severity="RED"):
        findings.append({"severity": severity, "code": code, "message": message,
                         "record_id": rec["id"] if rec else None,
                         "recorded_at": rec["recorded_at"] if rec else None})

    def linked(rid, kind):
        rec = by_id.get(rid)
        return rec if rec and rec["type"] == kind else None

    def label_maturity(payload):
        row = db.execute(
            "SELECT json_extract(payload, '$.end') AS bar_end FROM records "
            "WHERE type = 'bar' AND subject = ? AND recorded_at <= ? "
            "AND json_extract(payload, '$.completed') = 1 "
            "AND json_extract(payload, '$.end') <= ? "
            "ORDER BY bar_end DESC, recorded_at DESC, seq DESC LIMIT 1",
            (payload["ticker"], end, payload["as_of"])).fetchone()
        # Labels start at the last completed bar, not the end of the agent call.
        return (parse_utc(row["bar_end"]) + timedelta(minutes=payload["horizon_minutes"])
                if row else None)

    def state(rec):
        history = transitions[rec["id"] if rec["type"] == "order"
                              else rec["payload"]["trade_id"]]
        return (history[-1]["payload"]["to_state"] if history else
                rec["payload"].get("state", rec["payload"].get("initial_state")))

    def touched(rec):
        return rec["recorded_at"] >= start or any(
            r["recorded_at"] >= start for r in transitions[
                rec["id"] if rec["type"] == "order" else rec["subject"]])

    invalid = set()
    for rec in current:
        schema = SCHEMAS.get(rec["type"])
        if schema is None:
            continue
        try:
            schema(**{k: v for k, v in rec["payload"].items()
                      if k in schema.__dataclass_fields__}).validate()
        except (TypeError, ValueError) as exc:
            invalid.add(rec["id"])
            if touched(rec) or rec["type"] in ("forecast", "trade"):
                finding("invalid_record", str(exc), rec)

    if config.get("strategy.engine") != "probability":
        finding("v2_not_active", "Supplied config selects leaderboard; v2 cutover is not verified.",
                severity="AMBER")
    elif research_cycle_enabled(config):
        finding("research_enabled", "Supplied probability config still enables the research/critic cycle.",
                severity="AMBER")
    if not events:
        finding("no_window_evidence", "No relevant records in the requested window.", severity="AMBER")
    elif not any(r["type"] in ("forecast", "trade", "trade_transition", "forecast_label") for r in events):
        finding("v2_not_exercised", "No v2 forecast/bracket/label activity in this window.", severity="AMBER")

    forecasts = by_type["forecast"]
    labels = defaultdict(list)
    for rec in by_type["forecast_label"]:
        labels[rec["payload"].get("forecast_id")].append(rec)
        if rec["recorded_at"] < start or rec["id"] in invalid:
            continue
        p = rec["payload"]
        parent = linked(p["forecast_id"], "forecast")
        if parent is None:
            finding("label_forecast_missing", "Label has no forecast.", rec)
        elif any(p[k] != parent["payload"].get(k) for k in ("session_date", "adjustment_epoch")):
            finding("label_scope_mismatch", "Label crosses the forecast session or adjustment epoch.", rec)
        elif not p["unlabelable"] and parent["id"] not in invalid:
            maturity = label_maturity(parent["payload"])
            if maturity is None:
                finding("label_bar_unavailable", "No prior completed bar to verify label maturity.", rec, "AMBER")
            elif parse_utc(rec["recorded_at"]) < maturity:
                finding("early_label", "Label was recorded before the horizon ended.", rec)

    gate_counts = Counter()
    pending_labels = 0
    for rec in forecasts:
        if rec["id"] in invalid:
            continue
        p = rec["payload"]
        maturity = label_maturity(p) or (parse_utc(p["as_of"]) + timedelta(minutes=p["horizon_minutes"]))
        own_labels = labels[rec["id"]]
        if not own_labels:
            pending_labels += 1
            grace = timedelta(minutes=float(config.get("probability.bar_minutes", 15)))
            if parse_utc(end) > maturity + grace:
                finding("label_overdue", "Mature forecast has no label or unlabelable reason.",
                        rec, "AMBER")
        elif len(own_labels) > 1 and any(r["recorded_at"] >= start for r in own_labels):
            finding("duplicate_label", "Forecast has multiple non-superseded labels.", rec)
        if rec["recorded_at"] < start:
            continue
        gates = p["gate_trace"]
        gate_counts.update(g["gate"] for g in gates if not g.get("passed"))
        base = linked(p["base_rate_snapshot_id"], "base_rate_snapshot")
        if base is None:
            finding("base_rate_missing", "Forecast has no base-rate snapshot.", rec)
        elif any(p[k] != base["payload"].get(k) for k in (
                "ticker", "geometry_hash", "horizon_bars", "adjustment_epoch", "sl_bp", "tp_bp")):
            finding("base_rate_scope_mismatch", "Forecast/base-rate geometry or epoch differs.", rec)
        parsed, issues = validate_forecast(p["raw_answers"], evidence_ids=set(p["evidence_ids"]))
        if not p["validation_issues"]:
            if (issues or any(p["parsed_answers"].get(k) != v for k, v in parsed.items())
                    or p["parsed_answers"].get("cited_evidence_ids") != p["raw_answers"].get("cited_evidence_ids")):
                finding("parser_mismatch", "Stored valid forecast does not match the strict parser.", rec)
        for eid in p["evidence_ids"]:
            evidence = db.execute("SELECT type, recorded_at, payload FROM records WHERE id = ?",
                                  (eid,)).fetchone()
            if evidence is None or evidence["recorded_at"] > p["as_of"]:
                finding("evidence_missing_or_future", f"Unavailable evidence {eid} at forecast time.", rec)
            elif evidence["type"] == "interpretation":
                ep = json.loads(evidence["payload"])
                if ep.get("ticker") != p["ticker"]:
                    finding("foreign_evidence", f"Interpretation {eid} belongs to another ticker.", rec)
                source = db.execute(
                    "SELECT id FROM records WHERE id = ? AND type = 'feed_item' AND recorded_at <= ?",
                    (ep.get("source_item_id"), p["as_of"])).fetchone()
                if source is None:
                    finding("source_missing", f"Interpretation {eid} lacks its source feed item.", rec)
        scope = p["calibration_scope"]
        if scope:
            expected = {k: p[k] for k in SCOPE_FIELDS if k != "question"}
            if scope.get("question") != "long_bracket" or any(scope.get(k) != v for k, v in expected.items()):
                finding("calibration_scope_mismatch", "Forecast uses a different calibration scope.", rec)
            fits = [f for f in by_type["calibration_fit"] if f["recorded_at"] <= p["as_of"]
                    and all(f["payload"].get(k) == scope.get(k) for k in SCOPE_FIELDS)]
            if not fits:
                finding("calibration_fit_missing", "Forecast references a scope with no prior fit.", rec)
            elif p["calibration_weights"].get("w_model") != fits[-1]["payload"].get("w_model"):
                finding("calibration_weight_mismatch", "Forecast weight differs from its scoped fit.", rec)
        if p["action"] == "buy":
            if (p["validation_issues"] or issues or not POLICY_GATES <= {g.get("gate") for g in gates}
                    or any(g.get("passed") is not True for g in gates)):
                finding("buy_gate_bypass", "Buy forecast has missing/failed parser or policy gates.", rec)
            if base and base["payload"].get("entry_blocked"):
                finding("blocked_base_rate_buy", "Buy used entry-blocked base rates.", rec)
            sizing = p["sizing"]
            quantity = sizing.get("quantity", 0)
            if (sizing.get("blocked") or quantity <= 0 or quantity != math.floor(quantity)
                    or not math.isclose(float(sizing.get("actual_risk_usd", -1)),
                                        float(sizing.get("actual_notional", 0)) * p["sl_bp"] / 10000,
                                        rel_tol=1e-6, abs_tol=1e-6)):
                finding("sizing_mismatch", "Buy lacks whole-share, stop-risk sizing.", rec)
            if any(p[k] is None for k in ("ev_raw_r", "ev_base_r", "ev_calibrated_r")):
                finding("ev_missing", "Buy lacks raw/base/calibrated EV.", rec)

    for rec in by_type["calibration_fit"]:
        if rec["recorded_at"] >= start and rec["id"] not in invalid:
            p = rec["payload"]
            if p["scope_hash"] != fit_scope_hash(**{k: p[k] for k in SCOPE_FIELDS}):
                finding("fit_hash_mismatch", "Calibration scope hash does not match its fields.", rec)

    orders = by_type["order"]
    trades = {r["payload"].get("trade_id"): r for r in by_type["trade"]}
    client_ids = defaultdict(list)
    for rec in orders:
        client_ids[rec["payload"].get("client_order_id")].append(rec)
    order_states = Counter()
    for rec in orders:
        p = rec["payload"]
        order_state = state(rec)
        if not touched(rec) and order_state not in ("created", "submitted", "accepted", "partially_filled", "unknown"):
            continue
        order_states[order_state] += 1
        if len(client_ids[p.get("client_order_id")]) > 1:
            finding("duplicate_client_id", "Multiple order aggregates share a client order ID.", rec)
        if order_state == "unknown":
            finding("unknown_order", "Broker outcome unresolved; do not retry blindly.", rec)
        decision = linked(p.get("decision_id"), "decision")
        if decision is None:
            finding("decision_missing", "Order has no decision.", rec)
            continue
        values = (decision["payload"].get("config_snapshot") or {}).get("values", {})
        mode = values.get("strategy", {}).get("engine")
        if mode == "probability" and p.get("side") == "buy" and not p.get("trade_id"):
            finding("legacy_buy", "Probability-mode buy bypasses the bracket entry path.", rec)
        if not p.get("trade_id"):
            continue  # legacy risk/operator exits deliberately remain valid
        if not any(t["payload"].get("to_state") == "approved" and t["seq"] < rec["seq"]
                   and t["recorded_at"] <= rec["recorded_at"] for t in transitions[decision["id"]]):
            finding("leg_not_approved", "Bracket order has no prior approved decision transition.", rec)
        trade = trades.get(p["trade_id"])
        if trade is None:
            finding("trade_missing", "Bracket leg has no trade aggregate.", rec)
        intent = linked(p.get("intent_id"), "order_intent")
        if intent is None:
            finding("intent_missing", "Bracket order has no write-ahead intent.", rec)
        elif intent["seq"] >= rec["seq"] or intent["recorded_at"] > rec["recorded_at"]:
            finding("intent_not_write_ahead", "Intent was not persisted before its order.", rec)
        elif intent["id"] in invalid or any(p.get(k) != intent["payload"].get(k) for k in (
                "client_order_id", "decision_id", "trade_id", "leg", "ticker", "side", "quantity")):
            finding("intent_mismatch", "Order disagrees with its leg-aware intent.", rec)
        trigger = decision["payload"].get("trigger", {})
        if trigger.get("trade_id") != p["trade_id"] or trigger.get("leg") != p.get("leg"):
            finding("leg_decision_mismatch", "Deterministic decision does not identify this trade/leg.", rec)
        if p.get("side") != ("buy" if p.get("leg") == "entry" else "sell"):
            finding("leg_side_mismatch", "Bracket leg has the wrong side.", rec)

    trade_states = Counter()
    for rec in trades.values():
        if rec["id"] in invalid:
            continue
        p = rec["payload"]
        trade_state = state(rec)
        if not touched(rec) and trade_state not in LIVE_TRADES:
            continue
        trade_states[trade_state] += 1
        forecast = linked(p["forecast_id"], "forecast")
        if forecast is None or forecast["payload"].get("action") != "buy":
            finding("trade_forecast_missing", "Trade does not link to a policy-approved buy forecast.", rec)
        elif any(p[k] != forecast["payload"].get(k) for k in ("ticker", "sl_bp", "tp_bp", "horizon_bars")):
            finding("trade_geometry_mismatch", "Trade differs from the approved forecast geometry.", rec)
        if trade_state in ("unknown", "error"):
            finding("unresolved_trade", "Managed bracket has no confirmed exit posture.", rec)
        if p["protection_mode"] != "managed":
            finding("native_protection", "Native protection is outside the approved v2 scope.", rec)
        if trade_state in LIVE_TRADES and p["filled_quantity"] > 0:
            price = p["entry_price"] or 0
            if (price <= 0 or p["sl_bp"] is None or p["tp_bp"] is None or any(
                    not math.isclose(float(p.get(k) or 0), expected, rel_tol=1e-6, abs_tol=1e-6)
                    for k, expected in {
                        "actual_stop": price * (1 - (p["sl_bp"] or 0) / 10000),
                        "actual_target": price * (1 + (p["tp_bp"] or 0) / 10000),
                        "actual_risk_usd": p["filled_quantity"] * price * (p["sl_bp"] or 0) / 10000,
                    }.items())):
                finding("unprotected_fill", "Filled trade lacks fill-derived levels or actual stop risk.", rec)
            if p["deadline"] is None or parse_utc(p["deadline"]) < parse_utc(end):
                finding("overdue_trade", "Exposure remains past its deadline or has no deadline.", rec)
        for leg, coid in p["leg_client_ids"].items():
            matches = client_ids[coid]
            if not matches or any(r["payload"].get("trade_id") != p["trade_id"]
                                  or r["payload"].get("leg") != leg for r in matches):
                finding("leg_order_missing", f"Trade's {leg} client ID has no matching order.", rec)

    return {
        "scope": "local evidence only; not a live-health certification",
        "window": {"since": start, "until": end, "clock": "recorded_at, inclusive"},
        "config": {key: config.get(key) for key in (
            "strategy.engine", "probability.enabled", "orchestrator.research_cycle.enabled",
            "probability.cutover.legacy_position", "probability.execution.protection_mode",
            "probability.calibration.objective", "probability.candidates.source")},
        "counts": dict(Counter(r["type"] for r in events)),
        "forecast_lineages": sum(r["recorded_at"] >= start for r in forecasts),
        "pending_labels": pending_labels,
        "failed_gates": dict(gate_counts), "order_states": dict(order_states),
        "trade_states": dict(trade_states),
        "runtime_events": [{"id": r["id"], "recorded_at": r["recorded_at"], "payload": r["payload"]}
                           for r in events if r["type"] == "extraction"
                           and r["producer"] == "probability_runner"],
        "findings": findings,
        "verdict": ("RED" if any(f["severity"] == "RED" for f in findings)
                    else "AMBER" if findings else "GREEN"),
        "coverage_gaps": [
            "Disk config is not proof of the running/historical engine; inspect decision snapshots and logs.",
            "Broker positions/account/caps, process liveness, watcher cadence and agent dispatches need live/log evidence.",
            "Closed trades need broker-flat reconciliation; local records alone cannot prove flatness.",
            "Calibration statistics, session bars and capability gates need the LLM review; this audit checks stored links/invariants.",
        ],
    }


def _micros(value, *, end_of_day: bool = False) -> int:
    """ISO date/datetime or epoch number → microseconds (broker time unit)."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    seconds = int(ts.timestamp())
    if end_of_day and len(text) == 10:  # date-only end includes that whole day
        return (seconds + 86_400) * 1_000_000 - 1
    return seconds * 1_000_000


def tool_args(tool: str, args: dict, *, acc_id: str, market_id: int) -> dict:
    """Force account scope and give the broker the parameter shapes it requires."""
    args = dict(args)
    if tool.startswith("sim_trade_") and tool != "sim_trade_account_list":
        args["acc_id"] = acc_id
        args["market"] = int(market_id)
        if tool == "sim_trade_history_order_list":
            for src, dst in (("start", "time_begin"), ("end", "time_end")):
                if src in args:
                    args[dst] = _micros(args.pop(src), end_of_day=(src == "end"))
            args.setdefault("page_size", 100)
    return args


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="read-only v2 evidence audit / pinned-paper broker probe")
    parser.add_argument("tool", nargs="?", help="whitelisted MCP tool name")
    parser.add_argument("args", nargs="?", default="{}", help="tool arguments as JSON")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="print the broker whitelist and exit")
    mode.add_argument("--audit", action="store_true", help="audit v2 evidence locally; no broker/agent calls")
    parser.add_argument("--since", type=parse_utc, help="window start, ISO-8601 with timezone")
    parser.add_argument("--until", type=parse_utc, help="window end, ISO-8601 with timezone")
    parser.add_argument("--store", type=Path, help="existing SQLite store (defaults to config store.path)")
    parser.add_argument("--config", default=None)
    parser.add_argument("--secrets", default=None)
    opts = parser.parse_args(argv)

    if opts.audit:
        if opts.tool or opts.secrets or opts.since is None or opts.until is None:
            parser.error("--audit requires --since and --until, and accepts no broker tool or secrets")
        if opts.since > opts.until:
            parser.error("--since must not be after --until")
        try:
            cfg = (ConfigManager(opts.config) if opts.config else ConfigManager()).current()
            path = opts.store or REPO_ROOT / cfg.get("store.path", "data/evidence.sqlite3")
            report = audit_store(path, since=opts.since, until=opts.until, config=cfg)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            print(f"audit unavailable: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2, default=str))
        return 1 if report["findings"] else 0
    if opts.since or opts.until or opts.store:
        parser.error("--since/--until/--store require --audit")
    if opts.list:
        print("\n".join(sorted(READ_ONLY_TOOLS)))
        return 0
    if not opts.tool:
        parser.error("tool is required (or use --list / --audit)")
    if opts.tool not in READ_ONLY_TOOLS:
        print(f"REFUSED: {opts.tool!r} is not in the read-only whitelist", file=sys.stderr)
        return 2
    try:
        args = json.loads(opts.args)
    except json.JSONDecodeError as exc:
        print(f"bad JSON arguments: {exc}", file=sys.stderr)
        return 2
    if not isinstance(args, dict):
        print("arguments must be a JSON object", file=sys.stderr)
        return 2

    cfg = ConfigManager(opts.config) if opts.config else ConfigManager()
    secrets = Secrets(opts.secrets) if opts.secrets else Secrets()
    client = build_transport(cfg.current(), secrets)
    try:
        client.connect()  # fail-closed: verifies the pinned account and market
        args = tool_args(opts.tool, args, acc_id=client.acc_id,
                         market_id=client.market_id)
        data = client._mcp.call(opts.tool, args)
    except MCPAuthRequired as exc:
        print(f"operator OAuth consent pending: {exc}", file=sys.stderr)
        return 3
    except BrokerError as exc:
        print(f"broker fault: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(json.dumps(data, indent=2, default=str))
    # A tool-level failure must be visible to the calling agent, not exit 0.
    return 0 if data.get("ret_code") in (None, 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())