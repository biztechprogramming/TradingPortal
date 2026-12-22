"""Pushes data to open pages, so that no page has to poll.

A page opens one WebSocket and names the feeds it wants: ``status``,
``quotes``, ``candles?symbol=QQQ&bar_size=1h&days=36``. Each feed is read once
on its own schedule however many pages watch it, only while one does, and is
sent only when it changed. Reads run on their own threads and still give way
to orders (see ``priority``).

A slow page never builds up a queue: it gets the newest version of each feed
when it is ready for it. A heartbeat lets the page notice a dead connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qsl

import anyio
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

log = logging.getLogger("trading.push")

HEARTBEAT_SECONDS = 4.0
#: A page that cannot take a message for this long is gone.
SEND_TIMEOUT_SECONDS = 10.0
AUTH_TIMEOUT_SECONDS = 10.0
#: Soonest a feed is read again after being kicked.
MIN_GAP_SECONDS = 0.3
MAX_FEEDS_PER_PAGE = 60
READ_THREADS = 16
#: Closed with this when the token is wrong, so the page asks for one.
BAD_TOKEN = 4401


@dataclass(frozen=True)
class Source:
    """How to read a feed: ``read(**args)`` every ``every`` seconds."""

    read: Callable[..., Any]
    every: float
    #: Read again at once after an order or a kick from a page.
    kicked: bool = False


@dataclass(eq=False)
class _Feed:
    key: str
    source: Source
    args: dict[str, str]
    pages: set["_Page"] = field(default_factory=set)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    message: str | None = None
    digest: bytes = b""
    task: asyncio.Task | None = None


@dataclass(eq=False)
class _Page:
    """What one page still has to be sent: at most one message per feed."""

    pending: dict[str, str] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)

    def put(self, key: str, message: str) -> None:
        self.pending[key] = message
        self.ready.set()


class Hub:
    def __init__(self, sources: dict[str, Source], token: str) -> None:
        self._sources = sources
        self._token = token
        self._feeds: dict[str, _Feed] = {}
        self._threads: anyio.CapacityLimiter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # --- feeds ------------------------------------------------------------

    def _watch(self, page: _Page, key: str) -> None:
        feed = self._feeds.get(key)
        if feed is None:
            name, _, query = key.partition("?")
            source = self._sources.get(name)
            if source is None:
                raise ValueError(f"no feed named {name!r}")
            feed = _Feed(key, source, dict(parse_qsl(query)))
            self._feeds[key] = feed
            feed.task = asyncio.create_task(self._run(feed))
        feed.pages.add(page)
        if feed.message is not None:
            page.put(key, feed.message)

    def _unwatch(self, page: _Page, key: str) -> None:
        feed = self._feeds.get(key)
        if feed is None:
            return
        feed.pages.discard(page)
        page.pending.pop(key, None)
        if not feed.pages:
            del self._feeds[key]
            if feed.task is not None:
                feed.task.cancel()

    def _read(self, feed: _Feed) -> tuple[str, bytes, bool]:
        """Runs on a reader thread: the message, its fingerprint, and whether
        newer data is already on its way."""
        body = jsonable_encoder(feed.source.read(**feed.args))
        data = bytes(JSONResponse(body).body)
        same = body
        if isinstance(body, dict) and "generated_at" in body:
            same = {k: v for k, v in body.items() if k != "generated_at"}
        digest = hashlib.blake2b(
            data if same is body else json.dumps(same).encode(), digest_size=16).digest()
        soon = isinstance(body, dict) and body.get("refreshing") is True
        return f'{{"feed":{json.dumps(feed.key)},"data":{data.decode()}}}', digest, soon

    async def _run(self, feed: _Feed) -> None:
        failed = False
        while True:
            started = time.monotonic()
            feed.wake.clear()
            wait = feed.source.every
            try:
                message, digest, soon = await anyio.to_thread.run_sync(
                    self._read, feed, limiter=self._threads, abandon_on_cancel=True)
                failed = False
                if soon:
                    wait = min(wait, 2.5)
                if digest != feed.digest:
                    feed.message, feed.digest = message, digest
                    for page in feed.pages:
                        page.put(feed.key, message)
            except Exception as exc:
                if not failed:   # said once, not every second
                    log.warning("feed %s: %s: %s", feed.key, type(exc).__name__, exc)
                failed = True
                wait = max(wait, 2.0)
            try:
                await asyncio.wait_for(
                    feed.wake.wait(), max(0.05, wait - (time.monotonic() - started)))
                await asyncio.sleep(MIN_GAP_SECONDS)
            except asyncio.TimeoutError:
                pass

    def _kick(self) -> None:
        for feed in self._feeds.values():
            if feed.source.kicked:
                feed.wake.set()

    def kick(self) -> None:
        """Read the account feeds again now. Safe from any thread."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._kick)

    # --- pages ------------------------------------------------------------

    async def serve(self, socket: WebSocket) -> None:
        await socket.accept()
        self._loop = asyncio.get_running_loop()
        if self._threads is None:
            self._threads = anyio.CapacityLimiter(READ_THREADS)
        page, watching = _Page(), set()
        sender: asyncio.Task | None = None
        try:
            hello = await asyncio.wait_for(socket.receive_json(), AUTH_TIMEOUT_SECONDS)
            token = str(hello.get("token", "")) if isinstance(hello, dict) else ""
            if not hmac.compare_digest(token.encode(), self._token.encode()):
                await socket.close(BAD_TOKEN)
                return
            sender = asyncio.create_task(self._send(socket, page))
            while True:
                ask = asyncio.create_task(socket.receive_json())
                await asyncio.wait({ask, sender}, return_when=asyncio.FIRST_COMPLETED)
                if sender.done():
                    ask.cancel()
                    break
                message = ask.result()
                if not isinstance(message, dict):
                    continue
                key = str(message.get("watch") or "")
                if key and key not in watching and len(watching) < MAX_FEEDS_PER_PAGE:
                    try:
                        self._watch(page, key)
                        watching.add(key)
                    except ValueError as exc:
                        log.warning("page asked for %s", exc)
                gone = str(message.get("unwatch") or "")
                if gone in watching:
                    watching.discard(gone)
                    self._unwatch(page, gone)
                if message.get("kick"):
                    self._kick()
        except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, KeyError, RuntimeError):
            pass
        finally:
            if sender is not None:
                sender.cancel()
            for key in watching:
                self._unwatch(page, key)
            try:
                await asyncio.wait_for(socket.close(), 1.0)
            except Exception:
                pass   # already closed

    async def _send(self, socket: WebSocket, page: _Page) -> None:
        try:
            while True:
                try:
                    await asyncio.wait_for(page.ready.wait(), HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    await asyncio.wait_for(socket.send_text('{"beat":1}'), SEND_TIMEOUT_SECONDS)
                    continue
                page.ready.clear()
                while page.pending:
                    key = next(iter(page.pending))
                    await asyncio.wait_for(
                        socket.send_text(page.pending.pop(key)), SEND_TIMEOUT_SECONDS)
        except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, OSError):
            return
