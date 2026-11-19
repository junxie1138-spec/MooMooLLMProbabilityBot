"""Composite, smoothing, percentile and rank (plan P4).

    basket-weighted composite → median of the last N completed bars
    → within-(basket, regime) percentile → rank → top-5 + persistence

Everything is derived from the append-only store: smoothing history and
consecutive-bar persistence are read back from prior leaderboard snapshots, so
a restart cannot reset a name's streak or hand it a fresh score.

A blocked name keeps its rank and its top-5 flag but is not entry-ready, and
rank 6 is never promoted into the hole it leaves. Blocked capacity stays cash.
"""

from __future__ import annotations

import logging
import statistics
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .bars import BarRecorder
from .baskets import BasketManager, BasketSnapshot
from .broker.types import InstrumentInfo
from .clock import now_utc, parse_utc, to_utc_iso
from .competition import CompetitionRules
from .config import ConfigSnapshot
from .eligibility import evaluate_eligibility
from .features import IntradayFeatures
from .portfolio import PortfolioSnapshot
from .scoring import NewsVelocity, score_components
from .scoring.normalize import normalize_group, weighted_mean
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

PRODUCER = "leaderboard"
COMPONENTS = ("conformity", "news", "momentum")


@dataclass(frozen=True)
class LeaderboardRow:
    ticker: str
    basket: str
    as_of: str
    regime: str | None = None
    bar_end: str | None = None
    raw_score: float | None = None
    score: float | None = None                  # smoothed
    percentile: float | None = None
    rank: int | None = None
    top_n: bool = False
    persistence: int = 0
    entry_ready: bool = False
    score_age_seconds: float | None = None
    eligible: bool = False
    eligibility_reason: str = ""
    blocked: bool = False
    block_reason: str = ""
    sector: str | None = None
    theme: str | None = None
    cluster: str | None = None                  # filled by P5 correlation
    addv_usd: float | None = None
    spread_bps: float | None = None
    cost_bps: float | None = None
    bar_age_seconds: float | None = None
    components: dict[str, float | None] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def composite(components: Mapping[str, float | None], basket: str,
              config: ConfigSnapshot) -> tuple[float | None, dict[str, float], list[str]]:
    """Basket-weighted mean over the components that actually scored. A missing
    component renormalizes the weights; it never contributes a zero."""
    weights = config.get(f"leaderboard.weights.{basket}", {}) or {}
    used: dict[str, float] = {}
    missing: list[str] = []
    parts: list[tuple[float, float]] = []
    for name in COMPONENTS:
        value = components.get(name)
        weight = float(weights.get(name, 0.0))
        if value is None:
            missing.append(name)
            continue
        if weight <= 0:
            continue
        used[name] = weight
        parts.append((float(value), weight))
    return weighted_mean(parts), used, missing


def smooth(values: list[float], *, method: str = "median", alpha: float = 0.5) -> float | None:
    """values are oldest-first raw composites, the current bar last."""
    if not values:
        return None
    if method == "ema":
        out = values[0]
        for value in values[1:]:
            out = alpha * value + (1.0 - alpha) * out
        return out
    return float(statistics.median(values))


def consecutive_top(prior_rows: list[Mapping[str, Any]], current_top: bool) -> int:
    """prior_rows newest-first, one per completed bar. The streak breaks at the
    first bar the name was not top-N — it is never averaged or forgiven."""
    count = 1 if current_top else 0
    if not current_top:
        return 0
    for row in prior_rows:
        if not row.get("top_n"):
            break
        count += 1
    return count


def primary_basket(ticker: str, baskets: BasketSnapshot) -> str | None:
    """The one basket that owns a name: the first in config order. Ranking and
    exposure counting must agree on this, so both call the same function."""
    for name in baskets.basket_names():
        if ticker in baskets.baskets.get(name, ()):
            return name
    return None


class Leaderboard:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 baskets: BasketManager, recorder: BarRecorder,
                 features: IntradayFeatures, news: NewsVelocity, *,
                 rules: CompetitionRules | None = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._baskets = baskets
        self._recorder = recorder
        self._features = features
        self._news = news
        self._rules = rules or CompetitionRules.from_config(config)
        self._now = now
        self._alert = alert

    def _cfg(self, key: str, default: Any) -> Any:
        return self._config.get(f"leaderboard.{key}", default)

    def primary_basket(self, ticker: str, baskets: BasketSnapshot) -> str | None:
        """A name may sit in several baskets but is ranked in exactly one: the
        first in config order. Exposure is counted once too (P5)."""
        return primary_basket(ticker, baskets)

    def _prior_rows(self, ticker: str, bar_end: str | None, limit: int) -> list[dict]:
        """Newest-first, excluding the bar being scored now so a repeated
        refresh on the same bar cannot count itself twice."""
        out: list[dict] = []
        for rec in self._store.query(type="leaderboard_snapshot", subject=ticker, limit=limit):
            payload = rec.payload
            if bar_end is not None and payload.get("bar_end") == bar_end:
                continue
            out.append(payload)
        return out

    def _inputs(self, ticker: str, now: datetime,
                snapshot: PortfolioSnapshot | None, bar: Any
                ) -> tuple[InstrumentInfo | None, float | None, float | None]:
        quote = snapshot.quotes.get(ticker) if snapshot is not None else None
        price = quote.price if quote is not None else (bar.close if bar else None)
        info = snapshot.instruments.get(ticker) if snapshot is not None else None
        sessions = self._recorder.dollar_volume_by_session(
            ticker, sessions=int(self._cfg("eligibility.addv_lookback_sessions", 5)), now=now)
        addv = statistics.fmean(sessions.values()) if sessions else None
        return info, price, addv

    def _score_row(self, ticker: str, baskets: BasketSnapshot, now: datetime,
                   snapshot: PortfolioSnapshot | None,
                   spreads: Mapping[str, float | None],
                   clusters: Mapping[str, str]) -> LeaderboardRow:
        cfg = self._config
        basket = self.primary_basket(ticker, baskets) or "unassigned"
        ceiling = float(self._cfg(f"ceilings.{basket}", 0.0))
        intraday = self._features.for_ticker(ticker, now=now)
        bar_end = intraday.get("bar_end")
        bar = self._recorder.latest(ticker, now=now)
        info, price, addv = self._inputs(ticker, now, snapshot, bar)
        spread = spreads.get(ticker)
        gate = evaluate_eligibility(
            ticker, info=info, price=price, rules=self._rules, now=now, bar=bar,
            max_bar_age_seconds=float(self._cfg("eligibility.max_bar_age_seconds", 1200)),
            addv_usd=addv, min_addv_usd=float(self._cfg("eligibility.min_addv_usd", 20_000_000)),
            spread_bps=spread, max_spread_bps=float(self._cfg("eligibility.max_spread_bps", 25)),
            slippage_bps=float(cfg.get("execution.cost_model.slippage_bps", 0.0)),
            max_cost_bps=float(self._cfg("eligibility.max_execution_cost_bps", 60)),
            basket_ceiling=ceiling,
            require_instrument_eligible=bool(self._cfg("eligibility.require_instrument_eligible", True)),
        )
        base = {
            "ticker": ticker, "basket": basket, "as_of": to_utc_iso(now),
            "regime": intraday.get("regime"), "bar_end": bar_end,
            "score_age_seconds": ((now - parse_utc(bar_end)).total_seconds()
                                  if bar_end else None),
            "eligible": gate.eligible, "eligibility_reason": gate.reason,
            "sector": baskets.sector(ticker), "theme": baskets.theme(ticker),
            "cluster": clusters.get(ticker),
            "addv_usd": gate.addv_usd, "spread_bps": gate.spread_bps,
            "cost_bps": gate.cost_bps, "bar_age_seconds": gate.bar_age_seconds,
        }
        if not gate.eligible:
            # invariant 2: a failed gate is NO score, not a low score
            return LeaderboardRow(**base, degraded=["ineligible"])

        news = self._news.for_ticker(ticker, now=now)
        scored = score_components(ticker, basket, intraday, news, cfg)
        raw, weights, missing = composite(
            {"conformity": scored.conformity, "news": scored.news, "momentum": scored.momentum},
            basket, cfg)
        degraded = list(scored.degraded) + [f"composite:{m}" for m in missing]
        detail = dict(scored.detail)
        detail["composite"] = {"raw": raw, "weights": weights, "missing": missing}
        common = dict(base, components={"conformity": scored.conformity, "news": scored.news,
                                        "momentum": scored.momentum},
                      weights=weights, detail=detail,
                      blocked=news.blocked or scored.basket_disabled,
                      block_reason=("negative news block" if news.blocked
                                    else "basket disabled" if scored.basket_disabled else ""))
        if raw is None:
            return LeaderboardRow(**common, degraded=degraded + ["no_composite"])

        prior = self._prior_rows(ticker, bar_end, limit=int(self._cfg("smoothing.bars", 3)) + 2)
        window = int(self._cfg("smoothing.bars", 3))
        recent = [r for r in prior if r.get("raw_score") is not None][:max(0, window - 1)]
        values = [float(r["raw_score"]) for r in reversed(recent)] + [raw]
        smoothed = smooth(values, method=str(self._cfg("smoothing.method", "median")),
                          alpha=float(self._cfg("smoothing.ema_alpha", 0.5)))
        if len(values) < window:
            degraded.append("smoothing_window")
        return LeaderboardRow(**common, raw_score=raw, score=smoothed, degraded=degraded)

    def refresh(self, *, now: datetime | None = None,
                snapshot: PortfolioSnapshot | None = None,
                spreads: Mapping[str, float | None] | None = None,
                clusters: Mapping[str, str] | None = None) -> list[LeaderboardRow]:
        """Score every basket member on the latest completed bar and persist one
        snapshot per ticker. Read-only: nothing here proposes or submits orders."""
        now = now or self._now()
        baskets = self._baskets.current()
        spreads = spreads or {}
        clusters = clusters or {}
        rows = [self._score_row(t, baskets, now, snapshot, spreads, clusters)
                for t in baskets.tickers()]

        top_n = int(self._cfg("entry.top_n", 5))
        needed = int(self._cfg("entry.consecutive_bars", 2))
        groups: dict[tuple[str, str | None], list[LeaderboardRow]] = {}
        for row in rows:
            if row.score is not None:
                groups.setdefault((row.basket, row.regime), []).append(row)
        ranked: dict[str, LeaderboardRow] = {}
        for group in groups.values():
            percentiles = normalize_group({r.ticker: r.score for r in group})
            ordered = sorted(group, key=lambda r: (-(r.score or 0.0), r.ticker))
            for position, row in enumerate(ordered, start=1):
                prior = self._prior_rows(row.ticker, row.bar_end, limit=needed + 2)
                streak = consecutive_top(prior, position <= top_n)
                ranked[row.ticker] = LeaderboardRow(
                    **{**row.as_dict(), "rank": position, "top_n": position <= top_n,
                       "percentile": percentiles[row.ticker], "persistence": streak,
                       "entry_ready": (position <= top_n and streak >= needed
                                       and not row.blocked and row.eligible)})
        out = [ranked.get(r.ticker, r) for r in rows]
        self._persist(out, now)
        if bool(self._cfg("view.notify_on_check", True)):
            self._notify(summary(out, now=now))
        return out

    def _notify(self, message: str) -> None:
        log.info(message)
        if self._alert:
            self._alert(message)

    def _persist(self, rows: list[LeaderboardRow], now: datetime) -> None:
        for row in rows:
            previous = self._store.latest("leaderboard_snapshot", row.ticker)
            supersedes = (previous.id if previous is not None
                          and previous.payload.get("bar_end") == row.bar_end else None)
            links = []
            if row.bar_end:
                bar_id = self._recorder.record_id(row.ticker, parse_utc(row.bar_end))
                if bar_id is not None:
                    links.append({"rel": "bar", "id": bar_id})
            self._store.append("leaderboard_snapshot", row.as_dict(), producer=PRODUCER,
                               effective_at=now, recorded_at=now, subject=row.ticker,
                               supersedes=supersedes, links=links)


def latest_rows(store: EvidenceStore, tickers: list[str] | None = None, *,
                as_of: datetime | None = None) -> list[LeaderboardRow]:
    """Read the persisted leaderboard back — no broker, no recomputation."""
    if tickers is None:
        recs = store.query(type="leaderboard_snapshot", as_of=as_of, limit=10000)
        seen: dict[str, dict] = {}
        for rec in recs:
            seen.setdefault(rec.subject or rec.payload.get("ticker", ""), rec.payload)
        payloads = list(seen.values())
    else:
        payloads = []
        for ticker in tickers:
            rec = store.latest("leaderboard_snapshot", ticker, as_of=as_of)
            if rec is not None:
                payloads.append(rec.payload)
    rows = [LeaderboardRow(**{k: v for k, v in p.items()
                              if k in LeaderboardRow.__dataclass_fields__}) for p in payloads]
    return sorted(rows, key=lambda r: (r.basket, r.rank if r.rank is not None else 10**6, r.ticker))


def summary(rows: list[LeaderboardRow], *, now: datetime | None = None) -> str:
    """One operator notification per rank check."""
    stamp = to_utc_iso(now) if now is not None else (rows[0].as_of if rows else "")
    parts: list[str] = []
    for basket in sorted({r.basket for r in rows}):
        members = [r for r in rows if r.basket == basket]
        leaders = [f"{r.ticker}#{r.rank}({r.score:.0f})" for r in members
                   if r.rank is not None and r.top_n]
        ready = [r.ticker for r in members if r.entry_ready]
        blocked = [r.ticker for r in members if r.blocked and r.top_n]
        out = len([r for r in members if not r.eligible])
        text = f"{basket}: " + (" ".join(leaders) if leaders else "no scored names")
        text += f" | ready={','.join(ready) or '-'}"
        if blocked:
            text += f" blocked={','.join(blocked)}"
        if out:
            text += f" ineligible={out}"
        parts.append(text)
    if not parts:
        return f"leaderboard {stamp} — empty"
    return f"leaderboard {stamp} — " + "; ".join(parts)


def format_table(rows: list[LeaderboardRow], *, limit: int = 25) -> str:
    """Read-only CLI view. Every number the operator needs to audit a rank."""
    header = (f"{'TICKER':<7}{'BASKET':<11}{'RK':>3}{'PCTL':>7}{'SCORE':>7}{'RAW':>7}"
              f"{'C/N/M':>13}{'PERS':>5}{'AGE_s':>7}{'SPR_bp':>8}{'ADDV_M':>9}"
              f" {'SECTOR':<14} {'CLUSTER':<10} STATE")
    lines = [header, "-" * len(header)]
    for row in rows[:limit]:
        comp = "/".join(f"{row.components[c]:.0f}" if row.components.get(c) is not None else "-"
                        for c in COMPONENTS)
        state = ("ready" if row.entry_ready else "blocked" if row.blocked
                 else "top5" if row.top_n else "ranked" if row.rank is not None
                 else "ineligible" if not row.eligible else "unscored")
        note = row.eligibility_reason or row.block_reason or ",".join(row.degraded[:2])
        lines.append(
            f"{row.ticker:<7}{row.basket:<11}{row.rank if row.rank is not None else '-':>3}"
            f"{row.percentile if row.percentile is not None else 0.0:>7.1f}"
            f"{row.score if row.score is not None else 0.0:>7.1f}"
            f"{row.raw_score if row.raw_score is not None else 0.0:>7.1f}"
            f"{comp:>13}{row.persistence:>5}"
            f"{row.score_age_seconds if row.score_age_seconds is not None else -1:>7.0f}"
            f"{row.spread_bps if row.spread_bps is not None else -1:>8.1f}"
            f"{(row.addv_usd or 0.0) / 1e6:>9.1f}"
            f" {(row.sector or '-'):<14} {(row.cluster or '-'):<10} {state}"
            + (f"  {note}" if note else ""))
    if len(rows) > limit:
        lines.append(f"... {len(rows) - limit} more rows")
    return "\n".join(lines)