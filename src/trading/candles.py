"""Cached OHLCV candles, backed by SQLite.

Ninety days of hourly extended-hours bars is roughly 1,400 rows per symbol.
Re-fetching that on every dashboard refresh would be slow and would burn
broker rate limit for data that, by definition, cannot change: a bar that
closed last Tuesday is final.

So the cache is authoritative for everything except the recent edge, and a
refresh does the smallest fetch that can be correct:

* **Nothing cached** — fetch the whole window.
* **History does not reach back far enough** — fetch the missing head.
* **An interior gap** (a day the server was down) — fetch just that span.
* **Otherwise** — fetch only the last ``CANDLE_REFRESH_HOURS`` (default 2),
  which is what refreshes the still-forming current bar and the one behind
  it.

The last case is the common one and costs a single small request per symbol.

Schema changes go in :data:`MIGRATIONS` as new numbered entries, applied in
order and recorded in ``schema_version``. Existing entries are never edited —
an already-applied migration will not run again, so changing one would leave
old and new databases with different shapes.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from .models import FUTURES_ROOTS, Bar
from .session import EXTENDED_CLOSE, EXTENDED_OPEN
from .rolls import rebase, roll_adjustment

log = logging.getLogger("trading.candles")

#: Ordered schema migrations. Append only; never edit an existing entry.
MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS bars (
            symbol  TEXT    NOT NULL,
            ts      INTEGER NOT NULL,   -- bar OPEN, epoch seconds UTC
            open    REAL    NOT NULL,
            high    REAL    NOT NULL,
            low     REAL    NOT NULL,
            close   REAL    NOT NULL,
            volume  REAL    NOT NULL DEFAULT 0,
            source  TEXT    NOT NULL DEFAULT '',
            fetched_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (symbol, ts)
        );
        CREATE INDEX IF NOT EXISTS bars_symbol_ts ON bars (symbol, ts);
        """,
    ),
    (
        2,
        """
        -- Ranges we have already asked a broker for. A market holiday leaves a
        -- permanent hole that no fetch can fill, so without this the gap
        -- detector would re-request the same dead span on every refresh.
        CREATE TABLE IF NOT EXISTS fetched_ranges (
            symbol     TEXT    NOT NULL,
            start_ts   INTEGER NOT NULL,
            end_ts     INTEGER NOT NULL,
            fetched_at REAL    NOT NULL,
            PRIMARY KEY (symbol, start_ts, end_ts)
        );
        CREATE INDEX IF NOT EXISTS fetched_symbol ON fetched_ranges (symbol);
        """,
    ),
    (
        3,
        """
        -- Bar size becomes part of a bar's identity. Session extremes are
        -- derived from a minute series while the chart uses hourly bars, and
        -- without this the two would collide on (symbol, ts).
        -- SQLite cannot alter a primary key, so the table is rebuilt.
        CREATE TABLE IF NOT EXISTS bars_v3 (
            symbol   TEXT    NOT NULL,
            bar_size TEXT    NOT NULL,
            ts       INTEGER NOT NULL,
            open     REAL    NOT NULL,
            high     REAL    NOT NULL,
            low      REAL    NOT NULL,
            close    REAL    NOT NULL,
            volume   REAL    NOT NULL DEFAULT 0,
            source   TEXT    NOT NULL DEFAULT '',
            fetched_at REAL  NOT NULL DEFAULT 0,
            PRIMARY KEY (symbol, bar_size, ts)
        );
        INSERT OR IGNORE INTO bars_v3
            (symbol, bar_size, ts, open, high, low, close, volume, source, fetched_at)
        SELECT symbol, '1h', ts, open, high, low, close, volume, source, fetched_at
        FROM bars;
        DROP TABLE bars;
        ALTER TABLE bars_v3 RENAME TO bars;
        CREATE INDEX IF NOT EXISTS bars_lookup ON bars (symbol, bar_size, ts);

        -- Fetch bookkeeping is likewise per bar size.
        ALTER TABLE fetched_ranges ADD COLUMN bar_size TEXT NOT NULL DEFAULT '1h';
        """,
    ),
    (
        4,
        """
        -- Deep history is backfilled a year at a time, oldest-first gaps
        -- excepted. Once a source has nothing older, the series is marked
        -- complete so the backfill never asks again.
        CREATE TABLE IF NOT EXISTS history_done (
            symbol   TEXT NOT NULL,
            bar_size TEXT NOT NULL,
            done_at  REAL NOT NULL,
            PRIMARY KEY (symbol, bar_size)
        );
        """,
    ),
    (
        5,
        """
        -- The contract a back-adjusted continuous future is scaled to. When
        -- the front month rolls, every cached bar is on the old scale.
        CREATE TABLE IF NOT EXISTS series_version (
            symbol  TEXT NOT NULL PRIMARY KEY,
            version TEXT NOT NULL,
            seen_at REAL NOT NULL
        );
        """,
    ),
]

HOUR = 3600
ET = ZoneInfo("America/New_York")
#: thinkorswim aggregates intraday bars from midnight Central, so its 4H
#: bars start at 00/04/08/12/16/20 CT (01/05/09/13/17/21 ET). Ours match.
CT = ZoneInfo("America/Chicago")

#: Bar sizes built from a stored series rather than fetched:
#: ``{size: (stored size, bucket)}``. A bucket is hours (int), ``"week"``
#: or ``"month"``.
DERIVED: dict[str, tuple[str, int | str]] = {
    "2h": ("1h", 2), "4h": ("1h", 4), "1w": ("1d", "week"), "1mo": ("1d", "month"),
    # Built from the 1-minute session series, which is kept, not pruned.
    "5min": ("1min", "5min"), "15min": ("1min", "15min"), "30min": ("1min", "30min"),
}

#: The stored series of whole trading days: regular session only, kept
#: forever, and fetched back as far as the broker goes.
DAILY = "1d"


def day_start(ts: float) -> int:
    """Midnight Eastern of the trading day ``ts`` falls on.

    Brokers stamp daily bars differently (IBKR a bare date at UTC midnight,
    Schwab midnight Central), so daily bars are re-stamped to this before
    they are stored and both sources land on the same row.
    """
    local = datetime.fromtimestamp(ts + 12 * HOUR if _utc_midnight(ts) else ts, ET)
    return int(datetime(local.year, local.month, local.day, tzinfo=ET).timestamp())


def trades_overnight(symbol: str) -> bool:
    """Futures trade around the clock; their overnight bars are full bars."""
    return symbol.upper() in FUTURES_ROOTS


def day_session(symbol: str, bars: Sequence[Bar]) -> list[Bar]:
    """Intraday bars between 04:00 and 20:00 Eastern, Monday to Friday.

    Brokers send a stock's overnight bars on some nights and not others, and
    a handful of shares makes a whole bar, which bends the Keltner lines that
    stops are set from. They stay stored; they are only left out here.
    """
    if trades_overnight(symbol):
        return list(bars)
    out = []
    for bar in bars:
        local = datetime.fromtimestamp(bar.ts, ET)
        if local.weekday() < 5 and EXTENDED_OPEN <= local.time() < EXTENDED_CLOSE:
            out.append(bar)
    return out


def _restamp_daily(bars: Sequence[Bar]) -> list[Bar]:
    return [Bar(symbol=b.symbol, ts=day_start(b.ts), open=b.open, high=b.high,
                low=b.low, close=b.close, volume=b.volume) for b in bars]


def _utc_midnight(ts: float) -> bool:
    # A bare date at 00:00 UTC is the evening before in Eastern time.
    return int(ts) % 86400 == 0


def _bucket_start(ts: float, bucket: int | str) -> int:
    if isinstance(bucket, str) and bucket.endswith("min"):
        # Minute buckets: every timezone we use is a whole hour off UTC, so
        # flooring epoch seconds lands on :00, :05, :15, :30 Eastern.
        step = int(bucket[:-3]) * 60
        return int(ts) - int(ts) % step
    local = datetime.fromtimestamp(ts, ET)
    if bucket == "week":
        monday = local.date() - timedelta(days=local.weekday())
        return int(datetime(monday.year, monday.month, monday.day, tzinfo=ET).timestamp())
    if bucket == "day":
        return day_start(ts)
    if bucket == "month":
        return int(datetime(local.year, local.month, 1, tzinfo=ET).timestamp())
    local = datetime.fromtimestamp(ts, CT)
    start = local.replace(hour=local.hour // bucket * bucket, minute=0,
                          second=0, microsecond=0)
    return int(start.timestamp())


def aggregate(bars: Sequence[Bar], hours: int | str) -> list[Bar]:
    """Roll bars up into ``hours``-hour, weekly or monthly bars.

    Hour buckets count from midnight Central, as thinkorswim does, so 4h
    bars start at 01:00, 05:00, 09:00, 13:00, 17:00 and 21:00 Eastern and
    match its 4H chart bar for bar. Weeks start on Monday and months on the
    1st, both at midnight Eastern.
    """
    out: list[Bar] = []
    key = None
    for bar in bars:
        k = _bucket_start(bar.ts, hours)
        if k != key:
            out.append(Bar(symbol=bar.symbol, ts=k, open=bar.open, high=bar.high,
                           low=bar.low, close=bar.close, volume=bar.volume))
            key = k
        else:
            last = out[-1]
            out[-1] = Bar(symbol=last.symbol, ts=last.ts, open=last.open,
                          high=max(last.high, bar.high), low=min(last.low, bar.low),
                          close=bar.close, volume=last.volume + bar.volume)
    return out


class CandleStore:
    """SQLite-backed bar cache. Safe to use from several threads."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # The API serves requests on a thread pool, so the connection is
        # shared with check_same_thread=False and guarded by _lock.
        self._db = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=10.0
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                " version INTEGER PRIMARY KEY,"
                " applied_at REAL NOT NULL)"
            )
            applied = {
                row["version"]
                for row in self._db.execute("SELECT version FROM schema_version")
            }
            for version, sql in sorted(MIGRATIONS):
                if version in applied:
                    continue
                self._db.executescript(sql)
                self._db.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    (version, time.time()),
                )
                log.info("candle store: applied migration %d", version)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- writes -----------------------------------------------------------

    def upsert(self, bars: Iterable[Bar], source: str = "",
               bar_size: str = "1h") -> int:
        """Insert or replace bars. Returns how many rows were written.

        Replace rather than ignore: the most recent bar of a session is still
        forming, so a later fetch of the same timestamp is a *correction* and
        must win over what is already stored.
        """
        rows = [
            (b.symbol.upper(), bar_size, int(b.ts), b.open, b.high, b.low,
             b.close, b.volume, source, time.time())
            for b in bars
        ]
        if not rows:
            return 0
        with self._lock:
            self._db.executemany(
                "INSERT INTO bars"
                " (symbol, bar_size, ts, open, high, low, close, volume,"
                "  source, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol, bar_size, ts) DO UPDATE SET"
                "  open=excluded.open, high=excluded.high, low=excluded.low,"
                "  close=excluded.close, volume=excluded.volume,"
                "  source=excluded.source, fetched_at=excluded.fetched_at",
                rows,
            )
            self._db.commit()
        return len(rows)

    # --- reads ------------------------------------------------------------

    def bars(self, symbol: str, start: float, end: float,
             bar_size: str = "1h") -> list[Bar]:
        with self._lock:
            cursor = self._db.execute(
                "SELECT symbol, ts, open, high, low, close, volume FROM bars"
                " WHERE symbol = ? AND bar_size = ? AND ts >= ? AND ts <= ?"
                " ORDER BY ts",
                (symbol.upper(), bar_size, int(start), int(end)),
            )
            return [
                Bar(
                    symbol=row["symbol"], ts=row["ts"], open=row["open"],
                    high=row["high"], low=row["low"], close=row["close"],
                    volume=row["volume"],
                )
                for row in cursor
            ]

    def record_fetch(self, symbol: str, start: float, end: float,
                     bar_size: str = "1h") -> None:
        """Remember that this span was requested, filled or not."""
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO fetched_ranges"
                " (symbol, start_ts, end_ts, fetched_at, bar_size)"
                " VALUES (?, ?, ?, ?, ?)",
                (symbol.upper(), int(start), int(end), time.time(), bar_size),
            )
            self._db.commit()

    def was_fetched(self, symbol: str, start: float, end: float,
                    bar_size: str = "1h") -> bool:
        """True when some earlier request already covered this whole span."""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM fetched_ranges"
                " WHERE symbol = ? AND bar_size = ? AND start_ts <= ?"
                " AND end_ts >= ? LIMIT 1",
                (symbol.upper(), bar_size, int(start), int(end)),
            ).fetchone()
        return row is not None

    def source_of(self, symbol: str, bar_size: str, ts: float) -> str | None:
        """Where the stored bar at ``ts`` came from, or None if there is none."""
        with self._lock:
            row = self._db.execute(
                "SELECT source FROM bars WHERE symbol = ? AND bar_size = ?"
                " AND ts = ?", (symbol.upper(), bar_size, int(ts))).fetchone()
        return row["source"] if row else None

    def prune(self, symbol: str, bar_size: str, before: float) -> int:
        """Drop bars older than ``before`` for one series.

        Minute bars exist only to time the current session's extremes, so
        keeping 90 days of them would be ~86k rows per symbol for no benefit.
        """
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM bars WHERE symbol = ? AND bar_size = ? AND ts < ?",
                (symbol.upper(), bar_size, int(before)),
            )
            self._db.commit()
            return cursor.rowcount or 0

    def history_complete(self, symbol: str, bar_size: str = "1h") -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM history_done WHERE symbol = ? AND bar_size = ?",
                (symbol.upper(), bar_size),
            ).fetchone()
        return row is not None

    def mark_history_complete(self, symbol: str, bar_size: str = "1h") -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO history_done (symbol, bar_size, done_at)"
                " VALUES (?, ?, ?)", (symbol.upper(), bar_size, time.time()))
            self._db.commit()

    def version(self, symbol: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT version FROM series_version WHERE symbol = ?",
                (symbol.upper(),)).fetchone()
        return row["version"] if row else None

    def set_version(self, symbol: str, version: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO series_version (symbol, version, seen_at)"
                " VALUES (?, ?, ?)", (symbol.upper(), version, time.time()))
            self._db.commit()

    def bar_sizes(self, symbol: str) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT DISTINCT bar_size FROM bars WHERE symbol = ?",
                (symbol.upper(),)).fetchall()
        return [r["bar_size"] for r in rows]

    def drop_series(self, symbol: str, bar_size: str) -> None:
        """Forget one bar size of ``symbol``: its bars and fetch records."""
        with self._lock:
            for table in ("bars", "fetched_ranges", "history_done"):
                self._db.execute(f"DELETE FROM {table} WHERE symbol = ?"
                                 " AND bar_size = ?", (symbol.upper(), bar_size))
            self._db.commit()

    def reset_series(self, symbol: str, version: str) -> None:
        """Forget every bar and fetch record for ``symbol``; record ``version``."""
        sym = symbol.upper()
        with self._lock:
            for table in ("bars", "fetched_ranges", "history_done"):
                self._db.execute(f"DELETE FROM {table} WHERE symbol = ?", (sym,))
            self._db.execute(
                "INSERT OR REPLACE INTO series_version (symbol, version, seen_at)"
                " VALUES (?, ?, ?)", (sym, version, time.time()))
            self._db.commit()

    def coverage(self, symbol: str,
                 bar_size: str = "1h") -> tuple[int | None, int | None, int]:
        """``(oldest_ts, newest_ts, count)`` for one series."""
        with self._lock:
            row = self._db.execute(
                "SELECT MIN(ts) AS lo, MAX(ts) AS hi, COUNT(*) AS n"
                " FROM bars WHERE symbol = ? AND bar_size = ?",
                (symbol.upper(), bar_size),
            ).fetchone()
        return (row["lo"], row["hi"], row["n"] or 0)

    def interior_gaps(
        self, symbol: str, start: float, end: float, max_gap_hours: float,
        bar_size: str = "1h",
    ) -> list[tuple[int, int]]:
        """Spans inside the cached range with no bars for too long.

        A weekend is a legitimate ~65-hour hole in an extended-hours hourly
        series, so ``max_gap_hours`` has to be larger than that or every
        Monday would look like missing data.
        """
        bars = self.bars(symbol, start, end, bar_size)
        if len(bars) < 2:
            return []
        limit = max_gap_hours * HOUR
        gaps: list[tuple[int, int]] = []
        for previous, current in zip(bars, bars[1:]):
            if current.ts - previous.ts > limit:
                gaps.append((previous.ts, current.ts))
        return gaps


class CandleService:
    """Decides how little can be fetched and still be correct."""

    def __init__(self, settings: Any, store: CandleStore) -> None:
        self.settings = settings
        self.store = store
        self._filled: dict[tuple[str, str], float] = {}   # last good fill
        self._fill_tried: dict[tuple[str, str], float] = {}

    def _fetch(
        self,
        brokers: Sequence[Any],
        symbol: str,
        start: float,
        end: float,
        bar_size: str,
        outside_rth: bool | None = None,
    ) -> tuple[list[Bar], str, list[str]]:
        """Ask each broker in turn until one supplies bars."""
        errors: list[str] = []
        for broker in brokers:
            try:
                if not broker.connected:
                    broker.connect()
                bars = broker.get_price_bars(
                    symbol,
                    start,
                    end,
                    bar_size=bar_size,
                    # A daily bar is the regular session, as every chart
                    # platform draws it.
                    outside_rth=(outside_rth if outside_rth is not None
                                 else bar_size != DAILY
                                 and self.settings.candle_outside_rth),
                )
            except Exception as exc:
                errors.append(f"{broker.name}: {exc}")
                continue
            if bars is None:      # adapter cannot do bars at all
                continue
            if bar_size == DAILY:
                bars = _restamp_daily(bars)
            return bars, broker.name, errors
        return [], "", errors

    def check_roll(self, brokers: Sequence[Any], symbol: str,
                   realign: bool = False) -> str | None:
        """Notice when a continuous future's front month has rolled.

        Returns the current contract (e.g. ``NQZ6``), or None for a series
        that is not a continuous future or when no source can say. History
        is never thrown away at a roll: with ``realign`` the cached bars are
        moved onto the new contract's scale (see :meth:`_roll_over`), which
        takes a multi-year download, so only the background backfill asks
        for it. Until then the stored version stays the old contract.
        """
        for broker in brokers:
            ask = getattr(broker, "series_version", None)
            if ask is None or not broker.connected:
                continue
            try:
                current = ask(symbol)
            except Exception as exc:
                log.info("%s: cannot read the %s front month: %s",
                         broker.name, symbol, exc)
                continue
            if current is None:
                return None
            previous = self.store.version(symbol)
            if previous is None:
                self.store.reset_series(symbol, current)   # first sight
            elif previous != current and realign:
                log.warning("%s rolled %s -> %s: moving cached history onto "
                            "the new contract", symbol, previous, current)
                self._roll_over(broker, symbol, current)
            return current
        return self.store.version(symbol)

    def _roll_over(self, broker: Any, symbol: str, contract: str) -> None:
        """Move every cached bar of ``symbol`` onto ``contract``'s scale.

        The broker's fresh series replaces what it covers; everything older
        is shifted by the roll gap measured where the two overlap. All bar
        sizes are worked out before anything is written, so a failure
        leaves the cache exactly as it was, still on the old contract.
        """
        now = time.time()
        writes: list[tuple[str, list[Bar], list[Bar]]] = []
        for size in self.store.bar_sizes(symbol):
            if size not in (DAILY, self.settings.candle_bar_size):
                writes.append((size, [], []))   # session-timing bars: refetched
                continue
            if size == DAILY:
                fresh = _restamp_daily(broker.get_price_bars(
                    symbol, now - 6 * 365 * 86400, now, bar_size=DAILY,
                    outside_rth=False) or [])
            else:
                fresh = broker.history_chunk(
                    symbol, now, bar_size=size,
                    outside_rth=self.settings.candle_outside_rth)
            old = self.store.bars(symbol, 0, now + 86400, size)
            how = roll_adjustment(old, fresh)
            log.info("%s %s roll adjustment: %s %.4f", symbol, size, *how)
            covered = {b.ts for b in fresh}
            writes.append((size, rebase([b for b in old if b.ts not in covered], how),
                           fresh))
        for size, shifted, fresh in writes:
            if not shifted and not fresh:
                self.store.drop_series(symbol, size)
                continue
            self.store.upsert(shifted, source="rolled", bar_size=size)
            self.store.upsert(fresh, source=broker.name, bar_size=size)
        self.store.set_version(symbol, contract)

    def refresh(
        self,
        brokers: Sequence[Any],
        symbol: str,
        days: int | None = None,
        bar_size: str | None = None,
    ) -> dict[str, Any]:
        """Bring ``symbol`` up to date with the smallest correct fetch."""
        bar_size = bar_size or self.settings.candle_bar_size
        if symbol.upper() in FUTURES_ROOTS:
            current = self.check_roll(brokers, symbol)
            if current and current != self.store.version(symbol):
                # New-contract bars must not land among old-contract ones;
                # the backfill thread realigns first, within ten minutes.
                oldest, newest, count = self.store.coverage(symbol, bar_size)
                return {
                    "symbol": symbol.upper(), "bar_size": bar_size,
                    "reason": "roll pending", "ranges_fetched": [],
                    "bars_written": 0, "source": "", "cached_bars": count,
                    "oldest": oldest, "newest": newest,
                    "errors": [f"{symbol.upper()} rolled to {current}; older "
                               "history is being moved onto the new contract"],
                }
        days = days or self.settings.candle_days
        now = time.time()
        window_start = now - days * 86400
        oldest, newest, count = self.store.coverage(symbol, bar_size)

        ranges: list[tuple[float, float]] = []
        reason: str

        if count == 0 or oldest is None or newest is None:
            ranges = [(window_start, now)]
            reason = "empty cache: full backfill"
        else:
            # Head: history does not reach back far enough yet. Daily
            # history stops where the symbol starts trading, so once asked
            # for, a head the broker had nothing for is not asked again.
            if oldest > window_start + 86400 and not (
                bar_size == DAILY
                and self.store.was_fetched(symbol, window_start, oldest, bar_size)
            ):
                ranges.append((window_start, float(oldest)))
            # Tail: everything since the newest cached bar. Always at least
            # the refresh window, so the still-forming bar gets corrected.
            tail_start = min(
                float(newest), now - self.settings.candle_refresh_hours * HOUR
            )
            ranges.append((tail_start, now))
            # Interior: a span we never filled, e.g. the server was off.
            # Daily bars have none worth chasing: the whole window comes in
            # one request, and weekends and holidays are the only holes.
            gaps = [] if bar_size == DAILY else [
                (a, b)
                for a, b in self.store.interior_gaps(
                    symbol, window_start, now,
                    self.settings.candle_max_gap_hours, bar_size,
                )
                # A holiday or a half-session is a hole the broker simply has
                # no bars for. Asking once is diligence; asking every refresh
                # forever is a bug.
                if not self.store.was_fetched(symbol, a, b, bar_size)
            ]
            ranges.extend((float(a), float(b)) for a, b in gaps)
            reason = (
                "incremental refresh"
                if len(ranges) == 1
                else f"refresh plus {len(ranges) - 1} gap fill(s)"
            )

        written = 0
        source = ""
        errors: list[str] = []
        for start, end in ranges:
            bars, used, errs = self._fetch(brokers, symbol, start, end, bar_size)
            errors.extend(errs)
            if used:
                source = used
                # Only a request that actually reached a broker counts as
                # attempted; a connection failure must stay retryable.
                self.store.record_fetch(symbol, start, end, bar_size)
            if bars:
                written += self.store.upsert(bars, source=used, bar_size=bar_size)

        if bar_size == DAILY:
            errors.extend(self._today_from_intraday(brokers, symbol, now))

        # Minute bars are kept like every other series: the Keltner study
        # builds its 5/15/30-minute timeframes from them.

        oldest, newest, count = self.store.coverage(symbol, bar_size)
        return {
            "symbol": symbol.upper(),
            "bar_size": bar_size,
            "reason": reason,
            "ranges_fetched": [
                {"start": int(a), "end": int(b)} for a, b in ranges
            ],
            "bars_written": written,
            "source": source,
            "cached_bars": count,
            "oldest": oldest,
            "newest": newest,
            "errors": errors,
        }

    #: How often, and how far back the first time, hours are filled in.
    FILL_SECONDS = 600.0
    FIRST_FILL_DAYS = {"1h": 80, "1min": 10}

    def fill_hours(self, brokers: Sequence[Any], symbol: str,
                   bar_size: str) -> int:
        """Add the hours the usual source leaves out, from one that has them.

        Schwab usually sends a stock nothing from 8pm to 7am. Bars too old for
        the regular refresh to touch are also replaced, so each settles on one
        source. Newer ones are only added where no other broker has a bar, or
        the two would keep overwriting each other.
        """
        symbol = symbol.upper()
        first = self.FIRST_FILL_DAYS.get(bar_size)
        if (first is None or symbol in FUTURES_ROOTS
                or not self.settings.candle_outside_rth):
            return 0
        broker = next((b for b in brokers if b.connected
                       and getattr(b, "full_day_bars", False)), None)
        key, now = (symbol, bar_size), time.time()
        if broker is None or now - self._fill_tried.get(key, 0) < self.FILL_SECONDS:
            return 0
        self._fill_tried[key] = now
        last = self._filled.get(key)
        days = first if last is None else min(first, 2 + (now - last) / 86400)
        bars = broker.get_price_bars(symbol, now - days * 86400, now,
                                     bar_size=bar_size, outside_rth=True)
        if not bars:
            return 0
        if bar_size == "1h":
            # IBKR stamps an index's first hour 9:30, Schwab 9:00: write over
            # the stored bar instead of adding the same hour twice.
            bars = [replace(b, ts=b.ts // 3600 * 3600) if b.ts % 3600
                    and self.store.source_of(symbol, "1h", b.ts // 3600 * 3600)
                    is not None else b for b in bars]
        settled = (now - self.settings.candle_refresh_hours * HOUR) // HOUR * HOUR
        keep = [b for b in bars if b.ts < settled
                or self.store.source_of(symbol, bar_size, b.ts) in (None, broker.name)]
        written = self.store.upsert(keep, source=broker.name, bar_size=bar_size)
        self._filled[key] = now
        return written

    def _today_from_intraday(self, brokers: Sequence[Any], symbol: str,
                             now: float) -> list[str]:
        """Stand in for today's daily bar until the broker publishes it.

        Schwab adds a day's candle hours after the close, so without this the
        daily chart is a day behind all session. Today's bar is rolled up from
        30-minute regular-session bars and stored like any other; the
        broker's own candle replaces it once it arrives.
        """
        today = day_start(now)
        local = datetime.fromtimestamp(now, ET)
        if local.weekday() >= 5 or (local.hour, local.minute) < (9, 30):
            return []
        if self.store.source_of(symbol, DAILY, today) not in (None, "intraday"):
            return []   # the broker's own candle is in
        bars, _, errors = self._fetch(brokers, symbol, today, now, "30min",
                                      outside_rth=False)
        if not bars:
            return errors
        self.store.upsert(aggregate(bars, "day"), source="intraday",
                          bar_size=DAILY)
        return errors

    def refresh_plan(self, bar_size: str | None, days: int | None) -> tuple[str, int]:
        """Which stored series a chart needs, and how far back to refresh it.

        Only the recent window is kept fresh; anything older is the deep
        backfill's job, so a long chart never triggers a huge fetch. Daily
        bars are the exception: decades of them are one small request. The
        minute series is only refreshed over the session window.
        """
        bar_size = bar_size or self.settings.candle_bar_size
        days = days or self.settings.candle_days
        stored = DERIVED.get(bar_size, (bar_size, 1))[0]
        if stored == DAILY:
            return stored, days
        if stored == self.settings.session_bar_size:
            return stored, self.settings.session_days
        return stored, min(days, self.settings.candle_days)

    #: Least history sent per stored series: enough to cover the forming month,
    #: a long weekend of hours and one of minutes.
    RECENT_DAYS = {DAILY: 70, "1h": 5}

    def recent(self, symbol: str, days: int) -> dict[str, list[list[float]]]:
        """Newest bars of every timeframe, each starting on a whole bar.

        For the Study page, which shows every stored bar, overnight included.
        """
        now = time.time()
        minute = self.settings.session_bar_size
        out: dict[str, list[list[float]]] = {}
        for size in ("1h", DAILY, *DERIVED):
            stored, per = DERIVED.get(size, (size, 1))
            start = now - max(days, self.RECENT_DAYS.get(stored, 3)) * 86400
            if per != 1:
                start = _bucket_start(start, per)
            bars = self.store.bars(symbol, start, now,
                                   minute if stored == "1min" else stored)
            out[size] = [b.to_row() for b in (bars if per == 1 else aggregate(bars, per))]
        return out

    def series(
        self,
        brokers: Sequence[Any],
        symbol: str,
        days: int | None = None,
        refresh: bool = True,
        bar_size: str | None = None,
        max_bars: int = 6000,
        all_hours: bool = False,
    ) -> dict[str, Any]:
        """Bars for one chart. ``1d``/``1w``/``1mo`` cover all of ``days``.

        ``all_hours`` keeps a stock's overnight and weekend bars in, and adds
        ``line_bars``: the bars without them, which the stop lines come from.
        """
        bar_size = bar_size or self.settings.candle_bar_size
        days = days or self.settings.candle_days
        per = DERIVED.get(bar_size, (bar_size, 1))[1]
        stored, fresh_days = self.refresh_plan(bar_size, days)
        meta: dict[str, Any] = {}
        if refresh:
            meta = self.refresh(brokers, symbol, fresh_days, stored)
        now = time.time()
        bars = self.store.bars(symbol, now - days * 86400, now, stored)
        line_bars: list[Bar] | None = None
        if stored != DAILY and not trades_overnight(symbol):
            line_bars = day_session(symbol, bars)
            if not all_hours:
                bars, line_bars = line_bars, None
        if line_bars is not None and per != 1:
            line_bars = aggregate(line_bars, per)
        if per != 1:
            bars = aggregate(bars, per)
        if stored == DAILY:
            max_bars = max(max_bars, 20000)   # back to the 1950s for an index
        truncated = len(bars) > max_bars
        if truncated:
            bars = bars[-max_bars:]
        oldest, _, _ = self.store.coverage(symbol, stored)
        return {
            "symbol": symbol.upper(),
            "bar_size": bar_size,
            "outside_rth": stored != DAILY and self.settings.candle_outside_rth,
            "overnight": trades_overnight(symbol),
            "days": days,
            # [ts, o, h, l, c, v] per bar.
            "bars": [b.to_row() for b in bars],
            **({} if line_bars is None else
               {"line_bars": [b.to_row() for b in line_bars[-max_bars:]]}),
            "truncated": truncated,
            "history_oldest": oldest,
            # Daily history arrives whole with the request, not by backfill.
            "history_complete": (stored == DAILY
                                 or self.store.history_complete(symbol, stored)),
            # The front-month contract a continuous future is adjusted to.
            "contract": self.store.version(symbol),
            "refresh": meta,
        }

    def backfill_history(self, brokers: Sequence[Any], symbol: str,
                         bar_size: str = "1h") -> str:
        """Fetch one more year of history, older than anything cached.

        Returns ``"done"`` once a source has nothing older, ``"more"`` after
        a chunk was stored, or ``"no source"`` when no connected broker can
        serve deep history (only IBKR can). Called repeatedly by a
        background thread, so a restart simply resumes from the oldest bar.
        """
        if symbol.upper() in FUTURES_ROOTS:
            self.check_roll(brokers, symbol, realign=True)
        if self.store.history_complete(symbol, bar_size):
            return "done"
        sources = [b for b in brokers
                   if hasattr(b, "history_chunk") and b.connected]
        if not sources:
            return "no source"
        oldest, _, _ = self.store.coverage(symbol, bar_size)
        end = float(oldest) if oldest is not None else time.time()
        last_exc: Exception | None = None
        for broker in sources:
            try:
                bars = broker.history_chunk(
                    symbol, end, bar_size=bar_size,
                    outside_rth=self.settings.candle_outside_rth)
            except Exception as exc:
                last_exc = exc
                continue
            older = [b for b in bars if b.ts < end]
            if not older:
                self.store.mark_history_complete(symbol, bar_size)
                log.info("%s %s history complete back to %s", symbol, bar_size,
                         datetime.fromtimestamp(end, ET).date())
                return "done"
            self.store.upsert(older, source=broker.name, bar_size=bar_size)
            log.info("%s %s history back to %s (+%d bars)", symbol, bar_size,
                     datetime.fromtimestamp(older[0].ts, ET).date(), len(older))
            return "more"
        raise last_exc or RuntimeError("no history source answered")
