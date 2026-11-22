"""Story layer (PRD §9): cross-ticker clusters, saturating corroboration,
theme strength. Arrangement input only — the ranked news scorer is untouched
(§9.4): same feed items, same NewsVelocity, separate numbers.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any

from .clock import now_utc, to_utc_iso
from .config import ConfigSnapshot
from .laya import Laya, _sentences
from .scoring.news import source_quality
from .sensorboard.registry import load_themes
from .store.retrieval import jaccard, shingles
from .store.store import EvidenceStore, Record

log = logging.getLogger(__name__)

_SENTIMENT_SIGN = {"bullish": 1.0, "bearish": -1.0, "neutral": 0.0}

# §9.2 families. Unlisted sources fall back to general news, never to official.
_FAMILIES = {
    "sec_filing": "official", "earnings_release": "official",
    "macro_official": "official", "major_wire": "wire",
    "news": "news", "alpaca_news": "news", "unknown": "news",
    "x": "social", "reddit": "social",
}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class StoryLayer:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot, *,
                 laya: Laya | None = None):
        self._store = store
        self._config = config
        self._laya = laya or Laya(config)
        self._similarity = float(config.get("triggers.cluster_similarity", 0.6))
        self._window_hours = float(config.get("sensorboard.stories.window_hours", 48.0))
        self._half_life = float(config.get("sensorboard.stories.half_life_hours", 6.0))
        self._lam = float(config.get("sensorboard.stories.corroboration_lambda", 0.7))
        self._max_items = int(config.get("sensorboard.stories.max_items", 800))
        self._families = {**_FAMILIES,
                          **(config.get("sensorboard.stories.source_families") or {})}
        self._themes: dict[str, tuple[str, ...]] = {}
        try:
            self._themes = load_themes(config)
        except Exception as exc:  # theme file is optional for the digest alone
            log.warning("story layer: themes unavailable (%s)", exc)

    # -- clustering -------------------------------------------------------------

    def _canonical(self, item: Record) -> tuple[frozenset, dict[str, Any]]:
        p = item.payload
        title = str(p.get("title", ""))
        text = str(p.get("normalized") or p.get("text", ""))
        stored = self._store.latest("extraction", subject=item.id)
        if stored is not None:
            e = stored.payload
            extraction = {"entities": list(e.get("entities", [])),
                          "topics": list(e.get("topics", []))}
            alias_map = e.get("entity_matches") or {}
        else:
            extraction = self._laya.extract(title, text)
            alias_map = extraction["entity_matches"]
        body = " ".join([title, *_sentences(text)[:2]])
        aliases = sorted({a for als in alias_map.values() for a in als},
                         key=len, reverse=True)
        for alias in aliases:
            body = re.sub(r"\b" + r"\s+".join(re.escape(w) for w in alias.split()) + r"\b",
                          " ", body, flags=re.IGNORECASE)
        return shingles(body), extraction

    def _cluster(self, items: list[Record]) -> list[dict[str, Any]]:
        clusters: list[dict[str, Any]] = []
        for item in items:
            shingle_set, extraction = self._canonical(item)
            best: dict[str, Any] | None = None
            best_score = 0.0
            for cluster in clusters:
                score = jaccard(shingle_set, cluster["representative"])
                if score >= self._similarity and score > best_score:
                    best, best_score = cluster, score
            if best is None:
                fingerprint = "\x1f".join(
                    " ".join(words) for words in sorted(shingle_set))
                best = {
                    "story_id": "story_" + hashlib.sha256(
                        fingerprint.encode("utf-8")).hexdigest()[:16],
                    "fingerprint": fingerprint,
                    "representative": shingle_set,
                    "members": [],
                }
                clusters.append(best)
            best["members"].append((item, extraction))
        return clusters

    # -- interpretations ---------------------------------------------------------

    def _latest_interpretations(self, since: datetime) -> dict[str, Record]:
        out: dict[str, Record] = {}
        for rec in self._store.query(type="interpretation", since=since, limit=10000):
            p = rec.payload
            if p.get("abstain") or not p.get("source_item_id"):
                continue
            sid = str(p["source_item_id"])
            prev = out.get(sid)
            if prev is None or (rec.recorded_at, rec.id) > (prev.recorded_at, prev.id):
                out[sid] = rec
        return out

    def _family(self, source: str) -> str:
        return self._families.get(source, self._families.get("unknown", "news"))

    # -- digest -------------------------------------------------------------------

    def digest(self, *, now: datetime | None = None) -> dict[str, Any]:
        """One deterministic pass over the stored feed window. Appends
        story_cluster records (superseding the prior pass) and one
        story_member record per feed item; never writes outside the store."""
        now = now or now_utc()
        since = now - timedelta(hours=self._window_hours)
        items = list(reversed(self._store.query(
            type="feed_item", since=since, limit=self._max_items)))
        if not items:
            return {"stories": [], "theme_strength": {}, "degraded": ["no_feed_items"]}
        interpretations = self._latest_interpretations(since)
        stories: list[dict[str, Any]] = []
        degraded: list[str] = []
        for cluster in self._cluster(items):
            cluster_members: list[tuple[Record, dict[str, Any]]] = cluster["members"]
            members = [item for item, _ in cluster_members]
            tickers: set[str] = set()
            topics: set[str] = set()
            families: set[str] = set()
            interpreted = 0
            best_signed = 0.0
            for item, extraction in cluster_members:
                tickers.update(extraction["entities"])
                topics.update(extraction["topics"])
                source = str(item.payload.get("source", "unknown"))
                interp = interpretations.get(item.id)
                if interp is None:
                    continue
                interpreted += 1
                families.add(self._family(source))
                p = interp.payload
                ticker = str(p.get("ticker") or "").upper()
                if ticker:
                    tickers.add(ticker)
                sign = _SENTIMENT_SIGN.get(str(p.get("sentiment")), 0.0)
                relevance = _clamp(float(p.get("relevant", 0.0)), 0.0, 1.0)
                contribution = sign * relevance * source_quality(source, self._config)
                if abs(contribution) > abs(best_signed) or (
                        abs(contribution) == abs(best_signed) and contribution > best_signed):
                    best_signed = contribution
            if interpreted == 0:
                degraded.append("uninterpreted_members")
                continue
            first_seen = min(m.effective_at for m in members)
            last_seen = max(m.effective_at for m in members)
            age_h = max(0.0, (now - last_seen).total_seconds() / 3600.0)
            decay = 0.5 ** (age_h / self._half_life) if self._half_life > 0 else 0.0
            corroboration = 1.0 - math.exp(-self._lam * len(families))
            strength = abs(best_signed) * corroboration * decay
            story = {
                "story_id": cluster["story_id"],
                "fingerprint": hashlib.sha256(
                    cluster["fingerprint"].encode("utf-8")).hexdigest()[:32],
                "title": str(members[0].payload.get("title", "")),
                "first_seen": to_utc_iso(first_seen),
                "last_seen": to_utc_iso(last_seen),
                "source_families": sorted(families),
                "members": [m.id for m in members],
                "tickers": sorted(tickers),
                "topics": sorted(topics),
                "strength": round(strength, 6),
                "signed_strength": round(math.copysign(strength, best_signed)
                                         if best_signed else 0.0, 6),
                "themes": sorted(name for name, theme_members in self._themes.items()
                                 if tickers & set(theme_members)),
            }
            stories.append(story)
            self._persist(story, members)
        stories.sort(key=lambda s: (-abs(s["signed_strength"]), s["story_id"]))
        return {"stories": stories,
                "theme_strength": self._theme_strength(stories),
                "degraded": sorted(set(degraded))}

    def _theme_strength(self, stories: list[dict[str, Any]]) -> dict[str, float]:
        """Top 5 signed strengths, summed and clamped to ±1, times the
        saturating breadth term; the clamp is also the one-story cap (§9.3)."""
        out: dict[str, float] = {}
        for theme, members in sorted(self._themes.items()):
            member_set = set(members)
            relevant = [(s, member_set & set(s["tickers"])) for s in stories]
            relevant = [(s, tickers) for s, tickers in relevant if tickers]
            if not relevant:
                continue
            top = sorted(relevant, key=lambda pair: (-abs(pair[0]["signed_strength"]),
                                                     pair[0]["story_id"]))[:5]
            total = _clamp(sum(s["signed_strength"] for s, _ in top), -1.0, 1.0)
            tickers = {t for _, named in relevant for t in named}
            breadth = min(1.0, math.log(1 + len(tickers)) / math.log(21))
            out[theme] = round(total * breadth, 6)
        return out

    def _persist(self, story: dict[str, Any], members: list[Record]) -> None:
        prior = self._store.latest("story_cluster", story["story_id"])
        payload = {k: story[k] for k in (
            "story_id", "fingerprint", "title", "first_seen", "last_seen",
            "source_families", "members", "tickers", "topics", "themes",
            "strength", "signed_strength")}
        self._store.append(
            "story_cluster", payload, producer="story_layer", subject=story["story_id"],
            effective_at=max(m.effective_at for m in members),
            supersedes=prior.id if prior is not None else None)
        seen = {r.payload.get("item_id") for r in self._store.query(
            type="story_member", subject=story["story_id"], limit=10000)}
        for item in members:
            if item.id in seen:
                continue
            self._store.append(
                "story_member",
                {"story_id": story["story_id"], "item_id": item.id,
                 "source": item.payload.get("source", "unknown"),
                 "family": self._family(str(item.payload.get("source", "unknown")))},
                producer="story_layer", subject=story["story_id"],
                effective_at=item.effective_at,
                links=[{"rel": "source", "id": item.id}])
