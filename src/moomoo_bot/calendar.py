"""Market calendar + trading-day semantics (PRD §15, plan S2).

Broker endpoint is authoritative when available; a local fallback table covers
holidays and half-days. On mismatch the conservative reading wins: closed over
open, earlier close over later close. All reasoning in America/New_York.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Callable

from .clock import ET, UTC, to_et, to_utc_iso

log = logging.getLogger(__name__)

REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
HALF_DAY_CLOSE = time(13, 0)

# quote_market_state is quota-limited and every per-name bar gate asks for the
# same date; one authoritative answer per minute is enough.
BROKER_CACHE_SECONDS = 60.0

# Verified NYSE/Nasdaq fallback table. Extend before trading a new year.
# Sources: NYSE holiday calendars 2024–2027 (incl. special closures).
HOLIDAYS: dict[int, set[date]] = {
    2024: {
        date(2024, 1, 1),    # New Year's Day
        date(2024, 1, 15),   # MLK Day
        date(2024, 2, 19),   # Washington's Birthday
        date(2024, 3, 29),   # Good Friday
        date(2024, 5, 27),   # Memorial Day
        date(2024, 6, 19),   # Juneteenth
        date(2024, 7, 4),    # Independence Day
        date(2024, 9, 2),    # Labor Day
        date(2024, 11, 28),  # Thanksgiving
        date(2024, 12, 25),  # Christmas
    },
    2025: {
        date(2025, 1, 1),    # New Year's Day
        date(2025, 1, 9),    # National Day of Mourning (Carter)
        date(2025, 1, 20),   # MLK Day
        date(2025, 2, 17),   # Washington's Birthday
        date(2025, 4, 18),   # Good Friday
        date(2025, 5, 26),   # Memorial Day
        date(2025, 6, 19),   # Juneteenth
        date(2025, 7, 4),    # Independence Day
        date(2025, 9, 1),    # Labor Day
        date(2025, 11, 27),  # Thanksgiving
        date(2025, 12, 25),  # Christmas
    },
    2026: {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),    # Good Friday
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),    # Independence Day observed (Jul 4 = Sat)
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
    },
    2027: {
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),   # Good Friday
        date(2027, 5, 31),
        date(2027, 6, 18),   # Juneteenth observed (Jun 19 = Sat)
        date(2027, 7, 5),    # Independence Day observed (Jul 4 = Sun)
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),  # Christmas observed (Dec 25 = Sat)
    },
}

HALF_DAYS: dict[int, set[date]] = {
    2024: {date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)},
    2025: {date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)},
    2026: {date(2026, 11, 27), date(2026, 12, 24)},
    2027: {date(2027, 11, 26)},
}


@dataclass(frozen=True)
class SessionInfo:
    date: date
    is_open: bool
    open_et: time | None = None
    close_et: time | None = None
    is_half_day: bool = False
    source: str = "local"

    def open_dt(self) -> datetime | None:
        if not self.is_open or self.open_et is None:
            return None
        return datetime.combine(self.date, self.open_et, tzinfo=ET)

    def close_dt(self) -> datetime | None:
        if not self.is_open or self.close_et is None:
            return None
        return datetime.combine(self.date, self.close_et, tzinfo=ET)


BrokerCalendarProvider = Callable[[date], SessionInfo | None]


class MarketCalendar:
    def __init__(self, broker_provider: BrokerCalendarProvider | None = None, *,
                 clock: Callable[[], float] = monotonic):
        self._broker_provider = broker_provider
        self._clock = clock
        self._cache: dict[date, tuple[float, SessionInfo]] = {}

    def set_broker_provider(self, provider: BrokerCalendarProvider | None) -> None:
        """S4 wires the broker market-state endpoint in here."""
        self._broker_provider = provider
        self._cache.clear()

    def local_session(self, d: date) -> SessionInfo:
        if d.year not in HOLIDAYS:
            log.warning(
                "local calendar table does not cover %d — treating as closed; "
                "extend HOLIDAYS/HALF_DAYS before trading this year",
                d.year,
            )
            return SessionInfo(d, is_open=False, source="local-uncovered")
        if d.weekday() >= 5 or d in HOLIDAYS.get(d.year, set()):
            return SessionInfo(d, is_open=False)
        half = d in HALF_DAYS.get(d.year, set())
        return SessionInfo(
            d,
            is_open=True,
            open_et=REGULAR_OPEN,
            close_et=HALF_DAY_CLOSE if half else REGULAR_CLOSE,
            is_half_day=half,
        )

    def session(self, d: date) -> SessionInfo:
        """Current session reading: the broker's live state merged conservatively
        with the local schedule. Use `scheduled_session` for open/close boundaries."""
        local = self.local_session(d)
        if self._broker_provider is None:
            return local
        now = self._clock()
        cached = self._cache.get(d)
        if cached is not None and now - cached[0] < BROKER_CACHE_SECONDS:
            return cached[1]
        info = self._resolve(d, local)
        self._cache[d] = (now, info)
        return info

    def scheduled_session(self, d: date) -> SessionInfo:
        """Calendar schedule for d, ignoring the broker's CURRENT open/closed
        state. Pre-market and after-hours the broker reports closed, which would
        otherwise erase the day's open/close and skip the session entirely."""
        local = self.local_session(d)
        if local.source == "local-uncovered" and self._broker_provider is not None:
            return self._resolve(d, local)
        return local

    def _resolve(self, d: date, local: SessionInfo) -> SessionInfo:
        try:
            broker = self._broker_provider(d)
        except Exception as exc:
            log.warning("broker calendar unavailable for %s (%s) — local fallback", d, exc)
            return local
        if broker is None:
            return local
        if local.source == "local-uncovered":
            return broker
        return self._merge(d, local, broker)

    def _merge(self, d: date, local: SessionInfo, broker: SessionInfo) -> SessionInfo:
        if (
            local.is_open == broker.is_open
            and local.open_et == broker.open_et
            and local.close_et == broker.close_et
        ):
            return SessionInfo(d, local.is_open, local.open_et, local.close_et,
                               local.is_half_day, source="merged")
        log.warning(
            "calendar mismatch for %s: local(open=%s close=%s) broker(open=%s close=%s) "
            "— conservative reading wins",
            d, local.is_open, local.close_et, broker.is_open, broker.close_et,
        )
        if not local.is_open or not broker.is_open:
            return SessionInfo(d, is_open=False, source="conservative")
        open_et = max(local.open_et or REGULAR_OPEN, broker.open_et or REGULAR_OPEN)
        close_et = min(local.close_et or REGULAR_CLOSE, broker.close_et or REGULAR_CLOSE)
        if close_et <= open_et:
            return SessionInfo(d, is_open=False, source="conservative")
        return SessionInfo(d, True, open_et, close_et,
                           close_et < REGULAR_CLOSE, source="conservative")

    # -- trading-day helpers -------------------------------------------------

    def is_trading_day(self, d: date) -> bool:
        return self.scheduled_session(d).is_open

    def next_trading_day(self, d: date) -> date:
        """First trading day strictly after d."""
        nxt = d + timedelta(days=1)
        # Bounded: an uncovered year is all-closed locally, so guard the search.
        for _ in range(366):
            if self.is_trading_day(nxt):
                return nxt
            nxt += timedelta(days=1)
        raise ValueError(f"no trading day found within a year after {d}")

    def previous_trading_day(self, d: date) -> date:
        prev = d - timedelta(days=1)
        for _ in range(366):
            if self.is_trading_day(prev):
                return prev
            prev -= timedelta(days=1)
        raise ValueError(f"no trading day found within a year before {d}")

    def trading_session_date(self, now: datetime) -> date:
        """The ET trading day whose loss window `now` falls in. The window
        resets at 09:30 ET, not midnight: pre-open hours (and weekends/
        holidays) still belong to the previous trading day (§15)."""
        et = to_et(now)
        today = et.date()
        if self.is_trading_day(today) and et.time() >= REGULAR_OPEN:
            return today
        return self.previous_trading_day(today)

    def daily_loss_window_start(self, now: datetime) -> datetime:
        """Daily loss stop measures from the previous regular-session close
        (16:00 ET, 13:00 on half-days) through the current session; the window
        rolls to a new trading day at 09:30 ET. Returns an aware ET datetime."""
        session_date = self.trading_session_date(now)
        prev = self.previous_trading_day(session_date)
        close = self.scheduled_session(prev).close_dt()
        assert close is not None
        return close

    def is_regular_session(self, now: datetime) -> bool:
        et = to_et(now)
        info = self.session(et.date())
        if not info.is_open:
            return False
        open_dt, close_dt = info.open_dt(), info.close_dt()
        assert open_dt is not None and close_dt is not None
        return open_dt <= et < close_dt

    def next_session_open(self, now: datetime) -> datetime:
        et = to_et(now)
        info = self.scheduled_session(et.date())
        open_dt = info.open_dt()
        if open_dt is not None and et < open_dt:
            return open_dt
        return self.scheduled_session(self.next_trading_day(et.date())).open_dt()  # type: ignore[return-value]

    def previous_session_close(self, now: datetime) -> datetime:
        """Most recent regular-session close strictly before `now`."""
        et = to_et(now)
        info = self.scheduled_session(et.date())
        close_dt = info.close_dt()
        if close_dt is not None and et >= close_dt:
            return close_dt
        prev = self.previous_trading_day(et.date())
        return self.scheduled_session(prev).close_dt()  # type: ignore[return-value]


def resolve_et_schedule(hhmm: str, d: date) -> dict[str, str]:
    """A schedule defined in ET, stored as ET + resolved UTC instant (§15),
    so a DST change cannot shift it by an hour unnoticed."""
    hour, minute = (int(p) for p in hhmm.split(":"))
    et_dt = datetime.combine(d, time(hour, minute), tzinfo=ET)
    roundtrip = et_dt.astimezone(UTC).astimezone(ET)
    if roundtrip.replace(tzinfo=None) != et_dt.replace(tzinfo=None):
        raise ValueError(f"nonexistent ET wall time (DST gap): {hhmm} on {d}")
    if et_dt.utcoffset() != et_dt.replace(fold=1).utcoffset():
        raise ValueError(f"ambiguous ET wall time (DST fold): {hhmm} on {d}")
    return {"et": et_dt.isoformat(), "utc": to_utc_iso(et_dt)}