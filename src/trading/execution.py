"""Order execution: submit, monitor, reprice, handle partial fills.

One *leg* is one logical buy or sell. A leg may span several broker order
ids, because repricing is implemented as cancel/replace and most brokers
issue a new id each time. The engine tracks cumulative fills across all of
them so a partially-filled-then-replaced order is accounted for exactly once.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import audit as A
from .audit import AuditLog
from .brokers.base import Broker
from .config import Settings
from .errors import (
    MaxSlippageExceeded,
    OrderValidationError,
    WideSpreadError,
    OrderRejected,
    LegCancelledOutside,
    LegLeftWorking,
    OrderTimeout,
    QuoteError,
    TradingError,
)
from .models import Balances, Fill, Order, OrderState, Quote, Side
from .pricing import (
    PriceDecision, compute_limit_price, round_to_tick, should_reprice, validate_quote,
)
from .sizing import lot_floor
from .validation import validate_order

log = logging.getLogger("trading.execution")


@dataclass
class LegRequest:
    symbol: str
    side: Side
    quantity: int
    #: For buys: the maximum dollars this leg may spend in total. Repricing
    #: upward can only shrink the order, never breach this number.
    budget: float | None = None
    #: Position size available to sell, used by pre-submit validation.
    position_quantity: float | None = None
    balances: Balances | None = None
    #: A limit the user chose. Placed exactly as given.
    fixed_limit: float | None = None
    #: Only when the user ticked CHASE for this symbol: an unfilled chosen
    #: limit is moved toward the market, at most ``CHASE_MAX_TICKS_<SYMBOL>``
    #: from it. Off unless asked for.
    chase: bool = False


@dataclass
class _LegState:
    """Cumulative accounting across every order id used by this leg."""

    requested: int
    filled_by_order: dict[str, tuple[float, float]] = field(default_factory=dict)
    order_ids: list[str] = field(default_factory=list)
    reprices: int = 0
    notes: list[str] = field(default_factory=list)
    #: Chase steps skipped for want of a usable quote.
    chase_misses: int = 0

    def record(self, order: Order) -> None:
        if not order.order_id:
            return
        if order.order_id not in self.filled_by_order:
            self.order_ids.append(order.order_id)
        self.filled_by_order[order.order_id] = (
            order.filled_quantity,
            order.average_fill_price,
        )

    @property
    def filled(self) -> float:
        return sum(q for q, _ in self.filled_by_order.values())

    @property
    def notional(self) -> float:
        return sum(q * p for q, p in self.filled_by_order.values())

    @property
    def average_price(self) -> float:
        f = self.filled
        return self.notional / f if f > 0 else 0.0

    @property
    def remaining(self) -> int:
        return max(0, int(round(self.requested - self.filled)))


# --- changes made from the dashboard while a leg is watching -------------
# Changing a price from the dashboard is a cancel/replace, and Schwab gives
# the replacement a new id. A leg watching the old id would see it end and
# stop tracking a live order, so the change is noted here and the leg
# follows the new order instead. A dashboard cancel is noted the same way so
# the leg can say what happened rather than report a timeout.

_outside_lock = threading.Lock()
_replaced: dict[tuple[str, str], Order] = {}
_cancelled: set[tuple[str, str]] = set()
_replacing: set[tuple[str, str]] = set()

#: How long a leg waits for a dashboard replace that is in flight.
REPLACE_WAIT_SECONDS = 15.0


def note_replace_started(broker_name: str, order_id: str) -> None:
    with _outside_lock:
        _replacing.add((broker_name, str(order_id)))


def note_replace_failed(broker_name: str, order_id: str) -> None:
    with _outside_lock:
        _replacing.discard((broker_name, str(order_id)))


def note_replacement(broker_name: str, old_id: str, new_order: Order) -> None:
    with _outside_lock:
        _replacing.discard((broker_name, str(old_id)))
        _replaced[(broker_name, str(old_id))] = new_order


def note_cancel(broker_name: str, order_id: str) -> None:
    with _outside_lock:
        _cancelled.add((broker_name, str(order_id)))


def _take_replacement(
    broker_name: str, order_id: str,
    sleep: Callable[[float], None] = time.sleep,
) -> Order | None:
    """The replacement for ``order_id``, waiting briefly if one is in flight."""
    key = (broker_name, str(order_id))
    waited = 0.0
    while True:
        with _outside_lock:
            if key in _replaced:
                return _replaced.pop(key)
            if key not in _replacing or waited >= REPLACE_WAIT_SECONDS:
                return None
        sleep(0.25)
        waited += 0.25


def _was_cancelled_outside(broker_name: str, order_id: str) -> bool:
    with _outside_lock:
        key = (broker_name, str(order_id))
        found = key in _cancelled
        _cancelled.discard(key)
        return found


#: ``(broker_name, symbol) -> (source_broker_name, quote)`` or ``None``.
QuoteFallback = Callable[[str, str], "tuple[str, Quote] | None"]


class SharedQuotes:
    """One quote per symbol for a whole command, shared by every account.

    Every account prices from the same quote, and the broker is asked once
    instead of once per account. A quote is reused for ``ttl`` seconds; the
    first account to ask after that fetches a new one while the rest wait
    for it rather than asking too.
    """

    def __init__(self, ttl: float = 1.0) -> None:
        self.ttl = ttl
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._cache: dict[str, tuple[float, str, Quote]] = {}

    def get(
        self, symbol: str, fetch: Callable[[], Quote], source: str,
    ) -> tuple[Quote, str | None]:
        """``(quote, shared_from)``; ``shared_from`` is None when just fetched."""
        sym = symbol.upper()
        with self._guard:
            lock = self._locks.setdefault(sym, threading.Lock())
        with lock:
            hit = self._cache.get(sym)
            if hit is not None and time.monotonic() - hit[0] < self.ttl:
                return hit[2], hit[1]
            quote = fetch()
            self._cache[sym] = (time.monotonic(), source, quote)
            return quote, None


class ExecutionEngine:
    """Executes one leg at a time against one broker."""

    def __init__(
        self,
        settings: Settings,
        audit_log: AuditLog,
        command_id: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        quote_fallback: QuoteFallback | None = None,
        shared_quotes: SharedQuotes | None = None,
    ) -> None:
        self.settings = settings
        self._shared = shared_quotes
        self.audit = audit_log
        self.command_id = command_id
        self._sleep = sleep
        self._clock = clock
        #: Asked for a price from another account when this broker has none,
        #: e.g. an IBKR account without a market-data subscription.
        self._quote_fallback = quote_fallback

    # --- helpers ----------------------------------------------------------

    def _log(self, event: str, broker: str, **payload) -> None:
        self.audit.record(
            event, command_id=self.command_id, broker=broker, **payload
        )

    def fresh_quote(
        self, broker: Broker, symbol: str, *, allow_wide: bool = False
    ) -> Quote:
        """Fetch and validate a quote, auditing both outcomes.

        When this broker cannot price the symbol, a validated quote from
        another connected account is used instead, so a missing market-data
        subscription does not leave a position stranded. Within a command
        the quote is shared by every account (see :class:`SharedQuotes`).
        """
        if self._shared is None:
            return self._fetch_quote(broker, symbol, allow_wide=allow_wide)
        quote, shared_from = self._shared.get(
            symbol,
            lambda: self._fetch_quote(broker, symbol, allow_wide=True),
            broker.name,
        )
        try:
            validate_quote(quote, self.settings)
        except WideSpreadError as exc:
            if not allow_wide:
                self._log(A.QUOTE_REJECTED, broker.name, symbol=symbol,
                          quote=quote.to_dict(), reason=str(exc),
                          error_type=type(exc).__name__)
                raise
        except QuoteError:
            # Aged out while shared: this account asks for its own.
            return self._fetch_quote(broker, symbol, allow_wide=allow_wide)
        if shared_from is not None:
            self._log(A.QUOTE, broker.name, symbol=symbol,
                      quote=quote.to_dict(), shared_from=shared_from)
        return quote

    def _fetch_quote(
        self, broker: Broker, symbol: str, *, allow_wide: bool = False
    ) -> Quote:
        try:
            return self._own_quote(broker, symbol, allow_wide=allow_wide)
        except QuoteError as exc:
            if self._quote_fallback is None:
                raise
            borrowed = self._quote_fallback(broker.name, symbol)
            if borrowed is None:
                raise
            source, quote = borrowed
            try:
                validate_quote(quote, self.settings)
            except WideSpreadError:
                if not allow_wide:
                    raise exc from None
            except QuoteError:
                raise exc from None
            self._log(
                A.QUOTE,
                broker.name,
                symbol=symbol,
                quote=quote.to_dict(),
                borrowed_from=source,
                reason=f"own quote unusable: {exc}",
            )
            log.warning(
                "%s: no usable %s quote (%s); pricing from %s",
                broker.name, symbol, exc, source,
            )
            return quote

    def _own_quote(
        self, broker: Broker, symbol: str, *, allow_wide: bool = False
    ) -> Quote:
        quote = broker.get_quote(symbol)
        try:
            validate_quote(quote, self.settings)
        except WideSpreadError as exc:
            # A price the user chose does not cross the spread on our say-so,
            # so a wide extended-hours book is not a reason to refuse it.
            if not allow_wide:
                self._log(
                    A.QUOTE_REJECTED, broker.name, symbol=symbol,
                    quote=quote.to_dict(), reason=str(exc),
                    error_type=type(exc).__name__,
                )
                raise
        except QuoteError as exc:
            self._log(
                A.QUOTE_REJECTED,
                broker.name,
                symbol=symbol,
                quote=quote.to_dict(),
                reason=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        self._log(A.QUOTE, broker.name, symbol=symbol, quote=quote.to_dict())
        return quote

    def cancel_conflicting_orders(
        self, broker: Broker, symbols: set[str],
        orders: list[Order] | None = None,
        keep: Callable[[Order], bool] | None = None,
    ) -> list[str]:
        """Cancel every open order in our symbols and confirm each cancel.

        A working order we did not place can consume the cash we are about to
        commit, so this runs before any sizing. ``orders`` are the open
        orders just read, saving a second request for the same list. Orders
        ``keep`` returns True for are left working.
        """
        cancelled: list[str] = []
        if orders is None:
            orders = broker.get_open_orders_for(symbols)
        upper = {s.upper() for s in symbols}
        for order in orders:
            if order.symbol.upper() not in upper or not order.state.is_open:
                continue
            if keep is not None and keep(order):
                continue
            self._log(
                A.ORDER_CANCELLED,
                broker.name,
                order_id=order.order_id,
                symbol=order.symbol,
                reason="conflicting order present before command",
                order=order.to_dict(),
            )
            broker.cancel_order(order.order_id)
            final = broker.wait_until_cancelled(
                order.order_id, self.settings.cancel_confirm_timeout_seconds
            )
            if not final.state.is_terminal:
                raise OrderTimeout(
                    f"{broker.name}: cancel of order {order.order_id} "
                    f"({order.symbol}) was not confirmed within "
                    f"{self.settings.cancel_confirm_timeout_seconds}s; it may "
                    "still be live. Refusing to trade against an unknown "
                    "outstanding order."
                )
            cancelled.append(order.order_id)
        return cancelled

    # --- the main loop ----------------------------------------------------

    def execute_leg(
        self, broker: Broker, req: LegRequest, *, leave_working: bool = False,
    ) -> Fill:
        """Submit and manage one buy or sell until it fills, times out, or aborts.

        ``leave_working`` (chosen limits only): at the fill timeout the order
        is left working at the broker instead of cancelled, and
        :class:`LegLeftWorking` is raised carrying what has filled so far.
        """
        fixed = req.fixed_limit
        leave_working = leave_working and fixed is not None
        timed_out = False
        cancelled_outside = False
        quote = self.fresh_quote(broker, req.symbol, allow_wide=fixed is not None)
        anchor = quote.ask if req.side is Side.BUY else quote.bid

        if fixed is not None:
            check_price_deviation(req.symbol, fixed, quote, self.settings)
            decision = PriceDecision(
                symbol=req.symbol, side=req.side, limit_price=fixed,
                reference_price=anchor, anchor_price=anchor, slippage_bps=0.0,
                guard_price=fixed, attempt=0, spread_bps=0.0, capped=False,
                reason="limit chosen by user; moved toward the market if unfilled",
            )
        else:
            decision = compute_limit_price(
                quote, req.side, self.settings, anchor_price=anchor)
        state = _LegState(requested=int(req.quantity))

        record = validate_order(
            symbol=req.symbol,
            side=req.side,
            quantity=req.quantity,
            limit_price=decision.limit_price,
            account_id=broker.account.account_id if broker.account else None,
            settings=self.settings,
            balances=req.balances,
            position_quantity=req.position_quantity,
        )
        self._log(
            A.ORDER_VALIDATED,
            broker.name,
            validation=record,
            price_decision=decision.to_dict(),
        )

        order = broker.submit_limit_order(
            req.symbol, req.side, int(req.quantity), decision.limit_price
        )
        state.record(order)
        self._log(
            A.ORDER_SUBMITTED,
            broker.name,
            order=order.to_dict(),
            price_decision=decision.to_dict(),
            simulated=order.simulated,
        )

        deadline = self._clock() + self.settings.order_fill_timeout_seconds
        next_reprice = self._clock() + self.settings.reprice_interval_seconds
        chasing = fixed is not None and req.chase and self._can_chase(req.symbol)
        next_chase = self._clock() + self.settings.chase_interval_seconds
        current_limit = decision.limit_price
        abort_error: TradingError | None = None
        last_filled = 0.0

        while True:
            order = broker.get_order_status(order.order_id)
            state.record(order)

            if state.filled > last_filled:
                self._log(
                    A.ORDER_PARTIAL if not order.state.is_terminal else A.ORDER_STATUS,
                    broker.name,
                    order=order.to_dict(),
                    cumulative_filled=state.filled,
                    cumulative_average=round(state.average_price, 4),
                )
                last_filled = state.filled

            if order.state is OrderState.FILLED and state.remaining == 0:
                break

            if order.state is OrderState.REJECTED:
                self._log(
                    A.ORDER_REJECTED_EVT,
                    broker.name,
                    order=order.to_dict(),
                    message=order.status_message,
                )
                abort_error = OrderRejected(
                    f"{broker.name}: {req.side.value} {req.symbol} rejected"
                    + (f": {order.status_message}" if order.status_message else "")
                )
                break

            if order.state in (OrderState.CANCELLED, OrderState.EXPIRED):
                replacement = _take_replacement(broker.name, order.order_id, self._sleep)
                if replacement is not None:
                    # The price was changed from the dashboard; follow the
                    # replacement rather than lose track of a live order.
                    state.notes.append(
                        f"price changed to ${replacement.limit_price:,.2f} "
                        f"from the dashboard (order {replacement.order_id})")
                    order = replacement
                    current_limit = replacement.limit_price
                    if fixed is not None:
                        fixed = replacement.limit_price
                    chasing = False     # the price you set by hand stays
                    state.record(order)
                    continue
                if _was_cancelled_outside(broker.name, order.order_id) or fixed:
                    # Pulled from the dashboard or at the broker: never
                    # resubmit what the user just cancelled.
                    cancelled_outside = state.remaining > 0
                    break
                # Someone or something ended our order. If there is still
                # work to do and time on the clock, resubmit the remainder;
                # otherwise stop and report what we got.
                if state.remaining <= 0 or self._clock() >= deadline or fixed:
                    break
                state.notes.append(
                    f"order {order.order_id} ended as {order.state.value}; "
                    "resubmitting the remainder"
                )
                try:
                    order, current_limit = self._resubmit_remainder(
                        broker, req, state, anchor, current_limit
                    )
                except (MaxSlippageExceeded, QuoteError, TradingError) as exc:
                    abort_error = exc
                    break
                continue

            now = self._clock()

            if now >= deadline:
                self._log(
                    A.WARNING,
                    broker.name,
                    message="order fill timeout reached",
                    order_id=order.order_id,
                    timeout_seconds=self.settings.order_fill_timeout_seconds,
                )
                abort_error = OrderTimeout(
                    f"{broker.name}: {req.side.value} {req.symbol} did not "
                    f"complete within {self.settings.order_fill_timeout_seconds}s "
                    f"({state.filled:g}/{state.requested} filled)"
                )
                timed_out = True
                break

            if chasing and now >= next_chase:
                next_chase = now + self.settings.chase_interval_seconds
                step = self._chase_step(broker, req, state, order, current_limit)
                if step is None:
                    chasing = False
                else:
                    order, current_limit = step

            if (fixed is None and now >= next_reprice
                    and state.reprices < self.settings.max_reprice_attempts):
                next_reprice = now + self.settings.reprice_interval_seconds
                try:
                    order, current_limit = self._maybe_reprice(
                        broker, req, state, order, anchor, current_limit
                    )
                except MaxSlippageExceeded as exc:
                    abort_error = exc
                    break
                except QuoteError as exc:
                    # A bad quote mid-flight is not a reason to abandon a
                    # working order; keep it and try again next interval.
                    state.notes.append(f"reprice skipped: {exc}")
                    self._log(
                        A.WARNING, broker.name, message="reprice skipped",
                        reason=str(exc),
                    )

            self._sleep(self.settings.order_poll_interval_seconds)

        if leave_working and timed_out:
            # The user chose this price: keep it working rather than pull it.
            # It shows on the dashboard, where it can be changed or cancelled.
            state.record(order)
            fill = self._fill_from(req, state)
            fill.notes.append(
                f"left working at ${current_limit:,.2f} (order {order.order_id})")
            self._log(A.ORDER_PARTIAL, broker.name, fill=fill.to_dict(),
                      left_working=True, order=order.to_dict())
            err = LegLeftWorking(
                f"{broker.name}: {req.side.value} "
                f"{state.remaining} {req.symbol} still working at "
                f"${current_limit:,.2f}")
            err.fill = fill  # type: ignore[attr-defined]
            err.order = order  # type: ignore[attr-defined]
            raise err

        # Anything still working must be cancelled before we return, or we
        # would leave an order live that the next command knows nothing about.
        final_order = self._ensure_closed(broker, order, state)
        state.record(final_order)

        fill = self._fill_from(req, state)
        self._log(
            A.LEG_COMPLETE if fill.complete else A.ORDER_PARTIAL,
            broker.name,
            fill=fill.to_dict(),
            aborted=str(abort_error) if abort_error else None,
        )

        if abort_error is not None:
            abort_error.fill = fill  # type: ignore[attr-defined]
            raise abort_error

        if cancelled_outside and not fill.complete:
            err = LegCancelledOutside(
                f"{broker.name}: {req.side.value} {req.symbol} order was "
                "cancelled from the dashboard or at the broker "
                f"({state.filled:g} of {state.requested} filled)")
            err.fill = fill  # type: ignore[attr-defined]
            raise err

        if not fill.complete:
            err = OrderTimeout(
                f"{broker.name}: {req.side.value} {req.symbol} filled "
                f"{state.filled:g} of {state.requested}"
            )
            err.fill = fill  # type: ignore[attr-defined]
            raise err

        self._log(A.ORDER_FILLED, broker.name, fill=fill.to_dict())
        return fill

    @staticmethod
    def _fill_from(req: LegRequest, state: _LegState) -> Fill:
        return Fill(
            symbol=req.symbol,
            side=req.side,
            requested_quantity=state.requested,
            filled_quantity=state.filled,
            average_price=round(state.average_price, 6),
            order_ids=list(state.order_ids),
            complete=state.remaining == 0 and state.filled > 0,
            reprice_count=state.reprices,
            notes=state.notes,
        )

    # --- resting orders ---------------------------------------------------

    #: How long a resting order is watched for an immediate reject or fill.
    REST_ACK_SECONDS = 3.0

    def place_resting_leg(self, broker: Broker, req: LegRequest) -> Fill:
        """Place a chosen-limit order and leave it working until it fills.

        Never cancelled, and placed at exactly your price. Only if you ticked
        CHASE for the symbol is an unfilled one moved toward the market (see
        :meth:`_chase_step`), never past the furthest price allowed from
        yours; it stays working there. A broker
        rejection is still reported as one; whatever has filled by the time
        this returns is in the fill, and the rest keeps working.
        """
        if req.fixed_limit is None:
            raise OrderValidationError("a resting order needs a chosen limit")
        price = req.fixed_limit
        quote = self.fresh_quote(broker, req.symbol, allow_wide=True)
        check_price_deviation(req.symbol, price, quote, self.settings)
        record = validate_order(
            symbol=req.symbol, side=req.side, quantity=req.quantity,
            limit_price=price,
            account_id=broker.account.account_id if broker.account else None,
            settings=self.settings, balances=req.balances,
            position_quantity=req.position_quantity,
        )
        self._log(A.ORDER_VALIDATED, broker.name, validation=record, resting=True)
        order = broker.submit_limit_order(
            req.symbol, req.side, int(req.quantity), price)
        self._log(A.ORDER_SUBMITTED, broker.name, order=order.to_dict(),
                  resting=True, simulated=order.simulated)

        state = _LegState(requested=int(req.quantity))
        state.record(order)
        current = price
        ack_deadline = self._clock() + self.REST_ACK_SECONDS
        chasing = req.chase and self._can_chase(req.symbol)
        next_chase = self._clock() + self.settings.chase_interval_seconds
        chase_deadline = self._clock() + self.settings.order_fill_timeout_seconds
        while True:
            order = broker.get_order_status(order.order_id)
            state.record(order)
            if order.state is OrderState.REJECTED:
                self._log(A.ORDER_REJECTED_EVT, broker.name, order=order.to_dict(),
                          message=order.status_message)
                err = OrderRejected(
                    f"{broker.name}: {req.side.value} {req.symbol} rejected"
                    + (f": {order.status_message}" if order.status_message else ""))
                if state.filled > 0:
                    err.fill = self._fill_from(req, state)  # type: ignore[attr-defined]
                raise err
            if order.state is OrderState.FILLED and state.remaining == 0:
                break
            if order.state in (OrderState.CANCELLED, OrderState.EXPIRED):
                replacement = _take_replacement(broker.name, order.order_id, self._sleep)
                if replacement is None:
                    break           # cancelled from the dashboard or at the broker
                order, current, chasing = replacement, replacement.limit_price, False
                state.record(order)
                continue
            if order.state.is_terminal:
                break
            now = self._clock()
            if chasing and now >= chase_deadline:
                chasing = False
            if chasing and now >= next_chase:
                next_chase = now + self.settings.chase_interval_seconds
                step = self._chase_step(broker, req, state, order, current)
                if step is None:
                    chasing = False
                elif step[0] is not order:
                    order, current = step
                    continue
            if not chasing and now >= ack_deadline:
                break
            self._sleep(self.settings.order_poll_interval_seconds)

        fill = self._fill_from(req, state)
        if order.state.is_open and not fill.complete:
            moved = (f", moved from ${price:,.2f}" if abs(current - price) > 1e-9
                     else "")
            fill.notes.append(f"working at ${current:,.2f} until it fills{moved}")
            fill.working_limit = current
        return fill

    # --- chasing a chosen price ---------------------------------------------

    def _can_chase(self, symbol: str) -> bool:
        return self.settings.chase_max_ticks_for(symbol) > 0

    def _chase_step(
        self, broker: Broker, req: LegRequest, state: _LegState,
        order: Order, current: float,
    ) -> tuple[Order, float] | None:
        """Move an unfilled chosen-limit order one step toward a fill.

        A sell drops a tick, or straight to the bid if the market has fallen
        further; a buy rises the same way. Never past
        ``CHASE_MAX_TICKS_<SYMBOL>`` ticks from the price you chose. Returns
        ``(order, limit)`` after a move, or ``None`` when it can go no further.
        """
        if state.remaining <= 0 or req.fixed_limit is None or not req.chase:
            return None
        tick = self.settings.tick_size
        reach = self.settings.chase_max_ticks_for(req.symbol) * tick
        try:
            quote = self.fresh_quote(broker, req.symbol, allow_wide=True)
        except QuoteError as exc:
            state.chase_misses += 1
            if state.chase_misses >= 3:
                state.notes.append(f"stopped moving the price: {exc}")
                return None
            return order, current      # try again next interval
        if req.side is Side.SELL:
            bound = round_to_tick(req.fixed_limit - reach, tick)
            target = max(bound, min(current - tick, quote.bid))
            target = round_to_tick(target, tick, "up")
            if target > current - tick / 2:
                return None
        else:
            bound = round_to_tick(req.fixed_limit + reach, tick)
            target = min(bound, max(current + tick, quote.ask))
            target = round_to_tick(target, tick, "down")
            if target < current + tick / 2:
                return None
            if self._affordable_quantity(req, state, target) < state.remaining:
                state.notes.append(
                    f"stopped at ${current:,.2f}: a higher price no longer fits "
                    "the cash budget")
                return None
        try:
            new_order = broker.replace_order(order.order_id, target)
        except TradingError as exc:
            # Usually it filled in the meantime; the next status read says.
            state.notes.append(f"could not move the price to ${target:,.2f}: {exc}")
            return None
        if str(new_order.order_id) != str(order.order_id):
            try:   # catch any shares the old order filled before the replace
                state.record(broker.get_order_status(order.order_id))
            except Exception:
                pass
        state.reprices += 1
        state.record(new_order)
        self._log(
            A.ORDER_REPLACED, broker.name, previous_order_id=order.order_id,
            order=new_order.to_dict(), chase=True, from_limit=current,
            new_limit=target, chosen_limit=req.fixed_limit, attempt=state.reprices,
        )
        return new_order, target

    # --- repricing --------------------------------------------------------

    def _maybe_reprice(
        self,
        broker: Broker,
        req: LegRequest,
        state: _LegState,
        order: Order,
        anchor: float,
        current_limit: float,
    ) -> tuple[Order, float]:
        quote = self.fresh_quote(broker, req.symbol)
        decision = compute_limit_price(
            quote,
            req.side,
            self.settings,
            anchor_price=anchor,
            attempt=state.reprices + 1,
        )
        if not should_reprice(current_limit, decision, self.settings.tick_size):
            return order, current_limit

        remaining = state.remaining
        if remaining <= 0:
            return order, current_limit

        affordable = self._affordable_quantity(req, state, decision.limit_price)

        state.reprices += 1
        if affordable >= remaining:
            new_order = broker.replace_order(order.order_id, decision.limit_price)
            self._log(
                A.ORDER_REPLACED,
                broker.name,
                previous_order_id=order.order_id,
                order=new_order.to_dict(),
                price_decision=decision.to_dict(),
                attempt=state.reprices,
            )
            state.record(new_order)
            return new_order, decision.limit_price

        # A higher limit no longer fits the budget for the full remainder, so
        # we cancel and resubmit smaller rather than risk a funds rejection.
        if affordable <= 0:
            state.notes.append(
                "budget exhausted at the new limit price; keeping the working "
                "order unchanged"
            )
            state.reprices -= 1
            return order, current_limit

        # The remainder no longer fits the budget at the higher price, so the
        # leg's target shrinks. This is a smaller-than-planned entry, not a
        # failure: reducing the request keeps the outcome reported as
        # complete-but-noted rather than as a spurious error.
        state.notes.append(
            f"reduced remaining quantity {remaining} -> {affordable} to stay "
            "inside the cash budget at the higher limit"
        )
        state.requested = int(round(state.filled)) + affordable
        broker.cancel_order(order.order_id)
        closed = broker.wait_until_cancelled(
            order.order_id, self.settings.cancel_confirm_timeout_seconds
        )
        state.record(closed)
        if not closed.state.is_terminal:
            raise OrderTimeout(
                f"{broker.name}: could not confirm cancel of {order.order_id} "
                "while repricing"
            )

        remaining = min(affordable, state.remaining)
        if remaining <= 0:
            return closed, current_limit

        new_order = broker.submit_limit_order(
            req.symbol, req.side, int(remaining), decision.limit_price
        )
        state.record(new_order)
        self._log(
            A.ORDER_REPLACED,
            broker.name,
            previous_order_id=order.order_id,
            order=new_order.to_dict(),
            price_decision=decision.to_dict(),
            attempt=state.reprices,
            resized=True,
        )
        return new_order, decision.limit_price

    def _resubmit_remainder(
        self,
        broker: Broker,
        req: LegRequest,
        state: _LegState,
        anchor: float,
        current_limit: float,
    ) -> tuple[Order, float]:
        quote = self.fresh_quote(broker, req.symbol)
        decision = compute_limit_price(
            quote, req.side, self.settings, anchor_price=anchor,
            attempt=state.reprices,
        )
        affordable = self._affordable_quantity(req, state, decision.limit_price)
        remaining = min(state.remaining, affordable)
        if remaining <= 0:
            raise OrderRejected(
                f"{broker.name}: cannot resubmit the remainder of "
                f"{req.symbol}; no budget left at {decision.limit_price:.2f}"
            )
        if remaining < state.remaining:
            state.notes.append(
                f"resubmitting {remaining} of {state.remaining} remaining "
                "shares to stay inside the cash budget"
            )
            state.requested = int(round(state.filled)) + remaining
        order = broker.submit_limit_order(
            req.symbol, req.side, int(remaining), decision.limit_price
        )
        state.record(order)
        self._log(
            A.ORDER_SUBMITTED,
            broker.name,
            order=order.to_dict(),
            price_decision=decision.to_dict(),
            resubmitted_remainder=True,
        )
        return order, decision.limit_price

    def _affordable_quantity(
        self, req: LegRequest, state: _LegState, limit_price: float
    ) -> int:
        """How many more shares the budget allows at ``limit_price``."""
        if req.side is Side.SELL or req.budget is None:
            return state.remaining
        spent = state.notional
        left = req.budget - spent
        if left <= 0 or limit_price <= 0:
            return 0
        # Lot-align what the budget affords, then take the smaller of that and
        # what is actually left. Aligning after the min() would instead round
        # away the tail of a partially-filled leg, which is the broker's share
        # count to finish, not ours to reshape.
        affordable = lot_floor(left // limit_price, self.settings, req.quantity)
        return min(state.remaining, affordable)

    def _ensure_closed(
        self, broker: Broker, order: Order, state: _LegState
    ) -> Order:
        """Guarantee no order from this leg is left working."""
        try:
            latest = broker.get_order_status(order.order_id)
        except Exception as exc:
            self._log(
                A.ERROR, broker.name,
                message="could not read final order status",
                order_id=order.order_id, error=str(exc),
            )
            return order

        if not latest.state.is_open:
            return latest

        try:
            broker.cancel_order(latest.order_id)
            latest = broker.wait_until_cancelled(
                latest.order_id, self.settings.cancel_confirm_timeout_seconds
            )
            self._log(
                A.ORDER_CANCELLED,
                broker.name,
                order_id=latest.order_id,
                reason="leg finished with the order still working",
                order=latest.to_dict(),
            )
        except Exception as exc:
            state.notes.append(
                f"WARNING: order {latest.order_id} may still be live: {exc}"
            )
            self._log(
                A.ERROR, broker.name,
                message="failed to cancel a still-working order",
                order_id=latest.order_id, error=str(exc),
            )
        return latest


def leg_from_exception(exc: BaseException) -> Fill | None:
    """Recover the partial :class:`Fill` an execution error carried, if any."""
    return getattr(exc, "fill", None)


def check_price_deviation(
    symbol: str, price: float, quote: Quote, settings: Settings
) -> None:
    """Refuse a chosen price absurdly far from the market (fat-finger guard)."""
    reference = quote.last or quote.mid
    if reference <= 0 or price <= 0:
        if price <= 0:
            raise OrderValidationError(f"{symbol} limit must be positive")
        return
    deviation = abs(price - reference) / reference * 100.0
    if deviation > settings.ladder_max_deviation_pct:
        raise OrderValidationError(
            f"{symbol} limit ${price:,.2f} is {deviation:.1f}% away from the "
            f"last price ${reference:,.2f}, beyond "
            f"LADDER_MAX_DEVIATION_PCT={settings.ladder_max_deviation_pct:g}%. "
            "Refusing as a fat-finger guard."
        )
