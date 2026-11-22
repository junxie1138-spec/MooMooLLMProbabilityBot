"""Pairwise correlation, concentration clusters and ETF look-through (plan P5).

Correlation NEVER enters the leaderboard score. It produces concentration
groups that the existing factor-cap path in `validation.py` enforces, and the
headroom numbers P6 sizing takes its minimum over.

rho from 60 fifteen-minute returns is a noisy estimate, so it is bucketed into
bands rather than used as a precise dial: a cluster forms on a high band, or on
a shared sector/theme label with a mid-band rho. A labelled cluster therefore
does not silently dissolve the moment rho dips below the cluster threshold.

Returns are measured only between ADJACENT completed bars of the SAME regular
session: an overnight gap is a different risk, not a 15-minute return.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .bars import BarRecorder
from .baskets import BasketManager, BasketSnapshot
from .broker.types import Bar
from .clock import now_utc, to_et, to_utc_iso
from .config import ConfigSnapshot
from .store.store import EvidenceStore
from .validation import FactorGroup

log = logging.getLogger(__name__)

PRODUCER = "correlation"
BANDS = ("low", "mid", "high", "near_duplicate", "unknown")


@dataclass(frozen=True)
class PairCorrelation:
    a: str
    b: str
    rho: float | None
    obs: int
    band: str
    window: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CorrelationSnapshot:
    as_of: str
    pairs: tuple[PairCorrelation, ...] = ()
    clusters: dict[str, str] = field(default_factory=dict)   # ticker -> cluster id
    members: dict[str, tuple[str, ...]] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)     # cluster id -> sector/theme
    degraded: list[str] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def rho(self, a: str, b: str) -> float | None:
        for pair in self.pairs:
            if {pair.a, pair.b} == {a, b}:
                return pair.rho
        return None

    def cluster_of(self, ticker: str) -> str | None:
        return self.clusters.get(ticker)

    def near_duplicates(self) -> list[PairCorrelation]:
        return [p for p in self.pairs if p.band == "near_duplicate"]


def log_returns(bars: Sequence[Bar]) -> dict[datetime, float]:
    """Bar END -> log return against the immediately preceding completed bar.
    Non-adjacent bars and session crossings produce no return at all."""
    out: dict[datetime, float] = {}
    prev: Bar | None = None
    for bar in bars:
        if (prev is not None and bar.start == prev.end
                and to_et(bar.end).date() == to_et(prev.end).date()
                and prev.close > 0 and bar.close > 0):
            out[bar.end] = math.log(bar.close / prev.close)
        prev = bar
    return out


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """None when either series is constant: a flat name has no measurable
    correlation, and reporting 0.0 would invent a diversification benefit."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    vx = sum(d * d for d in dx)
    vy = sum(d * d for d in dy)
    if vx <= 0 or vy <= 0:
        return None
    rho = sum(a * b for a, b in zip(dx, dy)) / math.sqrt(vx * vy)
    return max(-1.0, min(1.0, rho))


def aligned_returns(a: Sequence[Bar], b: Sequence[Bar]) -> list[tuple[datetime, float, float]]:
    ra, rb = log_returns(a), log_returns(b)
    return [(end, ra[end], rb[end]) for end in sorted(ra.keys() & rb.keys())]


def band_of(rho: float | None, config: ConfigSnapshot) -> str:
    if rho is None:
        return "unknown"
    low = float(config.get("leaderboard.correlation.band_low", 0.50))
    high = float(config.get("leaderboard.correlation.band_high", 0.70))
    duplicate = float(config.get("leaderboard.correlation.near_duplicate", 0.85))
    if rho > duplicate:
        return "near_duplicate"
    if rho > high:
        return "high"
    if rho >= low:
        return "mid"
    return "low"


def pair_correlation(a: str, b: str, a_bars: Sequence[Bar], b_bars: Sequence[Bar],
                     config: ConfigSnapshot) -> PairCorrelation:
    window = int(config.get("leaderboard.correlation.window_bars", 60))
    min_obs = int(config.get("leaderboard.correlation.min_obs", 40))
    aligned = aligned_returns(a_bars, b_bars)[-window:]
    rho = pearson([x for _, x, _ in aligned], [y for _, _, y in aligned])
    if len(aligned) < min_obs:
        rho = None  # the min-obs gate: too few shared bars is UNKNOWN, not low
    return PairCorrelation(a, b, rho, len(aligned), band_of(rho, config), window)


def shares_label(a: str, b: str, baskets: BasketSnapshot) -> str | None:
    """The sector/theme fallback label, or None when the two names share neither."""
    for key in ("sector", "theme"):
        left, right = baskets.labels(a).get(key), baskets.labels(b).get(key)
        if left and right and left == right:
            return str(left)
    return None


def cluster_label(group: Sequence[str], baskets: BasketSnapshot) -> str:
    """The dominant shared sector, else theme, else a plain correlation label."""
    for key in ("sector", "theme"):
        counts: dict[str, int] = {}
        for ticker in group:
            value = baskets.labels(ticker).get(key)
            if value:
                counts[str(value)] = counts.get(str(value), 0) + 1
        if counts:
            best = max(sorted(counts), key=lambda k: counts[k])
            if counts[best] > 1:
                return best
    return "correlated"


def build_clusters(tickers: Iterable[str], pairs: Iterable[PairCorrelation],
                   baskets: BasketSnapshot, config: ConfigSnapshot
                   ) -> tuple[dict[str, str], dict[str, tuple[str, ...]], dict[str, str]]:
    """Union-find over linked pairs. A cluster is named after its first member
    alphabetically, so the id is stable while that member stays in the group."""
    threshold = float(config.get("leaderboard.correlation.cluster_threshold", 0.70))
    fallback = float(config.get("leaderboard.correlation.sector_fallback_threshold", 0.50))
    names = sorted(dict.fromkeys(tickers))
    parent = {t: t for t in names}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for pair in pairs:
        if pair.rho is None:
            continue
        if pair.rho >= threshold:
            linked = True
        elif pair.rho >= fallback:
            linked = shares_label(pair.a, pair.b, baskets) is not None
        else:
            linked = False
        if linked:
            ra, rb = find(pair.a), find(pair.b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)

    grouped: dict[str, list[str]] = {}
    for ticker in names:
        grouped.setdefault(find(ticker), []).append(ticker)
    clusters: dict[str, str] = {}
    members: dict[str, tuple[str, ...]] = {}
    labels: dict[str, str] = {}
    for group in grouped.values():
        if len(group) < 2:
            continue  # a lone name is not a concentration group
        cid = min(group)
        members[cid] = tuple(group)
        labels[cid] = cluster_label(group, baskets)
        for ticker in group:
            clusters[ticker] = cid
    return clusters, members, labels


def look_through_weights(direct: Mapping[str, float], baskets: BasketSnapshot, *,
                         enabled: bool = True) -> dict[str, float]:
    """Effective per-name weight = direct + sum(ETF weight x holding weight).

    A name held both directly and through an ETF is ONE key, so it is counted
    once; a name in two baskets is likewise one key. The ETF keeps its own
    direct weight (it is a separate instrument) and the unmodeled residual
    (1 - coverage) is never attributed to anybody.
    """
    out = dict(direct)
    if not enabled:
        return out
    for etf, weight in direct.items():
        for name, holding in baskets.holdings(etf).items():
            out[name] = out.get(name, 0.0) + weight * holding
    return out


def group_exposure(members: Iterable[str], effective: Mapping[str, float]) -> float:
    return sum(effective.get(member, 0.0) for member in dict.fromkeys(members))


class CorrelationEngine:
    """Recomputed on every bar close; consumed only at scheduled checks."""

    def __init__(self, store: EvidenceStore, config: ConfigSnapshot,
                 baskets: BasketManager, recorder: BarRecorder, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._config = config
        self._baskets = baskets
        self._recorder = recorder
        self._now = now

    def _cfg(self, key: str, default: Any) -> Any:
        return self._config.get(f"leaderboard.correlation.{key}", default)

    def compute(self, tickers: Iterable[str], *,
                now: datetime | None = None) -> CorrelationSnapshot:
        now = now or self._now()
        baskets = self._baskets.current()
        window = int(self._cfg("window_bars", 60))
        names = sorted(dict.fromkeys(tickers))
        bars: dict[str, list[Bar]] = {}
        degraded: list[str] = []
        for ticker in names:
            series = self._recorder.completed(ticker, limit=window * 2 + 40, now=now)
            if not series:
                degraded.append(f"no_bars:{ticker}")
            bars[ticker] = series
        pairs = tuple(
            pair_correlation(a, b, bars[a], bars[b], self._config)
            for i, a in enumerate(names) for b in names[i + 1:]
            if bars[a] and bars[b])
        for pair in pairs:
            if pair.obs < int(self._cfg("min_obs", 40)):
                degraded.append(f"min_obs:{pair.a}:{pair.b}")
        clusters, members, labels = build_clusters(names, pairs, baskets, self._config)
        return CorrelationSnapshot(
            as_of=to_utc_iso(now), pairs=pairs, clusters=clusters, members=members,
            labels=labels, degraded=degraded,
            inputs={"window_bars": window, "min_obs": int(self._cfg("min_obs", 40)),
                    "tickers": len(names), "pairs": len(pairs),
                    "bar_counts": {t: len(bars[t]) for t in names}})

    def refresh(self, tickers: Iterable[str], *,
                now: datetime | None = None) -> CorrelationSnapshot:
        now = now or self._now()
        snapshot = self.compute(tickers, now=now)
        self._persist(snapshot, now)
        return snapshot

    def _persist(self, snapshot: CorrelationSnapshot, now: datetime) -> None:
        baskets = self._baskets.current()
        for ticker in sorted(snapshot.inputs.get("bar_counts", {})):
            cid = snapshot.clusters.get(ticker)
            payload = {
                "ticker": ticker, "as_of": snapshot.as_of, "cluster": cid,
                "cluster_members": list(snapshot.members.get(cid, ())),
                "cluster_label": snapshot.labels.get(cid),
                "sector": baskets.sector(ticker), "theme": baskets.theme(ticker),
                "pairs": [p.as_dict() for p in snapshot.pairs if ticker in (p.a, p.b)],
                "degraded": [d for d in snapshot.degraded if d.endswith(ticker)
                             or f":{ticker}:" in d],
                "inputs": {"window_bars": snapshot.inputs["window_bars"],
                           "min_obs": snapshot.inputs["min_obs"],
                           "bar_count": snapshot.inputs["bar_counts"][ticker]},
            }
            previous = self._store.latest("correlation_snapshot", ticker)
            self._store.append(
                "correlation_snapshot", payload, producer=PRODUCER,
                effective_at=now, recorded_at=now, subject=ticker,
                supersedes=previous.id if previous is not None else None)


def latest_clusters(store: EvidenceStore, *,
                    as_of: datetime | None = None) -> dict[str, dict]:
    """Newest persisted correlation row per ticker — no recomputation."""
    seen: dict[str, dict] = {}
    for rec in store.query(type="correlation_snapshot", as_of=as_of, limit=10000):
        seen.setdefault(rec.subject or rec.payload.get("ticker", ""), rec.payload)
    return seen


def cluster_factors(store: EvidenceStore, config: ConfigSnapshot,
                    baskets: BasketManager, *,
                    as_of: datetime | None = None) -> list[FactorGroup]:
    """Dynamic concentration groups for the EXISTING factor-cap path. Read at
    check time from the store, so a restart cannot lose a binding cluster."""
    rows = latest_clusters(store, as_of=as_of)
    caps = config.get("leaderboard.caps", {}) or {}
    cluster_cap = float(caps.get("cluster_nav_pct", 0.10))
    sector_cap = float(caps.get("sector_nav_pct", 0.25))
    overrides = config.get("risk.caps.sector_nav_overrides", {}) or {}
    snapshot = baskets.current()
    groups: dict[str, FactorGroup] = {}
    by_cluster: dict[str, list[str]] = {}
    by_sector: dict[str, list[str]] = {}
    for ticker, payload in rows.items():
        cid = payload.get("cluster")
        if cid:
            by_cluster.setdefault(cid, []).append(ticker)
        sector = payload.get("sector") or snapshot.sector(ticker)
        if sector:
            by_sector.setdefault(sector, []).append(ticker)
    for cid, members in sorted(by_cluster.items()):
        if len(members) > 1:
            groups[f"cluster:{cid}"] = FactorGroup(f"cluster:{cid}", tuple(sorted(members)),
                                                  cluster_cap)
    for sector, members in sorted(by_sector.items()):
        if len(members) > 1:
            cap = float(overrides.get(sector, sector_cap))
            groups[f"sector:{sector}"] = FactorGroup(f"sector:{sector}", tuple(sorted(members)),
                                                     cap)
    return list(groups.values())