"""§10 arrangement orchestration: board -> LLM plan -> validator -> applier.

The LLM is a proposal source only. Everything that reaches `baskets.yaml` has
passed the deterministic validator; every failure leaves the prior roster in
place and lands in the store for audit.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import yaml

from ..baskets import DEFAULT_BASKETS_PATH
from ..clock import now_utc
from ..config import ConfigSnapshot, config_hash
from ..interpret import AgentError, QcaClient, estimate_tokens
from ..sensorboard.metrics import theme_selectability
from ..sensorboard.registry import load_etfs
from ..sensorboard.service import SensorBoardService
from ..store.store import EvidenceStore
from .policy import PlanError, parse_plan
from .schedule import may_write, run_kind, session_date
from .validator import validate_plan

log = logging.getLogger(__name__)

TASK = """You are the universe arranger. Read the sensor board context and
propose a session plan for the given session_date. Reply with one JSON object
and nothing else, with exactly these keys:

{"regime": {"label": "risk_on|neutral|risk_off", "confidence": 0..1},
 "themes": [{"theme": "<board theme name>", "stance": "long|hedge|watch",
             "confidence": 0..1, "horizon_days": <int >=1>,
             "numeric_support": [<board metric names only>],
             "story_ids": [<story ids from the context>],
             "tickers": [{"ticker": "<selectable stock or ETF>",
                          "role": "core|satellite|hedge"}]}],
 "changes": [{"action": "add|remove|hold", "ticker": "<ticker>",
              "reason": "<short>"}],
 "abstain": false}

Rules: 2 to 4 long themes, each with 8 to 24 stocks; watch themes carry no
tickers; hedge themes name inverse ETFs only. Only tickers listed in the
context pool or ETF list are valid. numeric_support may only cite metrics shown
on that theme. Prefer continuity with the prior universe; propose at most 10
membership changes. Use abstain=true when the board is too degraded to plan."""


def _digest_fingerprint(digest: dict) -> dict:
    """Structure and direction of the story digest, never its decaying
    magnitude: §13 `no_material_change` must survive strength decay, or every
    daily pass looks changed and buys an LLM call."""
    stories = []
    for story in digest.get("stories") or []:
        signed = story.get("signed_strength")
        sign = (signed > 0) - (signed < 0) if isinstance(
            signed, (int, float)) else 0
        stories.append({
            "id": story.get("story_id"),
            "sign": sign,
            "families": sorted(story.get("source_families") or []),
            "themes": sorted(story.get("themes") or []),
            "tickers": sorted(story.get("tickers") or []),
        })
    stories.sort(key=lambda s: str(s["id"]))
    return {"stories": stories,
            "degraded": sorted(digest.get("degraded") or [])}


class ArrangementService:
    def __init__(self, *, boards: SensorBoardService, store: EvidenceStore,
                 config: ConfigSnapshot, client: QcaClient, calendar,
                 apply_membership: Callable[[dict, dict], None] | None = None,
                 values_source: Callable[[], dict] | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._boards = boards
        self._store = store
        self._config = config
        self._client = client
        self._calendar = calendar
        self._apply = apply_membership
        self._values_source = values_source or self._read_baskets
        self._now = now
        self._last: tuple[Any, str] | None = None

    def _cfg(self, key: str, default):
        return self._config.get(f"arrangement.{key}", default)

    # -- public -------------------------------------------------------------------

    def maybe_run(self, *, now: datetime | None = None,
                  held: set[str] | frozenset[str] = frozenset()) -> dict | None:
        if not bool(self._cfg("enabled", False)):
            return None
        now = now or self._now()
        kind = run_kind(now, self._calendar)
        if kind is None:
            return None
        sdate = session_date(now, self._calendar)
        key = (sdate, kind)
        if self._last == key:
            return None
        self._last = key  # in-memory: a restart may re-run one kind once
        try:
            return self._run(kind, sdate, now, set(held))
        except Exception as exc:  # arrangement failures never reach the tick
            log.warning("arrangement %s run failed: %s", kind, exc)
            return {"kind": kind, "error": str(exc)}

    # -- one pass -----------------------------------------------------------------

    def _run(self, kind: str, sdate, now: datetime, held: set[str]) -> dict:
        mode = {"daily": "full", "freeze": "full",
                "proxy": "proxy", "narrow": "narrow"}[kind]
        board = self._boards.refresh(mode, now=now)
        if board is None:
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=["board_unavailable"])
            return {"kind": kind, "error": "board_unavailable"}
        payload = board.payload
        if kind in ("proxy", "narrow"):
            # shortcut: v1 proxies refresh sensors only; plan diffs need a full
            # pool, so LLM planning waits for the 09:05 freeze — upgrade when
            # a pooled proxy board exists and hourly token spend is justified
            return {"kind": kind, "board_hash": payload.get("board_hash"),
                    "planned": False}
        if board.pool is None:
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=["pool_missing"])
            return {"kind": kind, "error": "pool_missing"}

        digest = payload.get("story_digest") or {}
        digest_hash = config_hash(_digest_fingerprint(digest))
        prior_rec = self._latest_snapshot_record()
        prior = dict(prior_rec.payload) if prior_rec is not None else None
        same_session = (prior is not None
                        and prior.get("session_date") == sdate.isoformat())
        if kind == "freeze" and same_session and prior.get("kind") == "freeze":
            # a restart inside the freeze window must not apply a second churn
            # batch to the same session
            if prior.get("applied"):
                self._record_run(kind, sdate, now, accepted=True, digest_hash=digest_hash,
                                 reasons=["already_applied"])
                return {"kind": kind, "skipped": "already_applied"}
            if prior.get("apply_error"):
                self._record_run(kind, sdate, now, accepted=True,
                                 digest_hash=prior.get("digest_hash"),
                                 plan_hash=prior.get("plan_hash"),
                                 reasons=["prior_apply_failed"])
                return {"kind": kind, "skipped": "prior_apply_failed"}
            if prior.get("universe") and prior.get("labels"):
                return self._resume_apply(prior, prior_rec.id, kind, sdate, now)
        if kind == "daily" and prior is not None and prior.get("digest_hash") == digest_hash:
            self._record_run(kind, sdate, now, accepted=True, digest_hash=digest_hash,
                             reasons=["no_material_change"])
            return {"kind": kind, "skipped": "no_material_change"}

        if self._client.ledger.fraction_used() > 0.8:
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=["budget_guard"])
            return {"kind": kind, "error": "budget_guard"}

        etf_nodes = load_etfs(self._config)
        context = self._context(payload, board.pool, etf_nodes, prior, held, sdate)
        if context is None:
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=["context_too_large"])
            return {"kind": kind, "error": "context_too_large"}
        prompt_hash = config_hash({"task": TASK, "context": context})
        before = self._client.ledger.total_spent
        model_tier = str(self._cfg(
            "freeze_model" if kind == "freeze" else "hourly_model", "efficient"))
        try:
            raw = self._client.dispatch("arrangement", TASK, context,
                                        timeout=float(self._cfg("llm_timeout_seconds", 240)))
        except AgentError as exc:
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=[f"agent_error:{exc}"], digest_hash=digest_hash,
                             prompt_hash=prompt_hash, model_tier=model_tier)
            return {"kind": kind, "error": "agent_error"}
        tokens = self._client.ledger.total_spent - before

        try:
            plan = parse_plan(raw)
        except PlanError as exc:
            self._reject(sdate, kind, now, reason=f"plan_schema:{exc}",
                         digest_hash=digest_hash, plan_hash=None)
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=[f"plan_schema:{exc}"], digest_hash=digest_hash,
                             prompt_hash=prompt_hash, tokens=tokens,
                             model_tier=model_tier)
            return {"kind": kind, "error": "plan_schema"}

        plan_hash = config_hash(plan)
        baskets_values = self._baskets_values()
        result = validate_plan(
            plan, board=payload, pool=board.pool, config=self._config,
            etf_nodes=etf_nodes, baskets_values=baskets_values,
            prior=prior, held=held)
        if not result.accepted:
            self._reject(sdate, kind, now, reason=";".join(result.reasons),
                         digest_hash=digest_hash, plan_hash=plan_hash)
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=list(result.reasons), digest_hash=digest_hash,
                             prompt_hash=prompt_hash, tokens=tokens,
                             model_tier=model_tier, plan_hash=plan_hash)
            return {"kind": kind, "error": "rejected", "reasons": result.reasons}

        labels = self._labels(result, board.pool, etf_nodes,
                              baskets_values.get("labels") or {})
        snapshot = {
            "session_date": sdate.isoformat(),
            "kind": kind,
            "sensor_record": self._sensor_record_id(),
            "board_hash": payload.get("board_hash"),
            "digest_hash": digest_hash,
            "plan_hash": plan_hash,
            "plan": plan,
            "themes": [{"theme": t["theme"], "stance": t["stance"],
                        "verdict": t.get("verdict"),
                        "confidence": t["confidence"],
                        "numeric_support": list(t["numeric_support"]),
                        "story_ids": t["story_ids"],
                        "tickers": [i["ticker"] for i in t["tickers"]]}
                       for t in result.themes],
            "universe": {k: list(v) for k, v in result.universe.items()},
            "roles": dict(result.roles),
            "labels": labels,
            "changes": list(result.changes),
            "pending": list(result.pending),
            "downgraded": list(result.downgraded),
            "rejected": list(result.rejected),
            "applied": False,
            "apply_error": None,
        }
        try:
            # intent lands before any disk write: a crash between apply and
            # audit would otherwise let a restart plan (and churn) a second time
            intent_id = self._append("arrangement_snapshot", snapshot, now,
                                     subject=sdate.isoformat())
        except Exception as exc:
            log.error("arrangement audit write failed before apply: %s", exc)
            self._record_run(kind, sdate, now, accepted=False,
                             reasons=["audit_write_failed"], digest_hash=digest_hash,
                             prompt_hash=prompt_hash, tokens=tokens,
                             model_tier=model_tier, plan_hash=plan_hash)
            return {"kind": kind, "error": "audit_write_failed"}

        applied = False
        apply_error = None
        if may_write(self._now(), kind, self._calendar):
            if self._apply is None:
                apply_error = "applier_unavailable"
            else:
                try:
                    self._apply(result.universe, labels)
                    applied = True
                except Exception as exc:
                    apply_error = str(exc)
                    log.warning("arrangement apply failed: %s", exc)
            try:
                self._append("arrangement_snapshot",
                             {**snapshot, "applied": applied,
                              "apply_error": apply_error},
                             now, subject=sdate.isoformat(), supersedes=intent_id)
            except Exception as exc:
                # the intent record stays resumable; never hide an applied
                # roster from the runtime behind a failed audit write
                log.error("arrangement audit write failed (applied=%s): %s",
                          applied, exc)
        elif kind == "freeze":
            # §8.8: past the hard deadline keep the prior plan; the miss must
            # leave an audit record and reach the operator as an alert
            apply_error = "write_window_closed"
            try:
                self._append("arrangement_snapshot",
                             {**snapshot, "applied": False,
                              "apply_error": apply_error},
                             now, subject=sdate.isoformat(), supersedes=intent_id)
            except Exception as exc:
                log.error("arrangement audit write failed (late): %s", exc)
        late = kind == "freeze" and apply_error == "write_window_closed"
        self._record_run(kind, sdate, now, accepted=not late,
                         reasons=["write_window_closed"] if late else [],
                         digest_hash=digest_hash, prompt_hash=prompt_hash,
                         tokens=tokens, model_tier=model_tier, plan_hash=plan_hash)
        return {"kind": kind, "session_date": sdate.isoformat(),
                "applied": applied, "apply_error": apply_error,
                "pending": len(result.pending), "changes": len(result.changes)}

    # -- context ------------------------------------------------------------------

    def _context(self, board: dict, pool: dict[str, dict], etf_nodes: dict,
                 prior: dict | None, held: set[str], sdate) -> dict | None:
        digest = board.get("story_digest") or {}
        stories = digest.get("stories") or []
        themes = board.get("themes") or {}
        sectors = board.get("sectors") or {}
        theme_ctx = {}
        for name, node in themes.items():
            verdict = theme_selectability(node)
            theme_ctx[name] = {
                "stance_hint": verdict,
                "rel_5d": node.get("rel_5d"), "rel_20d": node.get("rel_20d"),
                "breadth_up": node.get("breadth_up"),
                "news_strength": node.get("news_strength"),
                "tradable_members": list(node.get("tradable_members") or [])[:12],
            }
        ranked = sorted(
            (t for t, info in pool.items() if info.get("selectable")),
            key=lambda t: (-(pool[t].get("turnover_usd") or 0.0), t))
        etf_ctx = {t: {k: n.get(k) for k in
                       ("class", "primary_sector", "theme", "exposure", "inverse_of")}
                   for t, n in etf_nodes.items()}
        prior_ctx = None
        if prior is not None:
            prior_ctx = {
                "session_date": prior.get("session_date"),
                "universe": prior.get("universe"),
                "pending": prior.get("pending"),
                "themes": [{"theme": t.get("theme"), "stance": t.get("stance")}
                           for t in prior.get("themes") or []],
            }
        base = {
            "session_date": sdate.isoformat(),
            "as_of": board.get("as_of"),
            "regime": {k: (board.get("regime") or {}).get(k)
                       for k in ("label", "confidence", "states")},
            "macros": {t: {k: n.get(k) for k in ("last", "ret_1d", "ret_5d", "ret_20d")}
                       for t, n in (board.get("macros") or {}).items()},
            "sectors": {name: {k: n.get(k) for k in
                               ("rel_5d", "rel_20d", "breadth_up", "pct_above_ma20")}
                        for name, n in sectors.items()},
            "themes": theme_ctx,
            "etfs": etf_ctx,
            "held": sorted(held),
            "prior": prior_ctx,
            "quotas": {
                "etf_total": 20, "broad_etf": 5,
                "leveraged_min": int((self._cfg("etf_expression.leveraged", [3, 5]) or [3, 5])[0]),
                "leveraged_max": int((self._cfg("etf_expression.leveraged", [3, 5]) or [3, 5])[1]),
                "inverse_max": int(self._cfg("etf_expression.max_inverse_in_universe", 2)),
                "stocks": 60,
                "themes_min": int(self._cfg("themes_min", 2)),
                "themes_max": int(self._cfg("themes_max", 4)),
                "names_per_theme": [8, int(self._cfg("max_names_per_theme", 24))],
                "max_changes_per_day": int(self._cfg("max_changes_per_day", 10)),
            },
            "data_quality": board.get("data_quality"),
            "degraded": board.get("degraded"),
        }
        budget = max(4000, int(self._cfg("max_llm_tokens_per_run", 20_000)) * 3 // 5)
        for limit in (300, 200, 100):
            context = dict(base)
            context["stories"] = [{k: s.get(k) for k in
                                   ("story_id", "title", "signed_strength",
                                    "source_families", "themes", "tickers")}
                                  for s in stories[:30 if limit == 300 else 15]]
            context["pool"] = [{"ticker": t, "sector": pool[t].get("sector"),
                                "plate": pool[t].get("plate"),
                                "range_pct": pool[t].get("range_pct"),
                                "rel_5d": pool[t].get("rel_5d"),
                                "turnover_usd": pool[t].get("turnover_usd")}
                               for t in ranked[:limit]]
            if estimate_tokens(json.dumps(context, default=str)) <= budget:
                return context
        return None

    def _labels(self, result, pool: dict[str, dict], etf_nodes: dict,
                existing: dict[str, dict]) -> dict:
        theme_of: dict[str, str] = {}
        for theme in result.themes:
            for item in theme["tickers"]:
                theme_of.setdefault(item["ticker"], theme["theme"])
        labels: dict[str, dict] = {}
        for tickers in result.universe.values():
            for ticker in tickers:
                node = etf_nodes.get(ticker)
                if node is not None:
                    sector = str(node.get("sector") or node.get("primary_sector")
                                 or "broad_market")
                    label = {"sector": sector}
                    if node.get("theme"):
                        label["theme"] = node["theme"]
                else:
                    info = pool.get(ticker) or {}
                    if info.get("sector"):
                        label = {"sector": info["sector"]}
                        prior_label = existing.get(ticker) or {}
                        if not theme_of.get(ticker) and prior_label.get("theme"):
                            label["theme"] = prior_label["theme"]
                    elif ticker in existing:
                        label = dict(existing[ticker])  # held name outside the screen
                    else:
                        label = {"sector": "unknown"}
                    if theme_of.get(ticker):
                        label["theme"] = theme_of[ticker]
                labels[ticker] = label
        return labels

    def _baskets_values(self) -> dict:
        try:
            return self._values_source() or {}
        except Exception as exc:
            log.warning("cannot read baskets values: %s", exc)
            return {}

    @staticmethod
    def _read_baskets() -> dict:
        return yaml.safe_load(DEFAULT_BASKETS_PATH.read_text(encoding="utf-8")) or {}

    # -- store --------------------------------------------------------------------

    def _resume_apply(self, prior: dict, prior_id: str, kind: str, sdate,
                      now: datetime) -> dict:
        """A freeze intent was stored but never confirmed applied (crash, or a
        failed audit follow-up). Replaying the same roster is idempotent; it
        never re-plans, so no second churn batch can land in one session."""
        if not may_write(self._now(), kind, self._calendar):
            self._record_run(kind, sdate, now, accepted=True,
                             digest_hash=prior.get("digest_hash"),
                             plan_hash=prior.get("plan_hash"),
                             reasons=["already_planned"])
            return {"kind": kind, "skipped": "already_planned"}
        universe = {k: list(v) for k, v in (prior.get("universe") or {}).items()}
        labels = {t: dict(n) for t, n in (prior.get("labels") or {}).items()}
        applied = False
        apply_error = None
        if self._apply is None:
            apply_error = "applier_unavailable"
        else:
            try:
                self._apply(universe, labels)
                applied = True
            except Exception as exc:
                apply_error = str(exc)
                log.warning("arrangement resumed apply failed: %s", exc)
        try:
            self._append("arrangement_snapshot",
                         {**prior, "kind": kind, "applied": applied,
                          "apply_error": apply_error, "resumed": True},
                         now, subject=sdate.isoformat(), supersedes=prior_id)
        except Exception as exc:
            log.error("arrangement audit write failed (resumed, applied=%s): %s",
                      applied, exc)
        self._record_run(kind, sdate, now, accepted=applied,
                         reasons=[] if applied else ["apply_failed"],
                         digest_hash=prior.get("digest_hash"),
                         plan_hash=prior.get("plan_hash"))
        return {"kind": kind, "session_date": sdate.isoformat(),
                "applied": applied, "apply_error": apply_error, "resumed": True}

    def _latest_snapshot_record(self):
        rows = self._store.query(type="arrangement_snapshot", limit=1)
        return rows[0] if rows else None

    def _latest_snapshot(self) -> dict | None:
        rec = self._latest_snapshot_record()
        return dict(rec.payload) if rec is not None else None

    def _sensor_record_id(self) -> str | None:
        rows = self._store.query(type="sensor_snapshot", limit=1)
        return rows[0].id if rows else None

    def _reject(self, sdate, kind: str, now: datetime, *, reason: str,
                digest_hash: str | None, plan_hash: str | None) -> None:
        self._append("arrangement_rejection", {
            "session_date": sdate.isoformat(), "kind": kind,
            "reason": reason, "digest_hash": digest_hash,
            "plan_hash": plan_hash,
        }, now, subject=sdate.isoformat())

    def _record_run(self, kind: str, sdate, now: datetime, *, accepted: bool,
                    reasons: list[str], digest_hash: str | None = None,
                    prompt_hash: str | None = None, tokens: int = 0,
                    model_tier: str | None = None,
                    plan_hash: str | None = None) -> None:
        self._append("arrangement_run", {
            "session_date": sdate.isoformat(), "kind": kind,
            "accepted": accepted, "reasons": list(reasons),
            "digest_hash": digest_hash, "prompt_hash": prompt_hash,
            "plan_hash": plan_hash, "tokens": tokens, "model_tier": model_tier,
        }, now, subject=sdate.isoformat())

    def _append(self, type: str, payload: dict, now: datetime, *, subject: str,
                supersedes: str | None = None) -> str:
        attempts = max(1, int(self._config.get(
            "arrangement.store_lock_alert_attempts", 3)))
        for attempt in range(attempts):
            try:
                return self._store.append(type, payload, producer="arrangement",
                                          effective_at=now, subject=subject,
                                          supersedes=supersedes)
            except sqlite3.OperationalError as exc:
                if attempt == attempts - 1:
                    log.error("store locked %d times writing %s: %s", attempts, type, exc)
                    raise
                time.sleep(0.5 * (2 ** attempt))
        raise AssertionError("unreachable")
