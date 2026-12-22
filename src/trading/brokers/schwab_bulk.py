"""One Schwab request for every account under a login, for the dashboard.

Reading each account on its own costs two requests per account per refresh.
Schwab allows about 120 a minute for the whole app, so with several accounts
the dashboard alone could use that up and make an order's own requests come
back 429. :class:`ReadBudget` keeps the dashboard well under the limit and
leaves the rest for orders. Orders never use anything in this module.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

from ..display import Shared


class ReadBudget:
    """Caps dashboard requests per minute; order requests count, never wait."""

    PER_MINUTE = 90
    #: Above this the per-second quotes slow down to leave room.
    BUSY = 65
    MAX_WAIT_SECONDS = 20.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._times: deque[float] = deque()
        self._paused_until = 0.0

    def _trim(self, now: float) -> None:
        while self._times and now - self._times[0] >= 60:
            self._times.popleft()

    def used(self) -> int:
        with self._lock:
            self._trim(time.monotonic())
            return len(self._times)

    def busy(self) -> bool:
        return self.used() >= self.BUSY

    def record(self) -> None:
        with self._lock:
            self._times.append(time.monotonic())

    def pause(self, seconds: float) -> None:
        """Schwab said 429: hold the dashboard back, not the orders."""
        with self._lock:
            self._paused_until = max(self._paused_until, time.monotonic() + seconds)

    def wait(self) -> None:
        """Take a slot for a dashboard request, waiting (bounded) for one."""
        deadline = time.monotonic() + self.MAX_WAIT_SECONDS
        while True:
            with self._lock:
                now = time.monotonic()
                self._trim(now)
                delay = self._paused_until - now
                if len(self._times) >= self.PER_MINUTE:
                    delay = max(delay, 60 - (now - self._times[0]))
                if delay <= 0 or now >= deadline:
                    self._times.append(now)
                    return
            time.sleep(min(delay, max(0.0, deadline - now), 1.0) + 0.001)


class LoginReads:
    """Every account's balances, positions and orders under one login."""

    #: Long enough for all the accounts' panels to share one answer.
    TTL_SECONDS = 3.0

    def __init__(self) -> None:
        self._shared = Shared()
        self._hashes: dict[str, str] = {}

    def _by_hash(self, request: Callable[..., Any], number: Any) -> str | None:
        number = str(number or "")
        if number not in self._hashes:
            rows = request("GET", "/trader/v1/accounts/accountNumbers").json() or []
            self._hashes = {str(r.get("accountNumber", "")): str(r.get("hashValue", ""))
                            for r in rows}
        return self._hashes.get(number)

    def accounts(self, request: Callable[..., Any]) -> dict[str, dict[str, Any]]:
        """Account payload (balances and positions) by account hash."""
        def fetch() -> dict[str, dict[str, Any]]:
            rows = request("GET", "/trader/v1/accounts",
                           params={"fields": "positions"}).json() or []
            out = {}
            for row in rows:
                payload = row.get("securitiesAccount", row) or {}
                key = self._by_hash(request, payload.get("accountNumber"))
                if key:
                    out[key] = payload
            return out
        return self._shared.get("accounts", self.TTL_SECONDS, fetch)

    def orders(self, request: Callable[..., Any], params: dict[str, Any],
               ) -> dict[str, list[dict[str, Any]]]:
        """Raw orders by account hash; an account without any is absent."""
        def fetch() -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for raw in request("GET", "/trader/v1/orders", params=params).json() or []:
                key = self._by_hash(request, raw.get("accountNumber"))
                if key is None:
                    raise ValueError("Schwab returned an order without a known account")
                out.setdefault(key, []).append(raw)
            return out
        return self._shared.get("orders", self.TTL_SECONDS, fetch)


_lock = threading.Lock()
_budgets: dict[str, ReadBudget] = {}
_logins: dict[str, LoginReads] = {}


def budget_for(app: str) -> ReadBudget:
    with _lock:
        return _budgets.setdefault(app, ReadBudget())


def reads_for(login: str) -> LoginReads:
    with _lock:
        return _logins.setdefault(login, LoginReads())
