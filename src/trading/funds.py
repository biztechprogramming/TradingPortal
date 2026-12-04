"""FUND LONG / FUND SHORT / FUND FLAT for mutual-fund-only accounts.

PCRA retirement accounts cannot hold ETFs, so they trade a mutual-fund pair
instead (by default IVNQX long, SOPIX short). A fund order has no limit
price and fills once, at the fund's NAV after the close:

* a buy is for a dollar amount: the cash available now, less the buffer;
* a sell redeems every share held;
* sale proceeds arrive only after the fund prices, so switching sides sells
  today and buys with whatever cash is already there. The rest is bought by
  pressing the button again once the proceeds have arrived.

A buy of the target fund already pending is left alone and no second one is
placed, exactly as GO LONG / GO SHORT treat a working buy.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone
from typing import Callable

from . import audit as A
from .audit import AuditLog
from .brokers.base import Broker
from .config import Settings
from .errors import InsufficientFunds, MarketClosed, OrderRejected, TradingError
from .execution import ExecutionEngine
from .models import (
    BrokerResult,
    Command,
    Order,
    OrderState,
    Position,
    Side,
    exposure_from_positions,
)
from .validation import market_status

log = logging.getLogger(__name__)

#: How long to watch a new fund order for an immediate rejection.
CONFIRM_SECONDS = 4.0


def check_fund_hours(settings: Settings, now: datetime | None = None) -> None:
    """Fund orders go in on trading days, before the NAV cutoff.

    A later order would sit queued overnight for the next day's price, so it
    is refused instead.
    """
    if not settings.market_hours_guard:
        return
    now = now or datetime.now(timezone.utc)
    status = market_status(now)
    if status.session == "closed":
        raise MarketClosed(
            f"Fund orders are placed on trading days only ({status.reason}, "
            f"now {status.now_eastern}).")
    from zoneinfo import ZoneInfo
    eastern = now.astimezone(ZoneInfo("America/New_York"))
    hh, mm = (int(x) for x in settings.fund_order_cutoff.split(":"))
    if (eastern.hour, eastern.minute) >= (hh, mm):
        raise MarketClosed(
            f"Fund orders close at {settings.fund_order_cutoff} ET (now "
            f"{status.now_eastern}); a later order would wait overnight for "
            "the next day's NAV. Place it on the next trading day.")


def _held(positions: list[Position], symbol: str) -> float:
    return sum(p.quantity for p in positions
               if p.symbol.upper() == symbol.upper() and p.quantity > 0)


class FundStrategy:
    def __init__(
        self, settings: Settings, audit_log: AuditLog, command_id: str,
        *, sleep: Callable[[float], None] = time.sleep,
        confirm_seconds: float = CONFIRM_SECONDS,
    ) -> None:
        self.settings = settings
        self.audit = audit_log
        self.command_id = command_id
        self._sleep = sleep
        self.confirm_seconds = confirm_seconds
        self.engine = ExecutionEngine(settings, audit_log, command_id, sleep=sleep)

    # --- entry point ------------------------------------------------------

    def run(self, broker: Broker, command: Command) -> BrokerResult:
        result = BrokerResult(broker=broker.name, command=command, ok=False,
                              mode=self.settings.mode)
        try:
            if not command.is_fund:
                raise TradingError(f"{command.value} is not a fund command")
            check_fund_hours(self.settings)
            if not broker.connected:
                broker.connect()
            self._run(broker, command, result)
            result.ok = not result.errors
        except TradingError as exc:
            self._fail(broker, result, exc)
        except Exception as exc:  # never let an adapter bug look like success
            log.exception("%s: unexpected failure during %s", broker.name, command)
            self._fail(broker, result, exc, unexpected=True)
        finally:
            result.finished_at = time.time()
        return result

    def _fail(self, broker: Broker, result: BrokerResult, exc: BaseException,
              unexpected: bool = False) -> None:
        result.errors.append(f"{type(exc).__name__}: {exc}")
        result.ok = False
        if unexpected or result.orders:
            # Something may have gone in before the failure.
            result.needs_attention = True
        self.audit.record(A.ERROR, command_id=self.command_id, broker=broker.name,
                          message=result.errors[-1], unexpected=unexpected,
                          needs_attention=result.needs_attention)

    def _read(self, broker: Broker, result: BrokerResult, label: str):
        positions = broker.get_positions()
        balances = broker.get_available_cash()
        orders = broker.get_open_orders_for(set(self.settings.fund_symbols))
        exposure = exposure_from_positions(positions, *self.settings.fund_symbols)
        self.audit.record(
            A.RECONCILE, command_id=self.command_id, broker=broker.name,
            label=label, funds=True, exposure=exposure.value,
            positions=[p.to_dict() for p in positions],
            balances=balances.to_dict(),
            open_orders=[o.to_dict() for o in orders],
        )
        return positions, balances, orders, exposure

    # --- the command ------------------------------------------------------

    def _run(self, broker: Broker, command: Command, result: BrokerResult) -> None:
        long_sym, short_sym = self.settings.fund_symbols
        target = {Command.FUND_LONG: long_sym,
                  Command.FUND_SHORT: short_sym}.get(command)
        exits = ([short_sym if target == long_sym else long_sym]
                 if target else [long_sym, short_sym])

        positions, balances, orders, exposure = self._read(broker, result, "pre-command")
        result.exposure_before = exposure
        result.cash_before = balances.cash_available

        def keep(o: Order) -> bool:
            """Pending orders that already do what was asked."""
            sym = o.symbol.upper()
            if o.side is Side.SELL:
                return sym in exits
            return target is not None and sym == target

        cancelled = self.engine.cancel_conflicting_orders(
            broker, set(self.settings.fund_symbols), orders=orders, keep=keep)
        if cancelled:
            result.warnings.append(
                f"cancelled {len(cancelled)} pending fund order(s): {cancelled}")
            positions, balances, orders, _ = self._read(broker, result, "after-cancel")
        kept = [o for o in orders if o.state.is_open and keep(o)]
        pending_sells = {o.symbol.upper() for o in kept if o.side is Side.SELL}

        # 1. Redeem the side being left (both sides for FUND FLAT).
        selling = False
        for sym in exits:
            shares = _held(positions, sym)
            if shares <= 0:
                continue
            selling = True
            if sym in pending_sells:
                result.warnings.append(
                    f"left pending: SELL all {sym}; it redeems at the next NAV")
                continue
            self._place(broker, result, sym, Side.SELL, shares=shares)

        if target is None:
            if not selling:
                result.warnings.append("already flat in funds; nothing to sell")
        else:
            self._buy(broker, result, target, balances.cash_available,
                      kept, selling, _held(positions, target))

        _, after, _, exposure_after = self._read(broker, result, "post-command")
        result.exposure_after = exposure_after
        result.cash_after = after.cash_available

    def _buy(self, broker: Broker, result: BrokerResult, target: str,
             cash: float, kept: list[Order], selling: bool, holding: float) -> None:
        pending = [o for o in kept if o.side is Side.BUY]
        if pending:
            result.warnings.append(
                "left pending: " + "; ".join(
                    f"BUY ${o.quantity:,.2f} {o.symbol}" if o.quantity_type == "DOLLARS"
                    else f"BUY {o.quantity:g} {o.symbol}" for o in pending)
                + ". No new order placed; cancel it first to replace it.")
            return

        dollars = math.floor(max(0.0, cash - self.settings.cash_buffer_dollars))
        self.audit.record(
            A.SIZING, command_id=self.command_id, broker=broker.name,
            symbol=target, funds=True, cash_available=cash,
            buffer=self.settings.cash_buffer_dollars, dollars=dollars,
        )
        if dollars >= self.settings.fund_min_order_dollars:
            self._place(broker, result, target, Side.BUY, dollars=dollars)
            return
        if selling:
            result.warnings.append(
                f"no cash to buy {target} until the sale proceeds arrive after "
                f"tonight's NAV; press this button again then to buy {target}")
        elif holding > 0:
            result.warnings.append(
                f"already holding {holding:g} {target}; ${cash:,.2f} cash is "
                "too little to add more")
        else:
            raise InsufficientFunds(
                f"${cash:,.2f} available less the "
                f"${self.settings.cash_buffer_dollars:,.2f} buffer is below the "
                f"${self.settings.fund_min_order_dollars:,.0f} fund minimum")

    def _place(self, broker: Broker, result: BrokerResult, symbol: str, side: Side,
               *, dollars: float | None = None, shares: float | None = None) -> Order:
        what = (f"BUY ${dollars:,.2f} {symbol}" if side is Side.BUY
                else f"SELL all {shares:g} {symbol}")
        order = broker.submit_fund_order(symbol, side, dollars=dollars, shares=shares)
        self.audit.record(A.ORDER_SUBMITTED, command_id=self.command_id,
                          broker=broker.name, order=order.to_dict(), funds=True)
        if side is Side.BUY and order.quantity_type != "DOLLARS":
            what = f"BUY {order.quantity:g} {symbol} (about ${dollars:,.0f})"
        order = self._confirm(broker, order)
        result.orders.append(order.to_dict())
        if order.state is OrderState.REJECTED:
            self.audit.record(A.ORDER_REJECTED_EVT, command_id=self.command_id,
                              broker=broker.name, order=order.to_dict(),
                              message=order.status_message)
            raise OrderRejected(
                f"{broker.name}: {what} rejected: {order.status_message or 'no reason given'}")
        result.warnings.append(
            f"{what} placed; it fills at the next closing NAV")
        return order

    def _confirm(self, broker: Broker, order: Order) -> Order:
        """Watch the new order briefly so an outright rejection is reported now."""
        deadline = time.monotonic() + self.confirm_seconds
        while True:
            try:
                current = broker.get_order_status(order.order_id)
            except Exception as exc:  # the order is in; its status is unknown
                log.info("%s: status of fund order %s unknown: %s",
                         broker.name, order.order_id, exc)
                return order
            if current.state is not OrderState.PENDING or time.monotonic() >= deadline:
                return current
            self._sleep(0.5)
