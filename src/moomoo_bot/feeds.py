"""Feed connectors (PRD §1, plan S5): filings, earnings, news (RSS and Alpaca),
macro, optional X/Reddit. Every item lands in the evidence store with event_type/is_official
metadata (§6 routes on it without an LLM) and is deduplicated. Missing or
failing feeds never block anything — no feed is a trading dependency.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable

from .clock import now_utc, parse_utc, to_utc_iso
from .config import ConfigSnapshot, Secrets
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

HttpGet = Callable[..., bytes]


def default_http_get(url: str, headers: dict[str, str] | None = None) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "moomoo-bot/0.1 (paper-trading research)", **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


@dataclass(frozen=True)
class FeedItem:
    source: str
    tickers: list[str]
    title: str
    raw: str
    event_type: str
    is_official: bool
    effective_at: datetime
    url: str = ""

    @property
    def normalized(self) -> str:
        return re.sub(r"\s+", " ", self.raw).strip()

    @property
    def dedupe_key(self) -> str:
        basis = f"{self.source}|{self.url or self.title}|{','.join(sorted(self.tickers))}"
        return hashlib.sha256(basis.encode()).hexdigest()


def _parse_date(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    try:
        dt = parsedate_to_datetime(value)
        # RFC-2822 '-0000' zones parse naive; the store requires tz-aware.
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        return parse_utc(value)
    except ValueError:
        pass
    try:
        return datetime.combine(date.fromisoformat(value), datetime.min.time(),
                                tzinfo=now_utc().tzinfo)
    except ValueError:
        return fallback


def parse_feed(xml_bytes: bytes, fallback_now: datetime) -> list[dict]:
    """RSS 2.0 and Atom, stdlib only."""
    root = ET.fromstring(xml_bytes)
    items = []
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        def child(name: str) -> str:
            for c in node:
                if c.tag.split("}")[-1] == name:
                    # space-join keeps block elements separable for sentence splitting
                    return re.sub(r"\s+", " ", " ".join(c.itertext())).strip() or c.get("href", "")
            return ""
        link = ""
        for c in node:
            if c.tag.split("}")[-1] == "link" and c.get("rel", "alternate") == "alternate":
                link = c.get("href") or (c.text or "").strip()
                if link:
                    break
        text = child("description") or child("summary") or child("content")
        published = child("pubDate") or child("published") or child("updated")
        items.append({"title": child("title"), "link": link, "text": text,
                      "published": _parse_date(published, fallback_now)})
    return items


class RssConnector:
    """Configurable RSS/Atom source; URL templates may contain {ticker}."""

    def __init__(self, source: str, urls: list[str], event_type: str,
                 is_official: bool, tickers: list[str], *,
                 per_ticker: bool = False, http_get: HttpGet = default_http_get,
                 entity_aliases: dict[str, list[str]] | None = None):
        self.name = source
        self._urls = urls
        self._event_type = event_type
        self._is_official = is_official
        self._tickers = tickers
        self._per_ticker = per_ticker
        self._http = http_get
        # same alias rule as Laya (kept local: feeds must not depend on laya):
        # \s+ between words; short all-caps aliases are tickers, case-sensitive
        self._alias_res = {
            ticker: [re.compile(
                r"\b" + r"\s+".join(re.escape(w) for w in alias.split()) + r"\b",
                0 if alias.isupper() and len(alias) <= 5 else re.IGNORECASE)
                for alias in aliases]
            for ticker, aliases in (entity_aliases or {}).items()
        }

    def fetch(self) -> list[FeedItem]:
        now = now_utc()
        out = []
        for url_template in self._urls:
            targets = ([(url_template.format(ticker=t), [t]) for t in self._tickers]
                       if self._per_ticker else [(url_template, self._tickers)])
            for url, tickers in targets:
                for entry in parse_feed(self._http(url), now):
                    if not self._per_ticker and self._event_type != "macro":
                        haystack = f"{entry['title']} {entry['text']}"
                        tickers = [t for t, res in self._alias_res.items()
                                   if any(r.search(haystack) for r in res)]
                    out.append(FeedItem(
                        source=self.name, tickers=tickers, title=entry["title"],
                        raw=entry["text"] or entry["title"], event_type=self._event_type,
                        is_official=self._is_official, effective_at=entry["published"],
                        url=entry["link"],
                    ))
        return out


class SecFilingsConnector:
    """EDGAR full-text search per universe ticker.

    shortcut: metadata + filing URL only, full document text is fetched on
    demand by the interpretation stage (S8); upgrade if S8 needs it in-store.
    """

    def __init__(self, tickers: list[str], forms: list[str], *,
                 http_get: HttpGet = default_http_get):
        self.name = "sec_filing"
        self._tickers = tickers
        self._forms = ",".join(forms)
        self._http = http_get

    def fetch(self) -> list[FeedItem]:
        now = now_utc()
        startdt = (now.date() - timedelta(days=7)).isoformat()
        enddt = now.date().isoformat()
        out = []
        for ticker in self._tickers:
            # shortcut: page 1 per ticker per week suffices for the paper
            # universe; add pagination if filing volume grows.
            url = (f"https://efts.sec.gov/LATEST/search-index?q=%22{ticker}%22"
                   f"&forms={self._forms}&dateRange=custom&startdt={startdt}&enddt={enddt}")
            data = json.loads(self._http(url))
            if "hits" not in data:
                raise ValueError(f"unexpected SEC response shape: {str(data)[:200]}")
            for hit in data["hits"].get("hits", []):
                src = hit.get("_source", {})
                names = src.get("display_names") or []
                # full-text search matches mentions in other filers' documents;
                # only the filer itself counts as an official filing.
                if not any(f"({ticker.lower()})" in n.lower() for n in names):
                    continue
                adsh = src.get("adsh", "")
                form = src.get("file_type", "filing")
                file_date = src.get("file_date")
                ciks = src.get("ciks") or []
                link = (f"https://www.sec.gov/Archives/edgar/data/{ciks[0]}/{adsh.replace('-', '')}/"
                        if ciks and adsh else "")
                out.append(FeedItem(
                    source=self.name, tickers=[ticker],
                    title=f"{form} filing — {names[0]} ({adsh})",
                    raw=f"{form} filed {file_date} by {names[0]} (accession {adsh}). {link}",
                    event_type="filing", is_official=True,
                    effective_at=_parse_date(file_date, now), url=link,
                ))
        return out


class AlpacaNewsConnector:
    """Alpaca News API (Benzinga newswire) for the whole universe in one call;
    API keys travel only in request headers, never in items or the store."""

    def __init__(self, tickers: list[str], api_key_id: str, api_secret_key: str, *,
                 http_get: HttpGet = default_http_get):
        self.name = "alpaca_news"
        self._tickers = tickers
        self._headers = {"APCA-API-KEY-ID": api_key_id,
                         "APCA-API-SECRET-KEY": api_secret_key}
        self._http = http_get

    def fetch(self) -> list[FeedItem]:
        now = now_utc()
        # shortcut: newest 50 articles per 60s poll suffice for this universe;
        # add next_page_token paging if a poll can miss articles.
        url = (f"https://data.alpaca.markets/v1beta1/news"
               f"?symbols={','.join(self._tickers)}&limit=50&sort=desc")
        data = json.loads(self._http(url, headers=self._headers))
        if "news" not in data:
            raise ValueError(f"unexpected Alpaca response shape: {str(data)[:200]}")
        out = []
        for article in data["news"]:
            # attribute only universe symbols; an unattributed item still lands
            tickers = [s for s in article.get("symbols") or [] if s in self._tickers]
            out.append(FeedItem(
                source=self.name, tickers=tickers,
                title=article.get("headline", ""),
                raw=article.get("summary") or article.get("headline", ""),
                event_type="news", is_official=False,
                effective_at=_parse_date(article.get("created_at"), now),
                url=article.get("url", ""),
            ))
        return out


class RedditConnector:
    def __init__(self, tickers: list[str], *, http_get: HttpGet = default_http_get):
        self.name = "reddit"
        self._tickers = tickers
        self._http = http_get

    def fetch(self) -> list[FeedItem]:
        out = []
        for ticker in self._tickers:
            url = f"https://www.reddit.com/search.json?q={ticker}&sort=new&limit=25"
            data = json.loads(self._http(url))
            if "data" not in data:
                raise ValueError(f"unexpected Reddit response shape: {str(data)[:200]}")
            for child in data["data"].get("children", []):
                post = child.get("data", {})
                created = post.get("created_utc")
                permalink = post.get("permalink") or (
                    f"/comments/{post['id']}" if post.get("id") else "")
                out.append(FeedItem(
                    source=self.name, tickers=[ticker], title=post.get("title", ""),
                    raw=post.get("selftext") or post.get("title", ""),
                    event_type="social", is_official=False,
                    effective_at=datetime.fromtimestamp(created, tz=now_utc().tzinfo) if created else now_utc(),
                    url="https://www.reddit.com" + permalink if permalink else "",
                ))
        return out


class XConnector:
    """Optional; without a bearer token in secrets it stays inactive."""

    def __init__(self, tickers: list[str], bearer_token: str | None, *,
                 http_get: HttpGet = default_http_get):
        self.name = "x"
        self._tickers = tickers
        self._token = bearer_token
        self._http = http_get

    def fetch(self) -> list[FeedItem]:
        if not self._token:
            return []
        out = []
        for ticker in self._tickers:
            url = f"https://api.twitter.com/2/tweets/search/recent?query={ticker}&max_results=25"
            data = json.loads(self._http(url, headers={"Authorization": f"Bearer {self._token}"}))
            if "data" not in data and "meta" not in data:
                raise ValueError(f"unexpected X response shape: {str(data)[:200]}")
            for tweet in data.get("data", []):
                out.append(FeedItem(
                    source=self.name, tickers=[ticker], title=tweet.get("text", "")[:80],
                    raw=tweet.get("text", ""), event_type="social", is_official=False,
                    effective_at=_parse_date(tweet.get("created_at"), now_utc()),
                    url=f"https://x.com/i/status/{tweet['id']}" if tweet.get("id") else "",
                ))
        return out


def build_connectors(config: ConfigSnapshot, secrets: Secrets, *,
                     http_get: HttpGet = default_http_get) -> dict[str, object]:
    tickers = config.get("universe.tickers", [])
    feeds = config.get("feeds", {})
    connectors: dict[str, object] = {}
    if feeds.get("sec_filings", False):
        connectors["sec_filing"] = SecFilingsConnector(
            tickers, feeds.get("sec_forms", ["8-K", "10-K", "10-Q"]), http_get=http_get)
    if feeds.get("earnings", False):
        connectors["earnings_release"] = RssConnector(
            "earnings_release", feeds.get("earnings_urls", []), "earnings", True,
            tickers, http_get=http_get,
            entity_aliases=config.get("laya.entities", {}))
    if feeds.get("news", False):
        connectors["news"] = RssConnector(
            "news", feeds.get("news_urls", []), "news", False, tickers,
            per_ticker=True, http_get=http_get)
    if feeds.get("macro", False):
        connectors["macro_official"] = RssConnector(
            "macro_official", feeds.get("macro_urls", []), "macro", True,
            tickers, http_get=http_get)
    if feeds.get("alpaca_news", False):
        key_id = secrets.get("alpaca.api_key_id")
        secret = secrets.get("alpaca.api_secret_key")
        if not key_id or not secret:
            log.warning("feeds.alpaca_news enabled but secrets has no alpaca keys — "
                        "Alpaca connector skipped")
        else:
            connectors["alpaca_news"] = AlpacaNewsConnector(
                tickers, key_id, secret, http_get=http_get)
    if feeds.get("reddit", False):
        connectors["reddit"] = RedditConnector(tickers, http_get=http_get)
    if feeds.get("x", False):
        token = secrets.get("x.bearer_token")
        if not token:
            log.warning("feeds.x enabled but secrets has no x.bearer_token — X connector skipped")
        else:
            connectors["x"] = XConnector(tickers, token, http_get=http_get)
    return connectors


class FeedRunner:
    """Polls enabled connectors, dedupes, appends to the store, tracks health."""

    def __init__(self, store: EvidenceStore, connectors: dict[str, object], *,
                 now: Callable[[], datetime] = now_utc,
                 max_item_age_seconds: float | None = None):
        self._store = store
        self._connectors = connectors
        self._now = now
        # Google News RSS serves evergreen quote pages years old; without a
        # cutoff a first poll buries fresh items under ancient ones for hours.
        self._max_age = max_item_age_seconds
        self.health: dict[str, dict] = {
            name: {"items": 0, "duplicates": 0, "errors": 0, "stale": 0, "last_success": None}
            for name in connectors
        }

    def poll_once(self) -> int:
        appended = 0
        cutoff = (self._now() - timedelta(seconds=self._max_age)
                  if self._max_age is not None else None)
        for name, connector in self._connectors.items():
            health = self.health[name]
            try:
                items = connector.fetch()
            except Exception as exc:
                health["errors"] += 1
                log.error("feed %s failed: %s — other feeds unaffected", name, exc)
                continue
            health["last_success"] = to_utc_iso(self._now())
            for item in items:
                try:
                    if cutoff is not None and item.effective_at < cutoff:
                        health["stale"] += 1
                        continue
                    key = item.dedupe_key
                    if self._store.latest("feed_item", subject=key) is not None:
                        health["duplicates"] += 1
                        continue
                    self._store.append(
                        "feed_item",
                        {"source": item.source, "tickers": item.tickers, "title": item.title,
                         "text": item.raw, "normalized": item.normalized,
                         "event_type": item.event_type, "is_official": item.is_official,
                         "url": item.url},
                        producer=f"feed:{name}", effective_at=item.effective_at,
                        recorded_at=self._now(), subject=key,
                    )
                except Exception as exc:
                    health["errors"] += 1
                    log.error("feed %s item failed: %s — skipping item, feed continues", name, exc)
                    continue
                health["items"] += 1
                appended += 1
        return appended