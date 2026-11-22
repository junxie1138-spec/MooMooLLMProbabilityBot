"""§9 acceptance: cross-ticker clusters, saturating corroboration, determinism.

The ranked news scorer is untouched; these tests only cover the arrangement
digest numbers.
"""

from __future__ import annotations

import math
from datetime import timedelta

import pytest

from moomoo_bot.clock import now_utc
from moomoo_bot.stories import StoryLayer
from moomoo_bot.store.store import EvidenceStore
from helpers import config_with

NOW = now_utc()


@pytest.fixture
def store():
    return EvidenceStore()


def add_item(store, title, text, source="news", *, at=None):
    return store.append(
        "feed_item", {"title": title, "text": text, "normalized": text,
                      "source": source, "tickers": []},
        producer="test", effective_at=at or NOW)


def add_reading(store, item_id, sentiment="bullish", relevant=1.0, ticker="NVDA"):
    return store.append(
        "interpretation",
        {"ticker": ticker, "relevant": relevant, "sentiment": sentiment,
         "abstain": False, "source_item_id": item_id},
        producer="test", subject=item_id)


def test_syndicated_copies_are_one_story_one_family(store):
    ids = [add_item(store, "Fed signals rate cut",
                    "The Federal Reserve signalled a rate cut next month. "
                    "Officials cited cooling inflation.")
           for _ in range(12)]
    for item_id in ids:
        add_reading(store, item_id, ticker="SPY")
    layer = StoryLayer(store, config_with())
    digest = layer.digest(now=NOW)
    assert len(digest["stories"]) == 1
    story = digest["stories"][0]
    assert len(story["members"]) == 12
    assert story["source_families"] == ["news"]
    # one family ≈ 50% of full corroboration (§9.2), never 12x
    expected = 0.6 * (1 - math.exp(-0.7))
    assert story["strength"] == pytest.approx(expected, abs=1e-4)


def test_second_family_raises_strength_sublinearly(store):
    a = add_item(store, "Fed signals rate cut", "The Federal Reserve signalled a rate cut.")
    add_reading(store, a)
    layer = StoryLayer(store, config_with())
    one = layer.digest(now=NOW)["stories"][0]["strength"]
    b = add_item(store, "Fed signals rate cut", "The Federal Reserve signalled a rate cut.",
                 source="major_wire")
    add_reading(store, b)
    two = StoryLayer(store, config_with()).digest(now=NOW)["stories"][0]
    assert two["source_families"] == ["news", "wire"]
    assert two["strength"] > one
    assert two["strength"] == pytest.approx(0.8 * (1 - math.exp(-1.4)), abs=1e-4)


def test_macro_story_over_many_tickers_is_one_story(store):
    text = ("Washington announced sweeping semiconductor export controls. "
            "The rules cover advanced chips and equipment.")
    item = add_item(store, "Export controls announced", text, source="major_wire")
    tickers = [f"T{i}" for i in range(40)]
    store.append("extraction",
                 {"source_item_id": item, "admitted": True, "entities": tickers,
                  "keywords": {}, "topics": ["semiconductors_ai_capex"]},
                 producer="test", subject=item)
    add_reading(store, item, sentiment="bearish", ticker="NVDA")
    digest = StoryLayer(store, config_with()).digest(now=NOW)
    assert len(digest["stories"]) == 1
    assert set(tickers).issubset(digest["stories"][0]["tickers"])
    assert "ai_hardware" in digest["stories"][0]["themes"]


def test_theme_strength_signed_and_capped(store):
    item = add_item(store, "Nvidia demand surges",
                    "Nvidia said datacenter demand is accelerating. Guidance was raised.")
    add_reading(store, item, sentiment="bullish", ticker="NVDA")
    digest = StoryLayer(store, config_with()).digest(now=NOW)
    strength = digest["theme_strength"]["ai_hardware"]
    assert 0 < strength <= 1
    assert strength < 0.6 * 0.6


def test_digest_is_deterministic_and_persisted(store):
    item = add_item(store, "Nvidia demand surges",
                    "Nvidia said datacenter demand is accelerating.")
    add_reading(store, item)
    first = StoryLayer(store, config_with()).digest(now=NOW)
    second = StoryLayer(store, config_with()).digest(now=NOW)
    assert first == second
    story_id = first["stories"][0]["story_id"]
    clusters = store.query(type="story_cluster", subject=story_id,
                           include_superseded=True)
    assert len(clusters) == 2 and clusters[0].supersedes == clusters[1].id
    members = store.query(type="story_member", subject=story_id)
    assert [m.payload["item_id"] for m in members] == [item]


def test_no_feed_is_degraded(store):
    digest = StoryLayer(store, config_with()).digest(now=NOW)
    assert digest["degraded"] == ["no_feed_items"]
    assert digest["theme_strength"] == {}


def test_strength_decays_with_age(store):
    stale = add_item(store, "Nvidia demand surges",
                     "Nvidia said datacenter demand is accelerating.",
                     at=NOW - timedelta(hours=12))
    add_reading(store, stale)
    digest = StoryLayer(store, config_with()).digest(now=NOW)
    assert digest["stories"][0]["strength"] == pytest.approx(
        0.6 * (1 - math.exp(-0.7)) * 0.25, abs=1e-4)
