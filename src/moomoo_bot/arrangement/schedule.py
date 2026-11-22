"""§10.6 cadence: which arrangement run belongs to `now`, and may it write.

Times are ET. One run per (session date, kind) is the caller's job; this module
only answers what `now` is for.
"""
from __future__ import annotations

from datetime import date, datetime, time

from ..calendar import REGULAR_OPEN, to_et

PROXY_TIMES = (time(5, 0), time(6, 0), time(7, 0), time(8, 20), time(8, 45))
FREEZE_START = time(9, 5)
FREEZE_WINDOW_END = time(9, 20)
FREEZE_DEADLINE = time(9, 25)  # hard write stop (§8.8): target 09:20, never past 09:25
DAILY_TIME = time(16, 35)
NARROW_TIME = time(12, 30)
WINDOW_MINUTES = 5


def _after(slot: time, now: time, minutes: int = WINDOW_MINUTES) -> bool:
    end = (slot.hour * 60 + slot.minute) + minutes
    return slot <= now < time(end // 60, end % 60)


def run_kind(now: datetime, calendar) -> str | None:
    et = to_et(now)
    day, t = et.date(), et.time()
    if not calendar.is_trading_day(day):
        return None
    if _after(DAILY_TIME, t):
        return "daily"
    if FREEZE_START <= t < FREEZE_WINDOW_END:
        return "freeze"
    if any(_after(slot, t) for slot in PROXY_TIMES):
        return "proxy"
    if _after(NARROW_TIME, t) and not calendar.scheduled_session(day).is_half_day:
        return "narrow"
    return None


def may_write(now: datetime, kind: str, calendar) -> bool:
    """§10.2: only the freeze run writes membership, and never at/after the
    09:25 ET hard deadline."""
    et = to_et(now)
    return (kind == "freeze" and calendar.is_trading_day(et.date())
            and et.time() < FREEZE_DEADLINE
            and calendar.scheduled_session(et.date()).open_et == REGULAR_OPEN)


def session_date(now: datetime, calendar) -> date:
    """The session the plan is for. After the close that is the next trading
    day; pre-open it is today (trading_session_date still calls it yesterday)."""
    return calendar.next_trading_day(calendar.trading_session_date(now))
