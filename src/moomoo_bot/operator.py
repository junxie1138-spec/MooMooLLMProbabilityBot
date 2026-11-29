"""Telegram notifications + operator controls + liveness (PRD §13/§15, plan S14).

Operator surface only — no decision logic. Control state (paused/killed) is
read by S9 dequeue and the S11 order gate; risk-reducing exits bypass pause
(§9.4). pause never silently implies liquidation: only an explicit flatten
variant exits positions. Times are shown as ET with a suffix + operator local
time (§15), never a bare clock time.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from .calendar import MarketCalendar
from .clock import format_dual, now_utc
from .config import ConfigSnapshot
from .feeds import default_http_get
from .portfolio import PortfolioState
from .store.decision_log import append_transition, current_state
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

# decision states that are still pending (no order at the broker yet)
_PENDING_STATES = frozenset({"proposed", "criticized", "revised", "validated",
                             "risk_checked", "approved"})

_KIND_LABELS = {"alert": "ALERT", "control": "STATUS", "info": "INFO",
                "digest": "DIGEST"}


class ControlState:
    """Shared pause/kill posture read by S9 (cycles) and S11 (entries)."""

    def __init__(self) -> None:
        self.paused = False
        self.killed = False

    def entries_blocked(self) -> bool:
        return self.paused or self.killed

    def cycles_blocked(self) -> bool:
        return self.killed  # pause stops entries, not research cycles (§13)


def default_http_post(url: str, payload: dict) -> bytes:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


class TelegramTransport:
    """Live Bot API send + command polling (§13). Credentials come from
    secrets.yaml; a Telegram outage is logged and never traps trading.
    Commands are accepted only from the configured operator chat."""

    def __init__(self, bot_token: str, chat_id: str, *,
                 http_get: Callable[..., bytes] | None = None,
                 http_post: Callable[[str, dict], bytes] | None = None):
        self._base = f"https://api.telegram.org/bot{bot_token}"
        self._chat_id = str(chat_id)
        self._http_get = http_get or default_http_get
        self._http_post = http_post or default_http_post
        self._offset = 0

    def send(self, text: str) -> None:
        for i in range(0, len(text), 4000):  # Bot API hard limit is 4096 chars
            try:
                self._http_post(f"{self._base}/sendMessage",
                                {"chat_id": self._chat_id, "text": text[i:i + 4000]})
            except Exception as exc:
                log.error("telegram send failed: %s", exc)

    def _updates(self) -> list[dict]:
        query = urllib.parse.urlencode({"timeout": 0, "offset": self._offset,
                                        "allowed_updates": json.dumps(["message"])})
        try:
            body = json.loads(self._http_get(f"{self._base}/getUpdates?{query}"))
        except Exception as exc:
            log.error("telegram getUpdates failed: %s", exc)
            return []
        updates = (body.get("result") or []) if body.get("ok") else []
        for upd in updates:
            self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
        return updates

    def drain(self) -> None:
        """Discard updates queued while the bot was offline: a stale /flatten
        from hours ago must not fire on restart."""
        self._updates()

    def poll_commands(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for upd in self._updates():
            msg = upd.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) != self._chat_id:
                continue
            text = (msg.get("text") or "").strip()
            if not text.startswith("/"):
                continue
            parts = text.split()
            command = parts[0][1:].lower().split("@")[0]
            out.append((command, parts[1].lower() if len(parts) > 1 else ""))
        return out


class TelegramNotifier:
    """Injectable send transport; default unconfigured (logs only). Credentials
    live in secrets.yaml and are read by the live transport, never here."""

    def __init__(self, config: ConfigSnapshot, *,
                 send: Callable[[str], None] | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._enabled = bool(config.get("notifications.telegram_enabled", False))
        self._tz = config.get("notifications.operator_timezone", "Asia/Singapore")
        self._send = send
        self._now = now
        self.sent: list[str] = []

    def notify(self, message: str, kind: str = "info") -> str:
        try:
            text = (f"[{_KIND_LABELS.get(kind, kind)}] "
                    f"{format_dual(self._now(), self._tz)} — {message}")
        except Exception as exc:  # a bad operator_timezone must never raise post-mutation
            log.error("notification timestamp failed: %s", exc)
            text = f"[{kind}] {message}"
        self.sent.append(text)
        if self._enabled and self._send is not None:
            try:
                self._send(text)
            except Exception as exc:  # a failed notification never traps trading
                log.error("telegram send failed: %s", exc)
        else:
            log.info(text)
        return text


class OperatorControls:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 portfolio: PortfolioState, execution: Any, validator: Any,
                 calendar: MarketCalendar, *,
                 control_state: ControlState | None = None,
                 trigger_engine: Any = None,
                 notifier: TelegramNotifier | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._config = config
        self._portfolio = portfolio
        self._execution = execution
        self._validator = validator
        self._calendar = calendar
        self.control_state = control_state or ControlState()
        self._triggers = trigger_engine
        self._notifier = notifier or TelegramNotifier(config, now=now)
        self._now = now
        self._liveness_minutes = float(config.get("notifications.liveness_alert_minutes", 60))
        self._last_activity = now()
        self._liveness_alerted = False
        self._session_date = calendar.trading_session_date(self._now())
        # probability mode: flatten/kill route bracketed tickers through the
        # trade aggregate (cancel legs, capped deterministic exit). None keeps
        # the legacy author_exit path.
        self.bracket_preempt: Callable[..., dict[str, Any]] | None = None
        # tickers of brackets still tracked (e.g. a resting entry with no position
        # yet) — kill/flatten must preempt them too or a later fill opens unprotected
        self.bracket_tickers: Callable[[], Iterable[str]] | None = None
        # wire the shared control state into the queue and the order gate, and
        # record cycle/execution activity so a healthy session never false-alerts
        if trigger_engine is not None:
            trigger_engine.control_state = self.control_state
            trigger_engine.on_activity = self.record_activity
        execution.control_state = self.control_state
        execution.on_activity = self.record_activity

    # -- commands (§13) -------------------------------------------------------------

    def pause(self, variant: str = "stop_entries", *, operator: str = "operator") -> dict[str, Any]:
        if variant not in ("stop_entries", "cancel_orders", "flatten"):
            raise ValueError(f"unknown pause variant {variant!r}")
        self.control_state.paused = True
        result: dict[str, Any] = {"variant": variant, "cancelled_orders": 0, "exited": []}
        if variant == "cancel_orders":
            # entries only: risk-reducing exits are never blocked by pause (§9.4)
            result["cancelled_orders"] = self._execution.cancel_open_orders(
                "operator pause: cancel orders", entries_only=True)
        elif variant == "flatten":
            result["cancelled_orders"] = self._execution.cancel_open_orders(
                "operator pause: flatten", entries_only=True)
            result["exited"] = self._exit_all("flatten", "operator pause: flatten")
        # stop_entries never liquidates — pausing is not a silent flatten (§13)
        detail = {
            "stop_entries": "new buys paused, open orders left alone",
            "cancel_orders": (f"new buys paused, {result['cancelled_orders']} open "
                              "buy order(s) cancelled"),
            "flatten": (f"new buys paused, {result['cancelled_orders']} open buy "
                        f"order(s) cancelled, {len(result['exited'])} position(s) exited"),
        }[variant]
        self._notifier.notify(
            f"Trading paused by {operator}: {detail}. Risk-reducing sells still "
            "work — /resume to trade again.", "control")
        self.record_activity()
        return result

    def resume(self, *, operator: str = "operator") -> None:
        self.control_state.paused = False
        self.control_state.killed = False
        self._validator.resume_kill_switch(operator)
        self._notifier.notify(f"Trading resumed by {operator}: new buys allowed again.",
                              "control")
        self.record_activity()

    def flatten(self, *, operator: str = "operator") -> dict[str, Any]:
        return self._preempt("flatten", operator)

    def kill(self, *, operator: str = "operator") -> dict[str, Any]:
        self.control_state.killed = True
        return self._preempt("kill", operator)

    def _preempt(self, priority: str, operator: str) -> dict[str, Any]:
        cancelled = (self._triggers.cancel_queued() if self._triggers is not None
                     else {"cycles": [], "buffered": 0})
        cancelled_cycles = cancelled["cycles"]
        # live entry orders still resting at the broker would re-create a position
        cancelled_orders = self._execution.cancel_open_orders(
            f"operator {priority}", entries_only=True)
        dropped = self._execution.cancel_pending_entries()
        abandoned = self._abandon_pending(f"operator {priority}")
        exited = self._exit_all(priority, f"operator {priority}")
        headline = (f"Kill switch activated by {operator}" if priority == "kill"
                    else f"Flatten started by {operator}")
        parts = [f"{len(cancelled_cycles)} research cycle(s) stopped"]
        if cancelled["buffered"]:
            parts.append(f"{cancelled['buffered']} queued trigger(s) dropped")
        parts += [f"{cancelled_orders} open buy order(s) cancelled",
                  f"{len(abandoned)} pending decision(s) abandoned",
                  f"{len(dropped)} queued entry(s) dropped",
                  f"{len(exited)} position(s) with sell orders placed"]
        self._notifier.notify(f"{headline}: " + ", ".join(parts), "control")
        self.record_activity()
        return {"cancelled_cycles": cancelled_cycles, "buffered_dropped": cancelled["buffered"],
                "cancelled_orders": cancelled_orders, "abandoned": abandoned,
                "dropped_entries": len(dropped), "exited": exited}

    def _abandon_pending(self, reason: str) -> list[str]:
        abandoned = []
        for rec in self._store.query(type="decision", limit=10000):
            state = current_state(self._store, rec.id)
            if state not in _PENDING_STATES:
                continue
            # never abandon an exit that already owns a live/queued order (§9.4):
            # approving-then-abandoning it would poison the MOO queue
            if self._execution.has_open_order(rec.id):
                continue
            append_transition(self._store, rec.id, "abandoned", actor="operator",
                              reason=reason, recorded_at=self._now())
            abandoned.append(rec.id)
        return abandoned

    def _exit_all(self, priority: str, reason: str) -> list[str]:
        # fills since the last refresh are invisible in a cached snapshot (§13)
        self._portfolio.refresh()
        snap = self._portfolio.snapshot()
        if snap is None:
            self._notifier.notify(
                "Flatten incomplete: no portfolio data, so positions could not be "
                "listed or sold. Check the broker connection and retry.", "alert")
            return []
        tickers = [p.ticker for p in snap.positions if p.quantity != 0]
        if self.bracket_tickers is not None:
            tickers.extend(t for t in self.bracket_tickers() if t not in tickers)
        exited = []
        skipped = []
        for ticker in tickers:
            pos = next((p for p in snap.positions if p.ticker == ticker), None)
            if self.bracket_preempt is not None:
                preempted = self.bracket_preempt(ticker, reason=reason,
                                                 priority=priority)
                if (preempted or {}).get("outcomes"):
                    # non-empty: the preempt authored an exit or refused (block is
                    # set) — it owns this ticker, never double-exit; empty: no
                    # bracket trade, so the legacy exit below applies
                    exited.extend(out.get("decision_id") for out
                                  in preempted["outcomes"] if out.get("decision_id"))
                    continue
            if pos is None or pos.quantity == 0:
                continue
            exit_side = "sell" if pos.quantity > 0 else "buy"
            qty = abs(pos.quantity)
            if self._execution.has_pending_exit(ticker, exit_side):
                if self._execution.pending_exit_is_fragile(ticker, exit_side):
                    # a policy-cancelable exit could leave the position open;
                    # cancel it and re-author a preempting flatten exit (§13)
                    self._execution.cancel_ticker_exits(ticker, reason, exit_side)
                else:
                    skipped.append(ticker)  # a reliable exit already owns this
                    continue
            exited.append(self._execution.author_exit(ticker, qty,
                                                      priority=priority, reason=reason,
                                                      producer="operator",
                                                      side=exit_side))
        self._execution.drain()
        outcomes = [did for did in exited
                    if current_state(self._store, did) not in ("rejected", "abandoned",
                                                               "expired")]
        failed = len(exited) - len(outcomes)
        if failed:
            self._notifier.notify(
                f"Flatten: {failed} sell order(s) were rejected by the broker — "
                "those positions may still be open.", "alert")
        if skipped:
            self._notifier.notify(
                f"Flatten: {len(skipped)} position(s) already had a sell in progress "
                f"({', '.join(skipped)}) — not sold twice.", "alert")
        return outcomes

    # -- liveness (§13) -------------------------------------------------------------

    def record_activity(self) -> None:
        self._last_activity = self._now()
        self._liveness_alerted = False

    def check_liveness(self) -> bool:
        now = self._now()
        session_date = self._calendar.trading_session_date(now)
        if session_date != self._session_date:
            # a new session gets its own heartbeat and a fresh idle grace (§13)
            self._session_date = session_date
            self._last_activity = now
            self._liveness_alerted = False
        if not self._calendar.is_regular_session(now):
            return False  # heartbeat only alerts during a session
        idle_minutes = (now - self._last_activity).total_seconds() / 60.0
        if idle_minutes >= self._liveness_minutes and not self._liveness_alerted:
            self._liveness_alerted = True
            self._notifier.notify(
                f"No trading activity for {idle_minutes:.0f} min during market "
                "hours — the bot may be stuck.", "alert")
            return True
        return False