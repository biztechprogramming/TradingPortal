"""Local HTTP interface: dashboard plus a token-authenticated JSON API.

Binds to loopback by default. Every mutating route requires a bearer token,
so a Shortcut, Stream Deck macro or curl one-liner can drive it, but a stray
page in your browser cannot.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Literal

import anyio
import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import audit as A
from .config import Settings, ensure_api_token, load_settings
from .errors import (
    ConfirmationRequired,
    DuplicateCommand,
    ExecutionLocked,
    MarketClosed,
    SafetyLimitExceeded,
    TradingError,
    UnreconciledState,
)
from .logins import IbkrGatewayRestart, LoginError, SchwabLoginFlow, gateway_container, ibeam_running, schwab_token_status
from .models import Command
from .order_actions import cancel_one_order, change_all_order_prices, change_order_price
from .orchestrator import TradingService
from .performance import HISTORY_MONTHS
from .push import Hub, Source
from .stops import cancel_stops, set_stops

log = logging.getLogger("trading.api")

WEB_DIR = Path(__file__).parent / "web"

#: Changes on every restart, so the dashboard reloads after a server-side
#: (Python) change too, not only when a static asset is edited.
STARTED_AT = time.time()


class CommandRequest(BaseModel):
    command: str = Field(..., description="GO_LONG | GO_SHORT | GO_FLAT")
    request_id: str | None = Field(
        None,
        description=(
            "Client-supplied idempotency key. Re-sending the same id never "
            "executes twice."
        ),
    )
    confirm_token: str | None = Field(
        None, description="Token returned by a previous confirmation-required response"
    )
    force: bool = Field(
        False, description="Bypass the duplicate-command time window"
    )
    order_type: Literal["LIMIT"] = Field(
        "LIMIT",
        description=(
            "Always LIMIT (repriced marketable limits). Market orders are "
            "not supported and are rejected."
        ),
    )
    max_spread_ticks: dict[str, float] | None = Field(
        None,
        description=(
            "Per-symbol maximum spread in ticks for this command alone, "
            'e.g. {"QQQ": 10, "PSQ": 2}. Symbols left out keep their '
            "configured limit."
        ),
    )
    limit_prices: dict[str, float] | None = Field(
        None,
        description=(
            'Limits you chose, by symbol, e.g. {"QQQ": 655.10, "PSQ": 27.40}. '
            "Placed exactly as given. Required for the symbol bought by "
            "GO_LONG / GO_SHORT in extended hours."
        ),
    )
    chase: list[str] | None = Field(
        None,
        description=(
            'Symbols whose CHASE box is ticked, e.g. ["PSQ"]. Only these have '
            "an unfilled chosen limit moved toward the market, at most "
            "CHASE_MAX_TICKS_<SYMBOL> ticks. Default: none, prices never move."
        ),
    )


class AcknowledgeRequest(BaseModel):
    note: str = ""


class SchwabLoginRequest(BaseModel):
    login: str = Field(..., description="A label from SCHWAB_LOGINS")


class SchwabPasteRequest(BaseModel):
    url: str = Field(..., description="The full URL Schwab redirected to")


class OrderActionRequest(BaseModel):
    broker: str = Field(..., description="Account name as the dashboard shows it")
    order_id: str = Field(..., description="The working order to act on")
    limit_price: float | None = Field(
        None, gt=0, description="New limit (change price only)")


class FundAccountRequest(BaseModel):
    broker: str = Field(..., description="Account name as the dashboard shows it")
    fund_only: bool = Field(..., description="True: mutual funds only (PCRA)")


class ChangeAllRequest(BaseModel):
    limit_prices: dict[str, float] = Field(
        ..., description="Symbol -> new limit; every working order in it moves")


class StopRequest(BaseModel):
    symbol: str = Field(..., description="QQQ or PSQ")
    side: str = Field(..., description="SELL closes a holding; BUY enters one")
    stop_price: float = Field(..., gt=0, description="Price that triggers the order")
    limit_price: float = Field(..., gt=0, description="Worst price it may fill at")
    move_only: bool = Field(False, description="Move working stops; never add one")
    confirm_token: str | None = Field(None, description="Needed to add a stop")


class CancelStopRequest(BaseModel):
    symbol: str = Field(..., description="QQQ or PSQ")
    side: str = Field(..., description="SELL or BUY")


class LadderOrderRequest(BaseModel):
    symbol: str = Field(..., description="Traded symbol, e.g. QQQ or PSQ")
    limit_price: float = Field(..., gt=0, description="Exact rung price to buy at")
    request_id: str | None = Field(
        None, description="Client-supplied idempotency key"
    )
    confirm_token: str | None = Field(
        None, description="Token returned by the confirmation-required response"
    )
    force: bool = Field(False, description="Bypass the duplicate-rung window")


#: Static assets are read from disk on every request, so editing app.js or
#: styles.css takes effect without restarting the server. This fingerprint
#: lets the open dashboard notice that and reload itself.
def _asset_version() -> str:
    digest = hashlib.sha256()
    for name in sorted((
            "index.html", "app.js", "home.js", "live.js", "nav.js", "stops.js",
            "zones.js", "shell.css", "styles.css")):
        digest.update(name.encode())
        try:
            # Hashed by content, not mtime: a touch, a git checkout or an
            # editor saving an unchanged file must not reload the dashboard
            # out from under someone mid-click.
            digest.update((WEB_DIR / name).read_bytes())
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()[:16]


#: Bar sizes a chart can ask for.
BAR_SIZES = "(5min|15min|30min|1h|2h|4h|1d|1w|1mo)"

#: Threads set aside for orders. The dashboard's reads use the server's shared
#: pool, where slow ones could otherwise fill every slot ahead of an order.
ORDER_THREADS = 8


def _order_route(
    limiter: anyio.CapacityLimiter, done: Callable[[], None] = lambda: None,
) -> Callable[[Callable], Callable]:
    """Run a route on the threads set aside for orders, then call ``done``."""
    def wrap(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def run(*args: Any, **kwargs: Any) -> Any:
            try:
                return await anyio.to_thread.run_sync(
                    functools.partial(fn, *args, **kwargs), limiter=limiter)
            finally:
                done()
        return run
    return wrap


def create_app(
    settings: Settings | None = None, service: TradingService | None = None
) -> FastAPI:
    settings = settings or load_settings()
    token = ensure_api_token(settings)
    service = service or TradingService(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.api_host not in ("127.0.0.1", "localhost", "::1"):
            log.warning(
                "API is bound to %s, not loopback. Anyone who can reach this "
                "port and holds the token can trade your accounts.",
                settings.api_host,
            )
        log.info(
            "Trading mode: %s%s",
            settings.mode.value.upper(),
            "  *** LIVE ORDERS ENABLED ***" if settings.is_live else "",
        )
        # Connecting talks to the network, so keep it off the event loop.
        await anyio.to_thread.run_sync(service.connect_all)
        yield

    app = FastAPI(
        title="QQQ/PSQ Switch",
        version="1.0.0",
        description="GO LONG / GO SHORT / GO FLAT across Schwab and IBKR",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.service = service

    async def require_token(request: Request) -> None:
        """Accept Authorization: Bearer, X-API-Token, or ?token= (Shortcuts).

        Async so that it never waits for a worker thread behind the dashboard's reads.
        """
        supplied = ""
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if not supplied:
            supplied = request.headers.get("X-API-Token", "").strip()
        if not supplied:
            supplied = request.query_params.get("token", "").strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid API token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    Auth = Depends(require_token)
    # Open pages are shown the result of an order as soon as it ends.
    order_route = _order_route(
        anyio.CapacityLimiter(ORDER_THREADS), done=lambda: hub.kick())

    # --- dashboard --------------------------------------------------------

    # Never cached: the dashboard watches the version feed and reloads when these
    # change, which only works if the reload actually refetches them.
    NO_STORE = {"Cache-Control": "no-store, must-revalidate"}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=NO_STORE)

    @app.get("/app.js", include_in_schema=False)
    def app_js() -> Any:
        from fastapi.responses import Response

        return Response(
            (WEB_DIR / "app.js").read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers=NO_STORE,
        )

    # The Keltner study: its own page, off the dashboard's initial load.
    @app.get("/study", response_class=HTMLResponse, include_in_schema=False)
    def study() -> HTMLResponse:
        html = (WEB_DIR / "study.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=NO_STORE)

    @app.get("/study.js", include_in_schema=False)
    @app.get("/live.js", include_in_schema=False)
    @app.get("/stops.js", include_in_schema=False)
    @app.get("/nav.js", include_in_schema=False)
    @app.get("/home.js", include_in_schema=False)
    @app.get("/zones.js", include_in_schema=False)
    @app.get("/study-live.js", include_in_schema=False)
    @app.get("/study-heat.js", include_in_schema=False)
    def study_js(request: Request) -> Any:
        from fastapi.responses import Response

        name = request.url.path.lstrip("/")
        return Response(
            (WEB_DIR / name).read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers=NO_STORE,
        )

    @app.get("/styles.css", include_in_schema=False)
    @app.get("/shell.css", include_in_schema=False)
    def styles(request: Request) -> Any:
        from fastapi.responses import Response

        return Response(
            (WEB_DIR / request.url.path.lstrip("/")).read_text(encoding="utf-8"),
            media_type="text/css",
            headers=NO_STORE,
        )

    @app.get("/api/version")
    def version() -> dict[str, Any]:
        """Fingerprint of the dashboard assets.

        Unauthenticated on purpose, like ``/api/health``: it exposes nothing
        about the account.
        """
        return {"assets": _asset_version(), "server_started_at": STARTED_AT}

    # --- read-only --------------------------------------------------------

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        """Unauthenticated liveness probe. Exposes no account information."""
        return {"ok": True, "mode": settings.mode.value, "live": settings.is_live}

    @app.get("/api/status", dependencies=[Auth])
    def get_status() -> dict[str, Any]:
        return service.status()

    @app.get("/api/holdings", dependencies=[Auth])
    def get_holdings() -> dict[str, Any]:
        return service.holdings()

    @app.get("/api/performance", dependencies=[Auth])
    def get_performance(
        months: int = Query(HISTORY_MONTHS, ge=1, le=24),
        backfill: bool = Query(True),
    ) -> dict[str, Any]:
        return service.performance(months=months, backfill=backfill, wait=False)

    @app.get("/api/accounts", dependencies=[Auth])
    def get_accounts() -> dict[str, Any]:
        """Which accounts exist, and which of them may trade."""
        return {
            "accounts": [
                {
                    "name": name,
                    "broker_type": broker.broker_type,
                    "account": (
                        broker.account.to_dict() if broker.account else None
                    ),
                    "read_only": broker.read_only,
                    "connected": broker.connected,
                    "error": broker.last_error,
                }
                for name, broker in sorted(service.brokers.items())
            ],
            "tradable": sorted(service.tradable_brokers),
            "fund_only": sorted(service.fund_accounts.names()),
            "trading_allowlist_active": bool(settings.trading_accounts),
        }

    @app.post("/api/accounts/fund-only", dependencies=[Auth])
    def set_fund_only(payload: FundAccountRequest) -> JSONResponse:
        """Mark an account mutual-fund only (FUND buttons) or QQQ/PSQ."""
        try:
            body = service.set_fund_only(payload.broker, payload.fund_only,
                                         source="dashboard")
        except TradingError as exc:
            return JSONResponse(status_code=400,
                                content={"status": "ERROR", "detail": str(exc)})
        return JSONResponse(status_code=200, content={"status": "OK", **body})

    @app.get("/api/fund-plan", dependencies=[Auth])
    def fund_plan(side: str) -> JSONResponse:
        """The mutual fund orders to enter by hand; nothing is placed."""
        try:
            return JSONResponse(service.fund_plan(side))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/api/audit", dependencies=[Auth])
    def get_audit(
        limit: int = Query(100, ge=1, le=500),
        command_id: str | None = None,
    ) -> dict[str, Any]:
        return {"events": service.audit.tail(limit=limit, command_id=command_id)}

    @app.get("/api/history", dependencies=[Auth])
    def get_history(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
        return {"history": service.state.data.history[-limit:]}

    @app.get("/api/config", dependencies=[Auth])
    def get_config() -> dict[str, Any]:
        return settings.to_public_dict()

    # --- commands ---------------------------------------------------------

    def _run(payload: CommandRequest, source: str) -> JSONResponse:
        try:
            command = Command(payload.command.strip().upper().replace(" ", "_"))
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"unknown command {payload.command!r}; expected one of "
                f"{[c.value for c in Command]}",
            )

        try:
            result = service.execute(
                command,
                request_id=payload.request_id,
                confirm_token=payload.confirm_token,
                force=payload.force,
                source=source,
                max_spread_ticks=payload.max_spread_ticks,
                limit_prices=payload.limit_prices,
                chase=payload.chase,
            )
        except ConfirmationRequired as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "CONFIRMATION_REQUIRED",
                    "detail": str(exc),
                    "confirm_token": exc.token,
                    "expires_at": exc.expires_at,
                    "command": command.value,
                    "order_type": payload.order_type,
                },
            )
        except DuplicateCommand as exc:
            return JSONResponse(
                status_code=409,
                content={"status": "DUPLICATE", "detail": str(exc)},
            )
        except ExecutionLocked as exc:
            return JSONResponse(
                status_code=423,
                content={"status": "LOCKED", "detail": str(exc)},
            )
        except UnreconciledState as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "NEEDS_ACKNOWLEDGEMENT",
                    "detail": str(exc),
                    "mismatch": service.state.data.mismatch,
                },
            )
        except (MarketClosed, SafetyLimitExceeded) as exc:
            return JSONResponse(
                status_code=409,
                content={"status": "BLOCKED", "detail": str(exc)},
            )
        except TradingError as exc:
            service.audit.record(
                A.ERROR, command=command.value, message=str(exc), source=source
            )
            return JSONResponse(
                status_code=400,
                content={"status": "ERROR", "detail": str(exc)},
            )

        body = result.to_dict()
        # A partial outcome must never read as success to a caller that only
        # checks the HTTP status code.
        http_status = 200 if result.status == "OK" else 207 if result.any_ok else 502
        return JSONResponse(status_code=http_status, content=body)

    @app.post("/api/command", dependencies=[Auth])
    @order_route
    def post_command(payload: CommandRequest) -> JSONResponse:
        return _run(payload, source="api")

    @app.post("/api/long", dependencies=[Auth])
    @order_route
    def post_long(payload: CommandRequest | None = None) -> JSONResponse:
        return _run(_alias(payload, "GO_LONG"), source="shortcut")

    @app.post("/api/short", dependencies=[Auth])
    @order_route
    def post_short(payload: CommandRequest | None = None) -> JSONResponse:
        return _run(_alias(payload, "GO_SHORT"), source="shortcut")

    @app.post("/api/flat", dependencies=[Auth])
    @order_route
    def post_flat(payload: CommandRequest | None = None) -> JSONResponse:
        return _run(_alias(payload, "GO_FLAT"), source="shortcut")

    @app.get("/api/candles", dependencies=[Auth])
    def get_candles(
        symbol: str = Query(..., description="Traded symbol, e.g. QQQ"),
        days: int = Query(0, ge=0, le=25000, description="0 uses CANDLE_DAYS"),
        refresh: bool = Query(True),
        bar_size: str = Query("1h", pattern=f"^{BAR_SIZES}$"),
        # The Keltner study page reads all of the hourly history at once.
        max_bars: int = Query(6000, ge=100, le=200000),
        all_hours: bool = Query(False, description="Include overnight and weekend bars"),
    ) -> dict[str, Any]:
        return service.candle_series(_chart_symbol(symbol), days=days or None,
                                     refresh=refresh, bar_size=bar_size,
                                     max_bars=max_bars, all_hours=all_hours)

    @app.get("/api/candles/recent", dependencies=[Auth])
    def get_recent_candles(
        symbol: str = Query(..., description="Chart symbol, e.g. QQQ"),
        days: int = Query(3, ge=1, le=400),
    ) -> dict[str, Any]:
        """The newest bars of every timeframe, for a page already loaded."""
        return service.recent_candles(_chart_symbol(symbol), days)

    def _chart_symbol(symbol: str) -> str:
        sym = symbol.upper().strip()
        # Charts cover the reference symbols too; trading does not. The order
        # routes still validate against settings.symbols alone.
        if sym not in {x.upper() for x in settings.chart_symbols}:
            raise HTTPException(
                status_code=400,
                detail=f"symbol {symbol!r} is not tracked; only "
                       f"{sorted(settings.chart_symbols)} are available",
            )
        return sym

    @app.get("/api/ladder", dependencies=[Auth])
    def get_ladder() -> dict[str, Any]:
        return service.ladder()

    @app.get("/api/quotes", dependencies=[Auth])
    def get_quotes() -> dict[str, Any]:
        return service.quotes()

    @app.post("/api/ladder/order", dependencies=[Auth])
    @order_route
    def post_ladder_order(payload: LadderOrderRequest) -> JSONResponse:
        try:
            result = service.place_ladder_order(
                payload.symbol,
                payload.limit_price,
                request_id=payload.request_id,
                confirm_token=payload.confirm_token,
                force=payload.force,
                source="dashboard",
            )
        except ConfirmationRequired as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "CONFIRMATION_REQUIRED",
                    "detail": str(exc),
                    "confirm_token": exc.token,
                    "expires_at": exc.expires_at,
                    "symbol": payload.symbol.upper(),
                    "limit_price": payload.limit_price,
                },
            )
        except DuplicateCommand as exc:
            return JSONResponse(
                status_code=409,
                content={"status": "DUPLICATE", "detail": str(exc)},
            )
        except ExecutionLocked as exc:
            return JSONResponse(
                status_code=423,
                content={"status": "LOCKED", "detail": str(exc)},
            )
        except UnreconciledState as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "NEEDS_ACKNOWLEDGEMENT",
                    "detail": str(exc),
                    "mismatch": service.state.data.mismatch,
                },
            )
        except (MarketClosed, SafetyLimitExceeded) as exc:
            return JSONResponse(
                status_code=409,
                content={"status": "BLOCKED", "detail": str(exc)},
            )
        except TradingError as exc:
            return JSONResponse(
                status_code=400,
                content={"status": "ERROR", "detail": str(exc)},
            )

        body = result.to_dict()
        http_status = (
            200 if result.status == "OK" else 207 if result.any_ok else 502
        )
        return JSONResponse(status_code=http_status, content=body)

    @app.post("/api/cancel-orders", dependencies=[Auth])
    @order_route
    def cancel_orders() -> JSONResponse:
        """Cancel every working QQQ/PSQ order in every tradable account."""
        try:
            body = service.cancel_working_orders(source="dashboard")
        except ExecutionLocked as exc:
            return JSONResponse(
                status_code=423, content={"status": "LOCKED", "detail": str(exc)}
            )
        code = {"OK": 200, "PARTIAL": 207}.get(body["status"], 502)
        return JSONResponse(status_code=code, content=body)

    def _stop_action(fn: Callable, *args: Any, **kwargs: Any) -> JSONResponse:
        try:
            body = fn(service, *args, source="dashboard", **kwargs)
        except ConfirmationRequired as exc:
            return JSONResponse(status_code=409, content={
                "status": "CONFIRMATION_REQUIRED", "detail": str(exc),
                "confirm_token": exc.token, "expires_at": exc.expires_at})
        except ExecutionLocked as exc:
            return JSONResponse(
                status_code=423, content={"status": "LOCKED", "detail": str(exc)})
        except TradingError as exc:
            return JSONResponse(
                status_code=400, content={"status": "ERROR", "detail": str(exc)})
        code = {"OK": 200, "PARTIAL": 207, "NOTHING_TO_DO": 409}.get(body["status"], 502)
        return JSONResponse(status_code=code, content=body)

    @app.post("/api/stops", dependencies=[Auth])
    @order_route
    def post_stops(payload: StopRequest) -> JSONResponse:
        """Place or move a stop-limit in every tradable account."""
        return _stop_action(
            set_stops, payload.symbol, payload.side, payload.stop_price,
            payload.limit_price, move_only=payload.move_only,
            confirm_token=payload.confirm_token)

    @app.post("/api/stops/cancel", dependencies=[Auth])
    @order_route
    def post_cancel_stops(payload: CancelStopRequest) -> JSONResponse:
        return _stop_action(cancel_stops, payload.symbol, payload.side)

    def _order_action(fn, *args) -> JSONResponse:
        try:
            return JSONResponse(status_code=200, content=fn(service, *args, source="dashboard"))
        except TradingError as exc:
            return JSONResponse(
                status_code=400, content={"status": "ERROR", "detail": str(exc)})
        except Exception as exc:  # a broker error must reach the screen
            log.exception("order action failed")
            return JSONResponse(
                status_code=502, content={"status": "ERROR", "detail": str(exc)})

    @app.post("/api/order/cancel", dependencies=[Auth])
    @order_route
    def cancel_order(payload: OrderActionRequest) -> JSONResponse:
        """Cancel one working order. Works while a command is running."""
        return _order_action(cancel_one_order, payload.broker, payload.order_id)

    @app.post("/api/order/price", dependencies=[Auth])
    @order_route
    def change_price(payload: OrderActionRequest) -> JSONResponse:
        """Change one working order's limit. Works while a command is running."""
        if payload.limit_price is None:
            return JSONResponse(
                status_code=400, content={"status": "ERROR", "detail": "limit_price is required"})
        return _order_action(change_order_price, payload.broker, payload.order_id,
                             payload.limit_price)

    @app.post("/api/orders/price", dependencies=[Auth])
    @order_route
    def change_all_prices(payload: ChangeAllRequest) -> JSONResponse:
        """Re-price every working order, per symbol, in every tradable account."""
        try:
            body = change_all_order_prices(service, payload.limit_prices, source="dashboard")
        except TradingError as exc:
            return JSONResponse(
                status_code=400, content={"status": "ERROR", "detail": str(exc)})
        code = {"OK": 200, "PARTIAL": 207}.get(body["status"], 502)
        return JSONResponse(status_code=code, content=body)

    @app.post("/api/acknowledge", dependencies=[Auth])
    def acknowledge(payload: AcknowledgeRequest) -> dict[str, Any]:
        cleared = service.acknowledge_mismatch(payload.note)
        return {"cleared": cleared}

    @app.post("/api/reconnect", dependencies=[Auth])
    def reconnect() -> dict[str, Any]:
        return {"errors": service.connect_all()}

    # --- logins -----------------------------------------------------------

    def _reconnect_after_login(broker_type: str, done: str) -> str:
        try:
            errors = service.rebuild_brokers()
        except ExecutionLocked:
            return f"{done} A command is running; press Refresh once it finishes."
        failed = [
            f"{name}: {err}" for name, err in errors.items()
            if err and service.brokers[name].broker_type == broker_type
        ]
        if failed:
            return f"{done} But reconnecting failed — " + "; ".join(failed)
        return f"{done} Connected."

    def _drop_ibkr_session() -> str | None:
        # Rebuild so the dashboard stops showing the old IBKR accounts as
        # connected; Schwab accounts are rebuilt too, harmlessly.
        try:
            service.rebuild_brokers()
        except ExecutionLocked:
            return ("Logged out of IBKR. A command is running; press Refresh "
                    "once it finishes.")
        return None

    schwab_login = SchwabLoginFlow(
        settings,
        on_success=lambda login: _reconnect_after_login(
            "schwab", f"Schwab login {login!r} authorized."),
    )
    ibkr_restart = IbkrGatewayRestart(
        settings,
        on_authenticated=lambda: _reconnect_after_login(
            "ibkr", "IBKR gateway logged in."),
        on_logged_out=_drop_ibkr_session,
    )

    @app.get("/api/logins", dependencies=[Auth])
    def get_logins() -> dict[str, Any]:
        """Login state for each broker, for the dashboard's Logins panel."""
        ibkr_brokers = [
            b for b in service.brokers.values() if b.broker_type == "ibkr"
        ]
        ibkr_enabled = "ibkr" in settings.brokers_enabled
        ibkr_connected = any(b.connected for b in ibkr_brokers)
        gateway_running = (ibeam_running(gateway_container(settings)[0])
                           if ibkr_enabled else None)
        # Only chase a gateway that is actually up: a stopped one is the
        # logged-out state, not a fault to recover from.
        if ibkr_enabled and not ibkr_connected and gateway_running is not False:
            ibkr_restart.reconnect_if_ready()
        return {
            "schwab": {
                "enabled": "schwab" in settings.brokers_enabled,
                "configured": bool(
                    settings.schwab_app_key and settings.schwab_app_secret
                ),
                "callback_url": settings.schwab_callback_url,
                "logins": [
                    _live_login_status(
                        schwab_token_status(settings, login), service.brokers
                    )
                    for login in settings.schwab_logins
                ],
                "flow": schwab_login.status(),
            },
            "ibkr": {
                "enabled": ibkr_enabled,
                "connected": ibkr_connected,
                "error": next(
                    (b.last_error for b in ibkr_brokers if b.last_error), None
                ),
                "gateway_running": gateway_running,
                "restart": ibkr_restart.status(),
            },
        }

    @app.post("/api/logins/schwab/start", dependencies=[Auth])
    def start_schwab_login(payload: SchwabLoginRequest) -> dict[str, Any]:
        try:
            return schwab_login.start(payload.login)
        except LoginError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/logins/schwab/paste", dependencies=[Auth])
    def paste_schwab_redirect(payload: SchwabPasteRequest) -> dict[str, Any]:
        try:
            return schwab_login.paste(payload.url)
        except LoginError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/logins/schwab/logout", dependencies=[Auth])
    def logout_schwab(payload: SchwabLoginRequest) -> dict[str, Any]:
        """Forget one login's token. Orders already at Schwab are not touched."""
        def log_out() -> list[str]:
            schwab_login.logout(payload.login)
            return [name for name, b in service.brokers.items()
                    if b.broker_type == "schwab" and _broker_login(b) == payload.login]

        try:
            service.drop_brokers(log_out)
        except LoginError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ExecutionLocked:
            raise HTTPException(
                status_code=409,
                detail="Not logged out: an order command is running, or the "
                       "accounts are still reconnecting after a login. Try "
                       "again in a minute.")
        hub.kick()
        return {"logged_out": payload.login}

    @app.post("/api/logins/ibkr/restart", dependencies=[Auth])
    def restart_ibkr_gateway() -> dict[str, Any]:
        return ibkr_restart.restart()

    @app.post("/api/logins/ibkr/logout", dependencies=[Auth])
    def logout_ibkr_gateway() -> dict[str, Any]:
        return ibkr_restart.logout()

    # --- pushed to open pages ---------------------------------------------

    def candle_feed(symbol: str, bar_size: str, days: str,
                    all_hours: str = "") -> dict[str, Any]:
        if not re.fullmatch(BAR_SIZES, bar_size):
            raise ValueError(f"unknown bar size {bar_size!r}")
        return service.candle_series(
            _chart_symbol(symbol), days=min(25000, max(1, int(days))), bar_size=bar_size,
            # The chart draws up to 15000 bars; a few more let it say so.
            max_bars=15100, all_hours=all_hours == "1")

    def recent_feed(symbol: str, days: str) -> dict[str, Any]:
        return service.recent_candles(_chart_symbol(symbol), min(400, max(1, int(days))))

    hub = Hub({
        "version": Source(version, 3),
        "quotes": Source(service.quotes, 1),
        "status": Source(service.status, 10, kicked=True),
        "ladder": Source(service.ladder, 10, kicked=True),
        "holdings": Source(service.holdings, 10, kicked=True),
        "audit": Source(lambda: {"events": service.audit.tail(limit=80)}, 10, kicked=True),
        "performance": Source(lambda: service.performance(wait=False), 30),
        "logins": Source(get_logins, 5, kicked=True),
        "candles": Source(candle_feed, 15),
        "recent": Source(recent_feed, 15),
    }, token)
    app.state.hub = hub

    @app.websocket("/ws")
    async def live(socket: WebSocket) -> None:
        """Everything the pages show. The first message must carry the token."""
        await hub.serve(socket)

    return app


def _broker_login(broker: Any) -> str | None:
    """The Schwab login behind a broker, looking through mode/permission wrappers."""
    for _ in range(4):
        login = getattr(broker, "login", None)
        if login:
            return login
        broker = getattr(broker, "inner", None) or getattr(broker, "real", None)
        if broker is None:
            return None
    return None


def _live_login_status(status: dict[str, Any], brokers: dict[str, Any]) -> dict[str, Any]:
    """Correct a token's age-based status with what Schwab actually said.

    Days left only says the token is not *expired*. Schwab can still reject
    it (re-authorized elsewhere, revoked), and two logins can turn out to
    reach the same account. Either way the panel must not say OK.
    """
    if status.get("state") not in ("ok", "expiring", "unknown"):
        return status
    mine = [b for b in brokers.values()
            if b.broker_type == "schwab" and _broker_login(b) == status["login"]]
    shared = next((b.warning for b in mine if getattr(b, "warning", None)), None)
    if shared:
        return {**status, "state": "shared", "detail": shared}
    if not mine:
        return {**status, "state": "rejected",
                "detail": "Schwab returned no accounts for this login. Log in again."}
    if not any(b.connected for b in mine):
        error = next((b.last_error for b in mine if b.last_error), None)
        if error:
            return {**status, "state": "rejected", "detail": error}
    return status


def _alias(payload: CommandRequest | None, command: str) -> CommandRequest:
    if payload is None:
        return CommandRequest(command=command)
    data = payload.model_dump()
    data["command"] = command
    return CommandRequest(**data)


def app_factory() -> FastAPI:  # pragma: no cover - uvicorn entry point
    """Build the app from the environment.

    Uvicorn's reloader re-imports the application in a fresh worker process,
    so it needs an import string rather than an object. This is that target.
    """
    return create_app(load_settings())


def run() -> None:  # pragma: no cover - entry point
    import uvicorn

    settings = load_settings()
    token = ensure_api_token(settings)
    app = create_app(settings)
    banner = "LIVE TRADING" if settings.is_live else settings.mode.value.upper()
    print(f"\n  QQQ/PSQ Switch — mode: {banner}")
    print(f"  Dashboard: http://{settings.api_host}:{settings.api_port}/?token={token}")
    print(f"  API token: {token}\n")
    uvicorn.run(app, host=settings.api_host, port=settings.api_port, log_level="info")
