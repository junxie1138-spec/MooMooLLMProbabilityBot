"""Laya — Stage 1 admission gate + retrieval index (PRD §2, plan S6).

Fully local and deterministic: same input ⇒ same output, no LLM, no
sentiment/relevance/priority/trading decisions (those are Stage 2 and §6).
Gate failures stay stored as raw evidence but are never interpreted.
Hints passed to Stage 2 are explicitly non-authoritative.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable

from .clock import now_utc, parse_utc
from .config import ConfigSnapshot
from .store.retrieval import jaccard, record_text, shingles
from .store.store import EvidenceStore, Record

log = logging.getLogger(__name__)

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]


class Laya:
    def __init__(self, config: ConfigSnapshot, *,
                 tickers: list[str] | Callable[[], list[str]] | None = None):
        # short all-caps aliases are ticker symbols (MU, NVDA): case-sensitive
        # so prose like "the mu variant" doesn't match; name aliases stay insensitive
        self._entity_res: dict[str, list[tuple[str, re.Pattern]]] = {
            ticker: [(alias, re.compile(
                r"\b" + r"\s+".join(re.escape(w) for w in alias.split()) + r"\b",
                0 if alias.isupper() and len(alias) <= 5 else re.IGNORECASE))
                for alias in aliases]
            for ticker, aliases in config.get("laya.entities", {}).items()
        }
        # live tradeable universe (baskets + held) covers names the static
        # entity list never names; discovery rotates that pool daily
        self._tickers = tickers
        self._extra_res: dict[str, list[tuple[str, re.Pattern]]] = {}
        self._extra_for: tuple[str, ...] | None = None
        self._keyword_res: dict[str, list[tuple[str, re.Pattern]]] = {
            category: [(kw, re.compile(r"\b" + re.escape(kw) + r"\b", re.IGNORECASE))
                       for kw in keywords]
            for category, keywords in config.get("laya.category_keywords", {}).items()
        }
        self._high_reliability = set(config.get("laya.high_reliability_sources", []))
        self.escalation_hours = config.get("laya.laya_escalation_hours", 8)

    # -- Job A: deterministic extraction + admission ---------------------------

    def _entity_patterns(self) -> dict[str, list[tuple[str, re.Pattern]]]:
        """Configured aliases plus a bare-symbol fallback for every tradeable
        name the static list does not cover."""
        if self._tickers is None:
            return self._entity_res
        current = tuple(self._tickers() if callable(self._tickers) else self._tickers)
        if current != self._extra_for:
            self._extra_res = {
                t: [(t, re.compile(r"\b" + re.escape(t) + r"\b", 0))]
                for t in current if t not in self._entity_res}
            self._extra_for = current
        return {**self._entity_res, **self._extra_res}

    def extract(self, title: str, text: str) -> dict[str, Any]:
        body = f"{title}. {text}" if title else text
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        body = re.sub(r"\s+", " ", body)
        sentences = _sentences(body)
        entity_matches: dict[str, list[str]] = {}
        keyword_matches: dict[str, list[str]] = {}
        matched: list[str] = []
        matched_idx: set[int] = set()
        entity_patterns = self._entity_patterns()
        for i, sentence in enumerate(sentences):
            hit = False
            for ticker, patterns in entity_patterns.items():
                aliases = sorted({alias for alias, pat in patterns if pat.search(sentence)})
                if aliases:
                    entity_matches.setdefault(ticker, []).extend(
                        a for a in aliases if a not in entity_matches[ticker])
                    hit = True
            for category, patterns in self._keyword_res.items():
                kws = sorted({kw for kw, pat in patterns if pat.search(sentence)})
                if kws:
                    keyword_matches.setdefault(category, []).extend(
                        k for k in kws if k not in keyword_matches[category])
                    hit = True
            if hit:
                matched.append(sentence)
                matched_idx.add(i)
        context: list[str] = []
        for i in sorted(matched_idx):
            for j in (i - 1, i + 1):
                if 0 <= j < len(sentences) and j not in matched_idx:
                    neighbor = sentences[j]
                    if neighbor not in context:
                        context.append(neighbor)
        return {
            "entities": sorted(entity_matches),
            "entity_matches": {t: sorted(entity_matches[t]) for t in sorted(entity_matches)},
            "keywords": {c: sorted(keyword_matches[c]) for c in sorted(keyword_matches)},
            "topics": sorted(keyword_matches),
            "matched_sentences": matched,
            "context": context,
        }

    def admit(self, item_payload: dict[str, Any], extraction: dict[str, Any]) -> tuple[bool, str]:
        if not extraction["entities"]:
            return False, "no configured entity match"
        if extraction["topics"]:
            return True, "entity match + category keyword hit"
        if item_payload.get("source") in self._high_reliability:
            return True, "entity match + high-reliability source"
        return False, "entity match but no keyword hit and source not high-reliability"

    def process(self, store: EvidenceStore, rec: Record) -> str:
        """Extract + gate one stored feed item; append the extraction record.
        Admitted items get non-authoritative hints; failures are never interpreted."""
        p = rec.payload
        text = str(p.get("normalized") or p.get("text", ""))
        extraction = self.extract(str(p.get("title", "")), text)
        admitted, reason = self.admit(p, extraction)
        hints = None
        if admitted:
            hints = {"title": p.get("title", ""),
                     "matched_sentences": extraction["matched_sentences"],
                     "context": extraction["context"],
                     "authoritative": False}
        payload = {"source_item_id": rec.id, "admitted": admitted, "reason": reason,
                   "tickers": extraction["entities"],
                   "entities": extraction["entities"],
                   "entity_matches": extraction["entity_matches"],
                   "keywords": extraction["keywords"],
                   "topics": extraction["topics"],
                   "hints": hints}
        return store.append(
            "extraction", payload, producer="laya", subject=rec.id,
            effective_at=rec.effective_at,
            links=[{"rel": "source", "id": rec.id}],
        )

    # -- coverage monitoring ----------------------------------------------------

    def coverage_warnings(self, store: EvidenceStore, tickers: list[str],
                          feed_health: dict[str, dict], *,
                          now: datetime | None = None) -> list[str]:
        """A ticker with zero admissions for escalation_hours while its feeds
        were active is a mis-tuned gate, not a quiet market (§2)."""
        now = now or now_utc()
        since = now - timedelta(hours=self.escalation_hours)
        # shortcut: activity is global per-feed, not per-ticker (S5 health shape);
        # per-ticker feed attribution is the upgrade path
        feeds_active = any(h.get("last_success") and parse_utc(h["last_success"]) >= since
                           for h in feed_health.values())
        if not feeds_active:
            return []
        if not any(rec.recorded_at >= since
                   for rec in store.query(type="feed_item", limit=10000)):
            return []
        admitted_tickers: set[str] = set()
        for rec in store.query(type="extraction", limit=10000):
            if rec.recorded_at >= since and rec.payload.get("admitted"):
                admitted_tickers.update(rec.payload.get("tickers", []))
        warnings = [t for t in tickers if t not in admitted_tickers]
        for t in warnings:
            log.warning("laya coverage warning: %s admitted zero items in %sh "
                        "while feeds were active", t, self.escalation_hours)
        return warnings


# -- Job B: retrieval index ------------------------------------------------------


class LayaIndex:
    """Deterministic index over stored evidence: entities, keywords, topics,
    source, ticker, time. Implements S3's SimilarityIndex protocol; rebuilt
    from the store on each query so it can never go stale (paper-scale volume).
    """

    def _features(self, store: EvidenceStore, rec: Record) -> dict[str, Any]:
        p = rec.payload
        extraction = store.latest("extraction", subject=rec.id)
        if extraction is not None:
            e = extraction.payload
            entities = set(e.get("entities", []))
            return {"entities": entities,
                    "keywords": {kw for kws in e.get("keywords", {}).values() for kw in kws},
                    "topics": set(e.get("topics", [])),
                    "source": p.get("source", ""),
                    "tickers": set(p.get("tickers", [])) | entities}
        tickers = set(p.get("tickers", []))
        return {"entities": tickers, "keywords": set(), "topics": set(),
                "source": p.get("source", ""), "tickers": tickers}

    def search(self, store: EvidenceStore, *, entity: str | None = None,
               keyword: str | None = None, topic: str | None = None,
               source: str | None = None, ticker: str | None = None,
               since: datetime | None = None, until: datetime | None = None,
               limit: int = 50) -> list[dict[str, Any]]:
        out = []
        for rec in store.query(type="feed_item", since=since, until=until, limit=10000):
            f = self._features(store, rec)
            if entity is not None and entity not in f["entities"]:
                continue
            if keyword is not None and not any(
                    re.search(r"\b" + re.escape(keyword) + r"\b", kw, re.IGNORECASE)
                    for kw in f["keywords"]):
                continue
            if topic is not None and topic not in f["topics"]:
                continue
            if source is not None and f["source"] != source:
                continue
            if ticker is not None and ticker not in f["tickers"]:
                continue
            out.append(rec)
        out.sort(key=lambda r: (r.effective_at, r.id), reverse=True)
        return [r.as_dict() for r in out[:limit]]

    def similar(self, store: EvidenceStore, rec: Record, limit: int) -> list[tuple[Record, float]]:
        """Laya similarity combines text-shingle and index-feature Jaccard (0.5 each)."""
        target_text = shingles(record_text(rec))
        target_f = self._features(store, rec)
        target_features = target_f["entities"] | target_f["keywords"] | target_f["topics"]
        scored: list[tuple[Record, float]] = []
        for cand in store.query(type="feed_item", limit=10000):
            if cand.id == rec.id:
                continue
            cand_f = self._features(store, cand)
            cand_features = cand_f["entities"] | cand_f["keywords"] | cand_f["topics"]
            text_score = jaccard(target_text, shingles(record_text(cand)))
            feature_score = jaccard(target_features, cand_features)
            score = 0.5 * text_score + 0.5 * feature_score
            if score > 0.0:
                scored.append((cand, score))
        scored.sort(key=lambda pair: (-pair[1], pair[0].id))
        return scored[:limit]