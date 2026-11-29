"""S18 capability probe — runs the 14 PRD v2 §15 gates against the live paper
environment and writes docs/gate-findings-v2.md (+ JSON).

Paper only: every call is scoped to broker.paper_acc_id / broker.market_id.
Safe by design — resting far-limit probes are always cancelled, every cancel is
followed by a fresh status read (a fill can race the cancel), any dealt probe
quantity is flattened exactly once in a finally block, and the probe tickers'
position delta plus open orders are re-verified before the findings may claim a
clean account. Behavior that needs a live gap, halt, session close, or
competition ruling is recorded as `pending` with its managed-mode fallback; the
build never guesses (plan S2).

Usage:
    uv run python scripts/probe_gates_v2.py
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moomoo_bot.broker import (  # noqa: E402
    BrokerError,
    BrokerSession,
    MCPAuthRequired,
    NotConnectedError,
    OrderRequest,
    build_transport,
)
from moomoo_bot.clock import now_et, now_utc, to_utc_iso  # noqa: E402
from moomoo_bot.config import ConfigManager, Secrets  # noqa: E402
from moomoo_bot.store.schemas import derive_leg_client_order_id  # noqa: E402

DOCS = Path(__file__).resolve().parents[1] / "docs"


@dataclass
class GateResult:
    gate: int
    name: str
    status: str          # pass | fail | pending
    detail: str
    affected_sections: str
    fallback: str


NAMES = {
    1: "Stop / conditional order support",
    2: "Attached target/stop (bracket) orders",
    3: "Reduce-only or position-effect constraints for sells",
    4: "Client order IDs persisted and echoed for every leg",
    5: "Conditional/armed/triggered status representation",
    6: "Trigger basis (last / bid / ask / other)",
    7: "Stop fill at trigger vs opening price after a gap",
    8: "DAY orders at close, halt, and reconnect",
    9: "Cancel/replace atomicity (no unprotected interval)",
    10: "Fee, partial-fill, lot-size, and fractional-share rules",
    11: "Quote depth and rate for a one-second managed loop",
    12: "Historical bar paging beyond 370",
    13: "Competition counting of resting legs and replacements",
    14: "Open-leg recovery after process restart",
}

SECTIONS = {
    1: "§15.1, §12.1", 2: "§15.2, §12.1", 3: "§15.3, §12.3", 4: "§15.4, §12.3",
    5: "§15.5, §12.2", 6: "§15.6, §12.1", 7: "§15.7, §8.3", 8: "§15.8, §12.5",
    9: "§15.9, §12.3", 10: "§15.10, §6.2, §10.5", 11: "§15.11, §12.1, §19.4",
    12: "§15.12, §8.1", 13: "§15.13, §10.5, §19.3", 14: "§15.14, §12.4",
}

FALLBACKS = {
    1: "No conditional/stop support ⇒ managed mode only (already the default). Stop and "
       "target exits are managed marketable sells; native protection stays disabled.",
    2: "No attached TP/SL ⇒ submit and manage each leg separately; the managed-mode crash "
       "exposure warning must be surfaced in state and logs.",
    3: "No reduce-only ⇒ every exit sell queries the current position and caps quantity to "
       "the remaining long before submission (S7); never assume position-effect semantics.",
    4: "Client IDs not echoed per leg ⇒ intent-ledger reconciliation is mandatory: match "
       "client ID, then broker ID, then (ticker, side, qty, price, time window); never "
       "blindly resubmit an ambiguous leg.",
    5: "Conditional states unrepresented ⇒ treat armed/triggered as unknown states, "
       "reconcile from fills, and block new entries for that ticker on any unknown leg.",
    6: "Trigger basis unverified ⇒ managed exits use market sells only; never submit native "
       "triggers until the basis is verified against a printed execution.",
    7: "Gap behavior unverified ⇒ assume a stop fills at the opening price after a gap; "
       "labels use bar_open and never assume a trigger-price fill.",
    8: "DAY-at-close/halt behavior unverified ⇒ the managed watcher exits before close "
       "(session_exit_buffer_minutes); no DAY order is assumed to survive overnight.",
    9: "Cancel/replace atomicity unverified ⇒ never replace a protection leg in place: "
       "submit the new leg first, cap quantity to the position, then cancel the old leg; "
       "any zero-protection window is alerted.",
    10: "Fee/lot/fractional rules unverified ⇒ configured probability.costs model applies; "
       "whole-share floor in sizing; zero/unknown paper fees stated as a limitation.",
    11: "Quote rate/depth insufficient for a 1s loop ⇒ degrade the managed interval to the "
       "measured rate, block entries on stale quotes, and keep the crash-exposure warning.",
    12: "History capped at 370 bars ⇒ base-rate gates may stay blocked until enough "
       "sessions accumulate; never fabricate older windows.",
    13: "Order-count semantics unverified ⇒ conservatively count every submitted leg and "
       "every cancel/replacement against competition.max_executed_orders_per_day; exits "
       "are never blocked (S6 caps, S7 budget).",
    14: "Restart recovery unverified ⇒ on restart match every leg by client ID, then broker "
       "ID, then fallback tuple; unknown posture blocks entries, alerts, and flattens "
       "unresolved protection.",
}

TERMINAL_STATES = ("cancelled", "rejected", "expired", "filled")
PROBE_TICKERS = ("NVDA",)
TOOL_SURFACE_PENDING = "tool surface unavailable (tools/list failed)"

CRASH_EXPOSURE_WARNING = (
    "**Crash exposure (applies to every gate): until native protection is verified, a "
    "process crash leaves open positions with managed-only protection — there is no "
    "broker-side stop. Managed mode is mandatory, and this document never claims native "
    "protection.**"
)


def _tool_named(tools: list[dict], *needles: str) -> list[str]:
    out = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if any(needle in name.lower() for needle in needles):
            out.append(name)
    return sorted(out)


def _schema_props(tools: list[dict], tool_name: str) -> dict:
    for tool in tools:
        if tool.get("name") == tool_name:
            return (tool.get("inputSchema") or {}).get("properties") or {}
    return {}


def _field_hits(props: dict, *needles: str) -> list[str]:
    return sorted(key for key in props if any(n in key.lower() for n in needles))


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = max(0, min(len(ordered) - 1, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[idx]


def _cancel_probe(transport, po: dict) -> tuple[bool, object | None]:
    """Cancel by broker id first (echo-independent), then client id. The cancel
    response only proves the request was accepted — never that the leg is closed,
    because a fill can race the cancel."""
    for fn, arg in ((transport.cancel_order_by_broker_id, po["broker_id"]),
                    (transport.cancel_order, po["client_id"])):
        try:
            return True, fn(arg)
        except Exception:
            continue
    return False, None


def _status_by_client_id(transport, client_id: str):
    try:
        return transport.get_order_status(client_id)
    except Exception:
        return None


def _open_by_broker_id(transport, broker_id: str) -> bool | None:
    """True/False from the open-order snapshot; None when it cannot be read."""
    try:
        return any(o.broker_order_id == broker_id for o in transport.get_open_orders())
    except Exception:
        return None


def _cleanup(transport, probe_orders: list[dict], bought: dict[str, float],
             probe_id: str, notes: list[str],
             probe_tickers: tuple[str, ...] = PROBE_TICKERS,
             baseline: dict[str, float] | None = None) -> None:
    """Best-effort, always run (finally). A successful cancel is not proof the leg
    is closed: after every attempt resolve the order by client id (cross-check the
    open-order snapshot by broker id when the status is unavailable), flatten any
    dealt quantity exactly once, and note anything not provably closed."""
    seen: set[str] = set()
    for po in probe_orders:
        bid = po.get("broker_id") or ""
        dedupe = bid or f"client:{po['client_id']}"
        if dedupe in seen:
            continue
        seen.add(dedupe)
        _cancel_probe(transport, po)
        st = _status_by_client_id(transport, po["client_id"])
        open_check = _open_by_broker_id(transport, bid) if st is None else None
        if st is not None and st.filled_qty > 0:
            bought[po["ticker"]] = bought.get(po["ticker"], 0.0) + st.filled_qty
        if st is None:
            if open_check:
                notes.append(f"probe order client_id={po['client_id']} broker_id={bid} "
                             f"left open (cancel did not close it; status unavailable)")
            elif open_check is None:
                notes.append(f"probe order client_id={po['client_id']} broker_id={bid} "
                             f"left in unknown state (status and open-order check both "
                             f"unavailable)")
            else:
                notes.append(f"probe order client_id={po['client_id']} broker_id={bid} "
                             f"cancel unconfirmed: status unavailable and the broker no "
                             f"longer lists it open, so any fill is unverified")
            continue
        if st.state not in TERMINAL_STATES:
            notes.append(f"probe order client_id={po['client_id']} broker_id={bid} not "
                         f"terminal after cancel (state={st.state}, "
                         f"filled={st.filled_qty}); remainder left open")
        elif st.filled_qty > 0:
            notes.append(f"probe order client_id={po['client_id']} broker_id={bid} dealt "
                         f"{st.filled_qty} before the cancel took effect; that quantity "
                         f"is flattened below")
    for ticker, qty in bought.items():
        if qty <= 0:
            continue
        sell_cid = derive_leg_client_order_id(f"{probe_id}-flatten-{ticker}", "time_exit", 1)
        try:
            st = transport.submit_order(OrderRequest(ticker, "sell", qty, "market", sell_cid))
        except Exception as exc:
            notes.append(f"flatten {ticker} {qty} failed: {exc}")
            continue
        if st.state != "filled" or st.filled_qty < qty:
            notes.append(f"flatten {ticker} {qty} incomplete (state={st.state}, "
                         f"filled={st.filled_qty})")
    _verify_cleanup(transport, probe_orders, probe_tickers, baseline, notes)


def _verify_cleanup(transport, probe_orders: list[dict],
                    probe_tickers: tuple[str, ...],
                    baseline: dict[str, float] | None, notes: list[str]) -> None:
    """Only a clean position delta AND no still-open probe broker id may let the
    findings say 'nothing left open'."""
    try:
        held = {p.ticker: p.quantity for p in transport.get_positions()}
    except Exception as exc:
        notes.append(f"cleanup verification: positions unreadable after flatten "
                     f"({exc}); residual position not verified")
    else:
        if baseline is None:
            residual = {t: held[t] for t in probe_tickers
                        if abs(held.get(t, 0.0)) > 1e-9}
            if residual:
                notes.append(f"probe ticker position(s) non-zero after flatten and no "
                             f"baseline was captured: {residual}")
        else:
            residual = {t: round(held.get(t, 0.0) - baseline.get(t, 0.0), 6)
                        for t in probe_tickers
                        if abs(held.get(t, 0.0) - baseline.get(t, 0.0)) > 1e-9}
            if residual:
                notes.append(f"residual position delta on probe tickers after flatten: "
                             f"{residual}")
    try:
        open_orders = transport.get_open_orders()
    except Exception as exc:
        notes.append(f"cleanup verification: open orders unreadable after flatten "
                     f"({exc}); residual orders not verified")
        return
    tracked = {po["broker_id"] for po in probe_orders if po.get("broker_id")}
    still_open = sorted(o.broker_order_id for o in open_orders
                        if o.broker_order_id in tracked)
    if still_open:
        notes.append(f"probe broker id(s) still open after cleanup: {still_open}")


def _effective_interval(per_poll: float, refresh: float, configured: float,
                        configured_interval: float) -> float:
    """Mirror BracketManager.effective_quote_interval: the batched watcher cost
    is constant, so the interval no longer grows with open brackets."""
    available = max(configured - refresh, configured / 4)
    if per_poll / max(configured_interval, 1e-9) <= available:
        return configured_interval
    return round(max(configured_interval, per_poll / available), 2)


def _uncapped_brackets(cfg) -> int | None:
    raw = cfg.get("probability.sizing.max_open_brackets", None)
    return None if raw is None else int(raw)


def _config_quote_metrics(cfg) -> dict:
    max_brackets = _uncapped_brackets(cfg)
    tick = max(1.0, float(cfg.get("runtime.tick_seconds", 15)))
    refresh = 4.0 / tick  # portfolio refresh: account, positions, quotes, instruments
    per_poll = 2.0  # one batched quote read + one batched position read
    configured = float(cfg.get("broker.rate_limits.quote_calls_per_30s", 30)) / 30.0
    interval = float(cfg.get("probability.execution.managed_exit_interval_seconds", 1))
    required = per_poll + refresh
    return {"measured": False, "max_open_brackets": max_brackets,
            "required_per_s": required, "configured_limiter_per_s": configured,
            "loop_feasible": configured >= required,
            "effective_interval_s": _effective_interval(per_poll, refresh, configured,
                                                         interval)}


def run_gates(session: BrokerSession, cfg) -> tuple[list[GateResult], list[str], dict]:
    results: list[GateResult] = []
    cleanup_notes: list[str] = []
    metrics: dict = {"quote": _config_quote_metrics(cfg)}
    probe_id = f"probe-{int(time.time())}"
    probe_orders: list[dict] = []
    bought: dict[str, float] = {}
    transport = session._t  # burst/cleanup hit the broker, not the wrapper
    max_brackets = _uncapped_brackets(cfg)
    probe_tickers = PROBE_TICKERS
    try:
        held = {p.ticker: p.quantity for p in transport.get_positions()}
        baseline: dict[str, float] | None = {t: held.get(t, 0.0) for t in probe_tickers}
    except Exception as exc:
        baseline = None
        cleanup_notes.append(f"probe-ticker position baseline unavailable before probing "
                             f"({exc}); residual-position verification degraded")

    def add(gate: int, status: str, detail: str) -> None:
        results.append(GateResult(gate, NAMES[gate], status, detail, SECTIONS[gate],
                                  FALLBACKS[gate]))

    def cid(leg: str, attempt: int) -> str:
        return derive_leg_client_order_id(probe_id, leg, attempt)

    def track(st, client_id: str, ticker: str) -> None:
        probe_orders.append({"client_id": client_id, "broker_id": st.broker_order_id,
                             "ticker": ticker})

    try:
        # Tool surface: schema-level evidence for the gates that cannot be
        # exercised safely without a reviewed conditional-order submission.
        tools_ok = True
        try:
            mcp = getattr(transport, "_mcp", None)
            tools = mcp.list_tools() if mcp is not None else []
        except BrokerError as exc:
            tools = []
            tools_ok = False
            cleanup_notes.append(f"{TOOL_SURFACE_PENDING}: {exc}; gates 1, 2, 3, 6, 9 "
                                 f"recorded pending")
        order_props = _schema_props(tools, "sim_trade_input_order")
        condition_tools = _tool_named(tools, "condition", "algo", "trigger", "stop")
        trigger_fields = _field_hits(order_props, "trigger", "stop", "condition")
        attach_fields = _field_hits(order_props, "profit", "target", "attach", "bracket", "tp", "sl")
        reduce_fields = _field_hits(order_props, "reduce", "position_effect", "position_side")

        # Gate 1 — stop/conditional support
        if not tools_ok:
            add(1, "pending", TOOL_SURFACE_PENDING)
        else:
            add(1, "pending" if condition_tools or trigger_fields else "fail",
                f"conditional-order tools={condition_tools}; sim_trade_input_order trigger "
                f"fields={trigger_fields} (schema-level evidence only; behavior unverified)")

        # Gate 2 — attached TP/SL
        if not tools_ok:
            add(2, "pending", TOOL_SURFACE_PENDING)
        else:
            add(2, "pending" if attach_fields else "fail",
                f"attached target/stop fields on sim_trade_input_order={attach_fields} "
                f"(schema-level evidence only)")

        # Gate 3 — reduce-only / position effect
        if not tools_ok:
            add(3, "pending", TOOL_SURFACE_PENDING)
        else:
            add(3, "pending" if reduce_fields else "fail",
                f"reduce-only/position-effect fields on sim_trade_input_order={reduce_fields}; "
                f"exit sells must cap quantity to the reconciled long until verified")

        # Gate 4 — per-leg client IDs persisted and echoed
        try:
            q = session.get_quote("NVDA")
            far_limit = round(q.price * 0.5, 2)
            submit_echo: dict[str, bool] = {}
            lookup_ok: dict[str, bool] = {}
            raw_echo: dict[str, str] = {}
            for leg, attempt in (("entry", 1), ("stop", 2)):
                cid_leg = cid(leg, attempt)
                req = OrderRequest("NVDA", "buy", 1, "marketable_limit", cid_leg,
                                   limit_price=far_limit)
                st = session.submit_order(req)
                submit_echo[leg] = st.client_order_id == cid_leg
                echo_keys = sorted(
                    key for key in ("text", "remark", "client_order_id")
                    if cid_leg in str(st.raw.get(key) or ""))
                raw_echo[leg] = (f"echo field(s) {echo_keys}" if echo_keys
                                 else "no echo field in the submit response")
                try:
                    lookup_ok[leg] = (
                        session.get_order_status(cid_leg).client_order_id == cid_leg)
                except BrokerError:
                    lookup_ok[leg] = False
                track(st, cid_leg, "NVDA")
                if leg == "stop":
                    for po in [p for p in probe_orders if p["client_id"] == cid_leg]:
                        _cancel_probe(transport, po)
                        after = _status_by_client_id(transport, cid_leg)
                        open_check = (_open_by_broker_id(transport, po["broker_id"])
                                      if after is None else None)
                        if (after is not None and after.state in TERMINAL_STATES
                                and after.filled_qty == 0):
                            probe_orders.remove(po)
                        else:
                            cleanup_notes.append(
                                f"gate 4 stop leg not proven closed by the cancel "
                                f"(client_id={cid_leg}, "
                                f"state={getattr(after, 'state', None)}, "
                                f"filled={getattr(after, 'filled_qty', None)}, "
                                f"open_order_check={open_check}); kept tracked so "
                                f"cleanup flattens any fill")
            ok = all(submit_echo.values()) and all(lookup_ok.values())
            add(4, "pass" if ok else "fail",
                f"persistence-by-client-id lookup verified={lookup_ok}; submit status "
                f"returned the request client id={submit_echo}; raw: entry "
                f"{raw_echo['entry']}, stop {raw_echo['stop']}")
        except BrokerError as exc:
            add(4, "fail", f"{exc}")

        # Gate 5 — conditional status representation
        add(5, "pending",
            "requires a working conditional order to observe armed/triggered states; "
            "connector order states map only working/filled/cancelled today")

        # Gate 6 — trigger basis
        if not tools_ok:
            add(6, "pending", TOOL_SURFACE_PENDING)
        else:
            add(6, "pending" if trigger_fields else "fail",
                f"trigger fields={trigger_fields}; basis (last/bid/ask) cannot be verified "
                f"without a printed conditional execution")

        # Gate 7 — gap fill behaviour (needs a live gap event; cannot be forced)
        add(7, "pending", "requires a live opening gap through a resting stop; labels "
                          "conservatively use bar_open")

        # Gate 8 — DAY at close / halt / reconnect (needs a session boundary)
        add(8, "pending", "requires a close/halt boundary; the managed watcher exits before "
                          "close and no DAY order is assumed to survive overnight")

        # Gate 9 — cancel/replace atomicity
        modify_tools = _tool_named(tools, "modify")
        if not tools_ok:
            add(9, "pending", TOOL_SURFACE_PENDING)
        else:
            add(9, "pending" if modify_tools else "fail",
                f"modify tool(s)={modify_tools}; atomicity against a zero-protection window "
                f"needs a timed replace test, so S7 always submits-then-cancels")

        # Gate 10 — fees, lot size, fractional shares
        try:
            info = {i.ticker: i for i in session.get_instrument_info(["NVDA"])}
            lot = info["NVDA"].lot_size if "NVDA" in info else None
            cid_frac = cid("target", 1)
            st = session.submit_order(OrderRequest("NVDA", "buy", 0.5, "market", cid_frac))
            time.sleep(2)
            try:
                st = session.get_order_status(cid_frac)
            except BrokerError:
                pass
            if st.state == "filled":
                bought["NVDA"] = bought.get("NVDA", 0.0) + 0.5
                if st.fees is None:
                    add(10, "pending",
                        f"0.5-share fill but fees=None (broker reported no fee); fee "
                        f"rules unverified; lot_size={lot}; partial-fill rules were not "
                        f"probed")
                else:
                    add(10, "pass",
                        f"0.5-share fill; fees={st.fees}; lot_size={lot}; partial-fill "
                        f"rules were not probed")
            elif st.state in ("rejected", "cancelled", "expired"):
                add(10, "fail", f"fractional order ended {st.state}; lot_size={lot}; "
                                f"whole-share sizing required")
            else:
                track(st, cid_frac, "NVDA")
                add(10, "pending", f"fractional order resting (state={st.state}); cancel "
                                   f"tracked; lot_size={lot}; fees unverified; "
                                   f"partial-fill rules were not probed")
        except BrokerError as exc:
            add(10, "fail", f"{exc}")

        # Gate 11 — quote depth + rate for a 1s managed loop
        try:
            book = session.get_order_book("NVDA")
            depth = book.bid is not None and book.ask is not None
            latencies: list[float] = []
            errors = 0
            t0 = time.monotonic()
            for _ in range(10):
                call_t0 = time.monotonic()
                try:
                    transport.get_quote("NVDA")
                except BrokerError:
                    errors += 1
                latencies.append((time.monotonic() - call_t0) * 1000.0)
            rate = len(latencies) / max(time.monotonic() - t0, 1e-9)
            tick = max(1.0, float(cfg.get("runtime.tick_seconds", 15)))
            refresh = 4.0 / tick
            per_poll = 2.0  # one batched quote + one batched position per watcher poll
            required = per_poll + refresh
            configured = float(cfg.get("broker.rate_limits.quote_calls_per_30s", 30)) / 30.0
            p50 = _percentile(latencies, 50)
            p95 = _percentile(latencies, 95)
            worst = max(latencies)
            ok = depth and errors == 0 and rate >= required and p95 < 1000.0
            metrics["quote"] = {
                "measured": True,
                "max_open_brackets": max_brackets,
                "depth": "bid/ask" if depth else "missing",
                "errors": errors,
                "p50_ms": p50, "p95_ms": p95, "max_ms": worst,
                "broker_rate_per_s": rate,
                "required_per_s": float(required),
                "configured_limiter_per_s": configured,
                "effective_interval_s": _effective_interval(
                    per_poll, refresh, configured,
                    float(cfg.get("probability.execution.managed_exit_interval_seconds", 1))),
                "loop_feasible": bool(depth and errors == 0 and rate >= required
                                      and configured >= required and p95 < 1000.0),
            }
            add(11, "pass" if ok else "fail",
                f"depth={'bid/ask' if depth else 'missing'}; transport quote calls="
                f"{len(latencies)} errors={errors}; latency p50={p50:.1f}ms "
                f"p95={p95:.1f}ms max={worst:.1f}ms; broker throughput={rate:.1f}/s "
                f"(required {required:.2f}/s = 2 batched reads + 4-call refresh every "
                f"{tick:.0f}s); configured wrapper limiter={configured:.1f}/s")
        except BrokerError as exc:
            metrics["quote"] = {**_config_quote_metrics(cfg), "error": str(exc)}
            add(11, "fail", f"{exc}")

        # Gate 12 — history paging beyond 370
        try:
            today = now_et().date()
            recent = session.get_history_bars("NVDA", end=today, num=370)
            older = session.get_history_bars("NVDA", end=today - timedelta(days=60), num=370)
            reachable = bool(recent and older and older[0].end < recent[0].end)
            add(12, "pass" if reachable else "fail",
                f"recent={len(recent)} bars, older_window={len(older)} bars ⇒ "
                f"beyond-370 windows {'reachable' if reachable else 'not reachable'}")
        except BrokerError as exc:
            add(12, "fail", f"{exc}")

        # Gate 13 — competition order counting
        add(13, "pending",
            "competition rulings must confirm whether resting legs and replacements count "
            "as executed orders; conservative count applied to S6 caps")

        # Gate 14 — restart recovery of open legs
        resting = list(probe_orders)
        if not resting:
            add(14, "fail", "no resting probe leg to recover (gate 4 did not leave one)")
        else:
            try:
                session.close()
                session.connect()  # fresh MCP session: broker must still know every leg
                open_ids = {o.client_order_id for o in session.get_open_orders()}
                recovered = [p["client_id"] for p in resting
                             if p["client_id"] in open_ids or
                             _recovered_by_broker_id(transport, p) or
                             _recovered_from_history(transport, p)]
                add(14, "pass" if len(recovered) == len(resting) else "fail",
                    f"{len(recovered)}/{len(resting)} open probe legs recovered after a "
                    f"transport restart (matched by client id / broker id in the open-order "
                    f"snapshot, then the tracked broker id in order history)")
            except BrokerError as exc:
                add(14, "fail", f"{exc}")
    finally:
        _cleanup(transport, probe_orders, bought, probe_id, cleanup_notes,
                 probe_tickers, baseline)
    return results, cleanup_notes, metrics


def _recovered_by_broker_id(transport, po: dict) -> bool:
    try:
        return any(o.broker_order_id == po["broker_id"]
                   for o in transport.get_open_orders())
    except Exception:
        return False


def _recovered_from_history(transport, po: dict) -> bool:
    """A leg that filled while the process was down has left the open-order
    snapshot but is still recoverable from broker history by client id."""
    st = _status_by_client_id(transport, po["client_id"])
    return (st is not None and bool(po.get("broker_id"))
            and st.broker_order_id == po["broker_id"])


def pending_results(reason: str) -> list[GateResult]:
    return [GateResult(g, NAMES[g], "pending", reason, SECTIONS[g], FALLBACKS[g])
            for g in range(1, 15)]


ORDER_COUNT_SEMANTICS = (
    "Conservative default until gate 13 is measured: every submitted leg (entry, stop, "
    "target, time_exit) and every cancel+replacement counts as one executed order against "
    "competition.max_executed_orders_per_day. Exit orders are never blocked by the budget; "
    "S6/S7 use this count until the competition ruling answers resting-leg semantics."
)

MANAGED_WATCHER = (
    "Managed mode is the default regardless of gate results (native protection stays "
    "disabled until S2 findings and a separate approval). The watcher makes one batched "
    "quote read and one batched position read per poll, so its cost does not grow with "
    "open brackets. Compare the two-call-per-poll requirement plus the portfolio refresh "
    "draw with the observed transport rate in gate 11 and the configured wrapper limiter "
    "(broker.rate_limits.quote_calls_per_30s). If the configured limiter is below the "
    "requirement, raise it only after gate 11 measures headroom, or degrade the watcher "
    "interval and surface the crash-exposure warning. Never restore per-bracket quote "
    "reads in the poll loop."
)


def _managed_watcher_section(metrics: dict | None) -> list[str]:
    quote = (metrics or {}).get("quote") or {}
    required = quote.get("required_per_s")
    configured = quote.get("configured_limiter_per_s")
    if required is None or configured is None:
        return [MANAGED_WATCHER]
    feasible = bool(quote.get("loop_feasible"))
    lines = [
        f"- Required rate for a 1-second loop: **{required:.2f} quotes/s** (2 batched "
        f"watcher reads + 4 portfolio-refresh calls every runtime.tick_seconds); cost is "
        f"constant for 1..max_open_brackets ({quote['max_open_brackets']}) open trades.",
        f"- Configured wrapper limiter: **{configured:.1f} quotes/s** "
        f"(broker.rate_limits.quote_calls_per_30s = {round(configured * 30)} calls/30 s).",
    ]
    if quote.get("measured"):
        lines.append(
            f"- Measured broker throughput: {quote['broker_rate_per_s']:.1f} quotes/s; "
            f"per-call latency p50={quote['p50_ms']:.1f} ms, "
            f"p95={quote['p95_ms']:.1f} ms, max={quote['max_ms']:.1f} ms "
            f"(depth={quote['depth']}, errors={quote['errors']}).")
    else:
        lines.append("- Live throughput and latency were not measured (gate 11 pending); "
                     "the configured-limiter comparison below still binds.")
    tail = (f"; measured broker throughput {quote['broker_rate_per_s']:.1f}/s"
            if quote.get("measured") else "")
    interval = quote.get("effective_interval_s")
    interval_tail = (f"; effective managed interval {interval:.2f}s"
                     if not feasible and interval else "")
    lines += [
        f"- One-second loop feasible under the shipped config: "
        f"**{'yes' if feasible else 'no'}** (required {required:.2f}/s vs configured "
        f"{configured:.1f}/s{tail}{interval_tail}).",
    ]
    if quote.get("error"):
        lines.append(f"- Gate 11 measurement failed: {quote['error']}.")
    return lines + ["", MANAGED_WATCHER]


def write_findings(results: list[GateResult], cleanup_notes: list[str] | None = None,
                   metrics: dict | None = None) -> None:
    DOCS.mkdir(exist_ok=True)
    (DOCS / "gate-findings-v2.json").write_text(
        json.dumps([asdict(r) for r in results], indent=2), encoding="utf-8")
    lines = [
        "# S18 capability gate findings — PRD v2 §15 (14 gates)",
        "",
        f"Generated: {to_utc_iso(now_utc())}",
        "",
        "Managed mode is the default; native protection stays disabled until these "
        "answers are confirmed on the live paper account.",
        "",
        CRASH_EXPOSURE_WARNING,
        "",
        "| Gate | Status | Finding | Affected PRD |",
        "| --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(f"| {r.gate}. {r.name} | **{r.status}** | {r.detail} | {r.affected_sections} |")
    lines += ["", "## Fallback decisions (apply on fail/pending)", ""]
    for r in results:
        lines.append(f"- **Gate {r.gate}** ({r.status}): {r.fallback}")
    lines += [
        "", "## Order-count semantics (S6 caps / S7 budget)", "", ORDER_COUNT_SEMANTICS,
        "", "## Managed watcher feasibility (PRD §19.4)", "",
    ]
    lines += _managed_watcher_section(metrics)
    lines += [
        "", CRASH_EXPOSURE_WARNING, "",
        "## Cleanup", "",
    ]
    if cleanup_notes:
        lines.append("The following probe orders/positions may be left open in the paper account:")
        lines += [f"- {n}" for n in cleanup_notes]
    else:
        lines.append("All probe orders cancelled and probe buys flattened; nothing left open. "
                     "(Pending run: no orders were placed.)")
    lines += [
        "", "## Smoke test", "",
        "The wrapper place/cancel path is verified against FakeBroker in "
        "`tests/test_broker.py` (same BrokerSession code path). Live smoke runs as part of "
        "gates 4/14 when the moomoo MCP connector is authorized.", "",
    ]
    (DOCS / "gate-findings-v2.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    cfg = ConfigManager().current()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--acc-id", default=str(cfg.get("broker.paper_acc_id", "")),
                    help="pinned paper account (default: broker.paper_acc_id)")
    ap.add_argument("--market-id", type=int, default=cfg.get("broker.market_id", 100))
    args = ap.parse_args()

    try:
        transport = build_transport(cfg, Secrets())
    except BrokerError as exc:
        if "qoder_cloud.api_key" in str(exc) or "mcp_url" in str(exc):
            results = pending_results(
                f"operator prerequisites missing ({exc}), and moomoo OAuth consent may "
                "also be pending. Configure the connector, approve consent, then re-run.")
            write_findings(results, metrics={"quote": _config_quote_metrics(cfg)})
            print(f"Wrote {DOCS / 'gate-findings-v2.md'} with all 14 gates pending.")
            return 2
        print(f"REFUSING TO PROBE — {exc}")
        return 3
    if args.acc_id:
        transport.acc_id = str(args.acc_id)
    transport.market_id = args.market_id
    session = BrokerSession(transport)
    try:
        session.connect()
    except MCPAuthRequired as exc:
        print(f"moomoo MCP authorization required: {exc.url or exc}")
        write_findings(pending_results(
            f"moomoo OAuth consent pending ({exc}). Approve the connector in Qoder or "
            "open the authorization URL, then re-run this probe."),
            metrics={"quote": _config_quote_metrics(cfg)})
        print(f"Wrote {DOCS / 'gate-findings-v2.md'} with all 14 gates pending.")
        return 2
    except NotConnectedError as exc:
        print(f"moomoo MCP endpoint unreachable: {exc}")
        write_findings(pending_results(
            f"moomoo MCP endpoint unreachable ({exc}). Re-run when the connector is reachable."),
            metrics={"quote": _config_quote_metrics(cfg)})
        print(f"Wrote {DOCS / 'gate-findings-v2.md'} with all 14 gates pending.")
        return 2
    except BrokerError as exc:
        print(f"REFUSING TO PROBE — {exc}")
        return 3
    try:
        results, cleanup_notes, metrics = run_gates(session, cfg)
    finally:
        session.close()
    write_findings(results, cleanup_notes, metrics)
    for r in results:
        print(f"gate {r.gate}: {r.status:7s} {r.detail}")
    for note in cleanup_notes:
        print(f"cleanup: {note}")
    return 0 if all(r.status == "pass" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
