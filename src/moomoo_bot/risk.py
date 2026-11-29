"""Risk monitoring: observations, decay, trend validation, auto actions,
portfolio manager (PRD §9.2–9.5, plan S13).

The observe/decay/auto-action half of risk (§9.1 block-only is S10). This is
the only component besides execution that can act without an LLM: automatic
exits are authored deterministically and submitted through S11's risk-priority
gate, so a failed agent can never trap an exit (§14). The orchestrator gets
advisory cycles only — it cannot cancel or reverse a risk action (§9.4).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .calendar import MarketCalendar
from .clock import now_utc, to_utc_iso
from .competition import CompetitionGuard
from .config import ConfigSnapshot
from .interpret import QcaClient
from .portfolio import PortfolioState
from .store.schemas import RiskObservation, SchemaError, provenance_key
from .store.store import EvidenceStore
from .validation import validate_agent_output

log = logging.getLogger(__name__)

# structural risks decay slowly (24h); everything else is news-driven (6h)
STRUCTURAL_RISK_TYPES = frozenset({"concentration", "thesis_contradiction"})


def _half_life_hours(risk_type: str, config: ConfigSnapshot) -> float:
    hl = config.get("risk.half_life_hours", {})
    key = "structural" if risk_type in STRUCTURAL_RISK_TYPES else "news"
    return float(hl.get(key, 24 if key == "structural" else 6))


_TREND_TEXT = {"escalating": "getting worse", "sustained": "staying high",
               "confirmed_hard_event": "a confirmed hard event",
               "none": "no clear trend"}


def _trend_text(trend: str) -> str:
    return _TREND_TEXT.get(trend, trend)


def _event_text(event: dict[str, Any]) -> str:
    """Operator-facing description of a portfolio threshold event."""
    value, band = float(event["value"]), float(event["band"])
    if event["kind"] == "drawdown":
        return f"Drawdown alert: account is {value:.1%} below its peak (alert level {band:.0%})"
    if event["kind"] == "day_pnl_up":
        return f"Daily gain alert: account is up {value:.1%} today (alert level +{band:.0%})"
    return (f"Daily loss alert: account is down {abs(value):.1%} today "
            f"(alert level -{band:.0%})")


def provenance_scores(store: EvidenceStore, subject: str, now: datetime,
                      config: ConfigSnapshot) -> dict[str, dict[str, Any]]:
    """§9.2–9.3: dedupe by provenance (repeats never accumulate), decay each by
    its half-life, age out after retention half-lives, honor resolution records.
    Returns provenance -> {score, max_severity, risk_type, last_seen, evidence_ids}.
    """
    cap = float(config.get("risk.risk_single_cap", 0.6))
    retention = float(config.get("risk.risk_retention_half_lives", 4))
    res_time: dict[str, datetime] = {}
    for r in store.query(type="risk_resolution", subject=subject, limit=10000):
        prov = r.payload.get("provenance")
        if prov:
            res_time[prov] = max(res_time.get(prov, r.recorded_at), r.recorded_at)
    groups: dict[str, dict[str, Any]] = {}
    for r in store.query(type="risk_observation", subject=subject, limit=10000):
        p = r.payload
        prov = p.get("provenance")
        if not prov:
            continue
        rt = res_time.get(prov)
        if rt is not None and r.recorded_at <= rt:
            continue  # explicitly resolved
        g = groups.setdefault(prov, {"max_severity": 0.0, "last_seen": r.recorded_at,
                                     "risk_type": p.get("risk_type", "news_severity"),
                                     "evidence_ids": []})
        g["max_severity"] = max(g["max_severity"], float(p.get("severity", 0.0)))
        g["last_seen"] = max(g["last_seen"], r.recorded_at)
        for eid in p.get("evidence_ids", []):
            if eid not in g["evidence_ids"]:
                g["evidence_ids"].append(eid)
    scores: dict[str, dict[str, Any]] = {}
    for prov, g in groups.items():
        hl = _half_life_hours(g["risk_type"], config)
        age_h = (now - g["last_seen"]).total_seconds() / 3600.0
        if age_h > retention * hl:
            continue  # aged out entirely
        score = min(g["max_severity"], cap) * (0.5 ** (age_h / hl))
        scores[prov] = {"score": score, "max_severity": g["max_severity"],
                        "risk_type": g["risk_type"], "last_seen": g["last_seen"],
                        "evidence_ids": g["evidence_ids"]}
    return scores


def aggregate_risk(store: EvidenceStore, subject: str, now: datetime,
                   config: ConfigSnapshot) -> tuple[float, dict[str, dict[str, Any]]]:
    """§9.3 saturating aggregate R = 1 − Π(1 − s_p); never exceeds 1."""
    scores = provenance_scores(store, subject, now, config)
    product = 1.0
    for s in scores.values():
        product *= (1.0 - s["score"])
    return 1.0 - product, scores


class RiskEngine:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 portfolio: PortfolioState, calendar: MarketCalendar,
                 execution: Any, *,
                 client: QcaClient | None = None,
                 trigger_engine: Any = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._portfolio = portfolio
        self._calendar = calendar
        self._execution = execution
        self._client = client
        self._triggers = trigger_engine
        self._now = now
        self._alert = alert
        self._tickers = list(config.get("universe.tickers", []))
        self._observe = float(config.get("risk.tier_observe", 0.35))
        self._reduce = float(config.get("risk.tier_reduce", 0.60))
        self._close = float(config.get("risk.tier_close", 0.80))
        self._deescalate = float(config.get("risk.hysteresis_deescalate_below", 0.30))
        self._persist = float(config.get("risk.risk_persist_minutes", 30)) * 60
        self._persist_close = float(config.get("risk.risk_persist_minutes_close", 60)) * 60
        self._esc_windows = int(config.get("risk.risk_escalation_windows", 3))
        self._esc_delta = float(config.get("risk.risk_escalation_delta", 0.2))
        self._reduce_fraction = float(config.get("risk.risk_reduce_fraction", 0.5))
        self._cooldown = float(config.get("risk.risk_action_cooldown_minutes", 30)) * 60
        self._max_reduces = int(config.get("risk.max_auto_actions_per_day", 6))
        self._max_closes = int(config.get("risk.max_auto_closes_per_day", 3))
        self._hard_sev = float(config.get("risk.hard_event_severity", 0.9))
        self._stale_seconds = float(config.get("state.state_stale_seconds", 60))
        self._competition = CompetitionGuard(store, calendar, config, now=now)
        self._ceiling_severity: dict[str, float] = {}
        pm = config.get("risk.portfolio_monitor", {})
        self._dd_bands = sorted(float(b) for b in pm.get("drawdown_bands", [0.02, 0.05, 0.10]))
        self._pnl_bands = sorted(float(b) for b in pm.get("day_pnl_bands", [0.015, 0.03]))
        self._rearm = float(pm.get("rearm_margin", 0.005))
        # shortcut: trend history is in-memory; after restart a sustained
        # condition re-confirms once persist_minutes elapse again. Hard-event
        # and kill/flatten exits never depend on it, so no exit is trapped.
        self._history: dict[str, list[tuple[datetime, float]]] = {}
        self._above_since: dict[tuple[str, str], datetime] = {}
        self._tier: dict[str, int] = {}
        self._alerted_tier: dict[str, int] = {}
        self._hard_acted: dict[str, frozenset[str]] = {}
        self._last_action: dict[str, datetime] = {}
        self._action_day: Any = None
        self._reduces_today = 0
        self._closes_today = 0
        self._dd_fired: set[float] = set()
        self._pnl_fired: set[tuple[str, float]] = set()
        # probability mode: any risk action on a bracketed ticker preempts the
        # whole trade (atomic bracket — cancel legs, then a capped deterministic
        # exit through the risk gate). None keeps the legacy decision path.
        self.exit_preempt: Callable[..., dict[str, Any]] | None = None
        self._restore_cap_state()

    def _restore_cap_state(self) -> None:
        """§9.4 caps must survive a supervised restart (§17.1): rebuild today's
        action counts and cooldown from the exits this engine already authored."""
        day = self._calendar.trading_session_date(self._now())
        self._action_day = day
        for rec in self._store.query(type="decision", limit=100000):
            trigger = rec.payload.get("trigger") or {}
            if trigger.get("kind") != "risk":
                continue
            if self._calendar.trading_session_date(rec.recorded_at) != day:
                continue
            if rec.producer == "bracket_manager":
                if trigger.get("trade_id") or trigger.get("leg"):
                    continue  # routine bracket leg (stop/target/time_exit), not a risk action
                # a preempt exit is an atomic full-bracket exit (any tier)
                self._closes_today += 1
            elif rec.producer == "risk_engine":
                reason = str(trigger.get("reason") or "")
                if reason.startswith("reduce:"):
                    self._reduces_today += 1
                elif reason.startswith("close:"):
                    self._closes_today += 1
                else:
                    continue
            else:
                continue
            ticker = rec.payload.get("ticker") or ""
            last = self._last_action.get(ticker)
            if ticker and (last is None or rec.recorded_at > last):
                self._last_action[ticker] = rec.recorded_at

    # -- observations (§9.2) ------------------------------------------------------

    def observe(self, ticker: str, risk_type: str, origin: str, severity: float,
                evidence_ids: list[str], *, scope: str | None = None) -> str:
        scope = scope or ("portfolio" if ticker == "portfolio" else "ticker")
        prov = provenance_key(ticker, risk_type, origin)
        prior = [r for r in self._store.query(type="risk_observation", subject=ticker,
                                              limit=10000)
                 if r.payload.get("provenance") == prov]
        obs = RiskObservation(
            ticker=ticker, scope=scope, risk_type=risk_type, provenance=prov,
            severity=severity, evidence_ids=evidence_ids,
            last_seen=to_utc_iso(self._now()) if prior else None,
        )
        return self._store.append("risk_observation", obs.to_payload(),
                                  producer="risk_engine", subject=ticker,
                                  recorded_at=self._now())

    def resolve(self, ticker: str, provenance: str, reason: str) -> str:
        return self._store.append("risk_resolution",
                                  {"provenance": provenance, "reason": reason},
                                  producer="risk_engine", subject=ticker,
                                  recorded_at=self._now())

    def risk_level(self, subject: str) -> tuple[float, dict[str, dict[str, Any]]]:
        return aggregate_risk(self._store, subject, self._now(), self._config)

    # -- trend validation (§9.3) ----------------------------------------------------

    def _trend(self, subject: str, R: float, scores: dict, now: datetime,
               sustained: bool) -> str:
        if any(s["max_severity"] >= self._hard_sev for s in scores.values()):
            return "confirmed_hard_event"
        hist = self._history.setdefault(subject, [])
        hist.append((now, R))
        if len(hist) > 1000:
            del hist[:-1000]
        n = self._esc_windows
        if len(hist) >= n:
            window = [r for _, r in hist[-n:]]
            if all(window[i] < window[i + 1] for i in range(n - 1)) \
                    and (window[-1] - window[0]) >= self._esc_delta:
                return "escalating"
        return "sustained" if sustained else "none"

    def _sustained(self, subject: str, name: str, threshold: float,
                   R: float, now: datetime, persist: float) -> bool:
        key = (subject, name)
        if R >= threshold:
            self._above_since.setdefault(key, now)
            return (now - self._above_since[key]).total_seconds() >= persist
        self._above_since.pop(key, None)
        return False

    # -- caps + freshness (§9.4) ------------------------------------------------------

    def _roll_day(self, now: datetime) -> None:
        day = self._calendar.trading_session_date(now)
        if self._action_day != day:
            self._action_day = day
            self._reduces_today = 0
            self._closes_today = 0

    def _caps_allow(self, ticker: str, action: str, now: datetime, bypass: bool) -> bool:
        if bypass:
            return True  # un-actioned hard event bypasses caps; operator alerted
        last = self._last_action.get(ticker)
        if last is not None and (now - last).total_seconds() < self._cooldown:
            return False
        if action == "reduce" and self._reduces_today >= self._max_reduces:
            return False
        if action == "close" and self._closes_today >= self._max_closes:
            return False
        return True

    def _fresh(self, ticker: str) -> bool:
        snap = self._portfolio.snapshot()
        if snap is None or not self._portfolio.is_fresh():
            return False
        age = self._portfolio.quote_age_seconds(ticker)
        return age is not None and age <= self._stale_seconds

    # -- per-ticker evaluation ----------------------------------------------------------

    def _evaluate_ticker(self, ticker: str, now: datetime) -> dict[str, Any] | None:
        R, scores = self.risk_level(ticker)
        hard_provenance = frozenset(p for p, s in scores.items()
                                    if s["max_severity"] >= self._hard_sev)
        was_above_reduce = (ticker, "reduce") in self._above_since
        sustained_reduce = self._sustained(ticker, "reduce", self._reduce, R, now, self._persist)
        sustained_close = self._sustained(ticker, "close", self._close, R, now, self._persist_close)
        sustained = sustained_close if R >= self._close else sustained_reduce
        trend = self._trend(ticker, R, scores, now, sustained)

        action = None
        if R >= self._close and (sustained_close or trend in ("escalating", "confirmed_hard_event")):
            action = "close"
        elif R >= self._reduce and (sustained_reduce or trend == "escalating"):
            # §9.4 table: a confirmed hard event confirms the close row only
            action = "reduce"
        elif R >= self._observe:
            action = "observe"

        # tier reflects the R level crossed (hysteresis: only drops below the
        # de-escalate band); the action itself still needs trend confirmation
        level_tier = 3 if R >= self._close else 2 if R >= self._reduce else 1 if R >= self._observe else 0
        prev = self._tier.get(ticker, 0)
        if level_tier >= prev or R < self._deescalate:
            self._tier[ticker] = level_tier
        if self._tier[ticker] == 0:
            self._alerted_tier[ticker] = 0

        # spike that crossed a threshold then fell back before confirming ⇒ alert
        # (edge-triggered: only on the tick the persistence timer clears)
        spike = (prev >= 2 and was_above_reduce and R < self._reduce
                 and any(s["score"] > 0 for s in scores.values()))
        if spike:
            self._notify(f"Risk on {ticker} spiked then eased back (score {R:.2f}) — "
                         "no action taken.")
            self._store.append("risk_observation", RiskObservation(
                ticker=ticker, scope="ticker", risk_type="news_severity",
                provenance=provenance_key(ticker, "news_severity", "spike"),
                severity=0.0, evidence_ids=[], trend_state="spike_unconfirmed").to_payload(),
                producer="risk_engine", subject=ticker, recorded_at=now)

        if action in ("reduce", "close"):
            self._act(ticker, action, R, trend, scores, now, hard_provenance, level_tier)
        elif (action == "observe" and self._tier.get(ticker, 0) == 1
              and self._alerted_tier.get(ticker, 0) != 1):
            self._alerted_tier[ticker] = 1
            self._notify(f"Risk rising on {ticker}: score {R:.2f}, {_trend_text(trend)} — "
                         "watching only, no action.")
            # §9.4 observe row: inform the orchestrator (advisory only)
            if self._triggers is not None:
                self._triggers.request_cycle(ticker, {"kind": "risk_observe", "R": R,
                                                      "trend": trend})
        return {"ticker": ticker, "R": R, "trend": trend, "action": action}

    def _act(self, ticker: str, action: str, R: float, trend: str,
             scores: dict, now: datetime, hard_provenance: frozenset[str],
             tier_level: int) -> None:
        snap = self._portfolio.snapshot()
        pos = next((p for p in snap.positions if p.ticker == ticker), None) if snap else None
        held = pos.quantity if pos else 0.0
        if held == 0:
            return  # nothing to exit
        exit_side = "sell" if held > 0 else "buy"
        held_size = abs(held)
        # one bypass per hard event: the same hard provenance never bypasses twice
        bypass = bool(hard_provenance) and self._hard_acted.get(ticker) != hard_provenance
        # a preempt books any tier as an atomic close, so its caps check must use
        # the close budget or the close cap is evadable via the reduce tier
        caps_action = "close" if self.exit_preempt is not None and action == "reduce" else action
        if not self._caps_allow(ticker, caps_action, now, bypass):
            self._notify(f"Risk {action} on {ticker} skipped — too many risk actions "
                         f"recently (score {R:.2f}).")
            return
        fresh = self._fresh(ticker)
        if action == "reduce":
            if not fresh:
                self._notify(f"Risk reduce on {ticker} postponed — prices are stale, "
                             "no action taken.")
                return
            qty = float(math.floor(held_size * self._reduce_fraction))
            if qty <= 0:
                return
        else:  # close
            qty = held_size  # stale/outside-session close queues MOO via execution (§9.4)
        provenance = sorted(scores)
        reason = (f"{action}: R={R:.3f} trend={trend} provenance={','.join(provenance)}")
        if self.exit_preempt is not None:
            preempted = self.exit_preempt(ticker, reason=reason, priority="risk")
            outcomes = (preempted or {}).get("outcomes") or []
            decision_ids = [out.get("decision_id") for out in outcomes
                            if out.get("decision_id")]
            if decision_ids or any(float(out.get("quantity") or 0.0) > 0
                                   for out in outcomes):
                self._last_action[ticker] = now
                self._alerted_tier[ticker] = tier_level
                if bypass:
                    self._hard_acted[ticker] = hard_provenance
                # a bracket preempt is atomic: even a reduce tier flattens the trade
                self._closes_today += 1
                exited = sum(float(out.get("quantity") or 0.0) for out in outcomes)
                if bypass:
                    self._notify(f"OPERATOR: hard-event risk close {ticker} "
                                 f"bypassed caps — {reason}")
                self._notify(f"risk auto-close {ticker} via bracket preempt "
                             f"{decision_ids} (tier {action}, qty {exited:g}) — {reason}")
                self._notify_pm(ticker, action, exited,
                                decision_ids[0] if decision_ids else "", R, trend)
                if self._triggers is not None:
                    self._triggers.request_cycle(ticker, {
                        "kind": "risk_advisory",
                        "decision_id": decision_ids[0] if decision_ids else None,
                        "action": action, "R": R, "trend": trend})
                return
            if outcomes:
                # refused preempt (cancel failure / unknown position): block is set
                # by the bracket manager; count nothing and never fall back to an
                # uncapped exit
                self._notify(f"risk {action} {ticker} preempt refused "
                             f"({outcomes[0].get('refused')}) — {reason}")
                return
            # outcomes empty: no bracket trade for this ticker — fall through to
            # the legacy author_exit path (e.g. a legacy position under
            # leave-until-flat)
        did = self._execution.author_exit(ticker, qty, priority="risk", reason=reason,
                                          producer="risk_engine", side=exit_side)
        self._execution.drain()
        self._last_action[ticker] = now
        self._alerted_tier[ticker] = tier_level
        if bypass:
            self._hard_acted[ticker] = hard_provenance
        if action == "reduce":
            self._reduces_today += 1
        else:
            self._closes_today += 1
        cause = ", ".join(p.replace("_", " ") for p in provenance) or "no single source"
        remaining = held + qty if held < 0 else held - qty
        what = (f"closing {ticker} ({qty:g} shares)" if action == "close"
                else f"cutting {ticker} from {held:g} to {remaining:g} shares")
        summary = (f"{what} — score {R:.2f}, {_trend_text(trend)}, caused by "
                   f"{cause} (decision {did[:8]})")
        if bypass:
            self._notify(f"OPERATOR: hard-event risk {action} on {ticker} overrode the "
                         f"usual limits — {summary}")
        self._notify(f"Risk engine: {summary}")
        self._notify_pm(ticker, action, qty, did, R, trend)
        # advisory cycle for the orchestrator: it may review, never reverse (§9.4)
        if self._triggers is not None:
            self._triggers.request_cycle(ticker, {"kind": "risk_advisory", "decision_id": did,
                                                  "action": action, "R": R, "trend": trend})

    def _notify_pm(self, ticker: str, action: str, qty: float, decision_id: str,
                   R: float, trend: str) -> None:
        """§9.4: every automatic action informs the portfolio manager too."""
        if self._client is None:
            return
        context = {"risk_action": {"ticker": ticker, "action": action, "quantity": qty,
                                   "decision_id": decision_id, "R": R, "trend": trend}}
        try:
            self._client.dispatch(
                "portfolio_manager", "risk_action", context,
                timeout=float(self._config.get("budgets.agent_timeout_seconds", 180)))
        except Exception as exc:  # a failed notice must never block the exit path (§14)
            log.error("portfolio-manager notice failed for risk %s %s: %s", action, ticker, exc)

    # -- portfolio monitoring (§9.5) ------------------------------------------------------

    def _peak_equity(self, equity: float) -> float:
        rec = self._store.latest("feature_snapshot", subject="equity_peak")
        if rec is None:
            self._store.append("feature_snapshot", {"equity": equity},
                               producer="risk_engine", subject="equity_peak")
            return equity
        peak = float(rec.payload["equity"])
        if equity > peak:
            self._store.append("feature_snapshot", {"equity": equity},
                               producer="risk_engine", subject="equity_peak", supersedes=rec.id)
            return equity
        return peak

    def _prior_close_equity(self, snap, now: datetime) -> float:
        window_start = self._calendar.daily_loss_window_start(now)
        total = snap.account.cash
        for pos in snap.positions:
            recs = [r for r in self._store.query(type="quote", subject=pos.ticker,
                                                 until=window_start, limit=10000)
                    if self._calendar.is_regular_session(r.effective_at)]
            price = (float(max(recs, key=lambda r: (r.effective_at, r.id)).payload["price"])
                     if recs else pos.avg_cost)
            total += pos.quantity * price
        return total

    def _ceiling_active(self, ticker: str) -> bool:
        prov = provenance_key(ticker, "concentration", "competition_ceiling")
        obs = [r for r in self._store.query(type="risk_observation", subject=ticker, limit=10000)
               if r.payload.get("provenance") == prov]
        if not obs:
            return False
        res = [r for r in self._store.query(type="risk_resolution", subject=ticker, limit=10000)
               if r.payload.get("provenance") == prov]
        last_res = max((r.recorded_at for r in res), default=None)
        return last_res is None or max(r.recorded_at for r in obs) > last_res

    def _monitor_single_stock_ceiling(self, snap) -> None:
        """A holding drifts above the competition's single-stock ceiling through
        price appreciation alone. Blocking new buys does not cure that, so raise
        a concentration risk the engine can reduce (§9.2)."""
        ceiling = self._competition.rules.max_single_stock_pct
        over = dict(self._competition.over_ceiling_holdings(snap))
        for pos in snap.positions:
            if pos.quantity == 0:
                continue
            ticker = pos.ticker
            if ticker not in over:
                if self._ceiling_active(ticker):
                    self.resolve(ticker, provenance_key(ticker, "concentration",
                                                        "competition_ceiling"),
                                 "single-stock exposure back under the competition ceiling")
                    self._ceiling_severity.pop(ticker, None)
                    self._notify(f"Competition rule: {ticker} is back under the "
                                 f"{ceiling:.0%} single-stock limit.")
                continue
            weight = over[ticker]
            # at the ceiling this is already reduce-tier; twice the ceiling is a
            # hard event, which bypasses persistence and the action caps
            severity = min(1.0, 0.6 + (weight - ceiling) / ceiling)
            prev = self._ceiling_severity.get(ticker)
            if prev is None or severity >= prev + 0.1:
                self.observe(ticker, "concentration", "competition_ceiling", severity, [])
                self._ceiling_severity[ticker] = severity
                self._notify(f"Competition rule: {ticker} is now {weight:.1%} of the "
                             f"account — over the {ceiling:.0%} single-stock limit.")

    def monitor_portfolio(self, now: datetime) -> list[dict[str, Any]]:
        snap = self._portfolio.snapshot()
        if snap is None:
            return []
        self._monitor_single_stock_ceiling(snap)
        equity = snap.account.equity
        peak = self._peak_equity(equity)
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        baseline = self._prior_close_equity(snap, now)
        day_pnl = (equity - baseline) / baseline if baseline > 0 else 0.0
        R, _ = self.risk_level("portfolio")
        candidate: list[dict[str, Any]] = []
        for band in self._dd_bands:
            if drawdown >= band and band not in self._dd_fired:
                candidate.append({"kind": "drawdown", "band": band, "value": drawdown})
            elif drawdown < band - self._rearm:
                self._dd_fired.discard(band)  # re-arm hysteresis
        for band in self._pnl_bands:
            for sign in ("up", "down"):
                key = (sign, band)
                value = day_pnl if sign == "up" else -day_pnl
                if value >= band and key not in self._pnl_fired:
                    candidate.append({"kind": f"day_pnl_{sign}", "band": band, "value": day_pnl})
                elif value < band - self._rearm:
                    self._pnl_fired.discard(key)
        # a band is consumed only after its PM dispatch succeeded, so a failed
        # transport retries on the next monitoring pass instead of being lost
        fired: list[dict[str, Any]] = []
        for event in candidate:
            if not self._dispatch_pm(snap, R, event, now):
                continue
            if event["kind"] == "drawdown":
                self._dd_fired.add(event["band"])
            else:
                self._pnl_fired.add(("up" if event["kind"] == "day_pnl_up" else "down",
                                     event["band"]))
            fired.append(event)
        return fired

    def _dispatch_pm(self, snap, R: float, event: dict, now: datetime) -> bool:
        candidates = list(dict.fromkeys([p.ticker for p in snap.positions if p.quantity != 0]
                                        + self._tickers))
        context = {"portfolio": {"equity": snap.account.equity, "cash": snap.account.cash,
                                 "positions": [{"ticker": p.ticker, "quantity": p.quantity,
                                                "market_val": p.market_val} for p in snap.positions],
                                 "state_version": snap.state_version},
                   "risk_level": R, "threshold_event": event,
                   "candidate_tickers": candidates,
                   "risk_thresholds": {
                       "drawdown_bands": list(self._dd_bands),
                       "day_pnl_bands": list(self._pnl_bands),
                       # upper-middle band = first material level for an even count
                       "material_drawdown_band": self._dd_bands[len(self._dd_bands) // 2],
                       "material_day_pnl_band": self._pnl_bands[len(self._pnl_bands) // 2],
                       "single_name_cap_pct": float(self._config.get(
                           "leaderboard.caps.single_name_pct", 0.08)),
                   }}
        base = _event_text(event)
        if self._client is None:
            self._notify(f"{base} — but no portfolio-manager AI is configured, so "
                         "nothing was investigated.")
            return True
        try:
            result = self._client.dispatch("portfolio_manager", "assess_threshold", context,
                                           timeout=float(self._config.get("budgets.agent_timeout_seconds", 180)))
            validate_agent_output("portfolio_manager", result, context)
            if result["investigate"] and not result["abstain"] and result["ticker"] not in candidates:
                raise SchemaError("portfolio_manager: ticker must be in candidate_tickers")
        except Exception as exc:
            # monitoring continues and the band stays armed for the next pass (§14)
            log.error("portfolio-manager agent failed: %s — logging no-investigate", exc)
            self._notify(f"{base} — the portfolio-manager AI call failed ({exc}); "
                         "will retry at the next check.")
            return False
        if result["investigate"] and not result["abstain"]:
            reason = result["reason"]
            ticker = result["ticker"]
            if self._triggers is not None:
                self._triggers.request_cycle(ticker, {"kind": "pm_review", "reason": reason,
                                                      "threshold_event": event})
            self._notify(f"{base} — portfolio manager is checking {ticker}: {reason}")
        else:
            reason = result.get("reason", "no reason given")
            log.info("PM no-investigate for %s: %s", event, reason)
            self._notify(f"{base} — portfolio manager sees no action needed: {reason}")
        return True

    # -- main tick ---------------------------------------------------------------------

    def evaluate(self) -> list[dict[str, Any]]:
        now = self._now()
        self._roll_day(now)
        results = [self._evaluate_ticker(t, now) for t in self._tickers]
        self.monitor_portfolio(now)  # continues during halts; never gated by session
        return [r for r in results if r is not None]

    def _notify(self, message: str) -> None:
        log.info(message)
        if self._alert:
            self._alert(message)