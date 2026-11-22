"""Sliding-window rate limiter honoring observed broker limits (S1 gate 8).

The broker counts every market-data read (quote, kline, order book, snapshot)
against ONE shared quota: a live sweep showed exactly 30 successes and then
ret_code=-11 for the rest. All of them therefore share a single joint bucket.
The window carries a margin: a call made exactly one window ago still counts
server-side, so releasing at the boundary alone still earns -11.
"""

from __future__ import annotations

import threading
import time
from collections import deque

DEFAULT_LIMITS = {"order": (10, 30.0), "quote": (30, 30.0)}
MARKET_DATA_KINDS = {"kline"}  # folded into the quote bucket
WINDOW_MARGIN_SECONDS = 0.5
PENALTY_RECOVERY_SECONDS = 60.0  # each quiet minute returns 10% of full rate
PENALTY_RECOVERY_FACTOR = 1.1


class RateLimiter:
    def __init__(self, limits: dict[str, tuple[int, float]] | None = None,
                 *, sleep=time.sleep):
        # bucket -> (max_calls, window_seconds)
        self._limits = dict(limits or DEFAULT_LIMITS)
        self._calls: dict[str, deque[float]] = {k: deque() for k in self._limits}
        self._penalty: dict[str, float] = {}
        self._penalty_at: dict[str, float] = {}
        self._cooldown_until = 0.0
        self._lock = threading.Lock()
        self._sleep = sleep

    def _bucket(self, kind: str) -> str:
        return "quote" if kind in MARKET_DATA_KINDS else kind

    def _allowance(self, bucket: str) -> tuple[int, float]:
        max_calls, window = self._limits[bucket]
        penalty = self._penalty.get(bucket, 1.0)
        if penalty < 1.0:
            quiet = time.monotonic() - self._penalty_at.get(bucket, 0.0)
            steps = int(quiet / PENALTY_RECOVERY_SECONDS)
            if steps > 0:
                penalty = min(1.0, penalty * PENALTY_RECOVERY_FACTOR ** steps)
                self._penalty[bucket] = penalty
                self._penalty_at[bucket] += steps * PENALTY_RECOVERY_SECONDS
        return max(1, int(max_calls * penalty)), window

    def acquire(self, kind: str, timeout: float = 60.0) -> None:
        bucket = self._bucket(kind)
        if bucket not in self._limits:
            return
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                pause = self._cooldown_until - time.monotonic()
            if pause > 0:
                if time.monotonic() + pause > deadline:
                    raise TimeoutError(f"rate limit wait exceeded for {kind!r}")
                self._sleep(min(pause, 0.25))
                continue
            with self._lock:
                now = time.monotonic()
                max_calls, window = self._allowance(bucket)
                calls = self._calls[bucket]
                while calls and now - calls[0] >= window + WINDOW_MARGIN_SECONDS:
                    calls.popleft()
                if len(calls) < max_calls:
                    calls.append(now)
                    return
                wait = window + WINDOW_MARGIN_SECONDS - (now - calls[0])
            if time.monotonic() + wait > deadline:
                raise TimeoutError(f"rate limit wait exceeded for {kind!r}")
            self._sleep(min(wait, 0.25))

    def try_acquire(self, kind: str) -> bool:
        """Non-blocking variant for optional background reads: consume a slot
        only when one is immediately available, never sleep or wait."""
        bucket = self._bucket(kind)
        if bucket not in self._limits:
            return True
        with self._lock:
            now = time.monotonic()
            if self._cooldown_until > now:
                return False
            max_calls, window = self._allowance(bucket)
            calls = self._calls[bucket]
            while calls and now - calls[0] >= window + WINDOW_MARGIN_SECONDS:
                calls.popleft()
            if len(calls) >= max_calls:
                return False
            calls.append(now)
            return True

    def penalize(self, kind: str, cooldown: float | None = None) -> None:
        """A -11 means our budget math was wrong: halve the bucket and pause
        callers. The pause spans the full server window — a short retry lands in
        the same exhausted window and burns the allowance again (live soak
        2026-11-19). The bucket creeps back 10% per quiet minute so one bad
        window (another process sharing the account quota) does not degrade the
        whole session."""
        bucket = self._bucket(kind)
        if bucket not in self._limits:
            return
        with self._lock:
            window = self._limits[bucket][1]
            self._penalty[bucket] = max(0.25, self._penalty.get(bucket, 1.0) * 0.5)
            self._penalty_at[bucket] = time.monotonic()
            pause = cooldown if cooldown is not None else window
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + pause)


def rate_limiter_from_config(config) -> RateLimiter:
    """Build the limiter from broker.rate_limits. Klines share the quote bucket
    because the broker quota is joint: a bar sweep must not oversubscribe it."""
    window = 30.0
    limits = {
        "order": (int(config.get("broker.rate_limits.order_calls_per_30s", 10)), window),
        "quote": (int(config.get("broker.rate_limits.quote_calls_per_30s", 30)), window),
    }
    return RateLimiter(limits)
