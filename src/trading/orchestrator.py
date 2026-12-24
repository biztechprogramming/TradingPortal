"""Multi-broker coordination: locking, confirmation, dispatch, aggregation.

This is the layer the CLI and the web API both call. It owns every safety
gate that applies to a *command* as opposed to an individual order.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import replace
from datetime import datetime
from datetime import time as dtime
from typing import Any, Callable

from . import audit as A
from . import priority
from .audit import AuditLog, new_command_id, setup_logging
from .backfill import Backfiller
from .candles import CandleService, CandleStore
from .display import CandleRefresher, Shared
from .brokers import build_brokers, verify_environment
from .brokers.base import Broker
from .brokers.simulated import ShadowBroker
from .config import Settings
from .performance import (
    DEFAULT_WINDOWS,
    HISTORY_MONTHS,
    BrokerPerformance,
    NavLedger,
    NavPoint,
    combine_series,
    compute_windows,
    nav_from_snapshot,
    series_to_dicts,
    today_eastern,
    trim_series,
)
from .errors import (
    ConfirmationRequired,
    ExecutionLocked,
    OrderValidationError,
    TradingError,
)
from .pricing import round_to_tick
from .ladder import (
    ANCHOR_NAMES,
    LadderExecutor,
    LadderOrderResult,
    build_rung_views,
    rung_key,
)
from .health import Health, HealthMonitor
from .locks import ExecutionLock
from .session import bar_seconds, compute_session_range
from .models import (
    Balances,
    BrokerResult,
    Order,
    Side,
    Quote,
    BrokerSnapshot,
    Command,
    CommandResult,
    Exposure,
    TradingMode,
    exposure_from_positions,
)
from .state import StateStore
from .strategy import Strategy
from .fund_accounts import FundAccountStore
from .flows import apply_flows, from_first_funded
from .funds import (
    EASTERN,
    FundPlanner,
    fund_exposure,
    is_cash_sweep,
    unrecognized_funds,
)
from .execution import ExecutionEngine, SharedQuotes
from .validation import market_status

log = logging.getLogger("trading.orchestrator")


class TradingService:
    def __init__(self, settings: Settings, brokers: dict[str, Broker] | None = None):
        self.settings = settings
        setup_logging(settings)
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(settings.log_dir)
        self.state = StateStore(settings.state_dir / "state.json")
        #: Accounts that may hold only mutual funds (PCRA): never sent
        #: QQQ/PSQ orders, traded by the FUND commands instead.
        self.fund_accounts = FundAccountStore(settings.state_dir)
        self.lock = ExecutionLock(settings.state_dir / "execution.lock")
        #: Injected brokers (tests) are kept as given; built ones can be
        #: rebuilt after a login, when accounts may have appeared.
        self._rebuildable = brokers is None
        self.brokers: dict[str, Broker] = brokers or build_brokers(settings)
        self.environment_warnings: list[str] = []
        self._connect_lock = threading.Lock()
        self._connected_once = False
        self.nav = NavLedger(settings.state_dir / "nav_history.jsonl")
        self.candle_store = CandleStore(settings.state_dir / "candles.db")
        self.candles = CandleService(settings, self.candle_store)
        #: Downloads bars in the background; chart requests never wait on it.
        self.refresher = CandleRefresher(
            self.candles, lambda: list(self.brokers.values()), self._has_live_quote)
        #: One account read shared by the status, holdings and ladder panels.
        self._account_reads = Shared()
        #: Short-lived quote memo for the *display* paths only. See
        #: :meth:`display_quote`.
        self._quote_memo: dict[str, tuple[float, Any, str | None]] = {}
        self._quote_memo_lock = threading.Lock()
        self._quote_inflight: set[str] = set()
        # Dashboard snapshots, keyed by (account name, broker object id) so a
        # rebuild never shows an old object's state as the new one's.
        self._snap_lock = threading.Lock()
        self._snap_inflight: dict[tuple[str, int], Any] = {}
        self._snap_last: dict[tuple[str, int], tuple[float, BrokerSnapshot]] = {}
        self._snap_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="snapshot")
        #: account name -> (fetched_at, fills by symbol or None if unsupported)
        self._fills_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self.backfiller = Backfiller(settings, self.nav, self.audit)
        self._nav_recorded: dict[str, str] = {}
        self._history_load_lock = threading.Lock()
        self._history_errors: dict[str, str] = {}
        #: Real "can this account trade right now" answers, on a timer.
        self.health = HealthMonitor(
            lambda: dict(self.brokers),
            interval=settings.health_check_interval_seconds,
            timeout=settings.health_check_timeout_seconds,
            on_change=self._health_changed,
        )

    def _health_changed(self, name: str, now: Health, before: Health | None) -> None:
        self.audit.record(
            A.HEALTH, broker=name, state=now.state, message=now.message,
            previous=before.state if before else None,
        )

    # --- connection -------------------------------------------------------

    def connect_all(self) -> dict[str, str | None]:
        """Connect every broker. Returns per-broker error strings (or None)."""
        errors: dict[str, str | None] = {}
        with self._connect_lock:
            self.environment_warnings = []
            for name, broker in self.brokers.items():
                try:
                    broker.connect()
                    self.environment_warnings.extend(
                        verify_environment(broker, self.settings)
                    )
                    errors[name] = None
                except Exception as exc:
                    errors[name] = str(exc)
                    log.warning("%s failed to connect: %s", name, exc)
            self._connected_once = True
        for warning in self.environment_warnings:
            log.warning("%s", warning)
        self.health.start()
        self.start_history_backfill()
        return errors

    def drop_brokers(self, names: Callable[[], list[str]]) -> None:
        """Take accounts off, e.g. after a logout, without touching the others.

        Nothing is reconnected, so this is immediate. Held under the execution
        lock so an account never disappears underneath a running command;
        ``names`` is called under it and does the logout itself.
        """
        with self.lock.acquire(owner="logout"):
            going = set(names())
            with self._connect_lock:
                old = self.brokers
                self.brokers = {n: b for n, b in old.items() if n not in going}
            self.health.drop(going)
            for name in going:
                try:
                    old[name].close()
                except Exception:
                    pass

    def rebuild_brokers(self) -> dict[str, str | None]:
        """Re-discover accounts and reconnect, e.g. after a fresh login.

        A broker that was down at startup is represented by a single fallback
        instance, and a new Schwab authorization may cover new accounts, so a
        reconnect alone is not enough. Held under the execution lock so the
        set of brokers never changes underneath a running command.
        """
        with self.lock.acquire(owner="rebuild_brokers"):
            if self._rebuildable:
                fresh = build_brokers(self.settings)
                with self._connect_lock:
                    old, self.brokers = self.brokers, fresh
                for broker in old.values():
                    try:
                        broker.close()
                    except Exception:
                        pass
            with self._quote_memo_lock:
                self._quote_memo = {}
                self._quote_inflight = set()
            with self._snap_lock:
                self._snap_inflight.clear()
                self._snap_last.clear()
            self._account_reads.clear()
            self._fills_cache.clear()
            self.health.forget()
            errors = self.connect_all()
            self.health.check_all()
            return errors

    def display_quote(
        self, broker: Broker, symbol: str, ttl: float | None = None,
    ) -> tuple[Any, str | None]:
        """A quote for the dashboard, memoised for a few seconds.

        NEVER use this to price an order. Execution calls the broker directly
        through ``ExecutionEngine.fresh_quote``, which validates staleness
        against ``MAX_QUOTE_AGE_SECONDS``; a memo would undermine exactly that
        check. This exists only because the dashboard asks for the same quote
        several times per poll, and because a *failing* snapshot costs several
        seconds of retries inside the adapter -- repeated once per symbol per
        broker per poll, that alone made the whole dashboard sluggish.

        Returns ``(quote, error)``; exactly one is set.
        """
        # Accounts at one broker see the same market, so they share quotes,
        # and one request brings every chart symbol at once.
        group = getattr(broker, "quote_group", None)
        key = f"{group or broker.name}:{symbol.upper()}"
        job = f"{group}:*" if group else key
        if ttl is None:
            ttl = self.settings.quote_display_ttl_seconds
        now = time.time()
        with self._quote_memo_lock:
            cached = self._quote_memo.get(key)
            if cached and now - cached[0] < ttl:
                return cached[1], cached[2]
            if job in self._quote_inflight:
                # Someone is already asking the broker; never stack a second
                # slow call behind it.
                return (cached[1], cached[2]) if cached else (None, "quote loading")
            inflight, memo = self._quote_inflight, self._quote_memo
            inflight.add(job)

        def fetch() -> tuple[Any, str | None]:
            if group:
                return fetch_all()
            try:
                quote = broker.get_quote(symbol)
                entry = (time.time(), quote, None)
            except Exception as exc:
                # Failures are memoised too, and that is the point: a missing
                # market-data subscription must not cost a retry storm per poll.
                entry = (time.time(), None, str(exc))
            with self._quote_memo_lock:
                inflight.discard(key)
                memo[key] = entry   # a pre-rebuild memo is simply dropped
            return entry[1], entry[2]

        def fetch_all() -> tuple[Any, str | None]:
            wanted = {symbol.upper(), *(s.upper() for s in self.settings.chart_symbols)}
            quotes, failed = {}, None
            try:
                quotes = broker.get_quotes(sorted(wanted))
            except Exception as exc:
                failed = str(exc)
            at = time.time()
            with self._quote_memo_lock:
                inflight.discard(job)
                for s in wanted:
                    memo[f"{group}:{s}"] = (
                        at, quotes.get(s),
                        None if s in quotes else failed or f"no quote for {s}")
                entry = memo[key]
            return entry[1], entry[2]

        if cached is None:
            return fetch()
        # Stale: show the last quote now and refresh it in the background, so
        # a broker whose market data is failing (Schwab 500s retry for many
        # seconds) cannot hold up the whole dashboard.
        threading.Thread(target=fetch, name=f"quote-{key}", daemon=True).start()
        return cached[1], cached[2]

    def _has_live_quote(self, symbol: str) -> bool:
        """True when the quote poll already keeps this symbol's price live."""
        symbol = symbol.upper()
        if symbol in {s.upper() for s in self.settings.symbols}:
            return True
        with self._quote_memo_lock:
            return any(entry[1] is not None and time.time() - entry[0] < 60
                       for key, entry in self._quote_memo.items()
                       if key.endswith(f":{symbol}"))

    # --- status -----------------------------------------------------------

    #: Shorter than the dashboard's 10-second poll: each poll reads afresh,
    #: but its panels share that one read.
    ACCOUNT_READ_TTL_SECONDS = 5.0

    def _account_state(self, broker: Broker) -> tuple[list[Any], Balances, list[Order]]:
        """Positions, balances and open orders for showing, never for orders."""
        return self._account_reads.get(
            (broker.name, id(broker)), self.ACCOUNT_READ_TTL_SECONDS, broker.display_state)

    def snapshot_broker(self, broker: Broker) -> BrokerSnapshot:
        snapshot = BrokerSnapshot(
            broker=broker.name,
            connected=broker.connected,
            mode=self.settings.mode,
            read_only=broker.read_only,
            broker_type=broker.broker_type,
        )
        try:
            if not broker.connected:
                broker.connect()
            snapshot.connected = broker.connected
            snapshot.account = broker.account
            snapshot.positions, snapshot.balances, snapshot.open_orders = (
                self._account_state(broker))
            fund_only = self.fund_accounts.is_fund_only(broker.name)
            snapshot.balances = _less_unreserved_buys(
                snapshot.balances, snapshot.open_orders,
                shares_too=not broker.reserves_cash_for_buys)
            snapshot.exposure = (
                fund_exposure(snapshot.positions, self.settings) if fund_only
                else exposure_from_positions(snapshot.positions, *self.settings.symbols))
            for symbol in () if fund_only else self.settings.symbols:
                quote, quote_error = self.display_quote(broker, symbol)
                if quote is not None:
                    snapshot.quotes[symbol] = quote
                else:  # quotes are nice-to-have on a dashboard
                    log.debug(
                        "%s quote for %s failed: %s",
                        broker.name, symbol, quote_error,
                    )
            self._record_nav(broker, snapshot)
        except Exception as exc:
            snapshot.connected = False
            snapshot.error = str(exc)
        return snapshot

    def _record_nav(self, broker: Broker, snapshot: BrokerSnapshot) -> None:
        """Write the account's value for the day, from observed state.

        This is the exact half of the performance picture: from today onward
        every account has a measured daily value, with no reconstruction and
        no dependence on a broker's analytics endpoint.
        """
        if snapshot.balances is None:
            return
        if _is_shadow(broker):
            return   # dry run: the values may be the simulator's own prices
        day = today_eastern().isoformat()
        stage = f"{day} {self._nav_stage(broker.name)}"
        if self._nav_recorded.get(broker.name) == stage:
            return
        b = snapshot.balances
        positions_value = sum(p.market_value for p in snapshot.positions)
        # The broker's own account value when it gives one: cash available
        # leaves out cash set aside for working buys.
        cash = (b.account_value - positions_value if b.account_value is not None
                else b.cash_available)
        self.nav.record(broker.name, nav_from_snapshot(cash, positions_value))
        self._nav_recorded[broker.name] = stage

    def _nav_stage(self, account: str) -> str:
        """Which of the day's readings this is; the latest one counts.

        The first reading of the day stands in until the close, and a fund
        account is read once more after its funds publish the day's price.
        """
        now = datetime.now(EASTERN).time()
        if now >= dtime(21, 0) and self.fund_accounts.is_fund_only(account):
            return "fund price"
        return "close" if now >= dtime(16, 5) else "first"

    def _snapshot_all(self) -> dict[str, BrokerSnapshot]:
        """Snapshot every account, from one consistent set of brokers.

        A login rebuilds the brokers and closes the old ones. A snapshot that
        straddled that swap read closed connections and would report healthy
        accounts as unreachable, so it is thrown away and taken again.
        """
        snapshots: dict[str, BrokerSnapshot] = {}
        for _ in range(3):
            brokers = self.brokers
            snapshots = self._snapshots_within_deadline(brokers)
            if self.brokers is brokers:
                break
        return snapshots

    def _snapshots_within_deadline(
        self, brokers: dict[str, Broker]
    ) -> dict[str, BrokerSnapshot]:
        """Each account gets a few seconds; a slow one never holds up the rest.

        One snapshot per account runs at a time. If it is not back by the
        deadline, the last snapshot that account gave is shown, marked stale,
        and the running one keeps going and is used once it lands.
        """
        deadline = time.monotonic() + self.settings.status_deadline_seconds
        futures = {}
        with self._snap_lock:
            for name, broker in brokers.items():
                key = (name, id(broker))
                running = self._snap_inflight.get(key)
                if running is None or running.done():
                    running = self._snap_pool.submit(self._snapshot_and_keep, key, broker)
                    self._snap_inflight[key] = running
                futures[name] = (key, broker, running)
        out: dict[str, BrokerSnapshot] = {}
        for name, (key, broker, future) in futures.items():
            try:
                out[name] = future.result(max(0.0, deadline - time.monotonic()))
                continue
            except FutureTimeout:
                pass
            with self._snap_lock:
                last = self._snap_last.get(key)
            if last is not None:
                out[name] = replace(last[1], stale_since=last[0])
            else:
                out[name] = BrokerSnapshot(
                    broker=broker.name, connected=broker.connected,
                    mode=self.settings.mode, read_only=broker.read_only,
                    broker_type=broker.broker_type,
                    error=f"{broker.broker_type or broker.name} is slow to answer; "
                          "still trying.",
                )
        return out

    def _snapshot_and_keep(self, key: tuple[str, int], broker: Broker) -> BrokerSnapshot:
        snapshot = self.snapshot_broker(broker)
        if not snapshot.error:
            with self._snap_lock:
                self._snap_last[key] = (time.time(), snapshot)
        return snapshot

    def status(self) -> dict[str, Any]:
        snapshots = self._snapshot_all()

        market = market_status()
        health = self.health.snapshot()
        brokers = {n: s.to_dict() for n, s in snapshots.items()}
        fund_only = self.fund_accounts.names()
        for name, entry in brokers.items():
            entry["health"] = health.get(name)
            entry["fund_only"] = name in fund_only
            entry["unrecognized_funds"] = (
                unrecognized_funds(snapshots[name].positions, self.settings)
                if name in fund_only else [])
        return {
            "mode": self.settings.mode.value,
            "live": self.settings.is_live,
            "generated_at": time.time(),
            "market": {
                "open": market.is_open,
                "session": market.session,
                "reason": market.reason,
                "now_eastern": market.now_eastern,
            },
            "config": self.settings.to_public_dict(),
            "environment_warnings": self.environment_warnings,
            "brokers": brokers,
            "combined": self._combine(snapshots),
            "state": self.state.snapshot(),
            "last_fills": self.last_fills(),
        }

    def _combine(self, snapshots: dict[str, BrokerSnapshot]) -> dict[str, Any]:
        """Totals for the QQQ/PSQ accounts, the mutual-fund accounts, and all.

        The top-level keys keep their meaning for the QQQ/PSQ side (exposure,
        shares) and the money figures are for every account; ``groups``
        breaks them out.
        """
        long_sym, short_sym = self.settings.symbols
        fund_long, fund_short = self.settings.fund_symbols
        fund_only = self.fund_accounts.names()
        groups = {
            "etf": _Group(long_sym, short_sym),
            "funds": _Group(fund_long, fund_short, funds=True),
        }
        for name, snapshot in snapshots.items():
            groups["funds" if name in fund_only else "etf"].add(snapshot)
        etf, funds = groups["etf"], groups["funds"]
        everything = _Group.total(etf, funds)

        return {
            "brokers_total": len(snapshots),
            "brokers_connected": everything.connected,
            f"{long_sym}_shares": etf.long,
            f"{short_sym}_shares": etf.short,
            "long_symbol": long_sym,
            "short_symbol": short_sym,
            "chart_symbols": list(self.settings.chart_symbols),
            "long_shares": etf.long,
            "short_shares": etf.short,
            "cash_available": round(everything.cash, 2),
            "positions_market_value": round(everything.positions, 2),
            "account_value": round(everything.value, 2),
            "exposure": etf.exposure().value,
            "open_orders": everything.orders,
            "exposures_agree": len(etf.exposures) <= 1,
            "groups": {
                "etf": etf.to_dict(),
                "funds": funds.to_dict(),
                "all": everything.to_dict(),
            },
        }

    def performance(
        self, months: int = HISTORY_MONTHS, backfill: bool = True, wait: bool = True
    ) -> dict[str, Any]:
        """Per-account, per-broker and combined returns over the windows.

        ``backfill`` reaches out to the brokers for history that predates
        this system; it self-limits to one attempt per account per day
        because IBKR rate limits its performance endpoint hard. With
        ``wait=False`` that runs in the background and this answers at once
        from what is already stored.
        """
        if backfill and wait:
            self._load_history(months)
        elif backfill:
            self._load_history_in_background(months)
        per_account: list[BrokerPerformance] = []
        series_by_account: dict[str, list[NavPoint]] = {}

        for name, broker in self.brokers.items():
            entry = BrokerPerformance(broker=name)
            entry.error = self._history_errors.get(name) if backfill else None

            series = self.nav.series(name)
            flows = self.backfiller.flows.get(name)
            if flows is not None:
                series = apply_flows(series, flows)
            series = from_first_funded(series)
            series_by_account[name] = series
            entry.series = trim_series(series, months)
            entry.windows = compute_windows(series)
            entry.current_nav = series[-1].nav if series else None
            per_account.append(entry)

        # Group accounts into their broker family, so three Schwab accounts
        # roll up to one "schwab" figure as well as reporting individually.
        by_type: dict[str, dict[str, list[NavPoint]]] = {}
        for name, broker in self.brokers.items():
            by_type.setdefault(broker.broker_type, {})[name] = series_by_account[name]

        def rollup(members: dict[str, list[NavPoint]]) -> dict[str, Any]:
            merged = combine_series(members)
            return {
                "accounts": sorted(members),
                "current_nav": round(merged[-1].nav, 2) if merged else None,
                "windows": [w.to_dict() for w in compute_windows(merged)],
                "series": series_to_dicts(trim_series(merged, months)),
            }

        fund_only = self.fund_accounts.names()
        kinds = {
            "etf": {n: s for n, s in series_by_account.items() if n not in fund_only},
            "funds": {n: s for n, s in series_by_account.items() if n in fund_only},
        }

        return {
            "generated_at": time.time(),
            "months": months,
            "windows": [label for label, _ in DEFAULT_WINDOWS],
            "accounts": [
                e.to_dict() for e in sorted(per_account, key=lambda x: x.broker)
            ],
            "by_broker": [
                {"broker_type": t, **rollup(members)}
                for t, members in sorted(by_type.items())
            ],
            #: QQQ/PSQ accounts and mutual-fund accounts, as on the status cards.
            "by_kind": [
                {"kind": kind, **rollup(members)}
                for kind, members in kinds.items() if members
            ],
            "combined": rollup(series_by_account),
            "account_labels": {
                name: {
                    "display_id": (
                        broker.account.display_id if broker.account else None
                    ),
                    "broker_type": broker.broker_type,
                    "read_only": broker.read_only,
                }
                for name, broker in self.brokers.items()
            },
        }

    def _load_history(self, months: int) -> None:
        """Ask the brokers for older values and for deposits, when due."""
        with self._history_load_lock:
            for name, broker in self.brokers.items():
                try:
                    if not broker.connected:
                        broker.connect()
                    self.backfiller.backfill(broker, months)
                    if self.backfiller.refresh_flows(broker, months):
                        # Read the value again, so it includes the money too.
                        self._nav_recorded.pop(name, None)
                    self._history_errors.pop(name, None)
                except Exception as exc:
                    self._history_errors[name] = f"backfill unavailable: {exc}"

    def _load_history_in_background(self, months: int) -> None:
        if not self._history_load_lock.locked():
            threading.Thread(target=self._load_history, args=(months,),
                             name="account-history", daemon=True).start()

    def holdings(self) -> dict[str, Any]:
        """Every position in every account, not just the two traded symbols."""
        for _ in range(3):   # retaken if a login swapped the brokers mid-read
            brokers = self.brokers
            out = self._holdings_from(brokers)
            if self.brokers is brokers:
                break
        return out

    def _holdings_from(self, brokers: dict[str, Broker]) -> dict[str, Any]:
        out: dict[str, Any] = {"brokers": {}, "generated_at": time.time()}
        for name, broker in brokers.items():
            entry: dict[str, Any] = {"error": None, "positions": []}
            try:
                if not broker.connected:
                    broker.connect()
                entry["account"] = broker.account.to_dict() if broker.account else None
                positions, balances, _ = self._account_state(broker)
                entry["positions"] = [p.to_dict() for p in positions]
                entry["balances"] = balances.to_dict()
            except Exception as exc:
                entry["error"] = str(exc)
            out["brokers"][name] = entry
        return out

    # --- candles ----------------------------------------------------------

    def candle_series(
        self, symbol: str, days: int | None = None, refresh: bool = True,
        bar_size: str | None = None, max_bars: int = 6000,
        all_hours: bool = False,
    ) -> dict[str, Any]:
        """Cached bars for one symbol, refreshing only the recent edge."""
        # Read-only accounts are perfectly good sources of market data, so
        # unlike order routing this uses every connected broker.
        stored, fresh_days = self.candles.refresh_plan(bar_size, days)
        if refresh:
            self.refresher.request(symbol, stored, fresh_days)
        body = self.candles.series([], symbol, days=days, refresh=False,
                                   bar_size=bar_size, max_bars=max_bars,
                                   all_hours=all_hours)
        body["refresh"] = self.refresher.meta(symbol, stored)
        #: True while newer bars are on their way: ask again shortly.
        body["refreshing"] = self.refresher.running(symbol, stored)
        return body

    def recent_candles(self, symbol: str, days: int) -> dict[str, Any]:
        """The newest bars of every timeframe in one answer (the Study page)."""
        refreshing = False
        for stored in ("1h", "1d", self.settings.session_bar_size):
            self.refresher.request(
                symbol, stored, self.candles.refresh_plan(stored, days)[1])
            refreshing |= self.refresher.running(symbol, stored)
        return {"symbol": symbol.upper(), "refreshing": refreshing,
                "series": self.candles.recent(symbol, days)}

    #: IBKR allows 60 historical requests per 10 minutes; stay well under.
    HISTORY_PAUSE_SECONDS = 12.0

    def start_history_backfill(self) -> None:
        """Pull all available hourly history in the background, once.

        A year per request, oldest cached bar backward, until IBKR has
        nothing older. Resumes after a restart; idle once every chart symbol
        is complete.
        """
        if getattr(self, "_history_thread", None) is not None:
            return

        def run() -> None:
            symbols = list(dict.fromkeys(s.upper() for s in self.settings.chart_symbols))
            pending = set(symbols)
            failures: dict[str, int] = {}
            while True:
                if not pending:
                    # Idle, but a futures roll has to be noticed and its
                    # history realigned, so look again now and then. A roll
                    # that failed to realign is retried here too.
                    time.sleep(600)
                    failures.clear()
                    pending = set(symbols)
                progressed = False
                for symbol in symbols:
                    if symbol not in pending:
                        continue
                    try:
                        state = self.candles.backfill_history(
                            list(self.brokers.values()), symbol)
                    except Exception as exc:
                        failures[symbol] = failures.get(symbol, 0) + 1
                        log.info("history backfill for %s failed (%d): %s",
                                 symbol, failures[symbol], exc)
                        if failures[symbol] >= 5:
                            pending.discard(symbol)   # retried next restart
                        continue
                    failures.pop(symbol, None)
                    if state == "done":
                        pending.discard(symbol)
                    elif state == "more":
                        progressed = True
                        time.sleep(self.HISTORY_PAUSE_SECONDS)
                if not progressed and pending:
                    time.sleep(300)   # no IBKR right now; try again later

        self._history_thread = threading.Thread(
            target=run, name="history-backfill", daemon=True)
        self._history_thread.start()

    #: Broker order history changes rarely; the dashboard polls every 10s.
    FILLS_TTL_SECONDS = 60.0

    def last_fills(self) -> dict[str, dict[str, Any]]:
        """Most recent fill per account per symbol, for the current accounts.

        The broker's own order history wins: it includes ladder orders, which
        return before filling, and trades placed outside this app. A broker
        that cannot list fills falls back to this app's command history.
        """
        history = self._history_fills()
        out: dict[str, dict[str, Any]] = {}
        for name, broker in self.brokers.items():
            fills = self._broker_fills(name, broker)
            out[name] = fills if fills is not None else history.get(name, {})
        return out

    def _broker_fills(self, name: str, broker: Broker) -> dict[str, Any] | None:
        cached = self._fills_cache.get(name)
        if cached and time.time() - cached[0] < self.FILLS_TTL_SECONDS:
            return cached[1]
        if not broker.connected:
            return cached[1] if cached else None
        try:
            orders = broker.get_recent_fills()
        except Exception as exc:
            log.debug("%s: recent fills unavailable: %s", name, exc)
            return cached[1] if cached else None
        result: dict[str, Any] | None = None
        if orders is not None:
            result = {}
            for order in sorted(orders, key=lambda o: o.updated_at, reverse=True):
                if order.symbol in result:
                    continue
                result[order.symbol] = {
                    "shares": order.filled_quantity,
                    "price": order.average_fill_price,
                    "side": order.side.value,
                    "at": order.updated_at,
                    "command": "broker",
                }
        self._fills_cache[name] = (time.time(), result)
        return result

    def _history_fills(self) -> dict[str, dict[str, Any]]:
        """Most recent fill per broker per symbol, from the command history.

        Walks history newest-first and keeps the first hit for each
        (broker, symbol) pair, so a symbol that was not touched by the latest
        command still reports the last time it *was* traded rather than
        blanking out.
        """
        out: dict[str, dict[str, Any]] = {}
        for record in reversed(self.state.data.history):
            for broker_result in record.get("results", []) or []:
                broker = broker_result.get("broker")
                if not broker:
                    continue
                bucket = out.setdefault(broker, {})
                for fill in broker_result.get("fills", []) or []:
                    symbol = (fill.get("symbol") or "").upper()
                    if not symbol or symbol in bucket:
                        continue
                    if not fill.get("filled_quantity"):
                        continue
                    bucket[symbol] = {
                        "shares": fill.get("filled_quantity"),
                        "price": fill.get("average_price"),
                        "side": fill.get("side"),
                        "at": record.get("finished_at") or record.get("started_at"),
                        "command": record.get("command"),
                    }
        return out

    # --- ladder -----------------------------------------------------------

    #: Memo for the price picker's one-second poll: short, so the box looks
    #: live, but still shared by every open tab.
    PICKER_QUOTE_TTL_SECONDS = 0.8

    def quotes(self) -> dict[str, Any]:
        """Just the display quote per traded symbol, for the price picker.

        The full ladder takes seconds (session bars, open orders per
        account); this is only the quote, so it can be polled every second.
        Display only, like ``display_quote``: never used to price an order.
        """
        out: dict[str, Any] = {"generated_at": time.time(), "symbols": {},
                               "reference": {}}
        # Reference symbols are charted, never traded, so they are kept apart.
        traded = {s.upper() for s in self.settings.symbols}
        for symbol in self.settings.chart_symbols:
            if symbol.upper() not in traded:
                last = self._reference_quote(symbol.upper())
                if last:
                    out["reference"][symbol.upper()] = {"quote": last, "error": None}
        for symbol in self.settings.symbols:
            entry: dict[str, Any] = {"quote": None, "error": None}
            for broker in self.brokers.values():
                if not broker.connected:
                    continue
                quote, error = self.display_quote(
                    broker, symbol, ttl=self._live_quote_ttl(broker))
                if quote is None:
                    entry["error"] = error
                    continue
                entry = {"quote": quote.to_dict(), "error": None}
                break
            out["symbols"][symbol] = entry
        return out

    def _live_quote_ttl(self, broker: Broker) -> float:
        """Every second, or every two when the request limit is getting close."""
        budget = getattr(broker, "read_budget", None)
        busy = budget is not None and budget.busy()
        return self.PICKER_QUOTE_TTL_SECONDS + (1.0 if busy else 0.0)

    def _reference_quote(self, symbol: str) -> dict[str, Any] | None:
        """A live price for a chart-only symbol, or its newest minute bar."""
        source = next((b for b in self.brokers.values()
                       if b.connected and getattr(b, "quote_group", None)), None)
        if source is not None:
            quote, _ = self.display_quote(source, symbol, ttl=self._live_quote_ttl(source))
            # Around a roll two brokers can be on different contracts, and the
            # price would jump by the gap between them.
            ours = self.candle_store.version(symbol)
            if quote is not None and quote.last > 0 and (
                    not quote.contract or not ours or quote.contract == ours):
                return quote.to_dict()
        fine = self.settings.session_bar_size
        self.refresher.request(symbol, fine, self.settings.session_days)
        now = time.time()
        bars = self.candle_store.bars(symbol, now - 300, now, fine)
        if not bars:
            return None
        return {"symbol": symbol, "last": bars[-1].close, "bid": 0.0, "ask": 0.0,
                "timestamp": min(now, bars[-1].ts + bar_seconds(fine) - 1),
                "source": "bars"}

    def ladder(self) -> dict[str, Any]:
        """Session high/low and the rung list for each traded symbol.

        Quotes and open orders are read live from one broker each time. The
        rungs themselves are broker-independent -- they come from the session
        range -- but the *open orders* shown against them are per account,
        because that is what tells the operator whether a click will place a
        new order or re-price an existing one.
        """
        out: dict[str, Any] = {
            "generated_at": time.time(),
            "enabled": self.settings.ladder_enabled,
            "levels": self.settings.ladder_levels,
            "symbols": {},
            "accounts": {},
        }

        # One quote per symbol, from the first broker that can supply one.
        quotes: dict[str, Any] = {}
        for symbol in self.settings.symbols:
            entry: dict[str, Any] = {
                "symbol": symbol,
                "step": self.settings.ladder_step_for(symbol),
                "tick": self.settings.ladder_tick_for(symbol),
                "quote": None,
                "rungs": [],
                "anchors": [],
                "error": None,
            }
            for broker in self.brokers.values():
                try:
                    if not broker.connected:
                        broker.connect()
                except Exception as exc:
                    entry["error"] = str(exc)
                    continue
                quote, quote_error = self.display_quote(broker, symbol)
                if quote is None:
                    entry["error"] = quote_error
                    continue
                quotes[symbol] = quote
                entry["quote"] = quote.to_dict()
                entry["error"] = None
                break

            # Session extremes come from a *minute* series, not the hourly
            # one the chart uses: an hourly bar can only say which hour a high
            # happened in, which is not a time. This also keeps the ladder
            # anchored when the quote feed is down but history still works.
            fine = self.settings.session_bar_size
            bars = []
            try:
                self.refresher.request(symbol, fine, self.settings.session_days)
                bars = self.candle_store.bars(
                    symbol,
                    time.time() - self.settings.session_days * 86400,
                    time.time(),
                    fine,
                )
            except Exception as exc:
                log.debug("session bars for %s unavailable: %s", symbol, exc)
            session = compute_session_range(
                symbol,
                bars,
                now=time.time(),
                quote=quotes.get(symbol),
                outside_rth=self.settings.candle_outside_rth,
                resolution_seconds=bar_seconds(fine),
            )
            entry["session"] = session.to_dict()

            quote = quotes.get(symbol)
            if session.has_swing_anchors:
                # Rungs hang off the live swing -- high since the low, low
                # since the high -- not off the day extremes, which can both
                # be hours stale and on the wrong side of the current leg.
                entry["anchors"] = [
                    {"code": code, "name": ANCHOR_NAMES.get(code, code),
                     "price": price}
                    for code, price in session.anchors
                ]
                entry["rungs"] = [
                    r.to_dict()
                    for r in build_rung_views(
                        symbol,
                        self.settings,
                        session.anchors,
                        reference_price=(quote.ask if quote else 0.0),
                        last_price=(
                            quote.last if quote else session.high_since_low
                        ),
                    )
                ]
                entry["error"] = None
            elif not entry["error"]:
                entry["error"] = (
                    f"no swing levels for {symbol} yet — neither the live "
                    "quote nor the cached bars cover the current session, so "
                    "no rungs can be anchored"
                )
            out["symbols"][symbol] = entry

        # Per-account working orders and positions, straight from the broker.
        for name, broker in self.brokers.items():
            account: dict[str, Any] = {
                "broker_type": broker.broker_type,
                "read_only": broker.read_only,
                "connected": broker.connected,
                "display_id": broker.account.display_id if broker.account else None,
                "open_orders": [],
                "positions": {},
                "cash_available": None,
                "error": None,
            }
            try:
                if not broker.connected:
                    broker.connect()
                account["connected"] = broker.connected
                positions, balances, orders = self._account_state(broker)
                traded = {s.upper() for s in self.settings.symbols}
                held = {p.symbol.upper(): p.quantity for p in reversed(positions)}
                account["open_orders"] = [
                    o.to_dict() for o in orders
                    if o.symbol.upper() in traded and o.state.is_open
                ]
                account["positions"] = {
                    sym: held.get(sym.upper(), 0.0) for sym in self.settings.symbols
                }
                account["cash_available"] = balances.cash_available
            except Exception as exc:
                account["error"] = str(exc)
            out["accounts"][name] = account

        return out

    def place_ladder_order(
        self,
        symbol: str,
        limit_price: float,
        *,
        request_id: str | None = None,
        confirm_token: str | None = None,
        force: bool = False,
        source: str = "api",
    ) -> LadderOrderResult:
        """Place or re-price one resting BUY limit at ``limit_price``.

        Every rung order requires a confirmation token, in every mode. That is
        stricter than the LONG/SHORT commands, which only confirm in live
        mode, and it is deliberate: a ladder is a grid of one-click buttons,
        so the click itself carries no weight and the confirmation is the
        only thing standing between a stray tap and an order.
        """
        symbol = (symbol or "").upper().strip()
        command_id = new_command_id()
        key = rung_key(symbol, limit_price)

        self.audit.record(
            A.COMMAND_RECEIVED,
            command_id=command_id,
            command=key,
            mode=self.settings.mode.value,
            source=source,
            request_id=request_id,
            force=force,
        )

        try:
            self._ladder_preflight(
                symbol, limit_price, key, request_id, confirm_token,
                force, command_id,
            )
        except TradingError as exc:
            self.audit.record(
                A.COMMAND_REJECTED,
                command_id=command_id,
                command=key,
                reason=str(exc),
                error_type=type(exc).__name__,
            )
            raise

        result = LadderOrderResult(
            command_id=command_id,
            symbol=symbol,
            limit_price=limit_price,
            mode=self.settings.mode,
        )

        with self.lock.acquire(owner=f"{source}:{key}:{command_id}"):
            self.audit.record(A.LOCK_ACQUIRED, command_id=command_id, command=key)
            self.state.record_command(key, command_id, request_id)
            targets, skipped = self._healthy_targets(command_id, key)
            from .ladder import RungOrderResult

            for name, health in skipped.items():
                result.results.append(RungOrderResult(
                    broker=name, ok=False, mode=self.settings.mode,
                    symbol=symbol, limit_price=limit_price,
                    errors=[f"skipped, not tradable: {health.message}"],
                ))
            self.audit.record(
                A.COMMAND_STARTED,
                command_id=command_id,
                command=key,
                brokers=list(targets),
                read_only_skipped=[
                    n for n, b in self.brokers.items() if b.read_only
                ],
            )

            def run_one(broker: Broker) -> Any:
                with priority.trading():
                    return LadderExecutor(
                        self.settings, self.audit, command_id,
                        quote_fallback=self._borrow_quote,
                    ).place(broker, symbol, limit_price)

            if targets:
                with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                    futures = {
                        name: pool.submit(run_one, broker)
                        for name, broker in targets.items()
                    }
                    for name, future in futures.items():
                        try:
                            result.results.append(future.result())
                        except Exception as exc:
                            log.exception("%s: ladder executor crashed", name)
                            result.results.append(
                                RungOrderResult(
                                    broker=name,
                                    ok=False,
                                    mode=self.settings.mode,
                                    symbol=symbol,
                                    limit_price=limit_price,
                                    errors=[f"{type(exc).__name__}: {exc}"],
                                    needs_attention=True,
                                )
                            )

        result.finished_at = time.time()
        payload = result.to_dict()
        self.state.record_result(payload)
        self.audit.record(
            A.COMMAND_FINISHED,
            command_id=command_id,
            command=key,
            status=result.status,
            result=payload,
        )
        return result

    def _ladder_preflight(
        self,
        symbol: str,
        limit_price: float,
        key: str,
        request_id: str | None,
        confirm_token: str | None,
        force: bool,
        command_id: str,
    ) -> None:
        if not self.settings.ladder_enabled:
            raise OrderValidationError(
                "the price ladder is disabled; set LADDER_ENABLED=true to use it"
            )
        if symbol not in {s.upper() for s in self.settings.symbols}:
            raise OrderValidationError(
                f"symbol {symbol!r} is not tradable by this system; only "
                f"{sorted(self.settings.symbols)} are permitted"
            )
        if limit_price is None or limit_price <= 0:
            raise OrderValidationError(
                f"limit price must be positive, got {limit_price!r}"
            )

        self.state.check_mismatch_clear(self.settings.require_mismatch_ack)
        self.state.check_daily_limit(self.settings.max_daily_commands)
        # Keyed on symbol AND price, so two different rungs never suppress
        # each other but a double-tap on one rung does.
        self.state.check_duplicate(
            key,
            self.settings.duplicate_command_window_seconds,
            request_id=request_id,
            force=force,
        )

        if not confirm_token or not self.state.consume_confirmation(
            confirm_token, key
        ):
            pending = self.state.issue_confirmation(
                key, self.settings.confirmation_ttl_seconds
            )
            self.audit.record(
                A.CONFIRMATION_ISSUED,
                command_id=command_id,
                command=key,
                expires_at=pending.expires_at,
            )
            raise ConfirmationRequired(
                f"BUY {symbol} at ${limit_price:,.4f}. Re-send with this "
                f"confirmation token within "
                f"{self.settings.confirmation_ttl_seconds:.0f}s to proceed.",
                pending.token,
                pending.expires_at,
            )
        self.audit.record(
            A.CONFIRMATION_ACCEPTED, command_id=command_id, command=key
        )

    # --- cancel working orders -------------------------------------------

    def cancel_working_orders(self, source: str = "api") -> dict[str, Any]:
        """Cancel every working QQQ/PSQ order in the QQQ/PSQ accounts.

        Mutual-fund accounts are left alone: Schwab's API cannot place fund
        orders, so their orders are entered and cancelled on schwab.com.
        Stops are left alone too: they have their own cancel button, so
        clearing a resting buy never strips a holding of its protection.

        Positions are untouched. Takes the execution lock so it cannot pull
        an order out from under a running command; that case reports LOCKED.
        Each account is handled independently, and each cancel is confirmed.
        """
        command_id = new_command_id()
        symbols = set(self.settings.symbols)
        self.audit.record(
            A.COMMAND_RECEIVED, command_id=command_id,
            command="CANCEL_ORDERS", source=source,
        )

        def cancel_one(broker: Broker) -> dict[str, Any]:
            with priority.trading():
                return _cancel_one(broker)

        def _cancel_one(broker: Broker) -> dict[str, Any]:
            entry: dict[str, Any] = {"cancelled": [], "errors": []}
            try:
                if not broker.connected:
                    broker.connect()
                orders = [o for o in broker.get_open_orders_for(symbols)
                          if not o.is_stop]
            except Exception as exc:
                entry["errors"].append(f"could not list orders: {exc}")
                return entry
            for order in orders:
                try:
                    broker.cancel_order(order.order_id)
                    final = broker.wait_until_cancelled(
                        order.order_id,
                        self.settings.cancel_confirm_timeout_seconds,
                    )
                except Exception as exc:
                    entry["errors"].append(
                        f"{order.symbol} {order.side.value} {order.order_id}: {exc}"
                    )
                    continue
                if not final.state.is_terminal:
                    entry["errors"].append(
                        f"{order.symbol} {order.side.value} {order.order_id}: "
                        "cancel not confirmed; it may still be working"
                    )
                    continue
                entry["cancelled"].append({
                    "order_id": order.order_id,
                    "symbol": order.symbol,
                    "side": order.side.value,
                    "quantity": order.quantity,
                    "filled_quantity": final.filled_quantity,
                    "state": final.state.value,
                })
                self.audit.record(
                    A.ORDER_CANCELLED, command_id=command_id,
                    broker=broker.name, order_id=order.order_id,
                    symbol=order.symbol, reason="cancel-orders button",
                    order=final.to_dict(),
                )
            return entry

        with self.lock.acquire(owner=f"{source}:CANCEL_ORDERS:{command_id}"):
            targets = self.etf_brokers
            results: dict[str, Any] = {}
            if targets:
                with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                    futures = {n: pool.submit(cancel_one, b) for n, b in targets.items()}
                    results = {n: f.result() for n, f in futures.items()}

        cancelled = sum(len(r["cancelled"]) for r in results.values())
        failed = sum(len(r["errors"]) for r in results.values())
        status = "FAILED" if failed and not cancelled else "PARTIAL" if failed else "OK"
        self.audit.record(
            A.COMMAND_FINISHED, command_id=command_id, command="CANCEL_ORDERS",
            status=status, cancelled=cancelled, errors=failed,
        )
        return {
            "command_id": command_id,
            "status": status,
            "cancelled": cancelled,
            "results": results,
        }

    # --- command execution ------------------------------------------------

    def execute(
        self,
        command: Command,
        *,
        request_id: str | None = None,
        confirm_token: str | None = None,
        force: bool = False,
        source: str = "api",
        max_spread_ticks: dict[str, float] | None = None,
        limit_prices: dict[str, float] | None = None,
        chase: list[str] | None = None,
    ) -> CommandResult:
        """Run one command across every tradable account.

        ``limit_prices`` are limits the user chose, by symbol, placed exactly
        as given. Only a symbol listed in ``chase`` (its CHASE box ticked)
        has an unfilled one moved toward the market, at most
        ``CHASE_MAX_TICKS_<SYMBOL>`` ticks from it. In extended hours GO LONG and GO SHORT
        refuse to run without one for the symbol they buy.

        ``max_spread_ticks`` overrides the maximum spread per symbol for this
        command alone (the dashboard's spread sliders, one per symbol).
        """
        command_id = new_command_id()
        self.audit.record(
            A.COMMAND_RECEIVED,
            command_id=command_id,
            command=command.value,
            mode=self.settings.mode.value,
            source=source,
            request_id=request_id,
            force=force,
            order_type="LIMIT",
            max_spread_ticks=max_spread_ticks,
            limit_prices=limit_prices,
            chase=chase,
        )

        try:
            settings = self._command_settings(max_spread_ticks)
            limits, require_limits = self._chosen_limits(command, limit_prices)
            chasing = frozenset(
                s.upper() for s in (chase or ()) if s.upper() in limits)
            self._preflight(command, request_id, confirm_token, force,
                            command_id, limits=limits, chase=chasing)
        except TradingError as exc:
            self.audit.record(
                A.COMMAND_REJECTED,
                command_id=command_id,
                command=command.value,
                reason=str(exc),
                error_type=type(exc).__name__,
            )
            raise

        try:
            with self.lock.acquire(owner=f"{source}:{command.value}:{command_id}"):
                self.audit.record(
                    A.LOCK_ACQUIRED, command_id=command_id, command=command.value
                )
                self.state.record_command(command.value, command_id, request_id)
                return self._run_all(command, command_id, settings,
                                     limits=limits, chase=chasing,
                                     require_limits=require_limits)
        except TradingError as exc:
            if isinstance(exc, ExecutionLocked):
                self.audit.record(
                    A.LOCK_CONTENDED,
                    command_id=command_id,
                    command=command.value,
                    reason=str(exc),
                )
            raise

    def _preflight(
        self,
        command: Command,
        request_id: str | None,
        confirm_token: str | None,
        force: bool,
        command_id: str,
        limits: dict[str, float] | None = None,
        chase: frozenset[str] = frozenset(),
    ) -> None:
        """Every gate that can reject a command before the lock is taken."""
        # A prior broker disagreement blocks everything except GO FLAT, which
        # is the command you want available when things have gone wrong.
        if command is not Command.GO_FLAT:
            self.state.check_mismatch_clear(self.settings.require_mismatch_ack)

        self.state.check_daily_limit(self.settings.max_daily_commands)
        self.state.check_duplicate(
            command.value,
            self.settings.duplicate_command_window_seconds,
            request_id=request_id,
            force=force,
        )

        key = command.value
        if limits:
            # A token for one price can never authorize another.
            key += ":" + ",".join(f"{k}@{v:.4f}" for k, v in sorted(limits.items()))
            # ...nor can a token for a fixed price authorize a chase.
            key += ":chase=" + ",".join(sorted(chase))
        if self._needs_confirmation(command):
            if not confirm_token or not self.state.consume_confirmation(
                confirm_token, key
            ):
                pending = self.state.issue_confirmation(
                    key, self.settings.confirmation_ttl_seconds
                )
                self.audit.record(
                    A.CONFIRMATION_ISSUED,
                    command_id=command_id,
                    command=command.value,
                    expires_at=pending.expires_at,
                )
                what = (
                    f"{command.value} with your limits "
                    + ", ".join(f"{k} ${v:,.2f}" for k, v in sorted(limits.items()))
                    + " (" + "; ".join(
                        f"{k}: CHASE on, if unfilled moved toward the market "
                        f"by up to {self.settings.chase_max_ticks_for(k):g}¢"
                        if k in chase else
                        f"{k}: exactly that price, never moved"
                        for k in sorted(limits))
                    + "; left working until it fills). "
                    if limits else
                    f"{command.value} in LIVE mode deploys the whole account. "
                )
                raise ConfirmationRequired(
                    what +
                    "Re-send the command with this confirmation token within "
                    f"{self.settings.confirmation_ttl_seconds:.0f}s to proceed.",
                    pending.token,
                    pending.expires_at,
                )
            self.audit.record(
                A.CONFIRMATION_ACCEPTED,
                command_id=command_id,
                command=command.value,
            )

    def _chosen_limits(
        self, command: Command,
        limit_prices: dict[str, float] | None,
    ) -> tuple[dict[str, float], bool]:
        """Validate user-chosen limits; say whether this command needs them.

        In extended hours the book is thin and a computed marketable limit
        can chase a bad price, so GO LONG / GO SHORT run only at a limit the
        user typed, and GO FLAT needs a sell limit for every symbol it will
        sell.
        """
        limits: dict[str, float] = {}
        allowed = {s.upper() for s in self.settings.symbols}
        for raw, price in (limit_prices or {}).items():
            sym = str(raw).upper().strip()
            if sym not in allowed:
                raise OrderValidationError(
                    f"limit given for {sym!r}; only {sorted(allowed)} trade here")
            try:
                value = float(price)
            except (TypeError, ValueError):
                raise OrderValidationError(f"{sym} limit {price!r} is not a number")
            if not value > 0:
                raise OrderValidationError(f"{sym} limit must be positive")
            limits[sym] = round_to_tick(value, self.settings.tick_size)
        require = (self.settings.extended_hours_require_limit
                   and market_status().session == "extended")
        # GO FLAT's sell limits are checked per account, against what each
        # one actually holds, before anything is sold.
        if require and command is not Command.GO_FLAT:
            target = (self.settings.long_symbol if command is Command.GO_LONG
                      else self.settings.short_symbol).upper()
            if target not in limits:
                raise OrderValidationError(
                    f"{command.value} in extended hours needs a buy limit you "
                    f"choose for {target}."
                )
        return limits, require

    #: Bounds on a per-command spread override, in ticks. Each symbol has
    #: its own: QQQ trades several cents wide at the open, PSQ a penny.
    SPREAD_TICKS_MIN = 1.0
    SPREAD_TICKS_MAX = 100.0

    def _command_settings(
        self, max_spread_ticks: dict[str, float] | None
    ) -> Settings:
        """Settings for one command, with its spread overrides applied."""
        settings = self.settings
        if max_spread_ticks:
            traded = {s.upper() for s in settings.symbols}
            limits = {
                sym: settings.max_spread_ticks_for(sym) for sym in settings.symbols
            }
            for raw_sym, ticks in max_spread_ticks.items():
                sym = str(raw_sym).upper().strip()
                if sym not in traded:
                    raise OrderValidationError(
                        f"max_spread_ticks names {raw_sym!r}, which is not "
                        f"traded; only {sorted(traded)}"
                    )
                if not (self.SPREAD_TICKS_MIN <= float(ticks) <= self.SPREAD_TICKS_MAX):
                    raise OrderValidationError(
                        f"max spread for {sym} must be "
                        f"{self.SPREAD_TICKS_MIN:g}-{self.SPREAD_TICKS_MAX:g} "
                        f"ticks, got {ticks:g}"
                    )
                limits[sym] = float(ticks)
            settings = replace(settings, max_spread_ticks_by_symbol=limits)
        return settings

    def _needs_confirmation(self, command: Command) -> bool:
        """Live LONG/SHORT commands deploy the entire account, so they confirm.

        GO FLAT is deliberately exempt: it only ever reduces risk, and making
        the panic button slower helps nobody.
        """
        if not self.settings.require_confirmation:
            return False
        if self.settings.mode is not TradingMode.LIVE:
            return False
        return command in (Command.GO_LONG, Command.GO_SHORT)

    @property
    def tradable_brokers(self) -> dict[str, Broker]:
        """Accounts a command may actually touch.

        Read-only accounts are shown on the dashboard but never dispatched
        to, so they cannot appear as failures in a command result either.
        """
        return {n: b for n, b in self.brokers.items() if not b.read_only}

    @property
    def etf_brokers(self) -> dict[str, Broker]:
        """Tradable accounts that take QQQ/PSQ orders."""
        funds = self.fund_accounts.names()
        return {n: b for n, b in self.tradable_brokers.items() if n not in funds}

    @property
    def fund_brokers(self) -> dict[str, Broker]:
        """Tradable accounts limited to mutual funds."""
        funds = self.fund_accounts.names()
        return {n: b for n, b in self.tradable_brokers.items() if n in funds}

    def fund_plan(self, side: str) -> dict[str, Any]:
        """What to enter by hand on schwab.com for FUND LONG/SHORT/FLAT.

        Schwab's Trader API cannot place mutual fund orders, so nothing is
        sent: this only reads each fund account and works out the orders.
        """
        return FundPlanner(self.settings).plan(side, self.fund_brokers)

    def set_fund_only(self, name: str, fund_only: bool, source: str = "api") -> dict[str, Any]:
        """Mark one account as mutual-fund only, or back to QQQ/PSQ."""
        if name not in self.brokers:
            raise OrderValidationError(f"unknown account {name!r}")
        self.fund_accounts.set(name, bool(fund_only))
        self.audit.record(A.FUND_ACCOUNT_SET, broker=name,
                          fund_only=bool(fund_only), source=source)
        with self._snap_lock:  # its stance is now measured differently
            for key in [k for k in self._snap_last if k[0] == name]:
                del self._snap_last[key]
        return {"broker": name, "fund_only": bool(fund_only),
                "fund_accounts": sorted(self.fund_accounts.names())}

    def _healthy_targets(
        self, command_id: str, command: str,
        pool: dict[str, Broker] | None = None,
    ) -> tuple[dict[str, Broker], dict[str, Health]]:
        """Tradable accounts split into (send to, skip because red).

        Sending an order to an account that cannot trade only produces a
        half-finished command, so a buy is not sent there at all. Red or
        unknown accounts are re-checked first; a stale red never blocks.
        """
        targets = self.etf_brokers if pool is None else pool
        if not self.settings.health_skip_unhealthy or not targets:
            return targets, {}
        skipped = self.health.unhealthy(list(targets))
        for name, health in skipped.items():
            self.audit.record(
                A.SKIPPED_UNHEALTHY, command_id=command_id, command=command,
                broker=name, state=health.state, message=health.message,
            )
            log.warning("%s: %s not sent, account not tradable: %s",
                        name, command, health.message)
        return {n: b for n, b in targets.items() if n not in skipped}, skipped

    def _borrow_quote(self, for_broker: str, symbol: str):
        """A quote from another connected account, for one that has none.

        Returns ``(source_name, quote)`` or ``None``. The caller validates it
        exactly as it would its own.
        """
        for name, broker in list(self.brokers.items()):
            if name == for_broker or not broker.connected:
                continue
            try:
                return name, broker.get_quote(symbol)
            except Exception as exc:
                log.info("%s: cannot lend a %s quote: %s", name, symbol, exc)
        return None

    def _prefetch_quotes(
        self, shared: SharedQuotes, targets: dict[str, Broker],
        settings: Settings, command_id: str,
    ) -> None:
        """Start fetching each symbol's quote for ``shared`` in the background.

        Asked of a Schwab account where there is one: IBKR accounts here
        often have no market-data subscription and would borrow it anyway.
        """
        connected = [b for b in targets.values() if b.connected]
        if not connected:
            return
        source = next((b for b in connected if b.broker_type == "schwab"),
                      connected[0])
        engine = ExecutionEngine(settings, self.audit, command_id,
                                 quote_fallback=self._borrow_quote,
                                 shared_quotes=shared)

        def fetch(symbol: str) -> None:
            with priority.trading():
                try:
                    engine.fresh_quote(source, symbol, allow_wide=True)
                except Exception as exc:  # each account still asks its own
                    log.info("prefetch of %s quote failed: %s", symbol, exc)

        for symbol in settings.symbols:
            threading.Thread(target=fetch, args=(symbol,), daemon=True,
                             name=f"prefetch-{symbol}").start()

    def _run_all(
        self,
        command: Command,
        command_id: str,
        settings: Settings | None = None,
        *,
        limits: dict[str, float] | None = None,
        chase: frozenset[str] = frozenset(),
        require_limits: bool = False,
    ) -> CommandResult:
        settings = settings or self.settings
        result = CommandResult(
            command_id=command_id, command=command, mode=self.settings.mode,
            order_type="LIMIT",
        )
        targets = self.etf_brokers
        if command is not Command.GO_FLAT:
            # GO FLAT only reduces risk: always try it everywhere, even on an
            # account whose last check was red.
            targets, skipped = self._healthy_targets(
                command_id, command.value, pool=targets)
            for name, health in skipped.items():
                failed = BrokerResult(
                    broker=name, command=command, ok=False,
                    mode=self.settings.mode,
                    errors=[f"skipped, not tradable: {health.message}"],
                )
                failed.finished_at = time.time()
                result.results.append(failed)
        self.audit.record(
            A.COMMAND_STARTED,
            command_id=command_id,
            command=command.value,
            brokers=list(targets),
            read_only_skipped=[
                n for n, b in self.brokers.items() if b.read_only
            ],
        )

        # One quote per symbol for the whole command, fetched now while the
        # accounts read their holdings, so it is ready when they need it.
        shared = SharedQuotes()
        self._prefetch_quotes(shared, targets, settings, command_id)

        def run_one(name: str, broker: Broker) -> BrokerResult:
            with priority.trading():
                strategy = Strategy(
                    settings, self.audit, command_id,
                    quote_fallback=self._borrow_quote,
                    limit_prices=limits, chase=chase,
                    require_limits=require_limits,
                    shared_quotes=shared,
                )
                return strategy.run(broker, command)

        if targets:
            # Accounts run concurrently and independently: none can block or
            # abort another, which is exactly the requested semantics.
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                futures = {
                    name: pool.submit(run_one, name, broker)
                    for name, broker in targets.items()
                }
                for name, future in futures.items():
                    try:
                        result.results.append(future.result())
                    except Exception as exc:  # a Strategy that itself exploded
                        log.exception("%s: strategy crashed", name)
                        failed = BrokerResult(
                            broker=name,
                            command=command,
                            ok=False,
                            mode=self.settings.mode,
                            errors=[f"{type(exc).__name__}: {exc}"],
                            needs_attention=True,
                        )
                        failed.finished_at = time.time()
                        result.results.append(failed)

        result.finished_at = time.time()
        self._handle_mismatch(result)

        payload = result.to_dict()
        self.state.record_result(payload)
        self.audit.record(
            A.COMMAND_FINISHED,
            command_id=command_id,
            command=command.value,
            status=result.status,
            result=payload,
        )
        return result

    def _handle_mismatch(self, result: CommandResult) -> None:
        """Never let a half-succeeded command look like a success."""
        needs_attention = any(r.needs_attention for r in result.results)
        if not result.mismatch and not needs_attention:
            return

        ok = [r.broker for r in result.results if r.ok]
        failed = [r.broker for r in result.results if not r.ok]
        summary = (
            f"{result.command.value}: succeeded at {ok or 'none'}, "
            f"failed at {failed or 'none'}"
        )
        detail = {
            "command_id": result.command_id,
            "command": result.command.value,
            "succeeded": ok,
            "failed": failed,
            "results": [r.to_dict() for r in result.results],
        }
        self.audit.record(
            A.MISMATCH,
            command_id=result.command_id,
            command=result.command.value,
            summary=summary,
            detail=detail,
        )
        log.error("BROKER MISMATCH — %s", summary)
        if self.settings.require_mismatch_ack:
            self.state.set_mismatch(summary, detail)

    def acknowledge_mismatch(self, note: str = "") -> dict[str, Any] | None:
        previous = self.state.clear_mismatch()
        self.audit.record(A.MISMATCH_ACK, note=note, cleared=previous)
        return previous

    def close(self) -> None:
        self.health.stop()
        for broker in self.brokers.values():
            try:
                broker.close()
            except Exception:
                pass


class _Group:
    """Running totals for one set of accounts on the summary."""

    def __init__(self, long_sym: str = "", short_sym: str = "",
                 funds: bool = False) -> None:
        self.funds = funds
        #: Shares by symbol of everything counted as a position.
        self.holdings: dict[str, float] = {}
        self.long_sym, self.short_sym = long_sym, short_sym
        self.long = self.short = self.cash = self.positions = self.value = 0.0
        self.orders = self.accounts = self.connected = 0
        self.exposures: set[Exposure] = set()

    def add(self, snapshot: BrokerSnapshot) -> None:
        """Positions are the traded pair, or in a fund account every fund
        held; the SWGXX cash sweep is cash. Account value is the broker's own."""
        self.accounts += 1
        traded = {self.long_sym.upper(), self.short_sym.upper()}
        for p in snapshot.positions:
            sym = p.symbol.upper()
            if sym in traded or (self.funds and not is_cash_sweep(sym)):
                self.positions += p.market_value
                self.holdings[sym] = self.holdings.get(sym, 0.0) + p.quantity
        b = snapshot.balances
        if b is not None:
            self.cash += b.cash_available
            self.value += (b.account_value if b.account_value is not None
                           else b.cash_balance + sum(p.market_value for p in snapshot.positions))
        self.orders += len(snapshot.open_orders)
        self.long += snapshot.position_qty(self.long_sym)
        self.short += snapshot.position_qty(self.short_sym)
        if snapshot.connected and not snapshot.error:
            self.connected += 1
            self.exposures.add(snapshot.exposure)

    def exposure(self) -> Exposure:
        if not self.exposures:
            return Exposure.UNKNOWN
        if Exposure.UNKNOWN in self.exposures:
            return Exposure.UNKNOWN
        if len(self.exposures) == 1:
            return next(iter(self.exposures))
        return Exposure.MIXED

    @classmethod
    def total(cls, *groups: "_Group") -> "_Group":
        out = cls()
        for g in groups:
            out.cash += g.cash
            out.positions += g.positions
            out.value += g.value
            out.orders += g.orders
            out.accounts += g.accounts
            out.connected += g.connected
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "accounts": self.accounts,
            "connected": self.connected,
            "long_symbol": self.long_sym,
            "short_symbol": self.short_sym,
            "long_shares": self.long,
            "short_shares": self.short,
            "holdings": self.holdings,
            "exposure": self.exposure().value if self.long_sym else None,
            "cash_available": round(self.cash, 2),
            "positions_market_value": round(self.positions, 2),
            "account_value": round(self.value, 2),
            "open_orders": self.orders,
        }


def _is_shadow(broker: Broker) -> bool:
    """True for a dry-run account, also behind a read-only wrapper."""
    return isinstance(getattr(broker, "inner", broker), ShadowBroker)


def _less_unreserved_buys(balances: Balances, orders: list[Order], *,
                          shares_too: bool) -> Balances:
    """Cash available, net of working buys the broker has not set cash aside
    for: a mutual fund buy by dollars (Schwab never reserves those) and, at a
    broker that does not reserve at all (IBKR), every buy at its limit."""
    pending = sum(
        o.remaining_quantity if o.quantity_type == "DOLLARS"
        else o.remaining_quantity * o.limit_price
        for o in orders
        if o.side is Side.BUY and o.state.is_open
        and (shares_too or o.quantity_type == "DOLLARS"))
    if not pending:
        return balances
    return replace(balances, cash_available=round(max(0.0, balances.cash_available - pending), 2))
