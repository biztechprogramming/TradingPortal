"""The broker-independent strategy: GO LONG / GO SHORT / GO FLAT.

Nothing in this module knows what a Schwab account hash or an IBKR conid is.
It reconciles real broker state, decides what must be sold and bought, and
hands legs to :class:`~trading.execution.ExecutionEngine`.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from . import audit as A
from . import priority
from .audit import AuditLog
from .brokers.base import Broker
from .config import Settings
from .errors import (
    LegCancelledOutside, LegLeftWorking, OrderValidationError, TradingError,
)
from .execution import (
    ExecutionEngine, LegRequest, QuoteFallback, SharedQuotes, leg_from_exception,
)
from .models import (
    Balances,
    BrokerResult,
    BrokerSnapshot,
    Command,
    Fill,
    Position,
    Side,
    exposure_from_positions,
)
from .sizing import calculate_quantity
from .validation import check_market_hours

log = logging.getLogger("trading.strategy")


class Strategy:
    """Runs one command against one broker, start to finish."""

    def __init__(
        self,
        settings: Settings,
        audit_log: AuditLog,
        command_id: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        quote_fallback: QuoteFallback | None = None,
        limit_prices: dict[str, float] | None = None,
        chase: set[str] | frozenset[str] | None = None,
        require_limits: bool = False,
        shared_quotes: SharedQuotes | None = None,
    ) -> None:
        self.settings = settings
        #: Limits the user chose, by symbol. Placed exactly as given.
        self.limit_prices = {k.upper(): v for k, v in (limit_prices or {}).items()}
        #: Symbols whose CHASE box the user ticked. Only these may have an
        #: unfilled chosen limit moved toward the market.
        self.chase = frozenset(s.upper() for s in (chase or ()))
        #: Extended hours: every leg of GO LONG/SHORT must use a chosen limit.
        self.require_limits = require_limits
        self.audit = audit_log
        self.command_id = command_id
        self._sleep = sleep
        self.engine = ExecutionEngine(
            settings, audit_log, command_id, sleep=sleep, clock=clock,
            quote_fallback=quote_fallback, shared_quotes=shared_quotes,
        )

    # --- entry point ------------------------------------------------------

    def run(self, broker: Broker, command: Command) -> BrokerResult:
        result = BrokerResult(
            broker=broker.name, command=command, ok=False, mode=self.settings.mode
        )
        try:
            check_market_hours(self.settings)

            if not broker.connected:
                broker.connect()

            snapshot = self.reconcile(broker)
            result.exposure_before = snapshot.exposure
            result.cash_before = (
                snapshot.balances.cash_available if snapshot.balances else 0.0
            )

            # GO LONG / GO SHORT leave a buy of the symbol they would buy
            # working: it is already doing what was asked. To replace it,
            # cancel orders first. A sell stop protecting that symbol stays
            # too. Everything else in our symbols goes, other stops included.
            target = self._target(command)
            cancelled = self.engine.cancel_conflicting_orders(
                broker, set(self.settings.symbols), orders=snapshot.open_orders,
                keep=(None if target is None else
                      lambda o: self._is_working_buy(o, target)
                      or self._is_exit_stop(o, target)),
            )
            kept_buys = [] if target is None else [
                o for o in snapshot.open_orders
                if self._is_working_buy(o, target)]
            # The holdings just read are what gets sold, without asking the
            # broker again. A cancelled order may have filled some shares
            # before it went, so then they are read fresh.
            positions = None if cancelled else snapshot.positions
            if cancelled:
                result.warnings.append(
                    f"cancelled {len(cancelled)} conflicting open order(s): "
                    f"{cancelled}"
                )

            if command is Command.GO_FLAT:
                self._go_flat(broker, result, positions)
            else:
                self._go_directional(broker, command, result, positions,
                                     kept_buys=kept_buys)

            final = self.reconcile(broker, label="post-command")
            result.exposure_after = final.exposure
            result.cash_after = (
                final.balances.cash_available if final.balances else 0.0
            )
            if command is Command.GO_FLAT:
                self._check_flat(final, result)
            result.ok = not result.errors

        except TradingError as exc:
            self._record_failure(broker, result, exc)
        except Exception as exc:  # never let an adapter bug look like success
            log.exception("%s: unexpected failure during %s", broker.name, command)
            self._record_failure(broker, result, exc, unexpected=True)
        finally:
            result.finished_at = time.time()

        return result

    def _record_failure(
        self,
        broker: Broker,
        result: BrokerResult,
        exc: BaseException,
        unexpected: bool = False,
    ) -> None:
        message = f"{type(exc).__name__}: {exc}"
        result.errors.append(message)
        result.ok = False

        partial = leg_from_exception(exc)
        if partial is not None and partial.filled_quantity > 0:
            result.fills.append(partial)
            result.needs_attention = True
            result.errors.append(
                f"PARTIAL EXECUTION: {partial.filled_quantity:g} of "
                f"{partial.requested_quantity:g} {partial.symbol} "
                f"{partial.side.value} filled at {partial.average_price:.4f}. "
                "The account is in an intermediate state."
            )

        if getattr(exc, "position_at_risk", False):
            result.needs_attention = True

        self.audit.record(
            A.ERROR,
            command_id=self.command_id,
            broker=broker.name,
            message=message,
            unexpected=unexpected,
            needs_attention=result.needs_attention,
        )

        # Always try to leave a truthful picture of where the account ended up.
        try:
            final = self.reconcile(broker, label="post-failure")
            result.exposure_after = final.exposure
            result.cash_after = (
                final.balances.cash_available if final.balances else 0.0
            )
        except Exception as reconcile_exc:
            result.errors.append(
                f"could not reconcile after failure: {reconcile_exc}"
            )
            result.needs_attention = True

    # --- reconciliation ---------------------------------------------------

    def reconcile(self, broker: Broker, label: str = "pre-command") -> BrokerSnapshot:
        """Read live broker state. Never trust what the last command did.

        Where the adapter allows it the three reads go out together, which
        is most of the time between pressing a button and the order.
        """
        symbols = set(self.settings.symbols)
        if broker.parallel_reads:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_pos = pool.submit(priority.carry(broker.get_positions))
                f_bal = pool.submit(priority.carry(broker.get_available_cash))
                f_ord = pool.submit(
                    priority.carry(broker.get_open_orders_for), symbols)
                positions, balances = f_pos.result(), f_bal.result()
                open_orders = f_ord.result()
        else:
            positions = broker.get_positions()
            balances = broker.get_available_cash()
            open_orders = broker.get_open_orders_for(symbols)
        exposure = exposure_from_positions(
            positions, self.settings.long_symbol, self.settings.short_symbol
        )
        snapshot = BrokerSnapshot(
            broker=broker.name,
            connected=broker.connected,
            mode=self.settings.mode,
            account=broker.account,
            positions=positions,
            balances=balances,
            open_orders=open_orders,
            exposure=exposure,
        )
        self.audit.record(
            A.RECONCILE,
            command_id=self.command_id,
            broker=broker.name,
            label=label,
            exposure=exposure.value,
            positions=[p.to_dict() for p in positions],
            balances=balances.to_dict(),
            open_orders=[o.to_dict() for o in open_orders],
        )
        return snapshot

    # --- GO FLAT ----------------------------------------------------------

    @staticmethod
    def _position(
        broker: Broker, symbol: str, positions: list[Position] | None,
    ) -> Position | None:
        """``symbol``'s holding from ``positions`` if given, else the broker."""
        if positions is None:
            return broker.get_position(symbol)
        for p in positions:
            if p.symbol.upper() == symbol.upper():
                return p
        return None

    def _go_flat(
        self, broker: Broker, result: BrokerResult,
        positions: list[Position] | None = None,
    ) -> None:
        """Sell everything we hold in either symbol. Buy nothing."""
        if self.require_limits:
            # Refuse before selling anything, so a missing price never leaves
            # one symbol sold and the other still held.
            missing = [
                sym for sym in (self.settings.long_symbol, self.settings.short_symbol)
                if (p := self._position(broker, sym, positions)) is not None
                and p.quantity > 0
                and sym.upper() not in self.limit_prices
            ]
            if missing:
                raise OrderValidationError(
                    f"{broker.name}: in extended hours choose a sell limit for "
                    f"{', '.join(missing)}; nothing was sold."
                )
        sold_any = False
        for symbol in (self.settings.long_symbol, self.settings.short_symbol):
            # A sell at a price you chose stays working until it fills.
            fill = self._liquidate(broker, symbol, result, rest=True,
                                   positions=positions)
            if fill is not None:
                sold_any = True
        if not sold_any:
            result.warnings.append("already flat; nothing to sell")

    def _check_flat(self, final: BrokerSnapshot, result: BrokerResult) -> None:
        """GO FLAT succeeded only if nothing is left; say so when it is not."""
        symbols = {self.settings.long_symbol.upper(), self.settings.short_symbol.upper()}
        # Shares covered by a sell still working at a chosen price are not a
        # failure: that order is live and shown on the dashboard.
        selling: dict[str, float] = {}
        for o in final.open_orders:
            if o.side is Side.SELL and o.state.is_open:
                sym = o.symbol.upper()
                selling[sym] = selling.get(sym, 0.0) + (
                    o.quantity - (o.filled_quantity or 0.0))
        left = []
        for p in final.positions:
            sym = p.symbol.upper()
            if sym not in symbols or p.quantity <= 0:
                continue
            if selling.get(sym, 0.0) >= p.quantity:
                result.warnings.append(
                    f"still holding {p.quantity:g} {p.symbol} until the "
                    "working sell fills")
            else:
                left.append(f"{p.quantity:g} {p.symbol}")
        if left:
            result.errors.append(
                "not flat after GO FLAT: still holding " + ", ".join(left)
            )

    def _liquidate(
        self, broker: Broker, symbol: str, result: BrokerResult,
        *, rest: bool = False, leave_working: bool = False,
        positions: list[Position] | None = None,
    ) -> Fill | None:
        """Sell the entire holding of ``symbol``, confirming the fill."""
        position = self._position(broker, symbol, positions)
        if position is None or position.quantity <= 0:
            return None

        quantity = int(position.quantity)
        if quantity <= 0:
            result.warnings.append(
                f"{symbol} position of {position.quantity:g} is not a whole "
                "share count; skipping"
            )
            return None

        # Shares bought today are unsettled but still sellable. Going flat
        # sells all of them; in a cash account that is only a problem when
        # the purchase was paid for with unsettled money.
        if position.settled_quantity is not None:
            unsettled = quantity - int(min(quantity, position.settled_quantity))
            if unsettled > 0:
                result.warnings.append(
                    f"{symbol}: selling {unsettled} of {quantity} shares before "
                    "they settle; in a cash account this is a good-faith "
                    "violation if they were bought with unsettled cash"
                )

        chosen = self.limit_prices.get(symbol.upper())
        if chosen is None and self.require_limits:
            raise OrderValidationError(
                f"{broker.name} holds {quantity} {symbol}, which must be sold "
                f"first. In extended hours choose a sell limit for {symbol}."
            )
        req = LegRequest(
            symbol=symbol,
            side=Side.SELL,
            quantity=quantity,
            position_quantity=position.quantity,
            fixed_limit=chosen,
            chase=symbol.upper() in self.chase,
        )
        if chosen is not None and rest:
            fill = self.engine.place_resting_leg(broker, req)
            if not fill.complete:
                result.warnings.append(
                    f"SELL {fill.requested_quantity - int(fill.filled_quantity)} "
                    f"{symbol} working at "
                    f"${fill.working_limit or chosen:,.2f} until it fills")
        else:
            fill = self.engine.execute_leg(broker, req, leave_working=leave_working)
        result.fills.append(fill)
        return fill

    # --- GO LONG / GO SHORT -----------------------------------------------

    def _target(self, command: Command) -> str | None:
        """The symbol GO LONG / GO SHORT buys; None for GO FLAT."""
        if command is Command.GO_LONG:
            return self.settings.long_symbol
        if command is Command.GO_SHORT:
            return self.settings.short_symbol
        return None

    @staticmethod
    def _is_working_buy(order, symbol: str) -> bool:
        return (order.side is Side.BUY and order.state.is_open
                and not order.is_stop
                and order.symbol.upper() == symbol.upper())

    @staticmethod
    def _is_exit_stop(order, symbol: str) -> bool:
        return (order.side is Side.SELL and order.is_stop
                and order.symbol.upper() == symbol.upper())

    def _go_directional(
        self, broker: Broker, command: Command, result: BrokerResult,
        positions: list[Position] | None = None,
        kept_buys: list | None = None,
    ) -> None:
        if command is Command.GO_LONG:
            target, opposite = self.settings.long_symbol, self.settings.short_symbol
        else:
            target, opposite = self.settings.short_symbol, self.settings.long_symbol

        # 1. Exit the opposite side first and confirm it is gone. A sell at a
        # price you chose that has not filled by the timeout stays working,
        # and nothing is bought until it has.
        verb = command.value.replace("_", " ")
        try:
            opposite_fill = self._liquidate(
                broker, opposite, result, leave_working=True,
                positions=positions)
        except LegLeftWorking as exc:
            fill = leg_from_exception(exc)
            if fill is not None:
                result.fills.append(fill)
            result.warnings.append(
                f"{exc}; nothing bought yet. Once it fills, press {verb} "
                f"again to buy {target}.")
            return
        except LegCancelledOutside as exc:
            fill = leg_from_exception(exc)
            if fill is not None and fill.filled_quantity > 0:
                raise
            result.warnings.append(f"{exc}; nothing bought.")
            return
        if opposite_fill is not None:
            remaining = broker.get_position(opposite)
            if remaining is not None and remaining.quantity > 0:
                raise TradingError(
                    f"{broker.name}: {opposite} still shows "
                    f"{remaining.quantity:g} shares after the sell filled; "
                    "refusing to buy the other side while both are held"
                )

        # A buy of the target already working is left alone, and no second
        # buy is placed beside it.
        if kept_buys:
            result.warnings.append(
                "left working: " + "; ".join(
                    f"BUY {o.remaining_quantity:g} {o.symbol} at "
                    f"${o.limit_price:,.2f}" for o in kept_buys)
                + ". No new order placed; cancel orders first to replace it.")
            return

        # 2. Find out what cash is genuinely available now.
        balances = self._settled_balances(
            broker,
            result,
            expect_proceeds=(opposite_fill.notional if opposite_fill else 0.0),
            baseline_cash=result.cash_before,
        )

        # 3. Size the entry.
        existing = broker.get_position(target)
        existing_qty = existing.quantity if existing else 0.0

        chosen = self.limit_prices.get(target.upper())
        if chosen is None and self.require_limits:
            raise OrderValidationError(
                f"In extended hours choose a buy limit for {target}."
            )
        quote = self.engine.fresh_quote(
            broker, target, allow_wide=chosen is not None)
        from .pricing import compute_limit_price

        decision = compute_limit_price(quote, Side.BUY, self.settings)
        price = chosen if chosen is not None else decision.limit_price
        sizing = calculate_quantity(balances, price, self.settings, target)
        self.audit.record(
            A.SIZING,
            command_id=self.command_id,
            broker=broker.name,
            symbol=target,
            sizing=sizing.to_dict(),
            price_decision=decision.to_dict(),
            existing_position=existing_qty,
            order_type="LIMIT",
            sized_at=price,
        )

        if existing_qty > 0 and sizing.quantity < self.settings.min_order_shares:
            result.warnings.append(
                f"already holding {existing_qty:g} {target}; remaining cash "
                f"${sizing.usable_cash:,.2f} buys no further whole shares, so "
                "no order was placed"
            )
            return

        if sizing.quantity < self.settings.min_order_shares:
            # The caps explain *why* it came to zero, which for a lot-sized
            # account is usually "9 shares is not a whole lot of 10" rather
            # than genuine insufficient funds.
            why = f" [{'; '.join(sizing.caps_applied)}]" if sizing.caps_applied else ""
            result.errors.append(
                f"insufficient funds: ${balances.cash_available:,.2f} available, "
                f"${self.settings.cash_buffer_dollars:,.2f} buffer, "
                f"{target} limit ${price:,.2f} -> "
                f"{sizing.quantity} shares{why}"
            )
            return

        if existing_qty > 0:
            result.warnings.append(
                f"already holding {existing_qty:g} {target}; keeping it and "
                f"adding {sizing.quantity} share(s) with the remaining cash"
            )

        # 4. Buy, bounded by exactly the money we said we would spend.
        budget = sizing.quantity * price
        req = LegRequest(
            symbol=target,
            side=Side.BUY,
            quantity=sizing.quantity,
            budget=budget,
            balances=balances,
            fixed_limit=chosen,
            chase=target.upper() in self.chase,
        )
        if chosen is not None:
            # A buy at a price you chose waits for the market to come to it,
            # like a ladder order, instead of being cancelled at the timeout.
            fill = self.engine.place_resting_leg(broker, req)
            if not fill.complete:
                result.warnings.append(
                    f"BUY {fill.requested_quantity} {target} working at "
                    f"${fill.working_limit or chosen:,.2f} until it fills"
                    + (f" ({fill.filled_quantity:g} filled so far)"
                       if fill.filled_quantity else "")
                )
        else:
            fill = self.engine.execute_leg(broker, req)
        result.fills.append(fill)

    def _settled_balances(
        self,
        broker: Broker,
        result: BrokerResult,
        expect_proceeds: float = 0.0,
        baseline_cash: float = 0.0,
    ) -> Balances:
        """Re-read cash after a sale, giving the broker a moment to credit it.

        We never assume proceeds are available; we poll until the broker says
        so or the wait expires, then size against whatever it actually reports.
        ``baseline_cash`` is the cash reported *before* the sale, so the
        comparison measures the credit rather than comparing a number to
        itself.
        """
        balances = broker.get_available_cash()
        if expect_proceeds <= 0:
            return balances

        target = baseline_cash + expect_proceeds * 0.95
        deadline = time.monotonic() + self.settings.settlement_wait_seconds
        while balances.cash_available < target and time.monotonic() < deadline:
            self._sleep(min(1.0, max(0.1, self.settings.settlement_wait_seconds / 5)))
            balances = broker.get_available_cash()

        credited = balances.cash_available - baseline_cash
        if credited < expect_proceeds * 0.95:
            result.warnings.append(
                f"only ${max(0.0, credited):,.2f} of ${expect_proceeds:,.2f} in "
                "sale proceeds is showing as available for trading (cash "
                "accounts settle T+1). Sizing against reported availability "
                "only."
            )
        return balances
