"""Stop-limit orders: place, move and cancel them across every account.

A stop-limit rests at the broker, so it works with the dashboard closed. A
sell stop closes a holding when the price falls to it; a buy stop enters when
the price rises to it. Once triggered, the order fills only at its limit or
better, so a fast move can leave it unfilled.

Orders are day orders for the regular session: brokers do not trigger a stop
outside it, and nothing is queued for the next day.

Moving replaces the order at the broker in one step, so a holding is never
without its stop in between, and matches a sell stop to the shares held now.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

from . import audit as A
from . import priority
from .audit import new_command_id
from .errors import ConfirmationRequired, OrderRejected, OrderValidationError, TradingError
from .execution import check_price_deviation
from .models import Balances, Order, OrderState, Quote, Side
from .pricing import round_to_tick
from .sizing import calculate_quantity
from .validation import check_market_hours, market_status, validate_order

if TYPE_CHECKING:
    from .brokers.base import Broker
    from .orchestrator import TradingService

log = logging.getLogger("trading.stops")

#: In the regular session a quote older than this cannot vouch that a stop is
#: on the right side of the market.
MAX_QUOTE_AGE_SECONDS = 30.0


def set_stops(
    service: TradingService, symbol: str, side: str, stop_price: float,
    limit_price: float, *, move_only: bool = False,
    confirm_token: str | None = None, source: str = "api",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Put this stop-limit in every account it applies to.

    An account that already has one gets it moved; ``move_only`` never adds
    one. Adding needs a confirmation token; moving does not, so a stop can
    follow the price quickly, and it does not use up the daily command limit.
    """
    symbol, order_side = _target(service, symbol, side)
    settings = service.settings
    stop, limit = _prices(order_side, stop_price, limit_price, settings.tick_size)
    command_id = new_command_id()
    key = f"STOP:{order_side.value}:{symbol}:{stop:.2f}:{limit:.2f}"
    service.audit.record(
        A.COMMAND_RECEIVED, command_id=command_id, command=key, source=source,
        mode=settings.mode.value, move_only=move_only)
    try:
        _check_session(settings, now)
        _check_side_of_market(service, symbol, order_side, stop, now)
        if not move_only:
            if order_side is Side.BUY:
                service.state.check_mismatch_clear(settings.require_mismatch_ack)
            service.state.check_daily_limit(settings.max_daily_commands)
            _confirm(service, key, confirm_token, command_id,
                     f"{order_side.value} {symbol}: stop ${stop:,.2f}, limit ${limit:,.2f}.")
    except TradingError as exc:
        service.audit.record(
            A.COMMAND_REJECTED, command_id=command_id, command=key,
            reason=str(exc), error_type=type(exc).__name__)
        raise

    def one(broker: Broker) -> dict[str, Any]:
        return _set_one(service, broker, symbol, order_side, stop, limit,
                        move_only, command_id)

    with service.lock.acquire(owner=f"{source}:{key}:{command_id}"):
        if not move_only:
            service.state.record_command(key, command_id, None)
        results = _each_account(service, one)
    return _finish(service, command_id, key, results,
                   symbol=symbol, side=order_side.value, stop_price=stop, limit_price=limit)


def cancel_stops(
    service: TradingService, symbol: str, side: str, source: str = "api",
) -> dict[str, Any]:
    """Cancel this symbol's stops on one side, in every account."""
    symbol, order_side = _target(service, symbol, side)
    command_id = new_command_id()
    key = f"CANCEL_STOP:{order_side.value}:{symbol}"
    service.audit.record(
        A.COMMAND_RECEIVED, command_id=command_id, command=key, source=source)

    def one(broker: Broker) -> dict[str, Any]:
        if not broker.connected:
            broker.connect()
        stops = [o for o in broker.get_open_orders_for({symbol})
                 if o.is_stop and o.side is order_side]
        if not stops:
            return _skipped("no stop working")
        for order in stops:
            broker.cancel_order(order.order_id)
            final = broker.wait_until_cancelled(
                order.order_id, service.settings.cancel_confirm_timeout_seconds)
            if not final.state.is_terminal:
                raise TradingError(
                    f"cancel of stop {order.order_id} was sent but not confirmed; "
                    "it may still be working")
            if final.state is OrderState.FILLED:
                raise TradingError(f"stop {order.order_id} filled before it could be cancelled")
            service.audit.record(
                A.ORDER_CANCELLED, command_id=command_id, broker=broker.name,
                order_id=order.order_id, symbol=symbol, reason="stop cancelled",
                order=final.to_dict())
        return {"action": "CANCELLED", "quantity": sum(o.remaining_quantity for o in stops)}

    with service.lock.acquire(owner=f"{source}:{key}:{command_id}"):
        results = _each_account(service, one)
    return _finish(service, command_id, key, results, symbol=symbol, side=order_side.value)


# --- checks before anything is sent ---------------------------------------


def _target(service: TradingService, symbol: str, side: str) -> tuple[str, Side]:
    symbol = (symbol or "").upper().strip()
    if symbol not in {s.upper() for s in service.settings.symbols}:
        raise OrderValidationError(
            f"symbol {symbol!r} is not tradable by this system; only "
            f"{sorted(service.settings.symbols)} are permitted")
    try:
        return symbol, Side((side or "").upper().strip())
    except ValueError:
        raise OrderValidationError(f"side must be BUY or SELL, got {side!r}") from None


def _prices(side: Side, stop: float, limit: float, tick: float) -> tuple[float, float]:
    try:
        stop, limit = float(stop), float(limit)
    except (TypeError, ValueError):
        raise OrderValidationError("stop and limit must be numbers") from None
    if not (0 < stop < float("inf") and 0 < limit < float("inf")):
        raise OrderValidationError("stop and limit must be positive")
    stop, limit = round_to_tick(stop, tick), round_to_tick(limit, tick)
    if side is Side.SELL and limit > stop:
        raise OrderValidationError(
            f"a sell stop's limit (${limit:,.2f}) must be at or below its stop (${stop:,.2f})")
    if side is Side.BUY and limit < stop:
        raise OrderValidationError(
            f"a buy stop's limit (${limit:,.2f}) must be at or above its stop (${stop:,.2f})")
    return stop, limit


def _check_session(settings: Any, now: datetime | None) -> None:
    check_market_hours(settings, now)
    if settings.market_hours_guard and "after-hours" in market_status(now).reason:
        raise OrderValidationError(
            "The regular session is over, so a stop placed now would wait for "
            "the next one. Set it again tomorrow; pre-market is fine.")


def _check_side_of_market(
    service: TradingService, symbol: str, side: Side, stop: float, now: datetime | None,
) -> None:
    """A stop already past the market would trigger the moment it arrives."""
    with priority.trading():
        lent = service._borrow_quote("", symbol)
    if lent is None:
        raise OrderValidationError(f"no {symbol} quote right now, so the stop cannot be checked")
    quote: Quote = lent[1]
    if (market_status(now).session == "regular"
            and quote.age_seconds() > MAX_QUOTE_AGE_SECONDS):
        raise OrderValidationError(
            f"the {symbol} quote is {quote.age_seconds():.0f}s old, so the stop cannot be checked")
    prices = [p for p in (quote.last, quote.bid if side is Side.SELL else quote.ask) if p > 0]
    if not prices:
        raise OrderValidationError(f"no usable {symbol} price, so the stop cannot be checked")
    if side is Side.SELL and stop >= min(prices):
        raise OrderValidationError(
            f"{symbol} is at ${min(prices):,.2f}; a sell stop must be below that, "
            f"or it triggers at once (got ${stop:,.2f})")
    if side is Side.BUY and stop <= max(prices):
        raise OrderValidationError(
            f"{symbol} is at ${max(prices):,.2f}; a buy stop must be above that, "
            f"or it triggers at once (got ${stop:,.2f})")
    check_price_deviation(symbol, stop, quote, service.settings)


def _confirm(
    service: TradingService, key: str, token: str | None, command_id: str, what: str,
) -> None:
    if token and service.state.consume_confirmation(token, key):
        service.audit.record(A.CONFIRMATION_ACCEPTED, command_id=command_id, command=key)
        return
    ttl = service.settings.confirmation_ttl_seconds
    pending = service.state.issue_confirmation(key, ttl)
    service.audit.record(
        A.CONFIRMATION_ISSUED, command_id=command_id, command=key,
        expires_at=pending.expires_at)
    raise ConfirmationRequired(
        f"{what} Re-send with this confirmation token within {ttl:.0f}s to proceed.",
        pending.token, pending.expires_at)


# --- one account ----------------------------------------------------------


def _skipped(why: str) -> dict[str, Any]:
    return {"action": "SKIPPED", "message": why}


def _set_one(
    service: TradingService, broker: Broker, symbol: str, side: Side,
    stop: float, limit: float, move_only: bool, command_id: str,
) -> dict[str, Any]:
    if not broker.connected:
        broker.connect()
    settings = service.settings
    orders = broker.get_open_orders_for(set(settings.symbols))
    stops = [o for o in orders
             if o.is_stop and o.side is side and o.symbol.upper() == symbol]
    if not stops and move_only:
        return _skipped("no stop working")
    if len(stops) > 1:
        raise OrderValidationError(
            f"{len(stops)} {side.value} stops are working for {symbol}; cancel them "
            "and place one")
    current = stops[0] if stops else None
    others = [o for o in orders if o is not current]
    held = {p.symbol.upper(): p.quantity for p in broker.get_positions()}

    balances: Balances | None = None
    if side is Side.SELL:
        quantity = int(held.get(symbol, 0.0))
        if quantity <= 0:
            return _skipped(f"not holding {symbol}")
        selling = sum(o.remaining_quantity for o in others
                      if o.side is Side.SELL and o.symbol.upper() == symbol)
        quantity -= int(selling)
        if quantity <= 0:
            raise OrderValidationError(
                f"all {symbol} shares are already in another working sell order")
    else:
        for sym in settings.symbols:
            if held.get(sym.upper(), 0.0) > 0:
                return _skipped(f"already holding {held[sym.upper()]:g} {sym}")
        if any(o.side is Side.BUY for o in others):
            raise OrderValidationError(
                "another buy order is already working and needs the same cash; cancel it first")
        balances = broker.get_available_cash()
        if current is not None:
            # Its own cash comes back when it is replaced. Brokers differ on
            # whether that is already in the figure, so take the larger.
            freed = current.remaining_quantity * current.limit_price
            balances = replace(
                balances, cash_available=max(balances.cash_available, freed),
                buying_power=max(balances.buying_power, freed))
        quantity = calculate_quantity(balances, limit, settings, symbol).quantity
        if current is not None:
            quantity = min(quantity, int(current.remaining_quantity))
        if quantity < settings.min_order_shares:
            raise OrderValidationError(
                f"insufficient funds: ${balances.cash_available:,.2f} available")

    if (current is not None and current.order_type == "STOP_LIMIT"
            and abs(current.stop_price - stop) < 0.005
            and abs(current.limit_price - limit) < 0.005
            and int(current.remaining_quantity) == quantity):
        return {"action": "UNCHANGED", "quantity": quantity}

    record = validate_order(
        symbol=symbol, side=side, quantity=quantity, limit_price=limit,
        account_id=broker.account.account_id if broker.account else None,
        settings=settings, balances=balances,
        position_quantity=held.get(symbol) if side is Side.SELL else None)
    service.audit.record(
        A.ORDER_VALIDATED, command_id=command_id, broker=broker.name,
        validation=record, stop_price=stop)

    if current is not None:
        order = broker.replace_stop_limit_order(current, quantity, stop, limit)
        service.audit.record(
            A.ORDER_REPLACED, command_id=command_id, broker=broker.name,
            old_order_id=current.order_id, old_stop=current.stop_price,
            old_limit=current.limit_price, order=order.to_dict(), reason="stop moved")
    else:
        order = broker.submit_stop_limit_order(symbol, side, quantity, stop, limit)
        service.audit.record(
            A.ORDER_SUBMITTED, command_id=command_id, broker=broker.name,
            order=order.to_dict(), simulated=order.simulated)
    _check_accepted(broker, order)
    return {"action": "MOVED" if current is not None else "PLACED",
            "quantity": quantity, "order_id": order.order_id}


def _check_accepted(broker: Broker, order: Order) -> None:
    """A broker can take an order and turn it down a moment later."""
    try:
        seen = broker.get_order_status(order.order_id)
    except Exception as exc:
        raise TradingError(
            f"the stop was sent as order {order.order_id}, but reading it back "
            f"failed ({exc}); check it at the broker") from exc
    if seen.state in (OrderState.REJECTED, OrderState.CANCELLED, OrderState.EXPIRED):
        raise OrderRejected(
            f"the broker turned the stop down: {seen.status_message or seen.state.value}")


# --- every account --------------------------------------------------------


def _each_account(
    service: TradingService, one: Callable[[Broker], dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    def run(broker: Broker) -> dict[str, Any]:
        with priority.trading():
            try:
                return one(broker)
            except TradingError as exc:
                return {"action": "ERROR", "message": str(exc)}
            except Exception as exc:
                log.exception("%s: stop order failed", broker.name)
                return {"action": "ERROR", "message": f"{type(exc).__name__}: {exc}"}

    targets = service.etf_brokers
    if not targets:
        return {}
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = {name: pool.submit(run, b) for name, b in targets.items()}
        return {name: f.result() for name, f in futures.items()}


def _finish(
    service: TradingService, command_id: str, key: str,
    results: dict[str, dict[str, Any]], **what: Any,
) -> dict[str, Any]:
    actions = [r["action"] for r in results.values()]
    failed = actions.count("ERROR")
    done = len(actions) - failed - actions.count("SKIPPED")
    status = ("PARTIAL" if failed and done else "FAILED" if failed
              else "OK" if done else "NOTHING_TO_DO")
    service.audit.record(
        A.COMMAND_FINISHED, command_id=command_id, command=key, status=status,
        result=results)
    return {"command_id": command_id, "status": status, "results": results, **what}
