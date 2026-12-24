"""FUND LONG / FUND SHORT / FUND FLAT for mutual-fund-only accounts.

PCRA retirement accounts cannot hold ETFs, so they trade a mutual-fund pair
instead (by default OTPIX long, SOPIX short). Schwab's Trader API cannot
place mutual fund orders (it accepts only EQUITY and OPTION instruments,
and a fund sent as EQUITY fails with a server error), so these buttons
place nothing. They read each fund account and work out the orders to
enter by hand on schwab.com:

* a buy is for a dollar amount: the cash available now, less the buffer;
* a sell redeems every share held;
* sale proceeds arrive only after the fund prices, so a side switch buys
  with the cash already there; the proceeds are bought the next day.
"""

from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .brokers.base import Broker
from .config import Settings
from .models import Exposure, Position

log = logging.getLogger(__name__)

SIDES = ("long", "short", "flat")
EASTERN = ZoneInfo("America/New_York")


def is_cash_sweep(symbol: str) -> bool:
    """Money market funds (SWGXX and the like) are cash: five letters, XX."""
    return len(symbol) == 5 and symbol.upper().endswith("XX")


def unrecognized_funds(positions: list[Position], settings: Settings) -> list[str]:
    """Holdings that are neither cash nor a fund known to be long or short."""
    known = {*settings.fund_longs, settings.fund_short_symbol}
    return sorted({p.symbol.upper() for p in positions
                   if p.quantity and p.symbol.upper() not in known
                   and not is_cash_sweep(p.symbol)})


def fund_exposure(positions: list[Position], settings: Settings) -> Exposure:
    """A fund account's stance; UNKNOWN when it holds an unrecognized fund,
    since a ticker alone does not say which way the fund goes."""
    if unrecognized_funds(positions, settings):
        return Exposure.UNKNOWN
    held = {p.symbol.upper() for p in positions if p.quantity > 0}
    is_long = bool(held & set(settings.fund_longs))
    is_short = settings.fund_short_symbol in held
    if is_long and is_short:
        return Exposure.MIXED
    if is_long:
        return Exposure.LONG
    return Exposure.SHORT if is_short else Exposure.FLAT


class FundPlanner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def plan(self, side: str, brokers: dict[str, Broker],
             now: datetime | None = None) -> dict[str, Any]:
        side = side.lower().strip()
        if side not in SIDES:
            raise ValueError(f"side must be one of {SIDES}, not {side!r}")
        long_sym, short_sym = self.settings.fund_symbols
        target = {"long": long_sym, "short": short_sym}.get(side)
        exits = [*(self.settings.fund_longs if side != "long" else ()),
                 *((short_sym,) if side != "short" else ())]

        navs = self._navs(brokers)
        with ThreadPoolExecutor(max_workers=max(1, len(brokers))) as pool:
            accounts = list(pool.map(
                lambda item: self._account(item[0], item[1], target, exits, navs),
                sorted(brokers.items())))

        now = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
        hh, mm = (int(x) for x in self.settings.fund_order_cutoff.split(":"))
        return {
            "side": side,
            "target": target,
            "exits": exits,
            "navs": navs,
            "cutoff": self.settings.fund_order_cutoff,
            "now_eastern": now.strftime("%a %b %-d, %-I:%M %p ET"),
            "after_cutoff": (now.hour, now.minute) >= (hh, mm) or now.weekday() >= 5,
            "accounts": accounts,
        }

    def _navs(self, brokers: dict[str, Broker]) -> dict[str, float | None]:
        navs: dict[str, float | None] = {s: None for s in self.settings.fund_symbols}
        for broker in brokers.values():
            for sym in navs:
                if navs[sym] is None:
                    try:
                        navs[sym] = broker.get_fund_nav(sym)
                    except Exception as exc:  # an estimate only
                        log.info("%s: no NAV for %s: %s", broker.name, sym, exc)
            if all(navs.values()):
                break
        return navs

    def _account(self, name: str, broker: Broker, target: str | None,
                 exits: list[str], navs: dict[str, float | None]) -> dict[str, Any]:
        entry: dict[str, Any] = {"broker": name, "steps": [], "notes": []}
        short_sym = self.settings.fund_short_symbol
        try:
            if not broker.connected:
                broker.connect()
            positions = broker.get_positions()
            cash = broker.get_available_cash().cash_available
            pending = broker.get_open_orders_for(
                {*self.settings.fund_longs, short_sym}
                | {p.symbol.upper() for p in positions})
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            return entry

        held = {p.symbol.upper(): p for p in positions if p.quantity > 0}
        entry["cash"] = cash
        entry["holdings"] = [
            {"symbol": p.symbol, "shares": p.quantity, "value": p.market_value}
            for p in held.values()]
        entry["pending"] = [
            {"symbol": o.symbol, "side": o.side.value, "quantity": o.quantity,
             "quantity_type": o.quantity_type} for o in pending]
        if pending:
            entry["notes"].append(
                "Fund orders are already pending here; check them before "
                "entering more.")

        unknown = unrecognized_funds(positions, self.settings)
        if unknown:
            entry["notes"].append(
                f"Holds {', '.join(unknown)}, which is not set up as a long or "
                "short fund, so no order is shown for it. Check it yourself.")

        proceeds = 0.0
        for sym in exits:
            pos = held.get(sym)
            if pos is None:
                continue
            value = pos.market_value or pos.quantity * (navs.get(sym) or 0)
            proceeds += value
            entry["steps"].append({
                "action": "SELL", "symbol": sym, "shares": pos.quantity,
                "dollars": round(value, 2), "how": "All shares"})

        if target is None:
            if not entry["steps"] and not unknown:
                entry["notes"].append("Already flat in funds; nothing to sell.")
            return entry

        dollars = math.floor(max(0.0, cash - self.settings.cash_buffer_dollars))
        nav = navs.get(target)
        if dollars >= self.settings.fund_min_order_dollars:
            entry["steps"].append({
                "action": "BUY", "symbol": target, "dollars": dollars,
                "shares": round(dollars / nav, 3) if nav else None,
                "how": "Dollar amount"})
        elif target in held and not proceeds:
            entry["notes"].append(
                f"Already holding {held[target].quantity:g} {target}; "
                f"${cash:,.2f} cash is too little to add more.")
        elif not proceeds:
            entry["notes"].append(
                f"${cash:,.2f} cash less the ${self.settings.cash_buffer_dollars:,.0f} "
                f"buffer is below the ${self.settings.fund_min_order_dollars:,.0f} "
                "minimum; nothing to buy.")
        if proceeds:
            entry["notes"].append(
                f"The sale proceeds (about ${proceeds:,.0f}) arrive after "
                f"tonight's NAV; press this button again then to see the "
                f"{target} buy for them.")
        others = [p for s, p in held.items()
                  if s != target and s not in exits and s not in unknown]
        if others:
            entry["notes"].append(
                "Also held: " + ", ".join(
                    f"{p.symbol} ${p.market_value:,.2f}" for p in others)
                + "."
                + (" Schwab may need the cash sweep sold first."
                   if any(is_cash_sweep(p.symbol) for p in others) else ""))
        return entry
