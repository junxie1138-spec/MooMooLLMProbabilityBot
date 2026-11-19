"""Decision triggers (PRD §6, plan S9): clustering, priority score, fast/slow
lanes, serialized per-ticker queue. Fully deterministic — no LLM anywhere.
Dispatches through the CycleRunner protocol that S12 implements; the global
order gate (§6.4) lives in S11, not here.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from .calendar import MarketCalendar
from .clock import UTC, now_utc, parse_utc
from .config import ConfigSnapshot
from .features import open_gap_pct
from .store.retrieval import jaccard, shingles
from .store.schemas import coerce_relevance
from .store.store import EvidenceStore, Record

log = logging.getLogger(__name__)

HARD_EVENT_TYPES = frozenset({"filing", "earnings", "guidance", "halt", "corporate_action"})

# -- safety-critical vocabulary (§12) ------------------------------------------
# Closed, typed sets: cost demotion and lateness must never delay these.
# Safety is never inferred from free text (titles, reasons, summaries).
SAFETY_CRITICAL_EVENT_TYPES = frozenset({"halt", "corporate_action"})
SAFETY_CRITICAL_KINDS = frozenset({
    "gap",                     # gap alerts
    "risk", "risk_advisory",   # risk-limit breaches and the exit they author
    "kill",                    # kill-switch
    "flatten",                 # forced reductions / closes
    "reconciliation_anomaly",  # broker / account reconciliation anomalies
})


def is_safety_critical(trigger: dict[str, Any]) -> bool:
    """Explicit marker first, then the typed vocabulary above. A hard event is
    safety-critical only for halts and corporate actions — filings, earnings
    and guidance stay discretionary and may be demoted."""
    if trigger.get("safety_critical") is True:
        return True
    kind = trigger.get("kind")
    if kind in SAFETY_CRITICAL_KINDS:
        return True
    return kind == "hard_event" and trigger.get("event_type") in SAFETY_CRITICAL_EVENT_TYPES


def news_age_seconds(source: Record, now: datetime) -> tuple[float | None, str | None]:
    """Age from event/published time (effective_at), falling back to system
    receipt (recorded_at). Returns (age, problem); a problem means the
    timestamps are unusable and the item must fail closed to slow processing.
    """
    for name in ("effective_at", "recorded_at"):
        raw = getattr(source, name, None)
        if raw is None:
            continue
        try:
            ts = raw if isinstance(raw, datetime) else parse_utc(str(raw))
            if ts.tzinfo is None:
                continue  # naive: never guess a zone
            age = (now - ts.astimezone(UTC)).total_seconds()
        except (ValueError, TypeError, AttributeError):
            continue
        if age < 0:
            return None, f"future_{name}"
        return age, None
    return None, "missing_or_invalid_timestamp"


def priority_score(fields: dict[str, Any], source: str, novelty: float,
                   config: ConfigSnapshot) -> tuple[float, dict[str, float]]:
    """§6.1 — the score calculation is deterministic after interpretation. The
    model currently contributes relevance, importance, category, and
    uncertainty; source reliability and novelty are deterministic controls.
    Components are returned so every trigger can log them."""
    w = config.get("priority.weights", {})
    cat_w = config.get("priority.category_weight", {})
    rel = config.get("priority.source_reliability", {})
    components = {
        "relevance": w.get("w_relevance", 0.2) * coerce_relevance(fields.get("relevant", 0.0)),
        "importance": w.get("w_importance", 0.3) * float(fields.get("importance", 0.0)),
        "category": w.get("w_category", 0.15) * cat_w.get(fields.get("category", "other"), 0.3),
        "source": w.get("w_source", 0.1) * rel.get(source, rel.get("unknown", 0.4)),
        "novelty": w.get("w_novelty", 0.15) * novelty,
        "uncertainty": -w.get("w_uncertainty", 0.1) * float(fields.get("uncertainty", 0.0)),
    }
    score = min(1.0, max(0.0, sum(components.values())))
    return score, components


@dataclass
class CycleInput:
    cycle_id: str
    ticker: str
    lane: str
    interpretation_ids: list[str]
    source_item_ids: list[str]
    triggers: list[dict[str, Any]] = field(default_factory=list)


class CycleRunner(Protocol):
    def run(self, cycle: CycleInput) -> None: ...


@dataclass
class _Cluster:
    id: str
    tickers: frozenset[str]
    members: list[tuple[str, frozenset]]  # (item_id, title+lede shingles)
    last_at: datetime


class TriggerEngine:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 calendar: MarketCalendar, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._config = config
        self._calendar = calendar
        self._now = now
        self._sim_threshold = config.get("triggers.cluster_similarity", 0.6)
        self._window = timedelta(hours=config.get("triggers.cluster_window_hours", 12))
        self._settle = config.get("triggers.news_settle_seconds", 900)
        self._settle_max = config.get("triggers.news_settle_max_seconds", 3600)
        self._immediate = config.get("priority.priority_immediate", 0.75)
        self._floor = config.get("priority.priority_floor", 0.25)
        self._max_cycles = config.get("triggers.max_concurrent_cycles", 2)
        self._gap_pct = config.get("triggers.gap_alert_pct", 0.05)
        self._news_max_age = config.get("triggers.news_max_age_seconds", 3600)
        self.demote_fast_lane = False  # S12 cost-governor hook (§12)
        self.control_state = None      # S14 operator control (kill blocks dequeue)
        self.on_activity: Callable[[], None] | None = None  # S14 liveness heartbeat hook
        self._clusters: list[_Cluster] = []
        self._buffers: dict[tuple[str, str], dict[str, Any]] = {}  # (ticker, cluster) -> pending slow cycle
        self._queued: dict[str, dict[str, Any]] = {}    # ticker -> queued cycle (FIFO)
        self._running: dict[str, dict[str, Any]] = {}   # ticker -> in-flight cycle
        self._gap_alerted: set[tuple[str, Any]] = set()
        self._rebuild_clusters()

    # -- clustering (§6.3) -------------------------------------------------------

    def _item_shingles(self, rec: Record) -> frozenset:
        p = rec.payload
        return shingles(f"{p.get('title', '')} {p.get('normalized') or p.get('text', '')}")

    def _rebuild_clusters(self) -> None:
        since = self._now() - self._window
        items = sorted(self._store.query(type="feed_item", since=since, limit=10000),
                       key=lambda r: (r.effective_at, r.id))
        for rec in items:
            self._assign(rec)

    def _assign(self, rec: Record) -> tuple[_Cluster, float]:
        """Join the best-matching cluster or start a new one. Returns the
        cluster and the item's novelty = 1 - max similarity to members."""
        tickers = frozenset(rec.payload.get("tickers", []))
        sh = self._item_shingles(rec)
        cutoff = self._now() - self._window
        # rolling window: a story stays live while linked items keep arriving
        self._clusters = [c for c in self._clusters if c.last_at >= cutoff]
        best: _Cluster | None = None
        best_sim = 0.0
        for cluster in self._clusters:
            if cluster.tickers != tickers:
                continue
            sim = max((jaccard(sh, m_sh) for m_id, m_sh in cluster.members
                       if m_id != rec.id), default=0.0)
            if sim >= self._sim_threshold and sim > best_sim:
                best, best_sim = cluster, sim
        if best is None:
            best = _Cluster(id=rec.id, tickers=tickers, members=[], last_at=rec.effective_at)
            self._clusters.append(best)
            best_sim = 0.0
        if rec.id not in {m_id for m_id, _ in best.members}:
            best.members.append((rec.id, sh))
        best.last_at = max(best.last_at, rec.effective_at)
        return best, 1.0 - best_sim

    # -- trigger inputs -----------------------------------------------------------

    def on_feed_item(self, rec: Record) -> None:
        """Metadata hard events route without an LLM (§6.2)."""
        self._assign(rec)
        event_type = rec.payload.get("event_type", "")
        if event_type in HARD_EVENT_TYPES:
            for ticker in rec.payload.get("tickers", []):
                self._enqueue(ticker, "fast", {
                    "kind": "hard_event", "event_type": event_type,
                    "source_item_id": rec.id, "interpretation_id": None,
                    "safety_critical": event_type in SAFETY_CRITICAL_EVENT_TYPES,
                })

    def on_interpretation(self, rec: Record) -> None:
        p = rec.payload
        if p.get("cycle_id"):
            return  # cycle-authored evidence never fires triggers (§6.4)
        if p.get("abstain"):
            return
        source = self._store.get(p.get("source_item_id", ""))
        if source is None:
            return
        cluster, novelty = self._assign(source)
        score, components = priority_score(p, p.get("source", source.payload.get("source", "unknown")),
                                           novelty, self._config)
        safety_critical = source.payload.get("event_type") in SAFETY_CRITICAL_EVENT_TYPES
        trigger = {"kind": "interpretation", "interpretation_id": rec.id,
                   "source_item_id": source.id, "cluster_id": cluster.id,
                   "priority": score, "components": components, "novelty": novelty,
                   "safety_critical": safety_critical}
        ticker = p.get("ticker") or (source.payload.get("tickers") or [None])[0]
        if not ticker:
            return
        if source.payload.get("event_type") in HARD_EVENT_TYPES:
            # metadata already fired the trigger; the interpretation only joins
            # the existing cycle's evidence, never creates a second trigger
            target = self._queued.get(ticker) or self._running.get(ticker)
            if target is not None:
                target["interpretation_ids"].add(rec.id)
                target["source_item_ids"].add(source.id)
                return
            # no cycle left to join (done or restarted): route normally, a
            # late fraud reading of an 8-K must still fire
        # §6.2 lateness: ordinary news past its freshness age never gets
        # fresh-news treatment, however high its novelty scores. Safety-critical
        # events stay immediate regardless of age or cost demotion.
        age, problem = news_age_seconds(source, self._now())
        late = problem is not None or (age is not None and age > self._news_max_age)
        if late and not safety_critical:
            log.info("late news downgrade %s: age=%s max_age=%.0fs reason=%s — slow lane",
                     source.id, "unknown" if age is None else f"{age:.0f}s",
                     self._news_max_age, problem or "exceeds_max_age")
        # safety-critical events ignore both cost demotion and lateness
        immediate_ok = safety_critical or (not self.demote_fast_lane and not late)
        if score >= self._immediate and immediate_ok:
            self._enqueue(ticker, "fast", trigger)
        elif score >= self._floor:
            self._buffer(ticker, trigger, cluster)
        else:
            log.info("below priority floor (%.3f < %.2f): stored, never fires — %s",
                     score, self._floor, rec.id)

    def _buffer(self, ticker: str, trigger: dict, cluster: _Cluster) -> None:
        now = self._now()
        key = (ticker, cluster.id)
        buf = self._buffers.get(key)
        if buf is None:
            self._buffers[key] = {
                "cluster_id": cluster.id, "first_arrival": now,
                "deadline": now + timedelta(seconds=self._settle),
                "triggers": [trigger],
            }
            return
        buf["triggers"].append(trigger)
        # linked items keep extending the settle window, capped so a breaking
        # story cannot starve indefinitely (§6.2)
        cap = buf["first_arrival"] + timedelta(seconds=self._settle_max)
        buf["deadline"] = min(now + timedelta(seconds=self._settle), cap)

    def _flush_buffer(self, key: tuple[str, str]) -> None:
        buf = self._buffers.pop(key, None)
        if buf:
            for trigger in buf["triggers"]:
                self._enqueue(key[0], "slow", trigger)

    def check_gaps(self, tickers: list[str]) -> None:
        """Open-gap hard event (§6.2): first session quote vs prior close."""
        now = self._now()
        day = self._calendar.trading_session_date(now)
        for ticker in tickers:
            if (ticker, day) in self._gap_alerted:
                continue
            gap = open_gap_pct(self._store, self._calendar, ticker, now)
            if gap is not None and abs(gap) > self._gap_pct:
                self._gap_alerted.add((ticker, day))
                self._enqueue(ticker, "fast", {"kind": "gap", "gap_pct": gap,
                                               "source_item_id": None,
                                               "interpretation_id": None,
                                               "safety_critical": True})

    def poll(self) -> None:
        now = self._now()
        for key in list(self._buffers):
            if now >= self._buffers[key]["deadline"]:
                self._flush_buffer(key)

    # -- serialized queue (§6.4) ----------------------------------------------------

    def _enqueue(self, ticker: str, lane: str, trigger: dict) -> None:
        if self.demote_fast_lane and lane == "fast" and not is_safety_critical(trigger):
            lane = "slow"  # cost governor demotes discretionary news only (§12)
        target = self._queued.get(ticker) or self._running.get(ticker)
        if target is not None:
            # merge into the queued/running cycle's input set — never a second cycle
            target["triggers"].append(trigger)
            if trigger.get("interpretation_id"):
                target["interpretation_ids"].add(trigger["interpretation_id"])
            if trigger.get("source_item_id"):
                target["source_item_ids"].add(trigger["source_item_id"])
            if lane == "fast":
                target["lane"] = "fast"
            return
        self._queued[ticker] = {
            "cycle_id": uuid.uuid4().hex, "lane": lane, "triggers": [trigger],
            "interpretation_ids": ({trigger["interpretation_id"]}
                                   if trigger.get("interpretation_id") else set()),
            "source_item_ids": ({trigger["source_item_id"]}
                                if trigger.get("source_item_id") else set()),
        }

    def dequeue(self) -> CycleInput | None:
        """One cycle per ticker in flight, global cap; inputs re-read here, not
        at enqueue: new evidence included, superseded dropped (§6.4)."""
        if len(self._running) >= self._max_cycles:
            return None
        if self.control_state is not None and self.control_state.cycles_blocked():
            return None  # kill cancels queued cycles; pause only blocks entries (§13)
        for ticker in list(self._queued):
            if ticker in self._running:
                continue
            cycle = self._queued.pop(ticker)
            if not cycle["triggers"]:
                # a requeue that carries only already-seen inputs has nothing to
                # act on; running it would spend research tokens on no event
                log.warning("dropping cycle %s for %s: no triggers",
                            cycle["cycle_id"], ticker)
                continue
            interp_ids, source_ids = self._reread_inputs(ticker, cycle)
            # the runner gets copies; remember what was delivered so merges
            # arriving mid-cycle can be re-queued at cycle_done (§6.4)
            cycle["delivered_triggers"] = len(cycle["triggers"])
            cycle["delivered_interpretation_ids"] = set(interp_ids)
            cycle["delivered_source_item_ids"] = set(source_ids)
            self._running[ticker] = cycle
            return CycleInput(cycle_id=cycle["cycle_id"], ticker=ticker, lane=cycle["lane"],
                              interpretation_ids=interp_ids, source_item_ids=source_ids,
                              triggers=list(cycle["triggers"]))
        return None

    def _reread_inputs(self, ticker: str, cycle: dict) -> tuple[list[str], list[str]]:
        cluster_items = set(cycle["source_item_ids"])
        cluster_ids = {t.get("cluster_id") for t in cycle["triggers"] if t.get("cluster_id")}
        for cluster in self._clusters:
            if cluster.id in cluster_ids:
                cluster_items.update(m_id for m_id, _ in cluster.members)
        fresh: list[tuple[datetime, str]] = []
        for rec in self._store.query(type="interpretation", limit=10000):
            p = rec.payload
            if p.get("cycle_id") or p.get("abstain"):
                continue
            if p.get("source_item_id") not in cluster_items:
                continue
            if self._store.is_superseded(rec.id):
                continue
            if p.get("ticker") and p["ticker"] != ticker:
                continue
            fresh.append((rec.recorded_at, rec.id))
        fresh.sort(reverse=True)  # newest first, deterministic
        sources = sorted(sid for sid in cluster_items if not self._store.is_superseded(sid))
        return [rid for _, rid in fresh], sources

    def cycle_done(self, cycle_id: str) -> None:
        for ticker, cycle in list(self._running.items()):
            if cycle["cycle_id"] == cycle_id:
                del self._running[ticker]
                new_interps = cycle["interpretation_ids"] - cycle["delivered_interpretation_ids"]
                new_sources = cycle["source_item_ids"] - cycle["delivered_source_item_ids"]
                if new_interps or new_sources:
                    # inputs merged mid-cycle never reached the runner: they
                    # get a follow-up cycle, not a silent drop (§6.4)
                    self._queued[ticker] = {
                        "cycle_id": uuid.uuid4().hex, "lane": cycle["lane"],
                        "triggers": cycle["triggers"][cycle["delivered_triggers"]:],
                        "interpretation_ids": set(cycle["interpretation_ids"]),
                        "source_item_ids": set(cycle["source_item_ids"]),
                    }
                if self.on_activity is not None:
                    self.on_activity()  # a completed cycle is liveness signal (§13)
                return
        raise ValueError(f"unknown running cycle {cycle_id}")

    def cancel_queued(self) -> dict[str, Any]:
        """flatten/kill cancel queued cycles (S14). Buffered settle-window
        triggers are dropped too; the loss is counted so it is never silent."""
        cycles = [c["cycle_id"] for c in self._queued.values()]
        buffered = sum(len(buf["triggers"]) for buf in self._buffers.values())
        self._queued.clear()
        self._buffers.clear()
        if buffered:
            log.warning("cancel_queued dropped %d buffered trigger(s)", buffered)
        return {"cycles": cycles, "buffered": buffered}

    def request_cycle(self, ticker: str, trigger: dict[str, Any], *,
                      lane: str = "slow") -> None:
        """S12 scheduled reviews / S13 portfolio-manager request a cycle through
        the same serialized queue (merges into a queued/running cycle, §6.4)."""
        self._enqueue(ticker, lane, trigger)