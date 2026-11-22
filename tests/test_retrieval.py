from datetime import timedelta

import pytest

from moomoo_bot.clock import now_utc
from moomoo_bot.store import (
    EvidenceStore,
    evidence_for_thesis,
    get_evidence,
    search_evidence,
    shingles,
    similar_evidence,
)


@pytest.fixture
def store():
    s = EvidenceStore(":memory:")
    yield s
    s.close()


def test_search_filters(store):
    t0 = now_utc()
    a = store.append("feed_item", {"ticker": "NVDA", "title": "Nvidia earnings beat",
                                   "text": "revenue up", "entities": ["NVDA"],
                                   "category": "earnings"},
                     producer="news", effective_at=t0)
    store.append("feed_item", {"ticker": "AMD", "title": "AMD news", "text": "x",
                               "entities": ["AMD"], "category": "product"},
                 producer="news", effective_at=t0)
    store.append("feed_item", {"tickers": ["NVDA", "AMD", "MU"], "title": "CPI print",
                               "text": "inflation", "category": "macro"},
                 producer="macro", effective_at=t0)

    assert len(search_evidence(store, ticker="NVDA")) == 2
    assert len(search_evidence(store, ticker="AMD", category="product")) == 1
    assert len(search_evidence(store, entity="NVDA")) == 1
    assert len(search_evidence(store, keyword="inflation")) == 1
    assert len(search_evidence(store, ticker="NVDA", since=t0 + timedelta(hours=1))) == 0
    ids = [r["id"] for r in search_evidence(store, ticker="NVDA", limit=1)]
    assert len(ids) == 1
    # every retrieval returns IDs + effective_at for verifiable citations
    for r in search_evidence(store, ticker="NVDA"):
        assert "id" in r and "effective_at" in r


def test_get_evidence_skips_missing(store):
    a = store.append("feed_item", {"ticker": "NVDA"}, producer="p")
    out = get_evidence(store, [a, "nope"])
    assert [r["id"] for r in out] == [a]


def test_search_hides_gate_rejected_items(store):
    t0 = now_utc()
    rejected = store.append("feed_item", {"ticker": "AMD", "title": "AMD in passing"},
                            producer="news", recorded_at=t0)
    rejected_extraction = store.append(
        "extraction", {"source_item_id": rejected, "admitted": False, "reason": "no keyword"},
        producer="laya", subject=rejected, recorded_at=t0 + timedelta(minutes=1))
    admitted = store.append("feed_item", {"ticker": "AMD", "title": "AMD beats"},
                            producer="news", recorded_at=t0)
    store.append("extraction", {"source_item_id": admitted, "admitted": True, "reason": "ok"},
                 producer="laya", subject=admitted, recorded_at=t0)
    ungated = store.append("feed_item", {"ticker": "AMD", "title": "AMD other"},
                           producer="p", recorded_at=t0)

    ids = {r["id"] for r in search_evidence(store, ticker="AMD")}
    assert rejected not in ids and rejected_extraction not in ids
    assert admitted in ids and ungated in ids
    # bitemporal: before the verdict was recorded the item was still visible
    assert rejected in {r["id"] for r in search_evidence(
        store, ticker="AMD", as_of=t0 + timedelta(seconds=30))}


def test_superseded_hidden_from_search(store):
    a = store.append("feed_item", {"ticker": "NVDA", "title": "wrong"}, producer="p")
    store.append("feed_item", {"ticker": "NVDA", "title": "right"}, producer="p",
                 supersedes=a)
    titles = [r["payload"]["title"] for r in search_evidence(store, ticker="NVDA")]
    assert titles == ["right"]


def test_evidence_for_thesis(store):
    e1 = store.append("feed_item", {"ticker": "NVDA", "title": "capex"}, producer="p")
    thesis = store.append("thesis", {"ticker": "NVDA", "thesis_text": "AI cycle",
                                     "supporting_evidence_ids": [e1], "status": "active"},
                          producer="orchestrator", subject="NVDA")
    interp = store.append("interpretation", {"ticker": "NVDA", "thesis_id": thesis},
                          producer="interpreter",
                          links=[{"rel": "thesis", "id": thesis}])
    out = evidence_for_thesis(store, thesis)
    ids = {r["id"] for r in out}
    assert {thesis, e1, interp} <= ids


def test_similar_evidence_syndicated_copies(store):
    title = "Nvidia beats earnings expectations on strong datacenter demand"
    lede = "Nvidia reported quarterly revenue above analyst estimates driven by AI chips"
    a = store.append("feed_item", {"ticker": "NVDA", "title": title, "lede": lede},
                     producer="wire")
    b = store.append("feed_item", {"ticker": "NVDA", "title": title, "lede": lede},
                     producer="outlet2")
    store.append("feed_item", {"ticker": "NVDA",
                               "title": "Tesla opens new gigafactory in Texas",
                               "lede": "Tesla expanded production capacity"},
                 producer="wire")
    out = similar_evidence(store, a, limit=5)
    assert out and out[0]["id"] == b
    assert out[0]["score"] == 1.0
    assert all(r["id"] != a for r in out)


def test_search_skips_dream_review_note_extractions(store):
    item = store.append("feed_item", {"ticker": "NVDA", "title": "NVDA news"},
                        producer="news")
    audit = store.append(
        "extraction",
        {"kind": "forecast_review_notes", "memory_version": 1,
         "memory_record_id": "mem-1", "note_ids": ["note-1"], "note_count": 1,
         "applied": True, "schema_version": 1},
        producer="probability_forecaster", subject="f-1",
        links=[{"rel": "forecast", "id": "f-1"}])
    ids = {r["id"] for r in search_evidence(store)}
    assert audit not in ids
    assert item in ids


def test_shingles_deterministic():
    text = "one two three four five six seven"
    assert shingles(text) == shingles(text)
    assert len(shingles(text)) == 3


def test_pluggable_index(store):
    class FakeIndex:
        def similar(self, store, rec, limit):
            return []

    a = store.append("feed_item", {"title": "x y z"}, producer="p")
    assert similar_evidence(store, a, index=FakeIndex()) == []


def test_short_near_duplicates_score(store):
    a = store.append("feed_item", {"ticker": "NVDA", "title": "Nvidia beats earnings"},
                     producer="wire")
    b = store.append("feed_item", {"ticker": "NVDA",
                                   "title": "Nvidia beats earnings expectations"},
                     producer="outlet2")
    store.append("feed_item", {"ticker": "TSLA", "title": "Tesla opens gigafactory"},
                 producer="wire")
    out = similar_evidence(store, a, limit=5)
    assert out and out[0]["id"] == b
    assert out[0]["score"] > 0.5
    assert all(r["id"] != a for r in out)
    assert {r["id"] for r in out} == {b}  # unrelated short text scores 0


def test_search_as_of_hides_later_records(store):
    t0 = now_utc()
    early = store.append("feed_item", {"ticker": "NVDA", "title": "early"},
                         producer="p", recorded_at=t0)
    store.append("feed_item", {"ticker": "NVDA", "title": "later"},
                 producer="p", recorded_at=t0 + timedelta(hours=1))
    out = search_evidence(store, ticker="NVDA", as_of=t0 + timedelta(minutes=1))
    assert [r["id"] for r in out] == [early]


def test_superseded_excluded_from_similar_evidence(store):
    title = "Nvidia beats earnings expectations on strong datacenter demand"
    a = store.append("feed_item", {"ticker": "NVDA", "title": title}, producer="wire")
    b = store.append("feed_item", {"ticker": "NVDA", "title": title}, producer="outlet2")
    c = store.append("feed_item", {"ticker": "NVDA", "title": title}, producer="outlet3",
                     supersedes=b)
    ids = [r["id"] for r in similar_evidence(store, a, limit=5)]
    assert c in ids and b not in ids


def test_superseded_excluded_from_thesis_supporting_evidence(store):
    e1 = store.append("feed_item", {"ticker": "NVDA", "title": "wrong"}, producer="p")
    store.append("feed_item", {"ticker": "NVDA", "title": "right"}, producer="p",
                 supersedes=e1)
    thesis = store.append("thesis", {"ticker": "NVDA", "thesis_text": "AI cycle",
                                     "supporting_evidence_ids": [e1], "status": "active"},
                          producer="orchestrator", subject="NVDA")
    ids = {r["id"] for r in evidence_for_thesis(store, thesis)}
    assert e1 not in ids