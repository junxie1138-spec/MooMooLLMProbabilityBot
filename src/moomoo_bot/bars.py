"""Intraday bar layer (plan P1) — the only source of 15-minute OHLCV.

Rules enforced here once, for every downstream consumer:
- a bar is usable only when COMPLETED (now >= bar.end); a forming bar is never
  recorded, never scored, never traded on;
- only regular-session bars are kept (no pre/post, no overnight);
- a completed bar older than leaderboard.bars.max_age_seconds is stale and must
  not drive a score;
- bars persist additively as `bar` records under a deterministic id, so
  re-fetching a window is idempotent and a restart loses no history.

moomoo stamps a kline with its END time (`time_key`), so bar.start = end - 15m.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta

from .broker.session import BrokerSession
from .broker.types import Bar, BrokerError
from .calendar import MarketCalendar
from .clock import ET, now_utc, parse_utc, to_et, to_utc_iso
from .config import ConfigSnapshot
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

PRODUCER = "bar_recorder"
# Read paths always scan the subject's full recorded history: `limit` bounds the
# RESULT, so it must be applied after epoch dedupe, never as a SQL row cap.
READ_ALL = 100_000


def bar_record_id(ticker: str, end: datetime, autype: int,
                  adjustment_epoch: int = 0) -> str:
    """Deterministic id: the same bar fetched twice is the same record.

    The adjustment epoch is part of bar identity (S1): bars stored under an
    older corporate-action scale must never collide with re-adjusted ones.
    Epoch 0 keeps the pre-v2 id, so an upgrade does not duplicate existing bars.
    """
    key = f"{ticker}:{to_utc_iso(end)}:{autype}"
    if adjustment_epoch:
        key += f":{adjustment_epoch}"
    digest = hashlib.sha256(key.encode()).hexdigest()
    return f"bar-{digest[:24]}"


def bar_to_payload(bar: Bar, *, autype: int) -> dict:
    return {
        "ticker": bar.ticker,
        "start": to_utc_iso(bar.start),
        "end": to_utc_iso(bar.end),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "turnover": bar.turnover,
        "period_minutes": bar.period_minutes,
        "completed": True,
        "autype": autype,
        "adjustment_epoch": bar.adjustment_epoch,
        "session_date": to_et(bar.end).date().isoformat(),
    }


def bar_from_payload(payload: dict) -> Bar:
    return Bar(
        ticker=payload["ticker"],
        start=parse_utc(payload["start"]),
        end=parse_utc(payload["end"]),
        open=float(payload["open"]),
        high=float(payload["high"]),
        low=float(payload["low"]),
        close=float(payload["close"]),
        volume=float(payload.get("volume", 0.0)),
        turnover=float(payload.get("turnover", 0.0)),
        completed=bool(payload.get("completed", True)),
        period_minutes=int(payload.get("period_minutes", 15)),
        adjustment_epoch=int(payload.get("adjustment_epoch", 0)),
    )


def newest_bars_by_end(records: Iterable, *, now: datetime) -> list[Bar]:
    """One bar per end at its highest adjustment epoch, ends ascending.

    `records` must arrive newest-recorded first (the store's query order), so an
    epoch tie keeps the most recently recorded row. Mixed epochs can still
    remain when only part of the history was re-adjusted — callers guard that
    with `common_adjustment_epoch`."""
    by_end: dict[datetime, Bar] = {}
    for rec in records:
        bar = bar_from_payload(rec.payload)
        if bar.end > now or not bar.completed:
            continue
        current = by_end.get(bar.end)
        if current is None or bar.adjustment_epoch > current.adjustment_epoch:
            by_end[bar.end] = bar
    return [by_end[end] for end in sorted(by_end)]


def common_adjustment_epoch(bars: Iterable[Bar]) -> int | None:
    """S1 epoch semantics: a window is usable only when every bar shares one
    adjustment epoch. Empty or mixed input returns None — no cross-epoch windows."""
    epochs = {bar.adjustment_epoch for bar in bars}
    return epochs.pop() if len(epochs) == 1 else None


def in_regular_session(bar: Bar, calendar: MarketCalendar) -> bool:
    et_end = to_et(bar.end)
    info = calendar.scheduled_session(et_end.date())
    open_dt, close_dt = info.open_dt(), info.close_dt()
    if open_dt is None or close_dt is None:
        return False
    return open_dt <= to_et(bar.start) and et_end <= close_dt


def is_stale(bar: Bar, now: datetime, max_age_seconds: float) -> bool:
    return (now - bar.end).total_seconds() > max_age_seconds


def _hhmm(value: str):
    hour, minute = (int(part) for part in str(value).split(":"))
    return hour * 60 + minute


def regime_of(when: datetime, config: ConfigSnapshot) -> str | None:
    """Time-of-day bucket (open/midday/close) for a bar END or a wall clock.

    Buckets are [start, end] with the latest matching start winning, so 10:30
    belongs to midday and the 16:00 close bar still belongs to `close`. Outside
    every bucket (pre-open, after hours) returns None.
    """
    minutes = to_et(when).hour * 60 + to_et(when).minute
    best: tuple[int, str, int] | None = None
    for name, window in (config.get("leaderboard.regimes", {}) or {}).items():
        start = _hhmm(window.get("start_et", "09:30"))
        end = _hhmm(window.get("end_et", "16:00"))
        if start <= minutes and (best is None or start > best[0]):
            best = (start, name, end)
    if best is None or minutes > best[2]:
        return None
    return best[1]


class BarRecorder:
    """Fetches, gates, and persists completed bars. Read paths never call the
    broker: features/ranking/correlation consume `completed()` from the store."""

    def __init__(self, store: EvidenceStore, session: BrokerSession,
                 config: ConfigSnapshot, calendar: MarketCalendar, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._session = session
        self._config = config
        self._calendar = calendar
        self._now = now
        # Failed names lead the next round: an alphabetical sweep always spends
        # the exhausted quota on the same tail, so the tail never recovers.
        self._sweep_failed: list[str] = []
        self._backfill_failed: list[str] = []

    # -- config surface ---------------------------------------------------------

    @property
    def autype(self) -> int:
        return int(self._config.get("leaderboard.bars.autype", 1))

    @property
    def extended_time(self) -> int:
        return int(self._config.get("leaderboard.bars.extended_time", 0))

    @property
    def max_age_seconds(self) -> float:
        return float(self._config.get("leaderboard.bars.max_age_seconds",
                                      self._config.get(
                                          "leaderboard.eligibility.max_bar_age_seconds", 1200)))

    @property
    def period_minutes(self) -> int:
        return int(self._config.get("leaderboard.bar_minutes", 15))

    # -- write path -------------------------------------------------------------

    def record(self, ticker: str, bars: Iterable[Bar], *,
               now: datetime | None = None) -> list[Bar]:
        """Persist only completed regular-session bars. Returns the new ones."""
        now = now or self._now()
        autype = self.autype
        written: list[Bar] = []
        for bar in bars:
            if bar.ticker != ticker:
                continue
            if not bar.completed or bar.end > now:
                continue  # forming bar: never recorded
            if bar.period_minutes != self.period_minutes:
                continue
            if not in_regular_session(bar, self._calendar):
                continue
            rid = bar_record_id(ticker, bar.end, autype, bar.adjustment_epoch)
            if self._store.get(rid) is not None:
                continue
            self._store.append(
                "bar", bar_to_payload(bar, autype=autype), producer=PRODUCER,
                effective_at=bar.end, recorded_at=now, subject=ticker, id=rid)
            written.append(bar)
        return written

    def sweep(self, tickers: Iterable[str], *,
              now: datetime | None = None) -> dict[str, list[Bar]]:
        """One per-bar-close fetch across the universe. A ticker whose kline
        call fails is isolated and retried FIRST next round, so a quota-starved
        tail cannot stay starved."""
        now = now or self._now()
        num = int(self._config.get("leaderboard.bars.cur_bars", 30))
        wanted = list(dict.fromkeys(tickers))
        lead = [t for t in self._sweep_failed if t in set(wanted)]
        out: dict[str, list[Bar]] = {}
        self._sweep_failed = []
        for ticker in lead + [t for t in wanted if t not in set(lead)]:
            try:
                bars = self._session.get_cur_bars(
                    ticker, num, autype=self.autype, extended_time=self.extended_time)
            except BrokerError as exc:
                log.warning("kline sweep failed for %s: %s", ticker, exc)
                out[ticker] = []
                self._sweep_failed.append(ticker)
                continue
            out[ticker] = self.record(ticker, bars, now=now)
        return out

    def backfill(self, tickers: Iterable[str], *, end: date | None = None,
                 now: datetime | None = None) -> dict[str, int]:
        now = now or self._now()
        end = end or to_et(now).date()
        num = int(self._config.get("leaderboard.bars.history_bars", 370))
        counts: dict[str, int] = {}
        for ticker in tickers:
            try:
                bars = self._session.get_history_bars(
                    ticker, end=end, num=num, autype=self.autype,
                    extended_time=self.extended_time)
            except BrokerError as exc:
                log.warning("kline backfill failed for %s: %s", ticker, exc)
                counts[ticker] = 0
                if ticker not in self._backfill_failed:
                    self._backfill_failed.append(ticker)
                continue
            counts[ticker] = len(self.record(ticker, bars, now=now))
            if ticker in self._backfill_failed:
                self._backfill_failed.remove(ticker)
        return counts

    def retry_backfill(self, *, end: date | None = None,
                       now: datetime | None = None) -> dict[str, int]:
        """Retry history fetches that failed at startup; names with no history
        can never become eligible, so recovery must not wait for a restart."""
        now = now or self._now()
        end = end or to_et(now).date()
        num = int(self._config.get("leaderboard.bars.history_bars", 370))
        counts: dict[str, int] = {}
        for ticker in list(self._backfill_failed):
            try:
                bars = self._session.get_history_bars(
                    ticker, end=end, num=num, autype=self.autype,
                    extended_time=self.extended_time)
            except BrokerError as exc:
                log.warning("kline backfill retry failed for %s: %s", ticker, exc)
                continue
            counts[ticker] = len(self.record(ticker, bars, now=now))
            self._backfill_failed.remove(ticker)
        return counts

    # -- read path --------------------------------------------------------------

    def completed(self, ticker: str, *, limit: int = 400,
                  now: datetime | None = None, since: datetime | None = None,
                  until: datetime | None = None) -> list[Bar]:
        """Completed bars, oldest first, one per end at its NEWEST adjustment
        epoch. `until` defaults to now so a bar that has not closed yet can
        never leak into a feature window. `limit` is applied AFTER epoch
        dedupe and returns the last N bars, so a re-adjusted backfill can never
        consume the window with stale duplicate rows."""
        now = now or self._now()
        recs = self._store.query(type="bar", subject=ticker, since=since,
                                 until=until or now, limit=READ_ALL)
        bars = newest_bars_by_end(recs, now=now)
        return bars[-limit:] if limit > 0 else []

    def record_id(self, ticker: str, end: datetime) -> str | None:
        """Stored bar record id for `end` under the newest adjustment epoch —
        the same record `completed()` would return for that end."""
        best_epoch: int | None = None
        best_id: str | None = None
        for rec in self._store.query(type="bar", subject=ticker, limit=READ_ALL):
            if parse_utc(rec.payload["end"]) != end:
                continue
            epoch = int(rec.payload.get("adjustment_epoch", 0))
            if best_epoch is None or epoch > best_epoch:
                best_epoch, best_id = epoch, rec.id
        return best_id

    def latest(self, ticker: str, *, now: datetime | None = None) -> Bar | None:
        bars = self.completed(ticker, limit=1, now=now)
        return bars[-1] if bars else None

    def fresh(self, ticker: str, *, now: datetime | None = None) -> Bar | None:
        """Latest completed bar, or None when it is too old to score on."""
        now = now or self._now()
        bar = self.latest(ticker, now=now)
        if bar is None or is_stale(bar, now, self.max_age_seconds):
            return None
        return bar

    def session_bars(self, ticker: str, session_date: date, *,
                     now: datetime | None = None) -> list[Bar]:
        start = datetime.combine(session_date, datetime.min.time(), tzinfo=ET)
        return self.completed(ticker, now=now, since=start,
                              until=start + timedelta(days=1))

    def dollar_volume_by_session(self, ticker: str, *, sessions: int = 5,
                                 now: datetime | None = None) -> dict[str, float]:
        """Per-session dollar volume, used for the ADDV liquidity gate."""
        now = now or self._now()
        bars = self.completed(ticker, limit=10000, now=now)
        totals: dict[str, float] = {}
        for bar in bars:
            key = to_et(bar.end).date().isoformat()
            value = bar.turnover if bar.turnover > 0 else bar.volume * bar.close
            totals[key] = totals.get(key, 0.0) + value
        keys = sorted(totals)[-sessions:] if sessions > 0 else sorted(totals)
        return {key: totals[key] for key in keys}