"""QCA dispatch client + Stage-2 interpretation (PRD §2/§7/§14, plan S8).

Budgets are independent allowances (§14): transport retries, one schema
repair, and (in S12) one critic revision never consume each other. Fan-out
bounds are enforced here in application code, never by prompt: children
interpret only, depth 1, fixed evidence budget + hard timeout each.

shortcut: the default transport is unconfigured (abstain path) — live QCA HTTP
wiring is opt-in via runtime.build_live; tests use a scripted transport.
The client never reads Secrets: credentials/account ids cannot enter context.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from .clock import now_utc, parse_utc
from .config import ConfigSnapshot
from .feeds import default_http_get
from .laya import Laya
from .store.schemas import Interpretation, SchemaError, coerce_relevance
from .store.store import EvidenceStore, Record

log = logging.getLogger(__name__)

HttpGet = Callable[..., bytes]


class AgentError(Exception):
    pass


def estimate_tokens(text: str) -> int:
    # shortcut: chars/4 approximation; swap for a real tokenizer if budget
    # precision matters — the bounds stay enforced either way
    return max(1, len(text) // 4)


class BudgetLedger:
    """Shared daily/monthly token ledger (§12). In-memory counters; per-record
    token_usage payloads are the persisted audit trail."""

    def __init__(self, config: ConfigSnapshot, *, now: Callable[[], datetime] = now_utc):
        self._daily = config.get("budgets.daily_token_budget", 2_000_000)
        self._monthly = config.get("budgets.monthly_token_budget", 30_000_000)
        self._now = now
        self._day: Any = None
        self._month: Any = None
        self.day_spent = 0
        self.month_spent = 0
        self.total_spent = 0  # monotonic; never resets on rollover

    def _roll(self) -> None:
        now = self._now()
        if self._day != now.date():
            self._day = now.date()
            self.day_spent = 0
        if self._month != (now.year, now.month):
            self._month = (now.year, now.month)
            self.month_spent = 0

    def debit(self, tokens: int) -> None:
        self._roll()
        self.day_spent += tokens
        self.month_spent += tokens
        self.total_spent += tokens

    def remaining(self) -> int:
        self._roll()
        return min(self._daily - self.day_spent, self._monthly - self.month_spent)

    def fraction_used(self) -> float:
        self._roll()
        return max(self.day_spent / self._daily, self.month_spent / self._monthly)


class AgentTransport(Protocol):
    def dispatch(self, role: str, task: str, context: dict[str, Any],
                 timeout: float) -> tuple[dict[str, Any], int]:
        """Returns (structured result, tokens used). Raises AgentError on
        timeout/error. Implementations must not log or echo credentials."""
        ...


class UnconfiguredTransport:
    def dispatch(self, role, task, context, timeout):
        raise AgentError("QCA transport not configured")


class QcaClient:
    def __init__(self, transport: AgentTransport, ledger: BudgetLedger, *,
                 retries: int = 2, keepalive: Callable[[], None] | None = None):
        self._transport = transport
        self.ledger = ledger
        self._retries = retries
        # Agent waits run for minutes inside the synchronous tick; refreshing
        # the portfolio snapshot between attempts keeps quote gaps bounded.
        self.keepalive = keepalive

    def dispatch(self, role: str, task: str, context: dict[str, Any], *,
                 timeout: float) -> dict[str, Any]:
        """Hard timeout per attempt; `retries` retries then AgentError (abstain)."""
        last: Exception | None = None
        for _ in range(self._retries + 1):
            if self.ledger.remaining() <= 0:
                raise AgentError("token budget exhausted")
            if self.keepalive is not None:
                self.keepalive()
            try:
                result, usage = self._transport.dispatch(role, task, context, timeout)
                self.ledger.debit(usage)
                return result
            except AgentError as exc:
                last = exc
                log.warning("agent %s attempt failed: %s", role, exc)
        raise AgentError(f"agent {role} failed after {self._retries + 1} attempts: {last}")


# -- length handling: paragraph-boundary chunks, never silent truncation -------


def _atomic_units(text: str, max_tokens: int) -> list[tuple[int, int, str]]:
    units: list[tuple[int, int, str]] = []
    pos = 0
    for para in text.split("\n\n"):
        start = pos
        pos += len(para) + 2
        if estimate_tokens(para) <= max_tokens:
            if para.strip():
                units.append((start, start + len(para), para))
            continue
        # oversized paragraph: split on sentences, then hard slices; capture
        # separators so offsets advance by exact part lengths (any whitespace run)
        sent_pos = start
        for sent in re.split(r"((?<=[.!?])\s+)", para):
            s_start = sent_pos
            sent_pos += len(sent)
            if not sent.strip():
                continue
            if estimate_tokens(sent) <= max_tokens:
                units.append((s_start, s_start + len(sent), sent))
            else:
                width = max_tokens * 4
                for i in range(0, len(sent), width):
                    piece = sent[i:i + width]
                    units.append((s_start + i, s_start + i + len(piece), piece))
    return units


def chunk_text(text: str, max_tokens: int) -> list[dict[str, Any]]:
    if estimate_tokens(text) <= max_tokens:
        return [{"chunk": 0, "start": 0, "end": len(text), "text": text}]
    chunks: list[dict[str, Any]] = []
    cur: list[tuple[int, int, str]] = []
    cur_tokens = 0
    for start, end, piece in _atomic_units(text, max_tokens):
        t = estimate_tokens(piece)
        if cur and cur_tokens + t > max_tokens:
            chunks.append(_merge_units(cur, len(chunks), text))
            cur, cur_tokens = [], 0
        cur.append((start, end, piece))
        cur_tokens += t
    if cur:
        chunks.append(_merge_units(cur, len(chunks), text))
    return chunks


def _merge_units(units: list[tuple[int, int, str]], idx: int, text: str) -> dict[str, Any]:
    # verbatim by construction: the chunk is exactly the cited source span
    return {"chunk": idx, "start": units[0][0], "end": units[-1][1],
            "text": text[units[0][0]:units[-1][1]]}


def reduce_chunks(results: list[dict[str, Any]], chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic merge of per-chunk interpretations into one record.
    Same inputs ⇒ same output; supporting_evidence cites chunk offsets.

    Aggregation rules: relevance is the MAXIMUM valid chunk relevance (the
    strongest chunk's reading survives; over legacy bools this is exactly the
    previous `any()`), and event_time is the EARLIEST valid chunk event_time
    (all chunks describe one item, so the first reported time wins; ties keep
    chunk order). Unparseable event_times are skipped, never guessed.
    """
    active = [(c, r) for c, r in zip(chunks, results) if not r.get("abstain")]
    if not active:
        return {"abstain": True, "relevant": 0.0, "sentiment": "neutral",
                "category": "other", "thesis_impact": "no_effect", "importance": 0.0,
                "uncertainty": 1.0, "supporting_evidence": [], "chunk_offsets": [],
                "event_time": None, "reasoning_summary": "all chunks abstained"}
    sentiments: dict[str, int] = {}
    for _, r in active:
        sentiments[r["sentiment"]] = sentiments.get(r["sentiment"], 0) + 1
    top = max(sentiments.values())
    winners = [s for s, n in sentiments.items() if n == top]
    sentiment = winners[0] if len(winners) == 1 else "neutral"
    best = max(active, key=lambda cr: (cr[1]["importance"], -cr[0]["chunk"]))
    impacts = {r["thesis_impact"] for _, r in active}
    impact = ("contradicts" if "contradicts" in impacts
              else "supports" if "supports" in impacts else "no_effect")
    evidence: list[str] = []
    offsets: list[dict] = []
    for c, r in active:
        quotes = list(r.get("supporting_evidence", []))
        evidence.extend(quotes)
        offsets.append({"chunk": c["chunk"], "start": c["start"], "end": c["end"],
                        "quotes": quotes})
    event_time: str | None = None
    earliest: datetime | None = None
    for _, r in active:
        raw = r.get("event_time")
        if not raw:
            continue
        try:
            parsed = parse_utc(raw)
        except (ValueError, TypeError):
            continue
        if earliest is None or parsed < earliest:
            earliest, event_time = parsed, raw
    return {
        "abstain": False,
        "relevant": max(coerce_relevance(r["relevant"]) for _, r in active),
        "sentiment": sentiment,
        "category": best[1]["category"],
        "thesis_impact": impact,
        "importance": max(r["importance"] for _, r in active),
        "uncertainty": max(r["uncertainty"] for _, r in active),
        "supporting_evidence": evidence,
        "chunk_offsets": offsets,
        "event_time": event_time,
        "reasoning_summary": " ".join(r["reasoning_summary"] for _, r in active),
    }


class InterpretationWorker:
    def __init__(self, config: ConfigSnapshot, client: QcaClient, store: EvidenceStore,
                 *, http_get: HttpGet = default_http_get,
                 now: Callable[[], datetime] = now_utc,
                 laya: Laya | None = None,
                 macro_context: Callable[[], dict | None] | None = None):
        self._config = config
        self._client = client
        self._store = store
        self._http = http_get
        self._now = now
        self._laya = laya
        self._macro_context = macro_context
        self._max_tokens = config.get("interpretation.interpret_max_tokens", 4000)
        self._timeout = config.get("budgets.agent_timeout_seconds", 180)
        self._repairs = config.get("budgets.schema_repairs", 1)

    # -- single item -----------------------------------------------------------

    def interpret_item(self, rec: Record, *, batch_id: str | None = None,
                       timeout: float | None = None,
                       token_cap: int | None = None) -> str | None:
        """Interpret one admitted feed item; returns the interpretation record
        id, or None when the item was never admitted (gate failures stay raw)."""
        # resolve to the latest non-superseded record so re-triggering an
        # already-superseded original neither crashes nor silently no-ops
        if rec.subject is not None:
            resolved = self._store.latest("feed_item", subject=rec.subject)
            if resolved is not None:
                rec = resolved
        extraction = self._store.latest("extraction", subject=rec.id)
        # full-text records inherit the original item's admission; walk the
        # rel=source chain when the local extraction is missing OR non-admitted
        # (laya may reject fetched filing text the metadata gate admitted)
        cur = rec
        while extraction is None or not extraction.payload.get("admitted"):
            src = next((l["id"] for l in cur.links if l["rel"] == "source"), None)
            if src is None:
                break
            cur = self._store.get(src)
            if cur is None:
                break
            extraction = self._store.latest("extraction", subject=src)
        if extraction is None or not extraction.payload.get("admitted"):
            return None
        p = rec.payload
        # chunk the RAW text: normalized collapses paragraph breaks, and
        # chunk offsets must be verbatim spans of the cited source
        text = str(p.get("text") or p.get("normalized", ""))
        source_item_id = rec.id
        if p.get("event_type") == "filing" and p.get("url"):
            # S5 stores filing metadata + URL only; full text fetched on demand.
            try:
                doc = self._http(p["url"]).decode("utf-8", errors="replace")
            except Exception as exc:
                log.error("filing text fetch failed for %s: %s — abstain", rec.id, exc)
                return self._append_abstain(rec, extraction.id, batch_id,
                                            f"filing text unavailable: {exc}")
            payload = {**p, "text": doc, "normalized": re.sub(r"\s+", " ", doc).strip()}
            source_item_id = self._store.append(
                "feed_item", payload, producer="interpretation_worker",
                effective_at=rec.effective_at, subject=rec.subject,
                supersedes=rec.id, links=[{"rel": "source", "id": rec.id}],
            )
            if self._laya is not None:
                self._laya.process(self._store, self._store.get(source_item_id))
            text = doc

        hints = extraction.payload.get("hints") or {}
        tickers = p.get("tickers") or extraction.payload.get("tickers") or []
        ticker = tickers[0] if tickers else ""
        chunks = chunk_text(text, self._max_tokens)
        results: list[dict[str, Any]] = []
        spent = 0
        for chunk in chunks:
            if token_cap is not None and spent >= token_cap:
                log.warning("batch token budget exhausted — item %s deferred", rec.id)
                return self._append_abstain(rec, extraction.id, batch_id,
                                            "batch token budget exhausted", tokens=spent)
            before = self._ledger_spent()
            fields, failure = self._dispatch_interpretation(
                chunk["text"], hints, ticker, timeout or self._timeout)
            spent += self._ledger_spent() - before
            if failure is not None:
                return self._append_abstain(rec, extraction.id, batch_id, failure,
                                            source_item_id=source_item_id, tokens=spent)
            results.append(fields)
        merged = (results[0] if len(chunks) == 1
                  else reduce_chunks(results, chunks))
        return self._append_interpretation(
            merged, ticker, source_item_id, extraction.id, p.get("source", "unknown"),
            batch_id, spent, chunk_offsets=merged.get("chunk_offsets") if len(chunks) > 1 else None)

    def _ledger_spent(self) -> int:
        return self._client.ledger.total_spent

    def _dispatch_interpretation(self, text: str, hints: dict, ticker: str,
                                 timeout: float) -> tuple[dict, str | None]:
        """One interpretation with independent retry and repair budgets.
        Returns (fields, failure_reason)."""
        context = {"article": text, "laya_hints": hints, "ticker": ticker,
                   "hints_authoritative": False}
        if self._macro_context is not None:
            macro = self._macro_context()
            if macro:
                context["macro_context"] = macro
        try:
            raw = self._client.dispatch("interpretation", "interpret", context,
                                        timeout=timeout)
        except AgentError as exc:
            return {}, f"agent failed: {exc}"
        for attempt in range(self._repairs + 1):
            fields, err = _coerce_interpretation(raw, ticker)
            if err is None:
                return fields, None
            if attempt >= self._repairs:
                return {}, f"invalid output after repair: {err}"
            try:
                raw = self._client.dispatch(
                    "interpretation", "repair",
                    {**context, "invalid_output": raw, "validation_error": err},
                    timeout=timeout)
            except AgentError as exc:
                return {}, f"repair failed: {exc}"
        return {}, "invalid output"

    # -- batch with bounded fan-out ---------------------------------------------

    def interpret_batch(self, recs: list[Record], *, backlog: int | None = None,
                        fanout_cap: int | None = None) -> list[str]:
        """Fan-out when backlog > threshold or a macro item affects >= 3 tickers.
        Bounds are application-enforced: <= enrich_fanout children, depth 1
        (children never fan out), fixed per-child token budget + hard timeout."""
        backlog = len(recs) if backlog is None else backlog
        threshold = self._config.get("interpretation.enrich_backlog_threshold", 20)
        macro_min = self._config.get("interpretation.macro_fanout_min_tickers", 3)
        fanout = self._config.get("interpretation.enrich_fanout", 4)
        if fanout_cap is not None:
            fanout = min(fanout, fanout_cap)
        wide_macro = any(r.payload.get("event_type") == "macro"
                         and len(r.payload.get("tickers", [])) >= macro_min for r in recs)
        if not (backlog > threshold or wide_macro) or fanout <= 1 or not recs:
            out = []
            for rec in recs:
                rid = self.interpret_item(rec)
                if rid:
                    out.append(rid)
            return out

        batch_id = "batch-" + hashlib.sha256(
            ",".join(sorted(r.id for r in recs)).encode()).hexdigest()[:12]
        n_children = min(fanout, len(recs))
        child_timeout = self._config.get("interpretation.child_timeout_seconds", 120)
        child_budget = self._config.get("interpretation.batch_token_budget", 100_000) // n_children
        out: list[str] = []
        for i in range(n_children):
            group = recs[i::n_children]  # round-robin: deterministic partition
            spent = 0
            for rec in group:
                # §7 bounds are app-enforced: never start an item whose
                # estimated cost would overshoot the child's remaining budget
                est = estimate_tokens(str(rec.payload.get("text")
                                          or rec.payload.get("normalized", "")))
                if spent + est > child_budget:
                    log.warning("child %s of %s token budget — item %s deferred",
                                i, batch_id, rec.id)
                    break
                before = self._ledger_spent()
                rid = self.interpret_item(rec, batch_id=batch_id, timeout=child_timeout,
                                          token_cap=child_budget - spent)
                spent += self._ledger_spent() - before
                if rid:
                    out.append(rid)
        return out

    # -- record writers ----------------------------------------------------------

    def _append_interpretation(self, fields: dict, ticker: str, source_item_id: str,
                               extraction_id: str, source: str, batch_id: str | None,
                               tokens: int, *, chunk_offsets: list[dict] | None = None) -> str:
        interp = Interpretation(
            ticker=ticker, relevant=fields["relevant"], sentiment=fields["sentiment"],
            category=fields["category"], thesis_impact=fields["thesis_impact"],
            importance=float(fields["importance"]),
            supporting_evidence=list(fields.get("supporting_evidence", [])),
            uncertainty=float(fields["uncertainty"]), abstain=bool(fields["abstain"]),
            reasoning_summary=str(fields.get("reasoning_summary", "")),
            source_item_id=source_item_id, extraction_id=extraction_id,
            chunk_offsets=chunk_offsets, event_time=fields.get("event_time"),
        )
        payload = interp.to_payload()
        payload.update({"source": source, "token_usage": tokens})
        if batch_id:
            payload["parent_batch_id"] = batch_id
        links = [{"rel": "source", "id": source_item_id},
                 {"rel": "extraction", "id": extraction_id}]
        return self._store.append(
            "interpretation", payload, producer="interpretation_worker",
            subject=source_item_id, recorded_at=self._now(), links=links,
        )

    def _append_abstain(self, rec: Record, extraction_id: str | None,
                        batch_id: str | None, reason: str, *,
                        source_item_id: str | None = None, tokens: int = 0) -> str:
        log.warning("interpretation abstain for %s: %s", rec.id, reason)
        p = rec.payload
        tickers = p.get("tickers") or []
        fields = {"relevant": 0.0, "sentiment": "neutral", "category": "other",
                  "thesis_impact": "no_effect", "importance": 0.0, "uncertainty": 1.0,
                  "abstain": True, "supporting_evidence": [], "event_time": None,
                  "reasoning_summary": f"abstained: {reason}"}
        return self._append_interpretation(
            fields, tickers[0] if tickers else "", source_item_id or rec.id,
            extraction_id or "", p.get("source", "unknown"), batch_id, tokens)


def _coerce_interpretation(raw: Any, ticker: str) -> tuple[dict, str | None]:
    if not isinstance(raw, dict):
        return {}, "output is not an object"
    fields = {k: raw.get(k) for k in (
        "relevant", "sentiment", "category", "thesis_impact", "importance",
        "supporting_evidence", "uncertainty", "abstain", "reasoning_summary",
        "event_time")}
    if fields["supporting_evidence"] is None:
        fields["supporting_evidence"] = []
    if fields["reasoning_summary"] is None:
        fields["reasoning_summary"] = ""
    try:
        Interpretation(ticker=ticker or "UNKNOWN", source_item_id="pending",
                       **fields).validate()
    except (SchemaError, TypeError) as exc:
        return {}, str(exc)
    return fields, None