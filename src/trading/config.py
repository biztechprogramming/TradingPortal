"""Configuration, loaded exclusively from the environment.

No secret is ever hard-coded, and no secret is ever returned by
:meth:`Settings.to_public_dict`, which is what the dashboard and audit log
consume.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .models import TradingMode

#: Default ladder rung spacing per symbol, in dollars. QQQ moves far more per
#: unit of time than PSQ, so the two ladders are deliberately not the same
#: width. Override either with ``LADDER_STEP_<SYMBOL>``.
DEFAULT_LADDER_STEPS: dict[str, float] = {"QQQ": 0.10, "PSQ": 0.005}

#: Fallback spacing for a symbol with no entry above and no explicit override.
FALLBACK_LADDER_STEP = 0.01

#: Hard-guard distance per symbol, in ticks. This is the number that decides
#: the worst price a leg may reach, so it is expressed in ticks rather than
#: basis points: 50 bps is $0.14 on PSQ and $3.00 on QQQ, which makes a single
#: bps setting meaningless across a pair whose prices differ by 20x.
#: Override with ``MAX_SLIPPAGE_TICKS_<SYMBOL>``.
DEFAULT_MAX_SLIPPAGE_TICKS: dict[str, float] = {"QQQ": 25.0, "PSQ": 10.0}
FALLBACK_MAX_SLIPPAGE_TICKS = 25.0

#: Widest spread, in ticks, we will price an order against. Each symbol has
#: its own: QQQ is penny-wide most of the session but runs 5-10 cents in the
#: minutes after the open, so a dime; PSQ is a penny wide essentially always,
#: so three cents is already a dislocation. Override with
#: ``MAX_SPREAD_TICKS_<SYMBOL>``, or per command with the dashboard sliders.
DEFAULT_MAX_SPREAD_TICKS: dict[str, float] = {"QQQ": 10.0, "PSQ": 3.0}
FALLBACK_MAX_SPREAD_TICKS = 10.0

#: How far, in ticks, a command may move a price you chose to get it filled.
#: An unfilled order steps one tick (or straight to the touch, if the market
#: has moved further) every ``CHASE_INTERVAL_SECONDS`` until it fills or
#: reaches this distance from your price, then stays working there. Each
#: symbol has its own; 0 places your price exactly and never moves it.
#: Override with ``CHASE_MAX_TICKS_<SYMBOL>``.
DEFAULT_CHASE_MAX_TICKS: dict[str, float] = {"QQQ": 10.0, "PSQ": 5.0}
FALLBACK_CHASE_MAX_TICKS = 5.0

#: Substrings that mark an environment variable as secret. Used by the
#: redactor so a future variable named ``*_TOKEN`` is protected by default.
SECRET_MARKERS = (
    "SECRET", "TOKEN", "PASSWORD", "PASSWD", "KEY", "CREDENTIAL", "AUTH",
)


def _env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name)
    if val is None:
        return default
    val = val.strip()
    return val if val else default


def _bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _ibkr_backend() -> str:
    value = (_env("IBKR_BACKEND", "cp") or "cp").strip().lower()
    if value not in ("cp", "tws"):
        raise ConfigError(f"IBKR_BACKEND must be 'cp' or 'tws', not {value!r}")
    return value


def _int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return int(float(raw))
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _resolve_bps(pct_name: str, bps_name: str, default_bps: float) -> float:
    """Slippage may be expressed as a percentage or in basis points.

    Percentage wins when both are set, because it is the more human-readable
    of the two and therefore the more likely to be the deliberate choice.
    """
    pct = _env(pct_name)
    bps = _env(bps_name)
    if pct is not None and bps is not None:
        return float(pct) * 100.0
    if pct is not None:
        return float(pct) * 100.0
    if bps is not None:
        return float(bps)
    return default_bps


@dataclass
class Settings:
    # --- mode -------------------------------------------------------------
    mode: TradingMode = TradingMode.DRY_RUN
    live_trading_enabled: bool = False
    require_confirmation: bool = True
    confirmation_ttl_seconds: float = 60.0
    confirmation_phrase: str = "EXECUTE"

    # --- symbols ----------------------------------------------------------
    long_symbol: str = "QQQ"
    short_symbol: str = "PSQ"
    #: Charted but NEVER traded. QQQ and PSQ both track the Nasdaq-100, so the
    #: underlying is the thing that actually explains their moves. These are
    #: deliberately kept out of :attr:`symbols`, which is the tradable
    #: allowlist -- an order for one of these is rejected like any other
    #: unknown ticker.
    reference_symbols: tuple[str, ...] = ("NDX", "NQ")
    #: Mutual funds for accounts that can hold nothing else (PCRA retirement
    #: accounts). They trade once a day at the closing NAV, so they have their
    #: own buttons and never take QQQ/PSQ orders.
    fund_long_symbol: str = "OTPIX"
    fund_short_symbol: str = "SOPIX"
    #: Other funds that count as long when an account holds one. FUND LONG
    #: never buys these; FUND SHORT and FUND FLAT sell them.
    fund_long_also: tuple[str, ...] = ("IVNQX",)
    #: Fund orders are refused after this Eastern time (HH:MM): later ones
    #: would sit queued overnight for the next day's NAV.
    fund_order_cutoff: str = "16:00"
    #: The smallest fund purchase worth placing, in dollars.
    fund_min_order_dollars: float = 100.0

    # --- brokers ----------------------------------------------------------
    brokers_enabled: tuple[str, ...] = ("schwab", "ibkr")

    schwab_app_key: str | None = None
    schwab_app_secret: str | None = None
    schwab_callback_url: str = "https://127.0.0.1:8182/"
    schwab_token_path: Path = Path("var/state/schwab_token.json")
    schwab_account_number: str | None = None
    schwab_base_url: str = "https://api.schwabapi.com"
    #: One Schwab *login* per label. A single developer app can be authorized
    #: by several Schwab user IDs; each authorization has its own refresh
    #: token and must have its own token file — sharing one makes each refresh
    #: invalidate the other.
    schwab_logins: tuple[str, ...] = ("default",)
    schwab_token_paths: dict[str, Path] = field(default_factory=dict)

    ibkr_base_url: str = "https://localhost:5000/v1/api"
    ibkr_account_id: str | None = None
    ibkr_account_ids: tuple[str, ...] = ()
    ibkr_verify_ssl: bool = False
    ibkr_conid_overrides: dict[str, int] = field(default_factory=dict)
    ibkr_allow_delayed_quotes: bool = False
    ibkr_auto_confirm_all_questions: bool = False
    #: "tws" = IB Gateway + TWS API (ibkr_tws.py); "cp" = Client Portal
    #: gateway + ibeam (ibkr.py), kept as the fallback.
    ibkr_backend: str = "cp"
    ibkr_tws_host: str = "127.0.0.1"
    ibkr_tws_port: int = 4001
    #: Fixed so IBKR hands open orders back after a reconnect. IB Gateway is
    #: configured with this as its master client id.
    ibkr_tws_client_id: int = 11
    ibkr_tws_connect_timeout: float = 15.0
    #: Show IBKR but never trade it, e.g. while proving a new gateway.
    ibkr_read_only: bool = False

    # --- account permissions ---------------------------------------------
    #: Accounts the trade commands may touch, by full number or last 4 digits.
    #: Empty means "every authorized account". Anything discovered but not
    #: listed is still shown on the dashboard, wrapped so it cannot trade.
    trading_accounts: tuple[str, ...] = ()
    #: Show authorized-but-not-tradable accounts read-only.
    show_readonly_accounts: bool = True

    # --- sizing -----------------------------------------------------------
    cash_buffer_dollars: float = 25.0
    allow_margin: bool = False
    max_order_notional_dollars: float = 0.0   # 0 = no cap
    max_shares_per_order: int = 0             # 0 = no cap
    min_order_shares: int = 1
    #: Orders are sized in whole lots of this many shares. 1 disables lotting.
    share_lot_size: int = 10
    #: Target band for how much of available cash a buy deploys, in percent.
    #: The max is a real ceiling; the min is a reporting threshold, because lot
    #: rounding on a high-priced symbol cannot always reach it.
    target_cash_min_pct: float = 95.0
    target_cash_max_pct: float = 98.0
    estimated_fee_fixed: float = 0.0
    estimated_fee_per_share: float = 0.0

    # --- limit pricing ----------------------------------------------------
    #: How far through the touch a marketable limit is posted, in ticks. One
    #: tick covers the quote-to-arrival latency on a penny-wide book, which is
    #: the whole reason to cross at all.
    buy_offset_ticks: float = 1.0
    sell_offset_ticks: float = 1.0
    #: The offset is also allowed to scale with the spread, so a thin book gets
    #: more cushion without loosening anything on a normal one. The applied
    #: offset is ``max(offset_ticks * tick, spread_multiple * spread)``.
    spread_multiple: float = 1.0
    #: Added to the offset on each cancel/replace, in ticks.
    reprice_step_ticks: float = 1.0
    #: Hard guard, in ticks, from the anchor price. 0 disables the tick guard
    #: and leaves ``max_slippage_bps`` as the only boundary.
    max_slippage_ticks: float = FALLBACK_MAX_SLIPPAGE_TICKS
    #: Widest tradable spread in ticks. 0 disables, leaving ``max_spread_bps``.
    max_spread_ticks: float = FALLBACK_MAX_SPREAD_TICKS
    #: Per-symbol overrides for the two guards above.
    max_slippage_ticks_by_symbol: dict[str, float] = field(default_factory=dict)
    max_spread_ticks_by_symbol: dict[str, float] = field(default_factory=dict)
    limit_offset_ticks: dict[str, float] = field(default_factory=dict)
    #: Outer cap, kept as a percentage-of-price backstop. Whichever of this and
    #: the tick guard is *tighter* wins, so a mistyped tick count on a symbol
    #: at any price still cannot authorize an unbounded chase.
    buy_slippage_bps: float = 10.0
    sell_slippage_bps: float = 10.0
    max_slippage_bps: float = 50.0
    reprice_step_bps: float = 5.0
    max_spread_bps: float = 75.0
    max_quote_age_seconds: float = 2.0
    tick_size: float = 0.01

    # --- ladder -----------------------------------------------------------
    #: Rungs are placed at HIGH/LOW of day plus or minus N steps. Each rung is
    #: a plain resting BUY limit order at exactly that price.
    ladder_enabled: bool = True
    ladder_levels: int = 2
    ladder_steps: dict[str, float] = field(default_factory=dict)
    ladder_ticks: dict[str, float] = field(default_factory=dict)
    #: Fat-finger guard: a rung price further than this from the last trade is
    #: refused, so a stale page or a mistyped API call cannot place an order at
    #: an absurd price.
    ladder_max_deviation_pct: float = 10.0

    # --- candles ----------------------------------------------------------
    #: Hourly extended-hours history, cached in SQLite. Only the most recent
    #: ``candle_refresh_hours`` is re-fetched on a refresh; older bars are
    #: final and are served from the cache.
    candle_days: int = 90
    candle_bar_size: str = "1h"
    candle_outside_rth: bool = True
    candle_refresh_hours: float = 2.0
    #: A weekend is a legitimate ~65h hole in an extended-hours hourly series,
    #: so anything at or below that must not be mistaken for missing data.
    candle_max_gap_hours: float = 80.0
    #: A second, finer series used only to time the session's extremes. The
    #: chart stays on ``candle_bar_size``; an hourly bar can only say which
    #: hour a high happened in, which is not a time.
    session_bar_size: str = "1min"
    #: Days of the fine series to keep. Two covers the previous session, so
    #: the figures on screen before the open are still last session's.
    session_days: int = 2
    #: Minimum gap between fine-series refreshes. The dashboard polls the
    #: ladder far more often than a minute bar can change.
    session_refresh_seconds: float = 45.0
    #: How long the dashboard may reuse a quote it already fetched. Display
    #: only -- order pricing always re-reads from the broker.
    quote_display_ttl_seconds: float = 5.0
    #: How long /api/status waits for an account before showing its last
    #: known state, marked stale.
    status_deadline_seconds: float = 4.0
    #: Background trading-availability check per account (see health.py).
    health_check_interval_seconds: float = 45.0
    health_check_timeout_seconds: float = 5.0
    #: Skip accounts whose check is red when placing buy-side orders.
    #: GO FLAT and Cancel are always attempted everywhere.
    health_skip_unhealthy: bool = True
    #: GO LONG / GO SHORT in extended hours run only at a limit you choose.
    extended_hours_require_limit: bool = True

    # --- order monitoring -------------------------------------------------
    order_fill_timeout_seconds: float = 90.0
    order_poll_interval_seconds: float = 1.0
    reprice_interval_seconds: float = 5.0
    max_reprice_attempts: int = 5
    #: Moving an unfilled chosen-limit order toward the market (see
    #: ``DEFAULT_CHASE_MAX_TICKS``).
    chase_interval_seconds: float = 2.0
    chase_max_ticks: float = FALLBACK_CHASE_MAX_TICKS
    chase_max_ticks_by_symbol: dict[str, float] = field(default_factory=dict)
    cancel_confirm_timeout_seconds: float = 15.0
    settlement_wait_seconds: float = 5.0

    # --- safety -----------------------------------------------------------
    duplicate_command_window_seconds: float = 30.0
    require_mismatch_ack: bool = True
    max_daily_commands: int = 50
    market_hours_guard: bool = True
    allow_outside_rth: bool = False
    http_timeout_seconds: float = 15.0

    # --- interfaces -------------------------------------------------------
    api_host: str = "127.0.0.1"
    api_port: int = 8787
    api_token: str = ""
    log_dir: Path = Path("var/log")
    state_dir: Path = Path("var/state")
    log_level: str = "INFO"

    # ------------------------------------------------------------------ #

    @property
    def is_live(self) -> bool:
        return self.mode is TradingMode.LIVE

    @property
    def mutations_allowed(self) -> bool:
        """Whether *any* order may be sent to a real broker endpoint."""
        return self.mode in (TradingMode.PAPER, TradingMode.LIVE)

    @property
    def symbols(self) -> tuple[str, str]:
        """The tradable pair. Never includes reference symbols."""
        return (self.long_symbol, self.short_symbol)

    @property
    def fund_symbols(self) -> tuple[str, str]:
        """The mutual-fund pair traded in fund-only accounts."""
        return (self.fund_long_symbol, self.fund_short_symbol)

    @property
    def fund_longs(self) -> tuple[str, ...]:
        """Every fund that counts as long, the one FUND LONG buys first."""
        return tuple(dict.fromkeys((self.fund_long_symbol, *self.fund_long_also)))

    @property
    def chart_symbols(self) -> tuple[str, ...]:
        """Everything the dashboard charts: the tradable pair plus references."""
        return self.symbols + tuple(
            s for s in self.reference_symbols if s not in self.symbols
        )

    def slippage_bps(self, side: str) -> float:
        return self.buy_slippage_bps if side == "BUY" else self.sell_slippage_bps

    def offset_ticks_for(self, symbol: str, side: str) -> float:
        """Base cushion beyond the touch, in ticks, for one symbol and side."""
        sym = (symbol or "").upper()
        if sym in self.limit_offset_ticks:
            return self.limit_offset_ticks[sym]
        return self.buy_offset_ticks if side == "BUY" else self.sell_offset_ticks

    def max_slippage_ticks_for(self, symbol: str) -> float:
        sym = (symbol or "").upper()
        if sym in self.max_slippage_ticks_by_symbol:
            return self.max_slippage_ticks_by_symbol[sym]
        return self.max_slippage_ticks

    def chase_max_ticks_for(self, symbol: str) -> float:
        sym = (symbol or "").upper()
        if sym in self.chase_max_ticks_by_symbol:
            return self.chase_max_ticks_by_symbol[sym]
        return self.chase_max_ticks

    def max_spread_ticks_for(self, symbol: str) -> float:
        sym = (symbol or "").upper()
        if sym in self.max_spread_ticks_by_symbol:
            return self.max_spread_ticks_by_symbol[sym]
        return self.max_spread_ticks

    def guard_distance_for(self, symbol: str, anchor_price: float) -> float:
        """Dollars from the anchor the limit may never cross.

        The tighter of the tick guard and the bps guard wins. Two units for one
        boundary is deliberate: ticks are the unit that actually means
        something on a given book, and bps is a price-proportional backstop so
        a fat-fingered tick count cannot authorize an unbounded chase.
        """
        bps_distance = abs(anchor_price) * self.max_slippage_bps / 10_000.0
        ticks = self.max_slippage_ticks_for(symbol)
        if ticks <= 0:
            return bps_distance
        return min(bps_distance, ticks * self.tick_size)

    def max_spread_dollars_for(self, symbol: str, mid_price: float) -> float:
        """Widest spread we will price against, in dollars. Tighter rule wins."""
        bps_distance = abs(mid_price) * self.max_spread_bps / 10_000.0
        ticks = self.max_spread_ticks_for(symbol)
        if ticks <= 0:
            return bps_distance
        return min(bps_distance, ticks * self.tick_size)

    def ladder_step_for(self, symbol: str) -> float:
        """Rung spacing for one symbol, in dollars."""
        sym = (symbol or "").upper()
        if sym in self.ladder_steps:
            return self.ladder_steps[sym]
        return DEFAULT_LADDER_STEPS.get(sym, FALLBACK_LADDER_STEP)

    def ladder_tick_for(self, symbol: str) -> float:
        """Smallest price increment a rung may land on.

        This is about *tradability*, not spacing: it is the grid the venue
        accepts, which the ladder step then walks across. Defaulting it to the
        step would be wrong -- QQQ steps by 0.10, and snapping to a 0.10 grid
        would throw away a session low of 497.75. So the default is the
        ordinary tick, narrowed only when the step is finer than it (PSQ's
        0.005).
        """
        sym = (symbol or "").upper()
        if sym in self.ladder_ticks:
            return self.ladder_ticks[sym]
        return min(self.ladder_step_for(sym), self.tick_size)

    def schwab_token_path_for(self, login: str) -> Path:
        """Token file for one Schwab login. Never shared between logins."""
        if login in self.schwab_token_paths:
            return self.schwab_token_paths[login]
        if login == "default":
            return self.schwab_token_path
        return self.schwab_token_path.parent / f"schwab_token_{login}.json"

    def may_trade_account(self, account_number: str) -> bool:
        """Whether this account is on the trading allowlist.

        Matching accepts the full number or the last four digits, because the
        full number is deliberately not kept in configuration or logs.
        """
        if not self.trading_accounts:
            return True
        number = (account_number or "").strip()
        if not number:
            return False
        for allowed in self.trading_accounts:
            allowed = allowed.strip()
            if not allowed:
                continue
            if number == allowed or number.endswith(allowed[-4:]):
                return True
        return False

    def to_public_dict(self) -> dict[str, Any]:
        """Configuration safe to display and log: no secrets, ever."""
        return {
            "mode": self.mode.value,
            "live_trading_enabled": self.live_trading_enabled,
            "require_confirmation": self.require_confirmation,
            "long_symbol": self.long_symbol,
            "short_symbol": self.short_symbol,
            "reference_symbols": list(self.reference_symbols),
            "chart_symbols": list(self.chart_symbols),
            "fund_long_symbol": self.fund_long_symbol,
            "fund_short_symbol": self.fund_short_symbol,
            "fund_long_also": list(self.fund_long_also),
            "fund_order_cutoff": self.fund_order_cutoff,
            "fund_min_order_dollars": self.fund_min_order_dollars,
            "brokers_enabled": list(self.brokers_enabled),
            "cash_buffer_dollars": self.cash_buffer_dollars,
            "allow_margin": self.allow_margin,
            "max_order_notional_dollars": self.max_order_notional_dollars,
            "max_shares_per_order": self.max_shares_per_order,
            "share_lot_size": self.share_lot_size,
            "target_cash_min_pct": self.target_cash_min_pct,
            "target_cash_max_pct": self.target_cash_max_pct,
            "buy_offset_ticks": self.buy_offset_ticks,
            "sell_offset_ticks": self.sell_offset_ticks,
            "spread_multiple": self.spread_multiple,
            "reprice_step_ticks": self.reprice_step_ticks,
            "max_slippage_ticks": {
                sym: self.max_slippage_ticks_for(sym) for sym in self.symbols
            },
            "max_spread_ticks": {
                sym: self.max_spread_ticks_for(sym) for sym in self.symbols
            },
            "buy_slippage_bps": self.buy_slippage_bps,
            "sell_slippage_bps": self.sell_slippage_bps,
            "max_slippage_bps": self.max_slippage_bps,
            "reprice_step_bps": self.reprice_step_bps,
            "max_spread_bps": self.max_spread_bps,
            "tick_size": self.tick_size,
            "max_quote_age_seconds": self.max_quote_age_seconds,
            "order_fill_timeout_seconds": self.order_fill_timeout_seconds,
            "max_reprice_attempts": self.max_reprice_attempts,
            "chase_interval_seconds": self.chase_interval_seconds,
            "chase_max_ticks": {
                sym: self.chase_max_ticks_for(sym) for sym in self.symbols
            },
            "duplicate_command_window_seconds": self.duplicate_command_window_seconds,
            "market_hours_guard": self.market_hours_guard,
            "allow_outside_rth": self.allow_outside_rth,
            "max_daily_commands": self.max_daily_commands,
            "ladder_enabled": self.ladder_enabled,
            "health_check_interval_seconds": self.health_check_interval_seconds,
            "health_skip_unhealthy": self.health_skip_unhealthy,
            "extended_hours_require_limit": self.extended_hours_require_limit,
            "ladder_levels": self.ladder_levels,
            "ladder_steps": {
                sym: self.ladder_step_for(sym) for sym in self.symbols
            },
            "ladder_ticks": {
                sym: self.ladder_tick_for(sym) for sym in self.symbols
            },
            "ladder_max_deviation_pct": self.ladder_max_deviation_pct,
            "candle_days": self.candle_days,
            "candle_bar_size": self.candle_bar_size,
            "candle_outside_rth": self.candle_outside_rth,
            "candle_refresh_hours": self.candle_refresh_hours,
            "session_bar_size": self.session_bar_size,
            "session_days": self.session_days,
            "session_refresh_seconds": self.session_refresh_seconds,
            "schwab_logins": list(self.schwab_logins),
            "trading_accounts_restricted": bool(self.trading_accounts),
            "trading_accounts_count": len(self.trading_accounts),
            "show_readonly_accounts": self.show_readonly_accounts,
            "schwab_account_configured": bool(self.schwab_account_number),
            "ibkr_account_configured": bool(
                self.ibkr_account_id or self.ibkr_account_ids
            ),
        }


def load_settings(env_file: str | os.PathLike[str] | None = ".env") -> Settings:
    """Build :class:`Settings` from the environment, validating as we go."""
    if env_file:
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file, override=False)
        except ImportError:  # dotenv is optional; real env vars still work
            pass

    mode_raw = (_env("TRADING_MODE", "dry_run") or "dry_run").lower()
    try:
        mode = TradingMode(mode_raw)
    except ValueError as exc:
        valid = ", ".join(m.value for m in TradingMode)
        raise ConfigError(
            f"TRADING_MODE must be one of: {valid} (got {mode_raw!r})"
        ) from exc

    brokers_raw = _env("BROKERS_ENABLED", "schwab,ibkr") or ""
    brokers = tuple(
        b.strip().lower() for b in brokers_raw.split(",") if b.strip()
    )
    unknown = set(brokers) - {"schwab", "ibkr", "simulated"}
    if unknown:
        raise ConfigError(f"Unknown broker(s) in BROKERS_ENABLED: {sorted(unknown)}")

    reference_symbols = tuple(
        v.strip().upper()
        for v in (_env("REFERENCE_SYMBOLS", "NDX,NQ") or "").split(",")
        if v.strip()
    )

    conid_overrides: dict[str, int] = {}
    for sym in {
        (_env("LONG_SYMBOL", "QQQ") or "QQQ").upper(),
        (_env("SHORT_SYMBOL", "PSQ") or "PSQ").upper(),
        *reference_symbols,
    }:
        raw = _env(f"IBKR_CONID_{sym}")
        if raw:
            conid_overrides[sym] = int(raw)

    def _csv(name: str) -> tuple[str, ...]:
        raw = _env(name, "") or ""
        return tuple(v.strip() for v in raw.split(",") if v.strip())

    schwab_logins = _csv("SCHWAB_LOGINS") or ("default",)
    if len(set(schwab_logins)) != len(schwab_logins):
        raise ConfigError("SCHWAB_LOGINS contains duplicate labels")

    token_paths: dict[str, Path] = {}
    for login in schwab_logins:
        override = _env(f"SCHWAB_TOKEN_PATH_{login.upper()}")
        if override:
            token_paths[login] = Path(override)

    ibkr_ids = _csv("IBKR_ACCOUNT_IDS")
    single_ibkr = _env("IBKR_ACCOUNT_ID")
    if single_ibkr and single_ibkr not in ibkr_ids:
        ibkr_ids = ibkr_ids + (single_ibkr,)

    # The token file lives beside the rest of the state unless explicitly
    # placed elsewhere. Deriving it means STATE_DIR alone relocates every
    # stateful file, which is what a container volume needs.
    state_dir = Path(_env("STATE_DIR", "var/state"))
    token_path_env = _env("SCHWAB_TOKEN_PATH")
    schwab_token_path = (
        Path(token_path_env) if token_path_env else state_dir / "schwab_token.json"
    )

    # Ladder spacing is per symbol, keyed on whatever LONG_SYMBOL/SHORT_SYMBOL
    # are actually set to rather than a hard-coded QQQ/PSQ pair.
    long_sym = (_env("LONG_SYMBOL", "QQQ") or "QQQ").upper()
    short_sym = (_env("SHORT_SYMBOL", "PSQ") or "PSQ").upper()
    ladder_steps: dict[str, float] = {}
    ladder_ticks: dict[str, float] = {}
    for sym in (long_sym, short_sym):
        step_raw = _env(f"LADDER_STEP_{sym}")
        if step_raw is not None:
            ladder_steps[sym] = _float(f"LADDER_STEP_{sym}", 0.0)
        tick_raw = _env(f"LADDER_TICK_{sym}")
        if tick_raw is not None:
            ladder_ticks[sym] = _float(f"LADDER_TICK_{sym}", 0.0)

    def _per_symbol(prefix: str) -> dict[str, float]:
        """Collect ``<PREFIX>_<SYMBOL>`` overrides for the tradable pair."""
        out: dict[str, float] = {}
        for sym in (long_sym, short_sym):
            if _env(f"{prefix}_{sym}") is not None:
                out[sym] = _float(f"{prefix}_{sym}", 0.0)
        return out

    def _seeded(prefix: str, defaults: dict[str, float]) -> dict[str, float]:
        """Per-symbol overrides, falling back to the per-symbol defaults table.

        Precedence is ``<PREFIX>_<SYMBOL>`` > ``<PREFIX>`` > the table. Setting
        the plain variable therefore means "this number, for both symbols" and
        is not silently shadowed by a default the user never asked for.
        """
        out = _per_symbol(prefix)
        if _env(prefix) is None:
            for sym in (long_sym, short_sym):
                if sym in defaults:
                    out.setdefault(sym, defaults[sym])
        return out

    trading_accounts = _csv("TRADING_ACCOUNTS")
    # Back-compat: the original single-account variable still pins Schwab.
    legacy_schwab = _env("SCHWAB_ACCOUNT_NUMBER")
    if legacy_schwab and not trading_accounts:
        trading_accounts = (legacy_schwab,)

    s = Settings(
        mode=mode,
        live_trading_enabled=_bool("LIVE_TRADING_ENABLED", False),
        require_confirmation=_bool("REQUIRE_CONFIRMATION", True),
        confirmation_ttl_seconds=_float("CONFIRMATION_TTL_SECONDS", 60.0),
        confirmation_phrase=_env("LIVE_CONFIRMATION_PHRASE", "EXECUTE") or "EXECUTE",
        long_symbol=(_env("LONG_SYMBOL", "QQQ") or "QQQ").upper(),
        reference_symbols=reference_symbols,
        short_symbol=(_env("SHORT_SYMBOL", "PSQ") or "PSQ").upper(),
        fund_long_symbol=(_env("FUND_LONG_SYMBOL", "OTPIX") or "OTPIX").upper(),
        fund_short_symbol=(_env("FUND_SHORT_SYMBOL", "SOPIX") or "SOPIX").upper(),
        fund_long_also=tuple(
            v.strip().upper()
            for v in (_env("FUND_LONG_ALSO", "IVNQX") or "").split(",")
            if v.strip()
        ),
        fund_order_cutoff=_env("FUND_ORDER_CUTOFF", "16:00") or "16:00",
        fund_min_order_dollars=_float("FUND_MIN_ORDER_DOLLARS", 100.0),
        brokers_enabled=brokers,
        schwab_app_key=_env("SCHWAB_APP_KEY"),
        schwab_app_secret=_env("SCHWAB_APP_SECRET"),
        schwab_callback_url=_env("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182/"),
        schwab_token_path=schwab_token_path,
        schwab_account_number=legacy_schwab,
        schwab_base_url=_env("SCHWAB_BASE_URL", "https://api.schwabapi.com"),
        schwab_logins=schwab_logins,
        schwab_token_paths=token_paths,
        trading_accounts=trading_accounts,
        show_readonly_accounts=_bool("SHOW_READONLY_ACCOUNTS", True),
        ibkr_base_url=_env("IBKR_BASE_URL", "https://localhost:5000/v1/api"),
        ibkr_account_id=single_ibkr,
        ibkr_account_ids=ibkr_ids,
        ibkr_verify_ssl=_bool("IBKR_VERIFY_SSL", False),
        ibkr_conid_overrides=conid_overrides,
        ibkr_allow_delayed_quotes=_bool("IBKR_ALLOW_DELAYED_QUOTES", False),
        ibkr_auto_confirm_all_questions=_bool("IBKR_AUTO_CONFIRM_ALL_QUESTIONS", False),
        ibkr_backend=_ibkr_backend(),
        ibkr_tws_host=_env("IBKR_TWS_HOST", "127.0.0.1") or "127.0.0.1",
        ibkr_tws_port=_int("IBKR_TWS_PORT", 4001),
        ibkr_tws_client_id=_int("IBKR_TWS_CLIENT_ID", 11),
        ibkr_tws_connect_timeout=_float("IBKR_TWS_CONNECT_TIMEOUT", 15.0),
        ibkr_read_only=_bool("IBKR_READ_ONLY", False),
        cash_buffer_dollars=_float("CASH_BUFFER_DOLLARS", 25.0),
        allow_margin=_bool("ALLOW_MARGIN", False),
        max_order_notional_dollars=_float("MAX_ORDER_NOTIONAL_DOLLARS", 0.0),
        max_shares_per_order=_int("MAX_SHARES_PER_ORDER", 0),
        min_order_shares=_int("MIN_ORDER_SHARES", 1),
        share_lot_size=_int("SHARE_LOT_SIZE", 10),
        target_cash_min_pct=_float("TARGET_CASH_MIN_PCT", 95.0),
        target_cash_max_pct=_float("TARGET_CASH_MAX_PCT", 98.0),
        estimated_fee_fixed=_float("ESTIMATED_FEE_FIXED", 0.0),
        estimated_fee_per_share=_float("ESTIMATED_FEE_PER_SHARE", 0.0),
        buy_offset_ticks=_float("BUY_OFFSET_TICKS", 1.0),
        sell_offset_ticks=_float("SELL_OFFSET_TICKS", 1.0),
        spread_multiple=_float("SPREAD_MULTIPLE", 1.0),
        reprice_step_ticks=_float("REPRICE_STEP_TICKS", 1.0),
        max_slippage_ticks=_float("MAX_SLIPPAGE_TICKS", FALLBACK_MAX_SLIPPAGE_TICKS),
        max_spread_ticks=_float("MAX_SPREAD_TICKS", FALLBACK_MAX_SPREAD_TICKS),
        limit_offset_ticks=_per_symbol("LIMIT_OFFSET_TICKS"),
        max_slippage_ticks_by_symbol=_seeded(
            "MAX_SLIPPAGE_TICKS", DEFAULT_MAX_SLIPPAGE_TICKS
        ),
        max_spread_ticks_by_symbol=_seeded(
            "MAX_SPREAD_TICKS", DEFAULT_MAX_SPREAD_TICKS
        ),
        buy_slippage_bps=_resolve_bps("BUY_SLIPPAGE_PCT", "BUY_SLIPPAGE_BPS", 10.0),
        sell_slippage_bps=_resolve_bps("SELL_SLIPPAGE_PCT", "SELL_SLIPPAGE_BPS", 10.0),
        max_slippage_bps=_resolve_bps("MAX_SLIPPAGE_PCT", "MAX_SLIPPAGE_BPS", 50.0),
        reprice_step_bps=_resolve_bps("REPRICE_STEP_PCT", "REPRICE_STEP_BPS", 5.0),
        max_spread_bps=_resolve_bps("MAX_SPREAD_PCT", "MAX_SPREAD_BPS", 75.0),
        max_quote_age_seconds=_float("MAX_QUOTE_AGE_SECONDS", 2.0),
        tick_size=_float("TICK_SIZE", 0.01),
        order_fill_timeout_seconds=_float("ORDER_FILL_TIMEOUT_SECONDS", 90.0),
        order_poll_interval_seconds=_float("ORDER_POLL_INTERVAL_SECONDS", 1.0),
        reprice_interval_seconds=_float("REPRICE_INTERVAL_SECONDS", 1.0),
        max_reprice_attempts=_int("MAX_REPRICE_ATTEMPTS", 5),
        chase_interval_seconds=_float("CHASE_INTERVAL_SECONDS", 2.0),
        chase_max_ticks=_float("CHASE_MAX_TICKS", FALLBACK_CHASE_MAX_TICKS),
        chase_max_ticks_by_symbol=_seeded("CHASE_MAX_TICKS", DEFAULT_CHASE_MAX_TICKS),
        cancel_confirm_timeout_seconds=_float("CANCEL_CONFIRM_TIMEOUT_SECONDS", 15.0),
        settlement_wait_seconds=_float("SETTLEMENT_WAIT_SECONDS", 5.0),
        duplicate_command_window_seconds=_float(
            "DUPLICATE_COMMAND_WINDOW_SECONDS", 30.0
        ),
        require_mismatch_ack=_bool("REQUIRE_MISMATCH_ACK", True),
        max_daily_commands=_int("MAX_DAILY_COMMANDS", 50),
        ladder_enabled=_bool("LADDER_ENABLED", True),
        ladder_levels=_int("LADDER_LEVELS", 2),
        ladder_steps=ladder_steps,
        ladder_ticks=ladder_ticks,
        ladder_max_deviation_pct=_float("LADDER_MAX_DEVIATION_PCT", 10.0),
        candle_days=_int("CANDLE_DAYS", 90),
        candle_bar_size=_env("CANDLE_BAR_SIZE", "1h") or "1h",
        candle_outside_rth=_bool("CANDLE_OUTSIDE_RTH", True),
        candle_refresh_hours=_float("CANDLE_REFRESH_HOURS", 2.0),
        candle_max_gap_hours=_float("CANDLE_MAX_GAP_HOURS", 80.0),
        session_bar_size=_env("SESSION_BAR_SIZE", "1min") or "1min",
        session_days=_int("SESSION_DAYS", 2),
        session_refresh_seconds=_float("SESSION_REFRESH_SECONDS", 45.0),
        quote_display_ttl_seconds=_float("QUOTE_DISPLAY_TTL_SECONDS", 5.0),
        status_deadline_seconds=_float("STATUS_DEADLINE_SECONDS", 4.0),
        health_check_interval_seconds=_float("HEALTH_CHECK_INTERVAL_SECONDS", 45.0),
        health_check_timeout_seconds=_float("HEALTH_CHECK_TIMEOUT_SECONDS", 5.0),
        health_skip_unhealthy=_bool("HEALTH_SKIP_UNHEALTHY", True),
        extended_hours_require_limit=_bool("EXTENDED_HOURS_REQUIRE_LIMIT", True),
        market_hours_guard=_bool("MARKET_HOURS_GUARD", True),
        allow_outside_rth=_bool("ALLOW_OUTSIDE_RTH", False),
        http_timeout_seconds=_float("HTTP_TIMEOUT_SECONDS", 15.0),
        api_host=_env("API_HOST", "127.0.0.1"),
        api_port=_int("API_PORT", 8787),
        api_token=_env("API_TOKEN", "") or "",
        log_dir=Path(_env("LOG_DIR", "var/log")),
        state_dir=state_dir,
        log_level=(_env("LOG_LEVEL", "INFO") or "INFO").upper(),
    )
    validate_settings(s)
    return s


def validate_settings(s: Settings) -> None:
    """Reject configurations that are unsafe or internally contradictory."""
    if s.mode is TradingMode.LIVE and not s.live_trading_enabled:
        raise ConfigError(
            "TRADING_MODE=live requires LIVE_TRADING_ENABLED=true. "
            "This second switch exists so that live trading is never a "
            "one-variable accident."
        )
    if s.long_symbol == s.short_symbol:
        raise ConfigError("LONG_SYMBOL and SHORT_SYMBOL must differ")
    if s.fund_long_symbol == s.fund_short_symbol:
        raise ConfigError("FUND_LONG_SYMBOL and FUND_SHORT_SYMBOL must differ")
    if s.fund_short_symbol in s.fund_long_also:
        raise ConfigError("FUND_LONG_ALSO must not contain FUND_SHORT_SYMBOL")
    if {*s.fund_longs, s.fund_short_symbol} & set(s.symbols):
        raise ConfigError("fund symbols must differ from LONG_SYMBOL/SHORT_SYMBOL")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s.fund_order_cutoff):
        raise ConfigError("FUND_ORDER_CUTOFF must be HH:MM, e.g. 16:00")
    for sym in s.reference_symbols:
        if sym in s.symbols:
            raise ConfigError(
                f"REFERENCE_SYMBOLS contains {sym}, which is already a traded "
                "symbol. Reference symbols are chart-only and must not overlap "
                "the tradable pair."
            )
    if s.cash_buffer_dollars < 0:
        raise ConfigError("CASH_BUFFER_DOLLARS must be >= 0")
    if s.max_slippage_bps < max(s.buy_slippage_bps, s.sell_slippage_bps):
        raise ConfigError(
            "MAX_SLIPPAGE_BPS must be >= BUY_SLIPPAGE_BPS and SELL_SLIPPAGE_BPS; "
            "the hard guard cannot be tighter than the working offset."
        )
    if s.max_slippage_bps <= 0:
        raise ConfigError("MAX_SLIPPAGE_BPS must be > 0")
    if s.max_slippage_bps > 1000:
        raise ConfigError(
            "MAX_SLIPPAGE_BPS above 1000 (10%) is refused as a fat-finger guard"
        )
    if s.tick_size <= 0:
        raise ConfigError("TICK_SIZE must be > 0")
    if s.spread_multiple < 0:
        raise ConfigError("SPREAD_MULTIPLE must be >= 0")
    if s.reprice_step_ticks < 0:
        raise ConfigError("REPRICE_STEP_TICKS must be >= 0")
    for name, value in (
        ("BUY_OFFSET_TICKS", s.buy_offset_ticks),
        ("SELL_OFFSET_TICKS", s.sell_offset_ticks),
    ):
        if value < 0:
            raise ConfigError(f"{name} must be >= 0")
    for sym in s.symbols:
        if s.offset_ticks_for(sym, "BUY") < 0 or s.offset_ticks_for(sym, "SELL") < 0:
            raise ConfigError(f"LIMIT_OFFSET_TICKS_{sym} must be >= 0")
        slip_ticks = s.max_slippage_ticks_for(sym)
        if slip_ticks < 0:
            raise ConfigError(f"MAX_SLIPPAGE_TICKS_{sym} must be >= 0")
        # A guard tighter than the working offset would clamp every order back
        # to the touch on its first attempt, silently disabling repricing.
        if 0 < slip_ticks < max(
            s.offset_ticks_for(sym, "BUY"), s.offset_ticks_for(sym, "SELL")
        ):
            raise ConfigError(
                f"MAX_SLIPPAGE_TICKS_{sym}={slip_ticks:g} is tighter than the "
                "working offset; the hard guard cannot be narrower than the "
                "cushion it is meant to bound."
            )
        if not 0 <= s.chase_max_ticks_for(sym) <= 100:
            raise ConfigError(f"CHASE_MAX_TICKS_{sym} must be 0-100")
        if s.max_spread_ticks_for(sym) < 0:
            raise ConfigError(f"MAX_SPREAD_TICKS_{sym} must be >= 0")
        if s.max_slippage_ticks_for(sym) > 1000:
            raise ConfigError(
                f"MAX_SLIPPAGE_TICKS_{sym} above 1000 ticks is refused as a "
                "fat-finger guard"
            )
    if s.min_order_shares < 1:
        raise ConfigError("MIN_ORDER_SHARES must be >= 1")
    if s.share_lot_size < 1:
        raise ConfigError("SHARE_LOT_SIZE must be >= 1")
    if not 0 < s.target_cash_max_pct <= 100:
        raise ConfigError("TARGET_CASH_MAX_PCT must be > 0 and <= 100")
    if not 0 < s.target_cash_min_pct <= s.target_cash_max_pct:
        raise ConfigError(
            "TARGET_CASH_MIN_PCT must be > 0 and <= TARGET_CASH_MAX_PCT"
        )
    if s.order_poll_interval_seconds <= 0:
        raise ConfigError("ORDER_POLL_INTERVAL_SECONDS must be > 0")
    if s.chase_interval_seconds <= 0:
        raise ConfigError("CHASE_INTERVAL_SECONDS must be > 0")
    if s.max_reprice_attempts < 0:
        raise ConfigError("MAX_REPRICE_ATTEMPTS must be >= 0")
    if not s.brokers_enabled:
        raise ConfigError("BROKERS_ENABLED must list at least one broker")
    if s.ladder_levels < 1:
        raise ConfigError("LADDER_LEVELS must be >= 1")
    if s.ladder_levels > 20:
        raise ConfigError(
            "LADDER_LEVELS above 20 is refused; each rung is a one-click live "
            "order and a wall of them is a fat-finger hazard, not a feature."
        )
    for sym in s.symbols:
        if s.ladder_step_for(sym) <= 0:
            raise ConfigError(f"LADDER_STEP_{sym} must be > 0")
        if s.ladder_tick_for(sym) <= 0:
            raise ConfigError(f"LADDER_TICK_{sym} must be > 0")
    if s.ladder_max_deviation_pct <= 0:
        raise ConfigError("LADDER_MAX_DEVIATION_PCT must be > 0")
    if s.candle_days < 1:
        raise ConfigError("CANDLE_DAYS must be >= 1")
    if s.candle_refresh_hours <= 0:
        raise ConfigError("CANDLE_REFRESH_HOURS must be > 0")
    if s.session_refresh_seconds < 0:
        raise ConfigError("SESSION_REFRESH_SECONDS must be >= 0")
    if s.session_days < 1:
        raise ConfigError("SESSION_DAYS must be >= 1")
    if not s.session_bar_size:
        raise ConfigError("SESSION_BAR_SIZE must be set")
    if s.candle_max_gap_hours <= 72:
        raise ConfigError(
            "CANDLE_MAX_GAP_HOURS must exceed 72; a weekend is a legitimate "
            "~65 hour hole in an extended-hours hourly series and must not be "
            "treated as missing data."
        )
    if s.mode is TradingMode.LIVE and not s.api_token:
        raise ConfigError(
            "API_TOKEN must be set explicitly before live trading; an "
            "auto-generated token would change on every restart."
        )
    if s.api_host not in ("127.0.0.1", "localhost", "::1") and not s.api_token:
        raise ConfigError(
            "API_TOKEN is required when API_HOST is not loopback."
        )


def ensure_api_token(s: Settings) -> str:
    """Return the API token, generating an ephemeral one when permitted.

    Auto-generation is only allowed outside live mode; :func:`validate_settings`
    requires an explicit token before any real money can move.
    """
    if s.api_token:
        return s.api_token
    s.api_token = secrets.token_urlsafe(32)
    return s.api_token


def redact(value: Any, key: str = "") -> Any:
    """Recursively strip anything that looks like a credential."""
    upper_key = key.upper()
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, key) for v in value]
    if any(marker in upper_key for marker in SECRET_MARKERS):
        return "***REDACTED***"
    return value
