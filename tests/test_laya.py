"""S6 acceptance: gate precision AND recall, determinism/replay, coverage warning."""

from __future__ import annotations

import random
import uuid
from datetime import timedelta

import pytest

from moomoo_bot.clock import now_utc, to_utc_iso
from moomoo_bot.config import ConfigManager, ConfigSnapshot
from moomoo_bot.laya import Laya, LayaIndex
from moomoo_bot.store.retrieval import similar_evidence
from moomoo_bot.store.store import EvidenceStore

# (title, text, source, label) — labels are the human-labeled gate decisions
CORPUS = [
    ("NVDA beats earnings expectations",
     "Nvidia reported quarterly revenue above estimates. EPS beat consensus.", "news", True),
    ("AMD announces new chip",
     "Advanced Micro Devices unveils a datacenter GPU.", "news", True),
    ("8-K filing — Tesla", "Tesla filed an 8-K with the regulator.", "sec_filing", True),
    ("Market commentary", "The Fed may cut interest rates this year.", "news", False),
    ("NVDA mentioned in blog", "I like Nvidia.", "news", False),
    ("Google lawsuit", "Alphabet faces an antitrust settlement.", "news", True),
    ("Tesla CEO resigns", "Tesla CEO resigns effective immediately.", "news", True),
    ("MU price target", "Micron shares rose on Tuesday.", "news", False),
    ("Earnings season preview", "Quarterly results and EPS expectations across semis.", "news", False),
    ("Nvidia withdraws guidance", "Nvidia withdraws guidance amid uncertainty.", "news", True),
]


@pytest.fixture
def config():
    return ConfigManager().current()


@pytest.fixture
def laya(config):
    return Laya(config)


def _append_item(store, title, text, source, id=None, recorded_at=None, **extra):
    return store.append("feed_item", {"title": title, "text": text, "source": source,
                                      "tickers": [], "event_type": "news",
                                      "is_official": source == "sec_filing", **extra},
                        producer="test", id=id, recorded_at=recorded_at)


def test_gate_precision_and_recall_on_fixture(laya, config):
    store = EvidenceStore()
    admitted, labels = [], []
    for title, text, source, label in CORPUS:
        rid = _append_item(store, title, text, source)
        rec = store.get(rid)
        extraction = laya.extract(title, text)
        ok, _reason = laya.admit(rec.payload, extraction)
        admitted.append(ok)
        labels.append(label)
    tp = sum(a and l for a, l in zip(admitted, labels))
    precision = tp / sum(admitted)
    recall = tp / sum(labels)
    assert precision == 1.0, f"false admits: {[c[0] for c, a, l in zip(CORPUS, admitted, labels) if a and not l]}"
    assert recall == 1.0, f"missed admits: {[c[0] for c, a, l in zip(CORPUS, admitted, labels) if l and not a]}"


def test_determinism_and_replay(laya):
    store1, store2 = EvidenceStore(), EvidenceStore()
    for i, (title, text, source, _) in enumerate(CORPUS):
        r1 = store1.get(_append_item(store1, title, text, source, id=f"item-{i}"))
        r2 = store2.get(_append_item(store2, title, text, source, id=f"item-{i}"))
        e1 = laya.process(store1, r1)
        e2 = laya.process(store2, r2)
        assert store1.get(e1).payload == store2.get(e2).payload
        assert laya.extract(title, text) == laya.extract(title, text)


def test_failures_stored_but_never_interpreted(laya):
    store = EvidenceStore()
    rid = _append_item(store, "NVDA mentioned in blog", "I like Nvidia.", "news")
    eid = laya.process(store, store.get(rid))
    extraction = store.get(eid)
    assert extraction.payload["admitted"] is False
    assert extraction.payload["hints"] is None
    assert store.get(rid) is not None  # raw evidence remains retrievable
    assert extraction.links == [{"rel": "source", "id": rid}]


def test_hints_non_authoritative(laya):
    store = EvidenceStore()
    rid = _append_item(store, *CORPUS[0][:2], CORPUS[0][2])
    eid = laya.process(store, store.get(rid))
    payload = store.get(eid).payload
    hints = payload["hints"]
    assert hints["authoritative"] is False
    assert hints["matched_sentences"]
    # hints carry only Stage-2 suggestion content; index fields stay top-level
    assert set(hints) == {"title", "matched_sentences", "context", "authoritative"}
    assert payload["entities"] == ["NVDA"]
    assert "earnings" in payload["topics"]
    assert "matched_sentences" not in payload and "context" not in payload
    assert "entities" not in hints and "keywords" not in hints and "topics" not in hints


def test_coverage_warning(laya, config):
    store = EvidenceStore()
    tickers = config.get("universe.tickers")
    rid = _append_item(store, *CORPUS[0][:2], CORPUS[0][2])
    laya.process(store, store.get(rid))  # only NVDA admitted
    health = {"news": {"last_success": to_utc_iso(now_utc()), "items": 1}}
    warnings = laya.coverage_warnings(store, tickers, health)
    assert "NVDA" not in warnings
    assert set(warnings) == set(tickers) - {"NVDA"}
    assert laya.coverage_warnings(store, tickers, {"news": {"last_success": None}}) == []


def _three_story_store(laya):
    store = EvidenceStore()
    ids = [
        _append_item(store, "NVDA beats earnings", "Nvidia quarterly revenue beat EPS estimates.", "news"),
        _append_item(store, "Nvidia beats earnings estimates", "Nvidia quarterly revenue beat EPS estimates today.", "news"),
        _append_item(store, "Tesla CEO resigns", "Tesla CEO resigns effective immediately.", "news"),
    ]
    for rid in ids:
        laya.process(store, store.get(rid))
    return store, ids


def test_index_similar_evidence_ranks_near_duplicate_first(laya):
    store, ids = _three_story_store(laya)
    results = similar_evidence(store, ids[0], limit=5, index=LayaIndex())
    assert results[0]["id"] == ids[1]
    assert all(r["id"] != ids[2] for r in results)  # unrelated ticker filtered


def test_index_search_filters(laya):
    store, ids = _three_story_store(laya)
    index = LayaIndex()
    assert {r["id"] for r in index.search(store, entity="NVDA")} == {ids[0], ids[1]}
    assert {r["id"] for r in index.search(store, keyword="earnings")} == {ids[0], ids[1]}
    assert {r["id"] for r in index.search(store, topic="personnel")} == {ids[2]}
    assert {r["id"] for r in index.search(store, ticker="TSLA")} == {ids[2]}
    assert index.search(store, source="sec_filing") == []
    future = now_utc().replace(year=now_utc().year + 1)
    assert index.search(store, since=future) == []


# -- regression coverage for hunter findings ------------------------------------


def test_coverage_mistuned_gate_empty_entities(config):
    values = config.values
    values["laya"] = {**config.get("laya"), "entities": {}}
    laya = Laya(ConfigSnapshot(values))
    store = EvidenceStore()
    tickers = config.get("universe.tickers")
    rid = _append_item(store, *CORPUS[0][:2], CORPUS[0][2])
    laya.process(store, store.get(rid))  # no entities configured ⇒ nothing admitted
    health = {"news": {"last_success": to_utc_iso(now_utc()), "items": 1}}
    assert laya.coverage_warnings(store, tickers, health) == tickers


def test_coverage_empty_store_no_startup_warnings(laya, config):
    health = {"news": {"last_success": to_utc_iso(now_utc()), "items": 0}}
    assert laya.coverage_warnings(EvidenceStore(), config.get("universe.tickers"), health) == []


def test_coverage_stale_last_success_not_active(laya, config):
    store = EvidenceStore()
    _append_item(store, *CORPUS[0][:2], CORPUS[0][2])
    stale = to_utc_iso(now_utc() - timedelta(days=16))
    health = {"news": {"last_success": stale, "items": 1}}
    assert laya.coverage_warnings(store, config.get("universe.tickers"), health) == []


def test_coverage_escalation_window_boundary(laya, config):
    tickers = config.get("universe.tickers")
    base = now_utc()
    store = EvidenceStore()
    rid = _append_item(store, *CORPUS[0][:2], CORPUS[0][2], recorded_at=base)
    laya.process(store, store.get(rid))  # NVDA admission recorded at ~base
    inside = base + timedelta(hours=laya.escalation_hours) - timedelta(minutes=1)
    outside = base + timedelta(hours=laya.escalation_hours) + timedelta(minutes=1)
    health_inside = {"news": {"last_success": to_utc_iso(inside)}}
    assert "NVDA" not in laya.coverage_warnings(store, tickers, health_inside, now=inside)
    # fresh item keeps feeds "active with items" at the outside instant, so the
    # NVDA warning can only come from the admission falling out of the window
    _append_item(store, "Fresh item", "No entities here.", "news", recorded_at=outside)
    health_outside = {"news": {"last_success": to_utc_iso(outside)}}
    assert "NVDA" in laya.coverage_warnings(store, tickers, health_outside, now=outside)


def test_replay_determinism_random_ids_and_insertion_order(laya):
    rng = random.Random(42)
    order1 = list(range(len(CORPUS)))
    order2 = order1[:]
    rng.shuffle(order2)
    payloads = []
    for order in (order1, order2):
        store = EvidenceStore()
        by_title = {}
        for i in order:
            title, text, source, _ = CORPUS[i]
            rid = _append_item(store, title, text, source, id=uuid.uuid4().hex)
            eid = laya.process(store, store.get(rid))
            p = dict(store.get(eid).payload)
            del p["source_item_id"]
            by_title[title] = p
        payloads.append(by_title)
    assert payloads[0] == payloads[1]


def test_multiword_alias_irregular_whitespace_admits(laya):
    extraction = laya.extract("AMD news", "Advanced  Micro\nDevices unveils a new chip.")
    assert extraction["entities"] == ["AMD"]
    ok, _reason = laya.admit({"source": "news"}, extraction)
    assert ok


def test_goog_does_not_match_inside_googl(laya):
    extraction = laya.extract("", "GOOGL shares climbed today.")
    assert extraction["entities"] == ["GOOGL"]
    assert "GOOG" not in extraction["entity_matches"]["GOOGL"]


def test_lowercase_prose_does_not_create_ticker_entity(laya):
    assert laya.extract("Variant study", "The mu variant spreads rapidly.")["entities"] == []
    miss = laya.extract("", "Miss Universe crowned tonight.")
    assert miss["entities"] == []
    assert laya.admit({"source": "news"}, miss)[0] is False


def test_high_reliability_without_entity_still_rejects(laya):
    extraction = laya.extract("Fed outlook", "The Fed may cut interest rates this year.")
    ok, reason = laya.admit({"source": "sec_filing"}, extraction)
    assert ok is False
    assert reason == "no configured entity match"


def test_context_excludes_matched_sentences(laya):
    extraction = laya.extract(
        "", "Nvidia beats earnings. Nvidia raises guidance. Markets were closed.")
    assert len(extraction["matched_sentences"]) == 2
    assert extraction["context"] == ["Markets were closed."]
    assert not set(extraction["context"]) & set(extraction["matched_sentences"])


def test_html_fragments_stripped_from_sentences(laya):
    extraction = laya.extract("Nvidia update", "<p>Nvidia raises guidance.</p><p>Markets closed.</p>")
    assert extraction["matched_sentences"] == ["Nvidia update.", "Nvidia raises guidance."]
    assert extraction["context"] == ["Markets closed."]
    for s in extraction["matched_sentences"] + extraction["context"]:
        assert "<" not in s and "&" not in s


def test_process_prefers_normalized_over_raw(laya):
    store = EvidenceStore()
    rid = _append_item(store, "Nvidia update", "Stale raw text about nothing.", "news",
                       normalized="Nvidia raises guidance.")
    eid = laya.process(store, store.get(rid))
    payload = store.get(eid).payload
    assert payload["admitted"] is True
    assert payload["hints"]["matched_sentences"] == ["Nvidia update.", "Nvidia raises guidance."]


def test_similar_returns_text_identical_items_without_features(laya):
    store = EvidenceStore()
    text = "The weather is nice today outside."
    id0 = _append_item(store, "", text, "news")
    id1 = _append_item(store, "", text, "news")
    pairs = LayaIndex().similar(store, store.get(id0), limit=5)
    assert [c.id for c, _ in pairs] == [id1]
    assert pairs[0][1] == pytest.approx(0.5)


def test_quote_records_do_not_count_as_feed_activity(laya, config):
    # quotes as PortfolioState writes them: type='quote', feed-shaped payload
    store = EvidenceStore()
    tickers = config.get("universe.tickers")
    for t in tickers:
        store.append("quote",
                     {"source": "moomoo_quote", "tickers": [t], "event_type": "quote",
                      "is_official": True, "title": f"{t} quote", "price": 1.0,
                      "volume": 100, "quote_type": "realtime", "normalized": ""},
                     producer="portfolio_state", subject=t)
    health = {"news": {"last_success": to_utc_iso(now_utc()), "items": 1}}
    assert laya.coverage_warnings(store, tickers, health) == []
    _append_item(store, *CORPUS[0][:2], CORPUS[0][2])  # real feed activity, no admissions
    assert laya.coverage_warnings(store, tickers, health) == tickers


def test_live_universe_symbols_match_and_rotate(config):
    live = ["NVDA", "INTC"]
    laya = Laya(config, tickers=lambda: live)
    found = laya.extract("INTC guidance cut", "INTC lowers guidance for the quarter.")
    assert "INTC" in found["entities"]
    live.append("PANW")  # discovery adopts a new basket name mid-run
    assert "PANW" in laya.extract("PANW outlook", "PANW raises guidance.")["entities"]
    assert "INTC" in laya.extract("INTC outlook", "INTC guidance.")["entities"]
