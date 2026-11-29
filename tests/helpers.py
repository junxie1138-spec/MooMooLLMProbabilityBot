"""Shared builders for the leaderboard phases (P1–P8).

Config comes from the real config/config.yaml so tests exercise the shipped
numbers; `config_with(leaderboard__sizing__risk_per_name_pct=0.005)` overrides
one dotted key without restating the whole block.
"""

from __future__ import annotations

import random
import uuid
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import Bar
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.config import ConfigManager, ConfigSnapshot
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import DIRECTIONAL_REQUIRED_GATES

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config" / "config.yaml"
BASKETS_PATH = REPO_ROOT / "config" / "baskets.yaml"

# Mon 2026-11-16 is a normal full trading day in the fallback calendar table.
DAY = datetime(2026, 11, 16, tzinfo=ET)
HALF_DAY = datetime(2026, 11, 27, tzinfo=ET)  # 13:00 ET close


def real_config() -> ConfigSnapshot:
    return ConfigManager(CONFIG_PATH).current()


def set_dotted(values: dict, key: str, value) -> None:
    parts = key.split(".")
    node = values
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def config_with(**overrides) -> ConfigSnapshot:
    values = deepcopy(real_config().values)
    for key, value in overrides.items():
        set_dotted(values, key.replace("__", "."), value)
    return ConfigSnapshot(values)


def bar(ticker: str, end: datetime, *, close: float = 100.0,
        open_: float | None = None, high: float | None = None,
        low: float | None = None, volume: float = 1_000_000.0,
        turnover: float | None = None, completed: bool = True,
        minutes: int = 15) -> Bar:
    open_ = close if open_ is None else open_
    high = max(open_, close) if high is None else high
    low = min(open_, close) if low is None else low
    return Bar(
        ticker=ticker, start=end - timedelta(minutes=minutes), end=end,
        open=open_, high=high, low=low, close=close, volume=volume,
        turnover=volume * close if turnover is None else turnover,
        completed=completed, period_minutes=minutes,
    )


def session_bars(ticker: str, day: datetime = DAY, *, start: float = 100.0,
                 step: float = 0.05, volume: float = 1_000_000.0,
                 wiggle: float = 0.002, seed: int = 7,
                 calendar: MarketCalendar | None = None) -> list[Bar]:
    """Every 15-min bar of one regular session, ends 09:45 … 16:00 ET (13:00 on
    a half day). Deterministic: the same inputs always produce the same bars."""
    cal = calendar or MarketCalendar()
    info = cal.local_session(day.date())
    open_dt, close_dt = info.open_dt(), info.close_dt()
    assert open_dt is not None and close_dt is not None
    rng = random.Random(f"{ticker}:{day.date().isoformat()}:{seed}")
    out: list[Bar] = []
    end = open_dt + timedelta(minutes=15)
    price = start
    while end <= close_dt:
        open_ = price
        price = round(price + step + rng.uniform(-wiggle, wiggle) * price, 4)
        high = round(max(open_, price) * (1 + rng.uniform(0, wiggle)), 4)
        low = round(min(open_, price) * (1 - rng.uniform(0, wiggle)), 4)
        vol = round(volume * rng.uniform(0.7, 1.4), 0)
        out.append(bar(ticker, end, close=price, open_=open_, high=high, low=low,
                       volume=vol))
        end += timedelta(minutes=15)
    return out


def fake_session(fake: FakeBroker | None = None, **kw) -> tuple[BrokerSession, FakeBroker]:
    fake = fake or FakeBroker()
    limits = kw.pop("rate_limiter", None) or RateLimiter(
        {"order": (10_000, 30.0), "quote": (10_000, 30.0)})
    session = BrokerSession(fake, rate_limiter=limits, sleep=lambda _: None, **kw)
    session.connect()
    return session, fake


def store() -> EvidenceStore:
    return EvidenceStore()


def entry_decision(store: EvidenceStore, clock, config: ConfigSnapshot, ticker: str,
                   target_weight: float, *, price: float = 100.0,
                   as_of: datetime | None = None, deadline_minutes: int = 60,
                   status: str = "pending", gates: list[dict] | None = None,
                   decision_id: str | None = None, action: str = "buy",
                   extra_sizing: dict | None = None,
                   extra_payload: dict | None = None) -> str:
    """A complete stored directional decision, for tests of the shared risk
    gates. Tests deliberately pass a hand-built decision only where they are
    not exercising the scan itself."""
    as_of = as_of or clock()
    gate_list = gates if gates is not None else [
        {"gate": name, "status": "passed"} for name in DIRECTIONAL_REQUIRED_GATES]
    payload = {
        "decision_id": decision_id or f"dec-test-{uuid.uuid4().hex[:12]}",
        "scan_id": "scan-test",
        "ticker": ticker,
        "action": action,
        "side": "short" if action == "short" else "long",
        "status": status,
        "as_of": to_utc_iso(as_of),
        "deadline": to_utc_iso(as_of + timedelta(minutes=deadline_minutes)),
        "account_id": str(config.get("broker.paper_acc_id", "") or ""),
        "strategy_version": config.get("probability.directional.strategy_version"),
        "model_version": config.get("probability.directional.model_version"),
        "exit_policy": config.get("probability.directional.exit_policy"),
        "config_hash": config.hash,
        "gates": gate_list,
        "sizing": {"target_weight": target_weight, **(extra_sizing or {})},
        "quote_price": price,
        **{key: value for key, value in (extra_payload or {}).items()
           if key not in {"decision_id", "sizing"}},
    }
    return store.append(
        "entry_decision", payload, producer="test", subject=ticker,
        effective_at=as_of, recorded_at=as_of, id=payload["decision_id"])


class Clock:
    """Mutable test clock: every collaborator gets the same callable."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> datetime:
        self.now += timedelta(**kwargs)
        return self.now


def add_news(st, title, *, ticker="NVDA", source="news", sentiment="bullish",
             uncertainty=0.0, age_hours=0.0, relevant=True, abstain=False, text=None,
             now=None, seq=0):
    """One deduped feed item plus its interpretation, persisted exactly as
    feeds.py and interpret.py write them (interpretation subject = source item).
    Returns (item_id, interpretation_id)."""
    now = now or DAY.replace(hour=11, minute=15)
    eff = now - timedelta(hours=age_hours)
    body = text if text is not None else title
    item_id = st.append(
        "feed_item",
        {"source": source, "tickers": [ticker], "title": title, "text": body,
         "normalized": body, "event_type": "news", "is_official": False, "url": ""},
        producer=f"feed:{source}", effective_at=eff, recorded_at=eff,
        subject=f"{ticker}:{source}:{title}:{seq}",
    )
    interp_id = st.append(
        "interpretation",
        {"ticker": ticker, "relevant": relevant, "sentiment": sentiment,
         "category": "product", "thesis_impact": "supports", "importance": 0.8,
         "supporting_evidence": [], "uncertainty": uncertainty, "abstain": abstain,
         "reasoning_summary": "", "source_item_id": item_id, "extraction_id": None,
         "source": source},
        producer="interpretation_worker", effective_at=eff, recorded_at=eff,
        subject=item_id,
    )
    return item_id, interp_id

def analyst_report(role: str, ticker: str) -> dict:
    """Contract-valid read-only analyst output with no citations (always safe
    against the supplied-evidence check, even with an empty context)."""
    if role == "news_macro_analyst":
        return {"ticker": ticker, "summary": "ok", "material_events": [],
                "macro_backdrop": "", "confidence": 0.5}
    if role == "fundamental_analyst":
        return {"ticker": ticker, "summary": "ok",
                "financial_health": {"assessment": "ok", "evidence_ids": []},
                "positive_factors": [], "negative_factors": [], "confidence": 0.5}
    return {"ticker": ticker, "trend": "sideways", "vwap_read": "", "momentum_read": "",
            "evidence_ids": [], "confidence": 0.5}


def critic_report(summary: str = "checked") -> dict:
    return {"summary": summary, "failure_modes": [], "contradictory_evidence": [],
            "missing_assumptions": [], "evidence_gaps": [], "missing_evidence_queries": [],
            "severity": 0.0, "recommend_revision": False, "evidence_ids": []}


def pm_report(*, ticker: str = "portfolio", investigate: bool = False) -> dict:
    return {"ticker": ticker, "investigate": investigate, "risk_level": 0.0,
            "reason": "stub assessment", "trigger_type": "drawdown", "evidence_ids": [],
            "abstain": False, "abstain_reason": None}
