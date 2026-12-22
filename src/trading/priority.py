"""Orders go first: dashboard broker reads wait while a command is trading.

Every broker request a command makes competes with the dashboard's polling
(status, holdings, quotes, candles) for the same connection and the same
broker rate limit. While any command or order action runs, a request from a
thread that is not doing that work waits its turn, up to ``MAX_WAIT_SECONDS``,
so the dashboard can never delay an order. The dashboard keeps showing its
last snapshot in the meantime.

Threads doing order work mark themselves with :func:`trading`. A pool that
order work fans out to must carry the mark over with :func:`carry`.
"""

from __future__ import annotations

import functools
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, TypeVar

T = TypeVar("T")

#: Longest a dashboard read waits for order work before going anyway.
MAX_WAIT_SECONDS = 30.0

_cond = threading.Condition()
_active = 0
_epoch = 0
_local = threading.local()


def _marked() -> bool:
    return getattr(_local, "on", False)


@contextmanager
def trading() -> Iterator[None]:
    """Run the block as order work: other broker reads wait for it."""
    global _active, _epoch
    before = _marked()
    _local.on = True
    with _cond:
        _active += 1
        _epoch += 1
    try:
        yield
    finally:
        _local.on = before
        with _cond:
            _active -= 1
            _epoch += 1
            _cond.notify_all()


@contextmanager
def exempt() -> Iterator[None]:
    """Never wait, without holding anything else up (health checks)."""
    before = _marked()
    _local.on = True
    try:
        yield
    finally:
        _local.on = before


def carry(fn: Callable[..., T]) -> Callable[..., T]:
    """Wrap ``fn`` so a pool thread runs it with the caller's mark."""
    if not _marked():
        return fn

    def run(*args, **kwargs) -> T:
        with exempt():
            return fn(*args, **kwargs)
    return run


def order_work(fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator: the whole call is order work (see :func:`trading`)."""
    @functools.wraps(fn)
    def run(*args, **kwargs) -> T:
        with trading():
            return fn(*args, **kwargs)
    return run


def is_order_thread() -> bool:
    """True on a thread doing order work or a health check."""
    return _marked()


def is_trading() -> bool:
    with _cond:
        return _active > 0


def epoch() -> int:
    """Changes whenever order work starts or ends, so shared reads expire."""
    with _cond:
        return _epoch


def wait_turn(max_wait: float = MAX_WAIT_SECONDS) -> None:
    """Called before every broker request; returns at once for order work."""
    if _marked():
        return
    deadline = time.monotonic() + max_wait
    with _cond:
        while _active > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            _cond.wait(left)
