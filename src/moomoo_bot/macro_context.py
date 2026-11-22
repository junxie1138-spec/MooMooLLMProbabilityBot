"""Macro backdrop for the interpreter: index/VIX regime plus calendar prints.

This is deliberately NOT a feed. Calendar text rarely names a portfolio ticker,
so routing it through Laya/feed_item would be dropped or could fan out triggers.
Instead a deterministic service refreshes a small snapshot on a fixed cadence
and the interpretation worker attaches it to its dispatch context as
application-supplied backdrop. It never enters evidence, clusters, or decisions.

Every broker call is failure-isolated: a macro refresh must never raise into the
trading tick, and an unavailable backdrop is simply omitted.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Callable

from .broker.session import BrokerSession
from .broker.types import EconomicEvent, IndexSnapshot, RateLimitError
from .calendar import MarketCalendar
from .clock import ET, now_utc, to_et, to_utc_iso
from .config import ConfigSnapshot
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

_RETRY_SECONDS = 600
_SLOT_GRACE_SECONDS = 120
_SLOT_LOOKBACK_DAYS = 7
# The sweep is synchronous inside the trading tick; a slow endpoint must not
# hold the managed-exit watcher hostage for the whole keyword/page matrix.
_REFRESH_BUDGET_SECONDS = 5.0


def _parse_hhmm(value: str) -> time | None:
    try:
        hour, minute = str(value).split(":", 1)
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        log.warning("macro.calendar_refresh_hhmm_et: ignoring %r", value)
        return None


class MacroContextService:
    def __init__(self, session: BrokerSession, store: EvidenceStore,
                 config: ConfigSnapshot, *, calendar: MarketCalendar | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._session = session
        self._store = store
        self._config = config
        self._calendar = calendar or MarketCalendar()
        self._now = now
        self._enabled = bool(config.get("macro.enabled", False))
        self._index_tickers = [str(t).lstrip(".").upper()
                               for t in config.get("macro.index_tickers", ["SPX", "VIX"])]
        self._index_interval = float(config.get("macro.index_refresh_seconds", 1800))
        self._keywords = [str(k) for k in config.get("macro.calendar_keywords", [])]
        self._search_type = int(config.get("macro.calendar_search_type", 3))
        self._page_limit = int(config.get("macro.calendar_page_limit", 30))
        self._pages = max(1, int(config.get("macro.calendar_pages", 2)))
        self._min_importance = int(config.get("macro.calendar_min_importance", 2))
        self._countries = {str(c).strip().lower()
                           for c in config.get("macro.calendar_countries", ["United States"])}
        self._recent = timedelta(days=float(config.get("macro.calendar_recent_days", 14)))
        self._upcoming = timedelta(days=float(config.get("macro.calendar_upcoming_days", 14)))
        self._max_events = max(0, int(config.get("macro.calendar_max_events", 8)))
        self._slots = [t for t in (_parse_hhmm(v) for v in config.get(
            "macro.calendar_refresh_hhmm_et", [])) if t is not None]
        self._index_at: datetime | None = None
        self._calendar_at: datetime | None = None
        self._last_slot: datetime | None = None
        self._index_retry_at: datetime | None = None
        self._calendar_retry_at: datetime | None = None
        self._indices: list[IndexSnapshot] = []
        self._events: list[EconomicEvent] = []
        self._prompt: dict | None = None

    # -- public -------------------------------------------------------------------

    def prompt_context(self) -> dict | None:
        """Read-only backdrop for `InterpretationWorker`; None when disabled or
        nothing has been fetched yet."""
        return self._prompt

    def maybe_refresh(self, *, now: datetime | None = None) -> dict:
        """Refresh what is due, swallow every broker/parse failure, and return a
        small status dict for the runtime tick report."""
        now = now or self._now()
        if not self._enabled:
            return {"enabled": False}
        status: dict = {"enabled": True}
        try:
            if not self._session.connected:
                status["skipped"] = "gateway down"
                return status
            refreshed = False
            deadline = monotonic() + _REFRESH_BUDGET_SECONDS
            if (self._index_due(now) and not self._retry_pending(self._index_retry_at, now)
                    and monotonic() < deadline):
                outcome = self._refresh_indices(now)
                status["indices"] = outcome
                refreshed = refreshed or "error" not in outcome
            if (self._calendar_due(now)
                    and not self._retry_pending(self._calendar_retry_at, now)
                    and monotonic() < deadline):
                outcome = self._refresh_calendar(now, deadline)
                status["calendar"] = outcome
                refreshed = refreshed or "error" not in outcome
            if refreshed:
                self._rebuild(now)
            elif self._prompt is not None:
                # Time moved (printed vs scheduled) even when no fetch was due;
                # refresh the labels without a broker call or a stored record.
                self._rebuild(now, persist=False)
        except Exception as exc:  # projection must never reach the trading tick
            log.exception("macro context rebuild failed")
            status["error"] = str(exc)
        return status

    # -- cadence ------------------------------------------------------------------

    @staticmethod
    def _retry_pending(retry_at: datetime | None, now: datetime) -> bool:
        return retry_at is not None and now < retry_at

    def _in_regular_session(self, now: datetime) -> bool:
        # scheduled_session avoids the broker calendar provider (and its calls)
        et = to_et(now)
        info = self._calendar.scheduled_session(et.date())
        open_dt, close_dt = info.open_dt(), info.close_dt()
        return bool(info.is_open and open_dt and close_dt and open_dt <= et < close_dt)

    def _index_due(self, now: datetime) -> bool:
        if self._index_at is None:
            return True
        if not self._in_regular_session(now):
            return False
        return (now - self._index_at).total_seconds() >= self._index_interval

    def _calendar_due(self, now: datetime) -> bool:
        if self._calendar_at is None:
            return True
        # No US data prints on weekends/holidays; keep the Friday read.
        if not self._calendar.is_trading_day(to_et(now).date()):
            return False
        if not self._slots:
            return (now - self._calendar_at).total_seconds() >= 21_600
        due_slot = self._latest_slot(now - timedelta(seconds=_SLOT_GRACE_SECONDS))
        return due_slot is not None and (
            self._last_slot is None or due_slot > self._last_slot)

    def _latest_slot(self, now: datetime) -> datetime | None:
        et = to_et(now)
        best: datetime | None = None
        for back in range(_SLOT_LOOKBACK_DAYS + 1):
            day: date = et.date() - timedelta(days=back)
            if not self._calendar.is_trading_day(day):
                continue  # a weekend/holiday slot cannot make a refresh due
            for slot in self._slots:
                candidate = datetime.combine(day, slot, tzinfo=ET)
                if candidate <= et and (best is None or candidate > best):
                    best = candidate
        return best

    # -- refresh ------------------------------------------------------------------

    def _refresh_indices(self, now: datetime) -> dict:
        try:
            rows = self._session.try_get_index_snapshots(self._index_tickers)
        except Exception as exc:  # BrokerError/RateLimitError/parse noise
            log.warning("macro index refresh failed: %s — backdrop unchanged", exc)
            self._index_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
            return {"error": str(exc)}
        self._index_retry_at = None
        if not rows:
            log.warning("macro index refresh returned no rows — backdrop unchanged")
            self._index_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
            return {"error": "no index rows"}
        self._indices = rows
        self._index_at = now
        return {"rows": len(rows)}

    def _refresh_calendar(self, now: datetime, deadline: float | None = None) -> dict:
        events: list[EconomicEvent] = []
        seen: set[tuple[str, datetime]] = set()
        budget_hit = False
        try:
            for keyword in self._keywords:
                next_key = ""
                for _ in range(self._pages):
                    if deadline is not None and monotonic() >= deadline:
                        budget_hit = True
                        log.warning(
                            "macro calendar sweep exceeded %.1fs budget — keeping "
                            "the partial result", _REFRESH_BUDGET_SECONDS)
                        break
                    batch, next_key = self._session.try_search_economic_calendar(
                        keyword, search_type=self._search_type,
                        limit=self._page_limit, next_key=next_key)
                    if not batch:
                        break
                    for event in batch:
                        key = (event.name.lower(), event.event_time)
                        if key not in seen:
                            seen.add(key)
                            events.append(event)
                    # pages ascend in time; everything after a page past the
                    # upcoming window is out of range too
                    if batch[-1].event_time > now + self._upcoming:
                        break
                    if not next_key:
                        break
                if budget_hit:
                    break
        except RateLimitError as exc:
            # A quota hit aborts the whole keyword sweep: pressing on would
            # deepen the shared market-data outage.
            log.warning("macro calendar rate limited: %s — backdrop unchanged", exc)
            self._calendar_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
            return {"error": str(exc)}
        except Exception as exc:
            log.warning("macro calendar refresh failed: %s — backdrop unchanged", exc)
            self._calendar_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
            return {"error": str(exc)}
        if not events:
            if budget_hit:
                log.warning("macro calendar refresh hit its budget before any page")
                self._calendar_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
                return {"error": "calendar refresh budget exceeded"}
            log.warning("macro calendar refresh returned no events — backdrop unchanged")
            self._calendar_retry_at = now + timedelta(seconds=_RETRY_SECONDS)
            return {"error": "no calendar events"}
        self._calendar_retry_at = None
        self._events = events
        self._calendar_at = now
        # Advance with the same grace used by _calendar_due: a first load just
        # after a slot must not consume that slot's vendor-lag re-read.
        due_slot = self._latest_slot(now - timedelta(seconds=_SLOT_GRACE_SECONDS))
        if due_slot is not None:
            self._last_slot = due_slot
        outcome = {"events": len(events)}
        if budget_hit:
            outcome["partial"] = True
        return outcome

    # -- projection ---------------------------------------------------------------

    def _select_events(self, now: datetime) -> list[EconomicEvent]:
        if self._max_events <= 0:
            return []
        recent = now - self._recent
        upcoming = now + self._upcoming
        rows = [e for e in self._events
                if e.country.strip().lower() in self._countries
                and e.importance >= self._min_importance
                and recent <= e.event_time <= upcoming]
        half = max(1, self._max_events // 2)
        past = sorted((e for e in rows if e.event_time <= now),
                      key=lambda e: e.event_time, reverse=True)[:half]
        future = sorted((e for e in rows if e.event_time > now),
                        key=lambda e: e.event_time)[:self._max_events - len(past)]
        return past + future

    def _index_entry(self, snap: IndexSnapshot) -> dict:
        entry: dict = {"ticker": snap.ticker,
                       "last": round(snap.last_price, 2),
                       "change_pct": (round(snap.change_pct, 2)
                                      if snap.change_pct is not None else None)}
        if snap.raise_count or snap.fall_count or snap.equal_count:
            entry["breadth"] = {"up": snap.raise_count, "down": snap.fall_count,
                                "flat": snap.equal_count}
        for n in (20, 60):
            if n in snap.ma_pct:
                entry[f"vs_close_{n}d_pct"] = round(snap.ma_pct[n], 2)
        if snap.high_52w:
            entry["from_52w_high_pct"] = round(
                (snap.last_price / snap.high_52w - 1.0) * 100.0, 2)
        return entry

    def _event_entry(self, event: EconomicEvent, now: datetime) -> dict:
        upcoming = event.event_time > now
        return {
            "name": event.name,
            "time_et": to_et(event.event_time).strftime("%Y-%m-%d %H:%M ET"),
            "importance": event.importance,
            "actual": event.actual,
            "consensus": event.consensus,
            "previous": event.previous,
            "scheduled": upcoming and event.actual == "",
        }

    def _summary(self, indices: list[dict], events: list[EconomicEvent],
                 now: datetime) -> str:
        parts = []
        for entry in indices:
            text = f"{entry['ticker']} {entry['last']:,.2f}"
            if entry.get("change_pct") is not None:
                text += f" ({entry['change_pct']:+.2f}% d/d)"
            breadth = entry.get("breadth")
            if breadth and (breadth["up"] or breadth["down"]):
                text += f", breadth {breadth['up']} up/{breadth['down']} down"
            if entry.get("vs_close_20d_pct") is not None:
                text += f", {entry['vs_close_20d_pct']:+.1f}% vs 20d close"
            parts.append(text)
        if events:
            stamps = []
            for event in events:
                stamp = (f"{event.name} {to_et(event.event_time).strftime('%b %d %H:%M ET')}: ")
                if event.actual:
                    stamp += f"actual {event.actual}"
                    if event.consensus:
                        stamp += f" vs consensus {event.consensus}"
                elif event.event_time > now:
                    stamp += "scheduled"
                else:
                    stamp += "awaiting print"
                stamps.append(stamp)
            parts.append("calendar — " + "; ".join(stamps))
        return "Macro backdrop (application-supplied, not evidence): " + "; ".join(
            parts) if parts else ""

    def _rebuild(self, now: datetime, *, persist: bool = True) -> None:
        selected = self._select_events(now)
        indices = [self._index_entry(s) for s in self._indices]
        events = [self._event_entry(e, now) for e in selected]
        summary = self._summary(indices, selected, now)
        if not indices and not events:
            self._prompt = None
            return
        indices_as_of = max((s.timestamp for s in self._indices), default=None)
        calendar_as_of = self._calendar_at
        self._prompt = {
            "as_of": to_utc_iso(now),
            "indices_as_of": (to_utc_iso(indices_as_of) if indices_as_of else None),
            "calendar_as_of": (to_utc_iso(calendar_as_of) if calendar_as_of else None),
            "indices": indices,
            "events": events,
            "summary": summary,
            "note": ("Application-supplied backdrop for calibrating tone and "
                     "importance only. It is not evidence: do not quote it as a "
                     "source and do not infer ticker-specific facts from it."),
        }
        if not persist:
            return
        try:
            self._store.append("macro_context", {
                "as_of": to_utc_iso(now),
                "indices": indices,
                "events": events,
                "summary": summary,
                "indices_as_of": (to_utc_iso(indices_as_of) if indices_as_of else None),
                "calendar_as_of": (to_utc_iso(calendar_as_of) if calendar_as_of else None),
                "index_tickers": [s.ticker for s in self._indices],
                "calendar_keywords": list(self._keywords),
            }, producer="macro_context_service", effective_at=now)
        except Exception as exc:
            log.warning("macro context record not stored: %s", exc)
