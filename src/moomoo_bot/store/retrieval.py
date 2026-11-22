"""Retrieval contract (§3): agents query through tools, never scan the store.

`similar_evidence` defaults to 5-word-shingle Jaccard; the Laya index (S6)
plugs in via the SimilarityIndex protocol without changing callers.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Protocol

from .store import EvidenceStore, Record

_TOKEN_RE = re.compile(r"[a-z0-9']+")


def shingles(text: str, n: int = 5) -> frozenset[tuple[str, ...]]:
    tokens = _TOKEN_RE.findall(text.lower())
    if len(tokens) < n:
        return frozenset({tuple(tokens)}) if tokens else frozenset()
    return frozenset(tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1))


def jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _text_similarity(a: str, b: str) -> float:
    a_tokens = _TOKEN_RE.findall(a.lower())
    b_tokens = _TOKEN_RE.findall(b.lower())
    # texts too short for a 5-shingle carry no shingle signal; compare unigrams
    if len(a_tokens) < 5 or len(b_tokens) < 5:
        return jaccard(frozenset(a_tokens), frozenset(b_tokens))
    return jaccard(shingles(a), shingles(b))


def record_text(rec: Record) -> str:
    p = rec.payload
    parts = [str(p.get("title", "")), str(p.get("lede", "")),
             str(p.get("text", "")), str(p.get("normalized", ""))]
    return " ".join(part for part in parts if part)


class SimilarityIndex(Protocol):
    """S6's Laya index implements this; the shingle default below is fallback."""

    def similar(self, store: EvidenceStore, rec: Record, limit: int) -> list[tuple[Record, float]]:
        ...


class ShingleIndex:
    def similar(self, store: EvidenceStore, rec: Record, limit: int) -> list[tuple[Record, float]]:
        target_text = record_text(rec)
        if not _TOKEN_RE.search(target_text.lower()):
            return []
        scored: list[tuple[Record, float]] = []
        for cand in store.query(type="feed_item", limit=10000):
            if cand.id == rec.id:
                continue
            score = _text_similarity(target_text, record_text(cand))
            if score > 0.0:
                scored.append((cand, score))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]


_default_index = ShingleIndex()


def _admission_verdicts(store: EvidenceStore,
                        as_of: datetime | None = None) -> dict[str, bool]:
    """Latest Laya verdict per source item. Only an explicit rejection hides an
    item: records that were never gated (pre-existing data, direct appends)
    stay visible."""
    verdicts: dict[str, bool] = {}
    for rec in store.query(type="extraction", as_of=as_of, limit=10000):
        sid = rec.payload.get("source_item_id")
        if sid is not None and "admitted" in rec.payload and sid not in verdicts:
            verdicts[str(sid)] = bool(rec.payload["admitted"])
    return verdicts


def search_evidence(
    store: EvidenceStore,
    ticker: str | None = None,
    entity: str | None = None,
    keyword: str | None = None,
    category: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    as_of: datetime | None = None,
    types: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[Record] = []
    for rtype in (types or ("feed_item", "extraction", "interpretation",
                            "feature_snapshot", "risk_observation")):
        candidates.extend(store.query(type=rtype, since=since, until=until,
                                      as_of=as_of, limit=10000))
    # A gate-rejected item must not reach agents at all: the soak critic killed
    # both proposals over "unadmitted evidence" the research agent cited.
    verdicts = _admission_verdicts(store, as_of=as_of)
    out: list[Record] = []
    for rec in candidates:
        p = rec.payload
        if rec.type == "feed_item" and verdicts.get(rec.id) is False:
            continue
        if rec.type == "extraction" and p.get("admitted") is False:
            continue
        if rec.type == "extraction" and p.get("kind") == "forecast_review_notes":
            # dream audit record, not evidence: it carries historical note IDs
            continue
        if ticker is not None:
            tickers = p.get("tickers") or ([p["ticker"]] if p.get("ticker") else [])
            if ticker not in tickers:
                continue
        if entity is not None and entity not in (p.get("entities") or []):
            continue
        if category is not None and p.get("category") != category:
            continue
        if keyword is not None and keyword.lower() not in record_text(rec).lower():
            continue
        out.append(rec)
    out.sort(key=lambda r: r.effective_at, reverse=True)
    return [r.as_dict() for r in out[:limit]]


def get_evidence(store: EvidenceStore, ids: list[str]) -> list[dict[str, Any]]:
    out = []
    for rid in ids:
        rec = store.get(rid)
        if rec is not None:
            out.append(rec.as_dict())
    return out


def evidence_for_thesis(store: EvidenceStore, thesis_id: str) -> list[dict[str, Any]]:
    out: list[Record] = []
    thesis = store.get(thesis_id)
    if thesis is not None and thesis.type in ("thesis", "thesis_update"):
        out.append(thesis)
        for eid in thesis.payload.get("supporting_evidence_ids", []):
            rec = store.get(eid)
            if rec is not None and not store.is_superseded(rec.id):
                out.append(rec)
    for rtype in ("interpretation", "proposal", "decision", "risk_observation", "thesis_update"):
        for rec in store.query(type=rtype, limit=10000):
            if rec.id in {r.id for r in out}:
                continue
            linked = any(link.get("rel") == "thesis" and link.get("id") == thesis_id
                         for link in rec.links)
            if linked or rec.payload.get("thesis_id") == thesis_id:
                out.append(rec)
    return [r.as_dict() for r in out]


def similar_evidence(
    store: EvidenceStore,
    rid: str,
    limit: int = 10,
    index: SimilarityIndex | None = None,
) -> list[dict[str, Any]]:
    rec = store.get(rid)
    if rec is None:
        return []
    pairs = (index or _default_index).similar(store, rec, limit)
    return [{"score": round(score, 6), **r.as_dict()} for r, score in pairs]