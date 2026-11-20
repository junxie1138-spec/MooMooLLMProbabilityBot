"""S5 acceptance: dedupe, metadata routing fields, disabled-feed behavior."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from moomoo_bot.clock import now_utc
from moomoo_bot.config import ConfigManager, ConfigSnapshot, Secrets
from moomoo_bot.feeds import (AlpacaNewsConnector, FeedItem, FeedRunner, RedditConnector,
                              RssConnector, SecFilingsConnector, XConnector,
                              build_connectors, parse_feed)
from moomoo_bot.store.store import EvidenceStore

EDGAR = json.dumps({"hits": {"hits": [{"_source": {
    "adsh": "0001234-26-000001", "file_type": "8-K", "file_date": "2026-11-16",
    "display_names": ["NVIDIA Corp  (NVDA)"], "ciks": ["1045810"]}}]}}).encode()

NEWS_RSS = b"""<rss><channel><item>
<title>NVDA beats earnings</title><link>https://example.com/a</link>
<description>Nvidia reported a revenue beat.</description>
<pubDate>Mon, 16 Nov 2026 14:00:00 GMT</pubDate></item></channel></rss>"""

MACRO_ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Fed holds rates</title><link href="https://fed.example/1"/>
<summary>Rate decision.</summary><updated>2026-11-16T19:00:00Z</updated>
</entry></feed>"""

REDDIT = json.dumps({"data": {"children": [{"data": {
    "title": "NVDA to the moon", "selftext": "discussion", "permalink": "/r/x/1",
    "created_utc": 1794800000}}]}}).encode()

ALPACA_NEWS = json.dumps({"news": [
    {"id": 1, "headline": "Nvidia unveils chip", "summary": "NVDA summary",
     "symbols": ["NVDA", "AMD", "ZZZ"], "created_at": "2026-11-16T15:00:00Z",
     "url": "https://alpaca.example/a"},
    {"id": 2, "headline": "Sector wrap", "summary": "no universe symbols",
     "symbols": [], "created_at": "2026-11-16T16:00:00Z",
     "url": "https://alpaca.example/b"},
]}).encode()


def make_config(**feed_overrides):
    feeds = {"sec_filings": True, "earnings": True, "news": True, "macro": True,
             "x": False, "reddit": False,
             "sec_forms": ["8-K", "10-K", "10-Q"],
             "news_urls": ["https://news.example/rss?q={ticker}"],
             "earnings_urls": [], "macro_urls": ["https://fed.example/feed"]}
    feeds.update(feed_overrides)
    return ConfigSnapshot({"universe": {"tickers": ["NVDA"]}, "feeds": feeds})


def router(fail_news=False):
    def get(url: str, headers=None) -> bytes:
        if "efts.sec.gov" in url:
            return EDGAR
        if "news.example" in url:
            if fail_news:
                raise OSError("news feed down")
            return NEWS_RSS
        if "fed.example" in url:
            return MACRO_ATOM
        if "reddit.com" in url:
            return REDDIT
        raise AssertionError(f"unexpected fetch: {url}")
    return get


def test_items_land_with_metadata_and_dedupe(tmp_path):
    store = EvidenceStore()
    connectors = build_connectors(make_config(), Secrets(tmp_path / "none.yaml"),
                                  http_get=router())
    runner = FeedRunner(store, connectors)
    assert runner.poll_once() == 3
    recs = store.query(type="feed_item")
    by_source = {r.payload["source"]: r.payload for r in recs}
    assert by_source["sec_filing"]["event_type"] == "filing"
    assert by_source["sec_filing"]["is_official"] is True
    assert by_source["news"]["event_type"] == "news"
    assert by_source["news"]["is_official"] is False
    assert by_source["macro_official"]["event_type"] == "macro"
    assert by_source["macro_official"]["tickers"] == ["NVDA"]
    assert all(r.payload["tickers"] == ["NVDA"] for r in recs)
    assert all(r.payload["normalized"] for r in recs)

    assert runner.poll_once() == 0  # same items again
    assert runner.health["sec_filing"]["duplicates"] == 1
    assert len(store.query(type="feed_item")) == 3
    # dedupe survives a restart (store-backed, not in-memory)
    runner2 = FeedRunner(store, build_connectors(make_config(), Secrets(tmp_path / "none.yaml"),
                                                 http_get=router()))
    assert runner2.poll_once() == 0


def test_effective_at_from_source_dates(tmp_path):
    store = EvidenceStore()
    connectors = build_connectors(make_config(), Secrets(tmp_path / "none.yaml"),
                                  http_get=router())
    FeedRunner(store, connectors).poll_once()
    recs = {r.payload["source"]: r for r in store.query(type="feed_item")}
    assert recs["macro_official"].effective_at.isoformat() == "2026-11-16T19:00:00+00:00"
    assert recs["sec_filing"].effective_at.isoformat() == "2026-11-16T00:00:00+00:00"
    assert recs["news"].effective_at.isoformat() == "2026-11-16T14:00:00+00:00"


def test_items_older_than_max_age_dropped_at_ingest():
    now = datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc)

    def item(title, eff):
        return FeedItem(source="stub", tickers=["NVDA"], title=title, raw=title,
                        event_type="news", is_official=False, effective_at=eff)

    class Stub:
        def fetch(self):
            return [item("fresh", now - timedelta(hours=1)),
                    item("ancient", now - timedelta(days=30))]

    store = EvidenceStore()
    runner = FeedRunner(store, {"stub": Stub()}, now=lambda: now,
                        max_item_age_seconds=7 * 86400)
    assert runner.poll_once() == 1
    assert runner.health["stub"]["stale"] == 1
    assert [r.payload["title"] for r in store.query(type="feed_item")] == ["fresh"]


def test_failing_feed_never_blocks_others(tmp_path):
    store = EvidenceStore()
    connectors = build_connectors(make_config(), Secrets(tmp_path / "none.yaml"),
                                  http_get=router(fail_news=True))
    runner = FeedRunner(store, connectors)
    assert runner.poll_once() == 2  # sec + macro still land
    assert runner.health["news"]["errors"] == 1
    assert runner.health["news"]["last_success"] is None
    assert runner.health["sec_filing"]["items"] == 1


def test_social_disabled_means_no_fetch_and_no_items(tmp_path):
    store = EvidenceStore()
    connectors = build_connectors(make_config(), Secrets(tmp_path / "none.yaml"),
                                  http_get=router())
    assert "x" not in connectors and "reddit" not in connectors
    FeedRunner(store, connectors).poll_once()
    assert not any(r.payload["event_type"] == "social" for r in store.query(type="feed_item"))


def test_social_enabled_lower_reliability_and_optional_x(tmp_path):
    secrets = Secrets(tmp_path / "none.yaml")
    connectors = build_connectors(make_config(reddit=True, x=True), secrets,
                                  http_get=router())
    assert "x" not in connectors  # no bearer token -> no connector, no HTTP, no false 'active'
    store = EvidenceStore()
    runner = FeedRunner(store, connectors)
    runner.poll_once()
    social = [r for r in store.query(type="feed_item") if r.payload["event_type"] == "social"]
    assert len(social) == 1 and social[0].payload["source"] == "reddit"
    reliability = ConfigManager().current().get("priority.source_reliability")
    assert reliability["reddit"] < reliability["news"]
    assert reliability["x"] < reliability["news"]


def test_x_with_token_fetches(tmp_path):
    tweets = json.dumps({"data": [{"id": "1", "text": "NVDA long",
                                   "created_at": "2026-11-16T15:00:00Z"}]}).encode()
    seen = {}

    def get(url, headers=None):
        seen["headers"] = headers
        return tweets

    conn = XConnector(["NVDA"], "token", http_get=get)
    items = conn.fetch()
    assert len(items) == 1
    assert items[0].source == "x" and items[0].event_type == "social"
    assert items[0].is_official is False
    assert seen["headers"]["Authorization"] == "Bearer token"


def test_alpaca_news_fetches_with_headers_and_filters_symbols():
    seen = {}

    def get(url, headers=None):
        seen["url"], seen["headers"] = url, headers
        return ALPACA_NEWS

    items = AlpacaNewsConnector(["NVDA", "AMD"], "key-id", "key-secret",
                                http_get=get).fetch()
    assert "symbols=NVDA,AMD" in seen["url"] and "sort=desc" in seen["url"]
    assert seen["headers"] == {"APCA-API-KEY-ID": "key-id",
                               "APCA-API-SECRET-KEY": "key-secret"}
    assert [i.tickers for i in items] == [["NVDA", "AMD"], []]  # ZZZ not in universe
    assert items[0].source == "alpaca_news" and items[0].event_type == "news"
    assert items[0].is_official is False
    assert items[0].effective_at.isoformat() == "2026-11-16T15:00:00+00:00"


def test_alpaca_news_build_skips_without_keys_and_survives_api_errors(tmp_path):
    cfg = make_config(alpaca_news=True, sec_filings=False, earnings=False,
                      news=False, macro=False)
    connectors = build_connectors(cfg, Secrets(tmp_path / "none.yaml"),
                                  http_get=lambda url, headers=None: ALPACA_NEWS)
    assert "alpaca_news" not in connectors  # no keys -> no connector, no fetch

    secrets_path = tmp_path / "secrets.yaml"
    secrets_path.write_text("alpaca:\n  api_key_id: kid\n  api_secret_key: sekrit\n")
    store = EvidenceStore()
    runner = FeedRunner(store, build_connectors(
        cfg, Secrets(secrets_path), http_get=lambda url, headers=None: ALPACA_NEWS))
    assert runner.poll_once() == 2
    assert all("sekrit" not in json.dumps(r.payload)
               for r in store.query(type="feed_item"))

    error = build_connectors(
        cfg, Secrets(secrets_path),
        http_get=lambda url, headers=None: b'{"message": "unauthorized"}')
    runner = FeedRunner(EvidenceStore(), error)
    assert runner.poll_once() == 0
    assert runner.health["alpaca_news"]["errors"] == 1


def test_naive_minus_0000_pubdate_lands_with_utc(tmp_path):
    rss = NEWS_RSS.replace(b"GMT", b"-0000")
    conn = RssConnector("news", ["https://news.example/rss"], "news", False,
                        ["NVDA"], per_ticker=True, http_get=lambda url, headers=None: rss)
    store = EvidenceStore()
    runner = FeedRunner(store, {"news": conn})
    assert runner.poll_once() == 1
    rec = store.query(type="feed_item")[0]
    assert rec.effective_at.isoformat() == "2026-11-16T14:00:00+00:00"
    assert runner.health["news"]["errors"] == 0


def test_bad_item_mid_feed_does_not_abort_feed_or_others(tmp_path):
    aware = now_utc()

    def item(title, eff):
        return FeedItem(source="stub", tickers=["NVDA"], title=title, raw=title,
                        event_type="news", is_official=False, effective_at=eff,
                        url=f"https://stub.example/{title}")

    class StubConnector:
        name = "stub"

        def fetch(self):
            return [item("a", aware), item("bad", datetime(2026, 11, 16, 14, 0)),
                    item("c", aware)]

    news = RssConnector("news", ["https://news.example/rss"], "news", False,
                        ["NVDA"], per_ticker=True, http_get=lambda url, headers=None: NEWS_RSS)
    store = EvidenceStore()
    runner = FeedRunner(store, {"stub": StubConnector(), "news": news})
    assert runner.poll_once() == 3  # a + c + news; the naive item is skipped
    assert runner.health["stub"]["errors"] == 1
    assert runner.health["stub"]["items"] == 2
    assert runner.health["news"]["items"] == 1


def test_sec_mention_only_hit_skipped_filer_match_lands(tmp_path):
    payload = json.dumps({"hits": {"hits": [
        {"_source": {"adsh": "9999999-26-000001", "file_type": "8-K",
                     "file_date": "2026-11-16", "ciks": ["1"],
                     "display_names": ["Other Corp  (OTHR)"]}},  # merely mentions NVDA
        {"_source": {"adsh": "0001234-26-000001", "file_type": "8-K",
                     "file_date": "2026-11-16", "ciks": ["1045810"],
                     "display_names": ["NVIDIA Corp  (NVDA)"]}},
    ]}}).encode()
    urls = []

    def get(url, headers=None):
        urls.append(url)
        return payload

    items = SecFilingsConnector(["NVDA"], ["8-K"], http_get=get).fetch()
    assert len(items) == 1 and items[0].tickers == ["NVDA"]
    assert "0001234-26-000001" in items[0].raw
    assert "dateRange=custom" in urls[0] and "startdt=" in urls[0] and "enddt=" in urls[0]


def test_cross_ticker_same_url_keeps_both_attributions(tmp_path):
    cfg = ConfigSnapshot({"universe": {"tickers": ["NVDA", "AMD"]},
                          "feeds": {"news": True,
                                    "news_urls": ["https://news.example/rss?q={ticker}"]}})
    connectors = build_connectors(cfg, Secrets(tmp_path / "none.yaml"),
                                  http_get=lambda url, headers=None: NEWS_RSS)
    store = EvidenceStore()
    assert FeedRunner(store, connectors).poll_once() == 2
    recs = store.query(type="feed_item")
    assert len({r.payload["url"] for r in recs}) == 1
    assert sorted(tuple(r.payload["tickers"]) for r in recs) == [("AMD",), ("NVDA",)]


def test_connectors_follow_the_live_ticker_source(tmp_path):
    live = ["NVDA", "AMD"]
    seen = []

    def get(url, headers=None):
        seen.append(url)
        if "news.example" in url:
            return NEWS_RSS
        if "data.alpaca.markets" in url:
            return ALPACA_NEWS
        raise AssertionError(f"unexpected fetch: {url}")

    secrets_path = tmp_path / "secrets.yaml"
    secrets_path.write_text("alpaca:\n  api_key_id: kid\n  api_secret_key: sekrit\n")
    cfg = make_config(sec_filings=False, earnings=False, macro=False,
                      alpaca_news=True, news=True)
    connectors = build_connectors(cfg, Secrets(secrets_path), tickers=lambda: live,
                                  http_get=get)
    connectors["news"].fetch()
    connectors["alpaca_news"].fetch()
    assert any("q=NVDA" in u for u in seen) and any("q=AMD" in u for u in seen)
    assert "symbols=NVDA,AMD" in next(u for u in seen if "data.alpaca.markets" in u)

    live.append("INTC")  # discovery adds a name without a restart
    seen.clear()
    connectors["news"].fetch()
    connectors["alpaca_news"].fetch()
    assert any("q=INTC" in u for u in seen)
    assert "symbols=NVDA,AMD,INTC" in next(u for u in seen if "data.alpaca.markets" in u)


def test_one_throttled_ticker_does_not_drop_the_poll():
    def get(url, headers=None):
        if "q=AMD" in url:
            raise OSError("429 Too Many Requests")
        return NEWS_RSS

    conn = RssConnector("news", ["https://news.example/rss?q={ticker}"], "news", False,
                        ["NVDA", "AMD"], per_ticker=True, http_get=get)
    assert [i.tickers for i in conn.fetch()] == [["NVDA"]]


def test_per_ticker_requests_rotate_across_polls():
    seen = []

    def get(url, headers=None):
        seen.append(url)
        return NEWS_RSS

    conn = RssConnector("news", ["https://news.example/rss?q={ticker}"], "news", False,
                        ["AAA", "BBB", "CCC"], per_ticker=True, http_get=get, batch_size=2)
    assert [i.tickers for i in conn.fetch()] == [["AAA"], ["BBB"]]
    # next poll wraps around, so the universe is covered over several polls
    assert [i.tickers for i in conn.fetch()] == [["CCC"], ["AAA"]]
    assert len(seen) == 4


def test_config_caps_per_ticker_requests(tmp_path):
    seen = []

    def get(url, headers=None):
        seen.append(url)
        return EDGAR if "efts.sec.gov" in url else NEWS_RSS

    secrets_path = tmp_path / "secrets.yaml"
    secrets_path.write_text("{}\n")
    cfg = make_config(sec_filings=True, news=True, earnings=False, macro=False,
                      alpaca_news=False, max_ticker_requests_per_poll=2)
    connectors = build_connectors(cfg, Secrets(secrets_path),
                                  tickers=lambda: ["AAA", "BBB", "CCC", "DDD"],
                                  http_get=get)
    connectors["news"].fetch()
    assert len(seen) == 2
    seen.clear()
    connectors["sec_filing"].fetch()
    assert len(seen) == 2


def test_earnings_attributes_only_mentioned_tickers(tmp_path):
    rss = b"""<rss><channel>
<item><title>Nvidia beats earnings</title><link>https://e.example/1</link>
<description>Revenue beat.</description></item>
<item><title>Small cap results</title><link>https://e.example/2</link>
<description>Nothing relevant here.</description></item>
</channel></rss>"""
    cfg = ConfigSnapshot({
        "universe": {"tickers": ["NVDA", "AMD"]},
        "laya": {"entities": {"NVDA": ["NVDA", "Nvidia"],
                              "AMD": ["AMD", "Advanced Micro Devices"]}},
        "feeds": {"earnings": True, "earnings_urls": ["https://e.example/feed"]}})
    connectors = build_connectors(cfg, Secrets(tmp_path / "none.yaml"),
                                  http_get=lambda url, headers=None: rss)
    store = EvidenceStore()
    assert FeedRunner(store, connectors).poll_once() == 2  # unmatched item still stored
    by_url = {r.payload["url"]: r.payload["tickers"] for r in store.query(type="feed_item")}
    assert by_url["https://e.example/1"] == ["NVDA"]
    assert by_url["https://e.example/2"] == []


def test_error_shaped_json_counts_error_not_success(tmp_path):
    def get(url, headers=None):
        if "efts.sec.gov" in url:
            return json.dumps({"message": "Too Many Requests"}).encode()
        if "fed.example" in url:
            return MACRO_ATOM
        raise AssertionError(f"unexpected fetch: {url}")

    connectors = build_connectors(make_config(news=False), Secrets(tmp_path / "none.yaml"),
                                  http_get=get)
    store = EvidenceStore()
    runner = FeedRunner(store, connectors)
    assert runner.poll_once() == 1  # macro still lands
    assert runner.health["sec_filing"]["errors"] == 1
    assert runner.health["sec_filing"]["last_success"] is None
    assert runner.health["macro_official"]["items"] == 1


def test_headline_edit_same_url_dedupes(tmp_path):
    feed = {"rss": NEWS_RSS}
    conn = RssConnector("news", ["https://news.example/rss"], "news", False,
                        ["NVDA"], per_ticker=True,
                        http_get=lambda url, headers=None: feed["rss"])
    store = EvidenceStore()
    runner = FeedRunner(store, {"news": conn})
    assert runner.poll_once() == 1
    feed["rss"] = NEWS_RSS.replace(b"NVDA beats earnings", b"NVDA beats earnings (updated)")
    assert runner.poll_once() == 0
    assert runner.health["news"]["duplicates"] == 1
    assert len(store.query(type="feed_item")) == 1


def test_degenerate_urls_do_not_collide(tmp_path):
    # SEC: hits without ciks get no document URL; accession in title keeps keys distinct
    payload = json.dumps({"hits": {"hits": [
        {"_source": {"adsh": "0001234-26-000001", "file_type": "8-K",
                     "file_date": "2026-11-16",
                     "display_names": ["NVIDIA Corp  (NVDA)"]}},
        {"_source": {"adsh": "0001234-26-000002", "file_type": "10-Q",
                     "file_date": "2026-11-16",
                     "display_names": ["NVIDIA Corp  (NVDA)"]}},
    ]}}).encode()
    sec = SecFilingsConnector(["NVDA"], ["8-K"], http_get=lambda url, headers=None: payload).fetch()
    assert len(sec) == 2 and all(i.url == "" for i in sec)
    assert sec[0].dedupe_key != sec[1].dedupe_key

    # Reddit: missing permalink falls back to the post id
    reddit = json.dumps({"data": {"children": [
        {"data": {"title": "a", "id": "p1", "created_utc": 1794800000}},
        {"data": {"title": "b", "id": "p2", "created_utc": 1794800000}}]}}).encode()
    posts = RedditConnector(["NVDA"], http_get=lambda url, headers=None: reddit).fetch()
    assert posts[0].url == "https://www.reddit.com/comments/p1"
    assert posts[0].dedupe_key != posts[1].dedupe_key

    # X: missing id -> empty URL, titles keep keys distinct
    tweets = json.dumps({"data": [{"text": "first"}, {"text": "second"}]}).encode()
    xs = XConnector(["NVDA"], "t", http_get=lambda url, headers=None: tweets).fetch()
    assert len(xs) == 2 and all(i.url == "" for i in xs)
    assert xs[0].dedupe_key != xs[1].dedupe_key


def test_atom_prefers_alternate_link_and_captures_xhtml():
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Fed holds rates</title>
<link rel="self" href="https://fed.example/self"/>
<link rel="alternate" href="https://fed.example/1"/>
<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">Rate <b>decision</b> held.</div></content>
<updated>2026-11-16T19:00:00Z</updated></entry></feed>"""
    items = parse_feed(atom, now_utc())
    assert items[0]["link"] == "https://fed.example/1"
    assert items[0]["text"] == "Rate decision held."


def test_authed_x_uses_injected_getter_and_keeps_secret_out_of_store(tmp_path):
    secrets_path = tmp_path / "secrets.yaml"
    secrets_path.write_text("x:\n  bearer_token: sekrit\n")
    tweets = json.dumps({"data": [{"id": "1", "text": "NVDA long",
                                   "created_at": "2026-11-16T15:00:00Z"}]}).encode()
    seen = {}

    def get(url, headers=None):
        seen["headers"] = headers
        return tweets

    connectors = build_connectors(
        make_config(x=True, sec_filings=False, earnings=False, news=False, macro=False),
        Secrets(secrets_path), http_get=get)
    store = EvidenceStore()
    assert FeedRunner(store, connectors).poll_once() == 1
    assert seen["headers"]["Authorization"] == "Bearer sekrit"
    assert all("sekrit" not in json.dumps(r.payload) for r in store.query(type="feed_item"))


def test_rss_alias_matching_follows_laya_rules():
    rss = b"""<rss><channel>
<item><title>Chip results</title><link>https://e.example/1</link>
<description>Advanced  Micro Devices reports revenue beat.</description></item>
<item><title>Health news</title><link>https://e.example/2</link>
<description>The mu variant is spreading.</description></item>
</channel></rss>"""
    conn = RssConnector("earnings_release", ["https://e.example/feed"], "earnings", True,
                        ["AMD", "MU"], http_get=lambda url, headers=None: rss,
                        entity_aliases={"AMD": ["AMD", "Advanced Micro Devices"],
                                        "MU": ["MU", "Micron"]})
    by_url = {i.url: i.tickers for i in conn.fetch()}
    assert by_url["https://e.example/1"] == ["AMD"]  # irregular whitespace still matches
    assert by_url["https://e.example/2"] == []  # lowercase prose 'mu' is not the ticker


def test_xhtml_block_elements_stay_separable():
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Fed update</title><link href="https://fed.example/2"/>
<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Rate decision.</p><p>Markets closed.</p></div></content>
<updated>2026-11-16T19:00:00Z</updated></entry></feed>"""
    items = parse_feed(atom, now_utc())
    assert "Rate decision. Markets closed." in items[0]["text"]