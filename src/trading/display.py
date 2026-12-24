"""Dashboard reads that never hold up an order.

Everything here is for *showing* data. Orders always ask the broker directly.

* :class:`Shared` lets every panel that wants the same thing share one read.
* :class:`CandleRefresher` downloads bars in the background, so a chart
  request is answered from the local store and never waits on a broker.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Hashable, Sequence

from . import priority

log = logging.getLogger("trading.display")


class Shared:
    """Short-lived results, one fetch at a time per key.

    A result is dropped as soon as any order work starts or ends, so the
    first read after a trade always shows that trade. Failures are shared
    too, or every waiting panel would repeat the same slow failure.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[Hashable, threading.Lock] = {}
        self._kept: dict[Hashable, tuple[int, float, Any, Exception | None]] = {}

    def get(self, key: Hashable, ttl: float, fetch: Callable[[], Any]) -> Any:
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            kept = self._kept.get(key)
            if (kept is None or kept[0] != priority.epoch()
                    or time.monotonic() - kept[1] >= ttl):
                epoch = priority.epoch()
                value, error = None, None
                try:
                    value = fetch()
                except Exception as exc:
                    error = exc
                kept = (epoch, time.monotonic(), value, error)
                self._kept[key] = kept
        if kept[3] is not None:
            raise kept[3]
        return kept[2]

    def clear(self) -> None:
        with self._guard:
            self._locks = {}
            self._kept = {}


class CandleRefresher:
    """Decides when a series is due and downloads it off the request thread."""

    #: A symbol with a live quote only needs its bars corrected now and then.
    QUOTED_SECONDS = 60.0
    #: Without one, the newest minute bar *is* the live price. IBKR allows 60
    #: history requests per 10 minutes and refuses a repeat within 15 seconds.
    UNQUOTED_MINUTE_SECONDS = 20.0
    UNQUOTED_SECONDS = 120.0
    #: Longest a request waits when there is nothing stored to show yet.
    FIRST_LOAD_SECONDS = 10.0

    def __init__(self, candles: Any, brokers: Callable[[], Sequence[Any]],
                 quoted: Callable[[str], bool]) -> None:
        self.candles = candles
        self._brokers = brokers
        self._quoted = quoted
        self._lock = threading.Lock()
        self._running: dict[tuple[str, str], Future] = {}
        self._started: dict[tuple[str, str], float] = {}
        self._days: dict[tuple[str, str], int] = {}
        self._meta: dict[tuple[str, str], dict[str, Any]] = {}
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="candles")

    def _interval(self, symbol: str, stored: str) -> float:
        settings = self.candles.settings
        if stored == settings.session_bar_size:
            return (settings.session_refresh_seconds if self._quoted(symbol)
                    else self.UNQUOTED_MINUTE_SECONDS)
        return self.QUOTED_SECONDS if self._quoted(symbol) else self.UNQUOTED_SECONDS

    def request(self, symbol: str, stored: str, days: int) -> bool:
        """Refresh the series if it is due. True while a download is running."""
        symbol = symbol.upper()
        key = (symbol, stored)
        interval = self._interval(symbol, stored)
        with self._lock:
            running = self._running.get(key)
            if running is None or running.done():
                started = self._started.get(key)
                due = (started is None or days > self._days.get(key, 0)
                       or time.monotonic() - started >= interval)
                if not due or priority.is_trading():
                    return False
                self._started[key] = time.monotonic()
                self._days[key] = max(days, self._days.get(key, 0))
                running = self._pool.submit(self._run, key, days)
                self._running[key] = running
        if self.candles.store.coverage(symbol, stored)[2] == 0:
            try:
                running.result(self.FIRST_LOAD_SECONDS)
            except Exception:   # still downloading; the page asks again
                pass
        return not running.done()

    def running(self, symbol: str, stored: str) -> bool:
        with self._lock:
            future = self._running.get((symbol.upper(), stored))
        return future is not None and not future.done()

    def meta(self, symbol: str, stored: str) -> dict[str, Any]:
        return self._meta.get((symbol.upper(), stored), {})

    def _run(self, key: tuple[str, str], days: int) -> None:
        symbol, stored = key
        try:
            self._meta[key] = self.candles.refresh(
                list(self._brokers()), symbol, days, stored)
        except Exception as exc:
            log.info("refreshing %s %s bars failed: %s", symbol, stored, exc)
            self._meta[key] = {"errors": [str(exc)]}
        try:
            self.candles.fill_hours(list(self._brokers()), symbol, stored)
        except Exception as exc:
            log.info("filling %s %s bars failed: %s", symbol, stored, exc)
