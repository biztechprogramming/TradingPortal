"""The dashboard against made-up accounts, for trying the page out safely.

    .venv/bin/python tests/practice_server.py [address ...]

It cannot trade: every account is a simulator, no .env or saved login is read,
outside requests are refused, and the IBKR gateway buttons are disconnected.
Charts use a copy of the stored bars; the prices then wander at random.
Open http://localhost:8799/?token=practice
"""

from __future__ import annotations

import json
import random
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from tests.conftest import make_settings  # noqa: E402
from trading import api, logins  # noqa: E402
from trading.brokers.simulated import SimulatedBroker, SimulationConfig  # noqa: E402
from trading.models import TradingMode  # noqa: E402
from trading.orchestrator import TradingService  # noqa: E402

PORT = 8799


def _refuse(*_args, **_kwargs):
    raise httpx.ConnectError("practice server: nothing goes out")


def _no_login(*_args, **_kwargs):
    raise logins.LoginError("This is the practice page; there is nothing to log in to.")


def cut_off() -> None:
    """Disconnect everything that could reach a broker, the network or Docker."""
    httpx.Client.send = _refuse
    httpx.AsyncClient.send = _refuse
    logins._docker = _no_login
    logins.exchange_schwab_code = _no_login
    logins.SchwabLoginFlow.start = _no_login
    logins.IbkrGatewayRestart.reconnect_if_ready = lambda *a, **k: None
    api.ibeam_running = lambda *a: False


def copy_bars(target: Path) -> dict[str, float]:
    """Copy the stored bars, if there are any. Returns the last price of each symbol."""
    source = next((p for p in (ROOT / "var/state/candles.db", Path.cwd() / "var/state/candles.db")
                   if p.exists()), None)
    if source is None:
        return {}
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as old, sqlite3.connect(target) as new:
        old.backup(new)
        return {sym: close for sym, close, _ in new.execute(
            "SELECT symbol, close, MAX(ts) FROM bars WHERE bar_size = '1h' GROUP BY symbol")}


def make_up_history(path: Path, brokers: dict[str, SimulatedBroker], last: dict[str, float]) -> None:
    """A year of invented account values, so Performance has something to draw."""
    lines = []
    for name, broker in brokers.items():
        # Walked back from today's value, so the line ends where the account is.
        value = broker.get_available_cash().cash_available + sum(
            p.quantity * last[p.symbol] for p in broker.get_positions())
        for back in range(1, 371):
            day = date.today() - timedelta(days=back)
            if day.weekday() < 5:
                value /= 1 + random.gauss(0.0006, 0.008)
                lines.append(json.dumps({
                    "broker": name, "date": day.isoformat(), "nav": round(value, 2), "cash": 100.0,
                    "positions_value": round(value - 100, 2), "external_flow": 0.0, "source": "snapshot"}))
    path.write_text("\n".join(reversed(lines)) + "\n")


def main() -> None:
    cut_off()
    state = Path(tempfile.mkdtemp(prefix="practice-"))
    last = {"QQQ": 600.0, "PSQ": 30.0, "OTPIX": 56.6, "SOPIX": 31.1, **copy_bars(state / "candles.db")}
    settings = make_settings(
        state, mode=TradingMode.DRY_RUN, live_trading_enabled=False, api_token="practice",
        state_dir=state, schwab_logins=("first", "second"), schwab_app_key="practice",
        schwab_app_secret="practice", schwab_token_path=state / "schwab_token.json",
        order_fill_timeout_seconds=20.0, order_poll_interval_seconds=0.5,
        reprice_interval_seconds=2.0, require_confirmation=True)
    for login, age in (("first", 5.6), ("second", 0.8)):
        settings.schwab_token_path_for(login).write_text(
            json.dumps({"obtained_at": time.time() - age * 86400}))

    brokers = {}
    for i, kind in enumerate(["etf", "etf", "etf", "etf", "fund", "fund", "fund"], start=1):
        login = "first" if i < 3 else "second"
        name = f"schwab:{login}:{i:04d}"
        broker = SimulatedBroker(
            settings, name=name, cash=round(900 / i, 2), account_id=f"PRACTICE{i:04d}",
            positions={"QQQ": 90 // i} if kind == "etf" else {"OTPIX": round(812.345 / i, 3)},
            sim=SimulationConfig(polls_before_fill=6))
        broker.broker_type, broker.login = "schwab", login
        broker.connect()
        brokers[name] = broker
    make_up_history(state / "nav_history.jsonl", brokers, last)
    service = TradingService(settings, brokers=brokers)
    for name in list(brokers)[4:]:
        service.fund_accounts.set(name, True)

    def wander() -> None:
        price = dict(last)
        while True:
            move = random.gauss(0, 0.00008)
            for sym in price:
                price[sym] *= 1 - move if sym == "PSQ" else 1 + move
            for broker in brokers.values():
                for sym, p in price.items():
                    half = 0.005 if sym == "PSQ" else 0.01
                    broker.set_quote(sym, round(p - half, 2), round(p + half, 2))
            time.sleep(1)

    threading.Thread(target=wander, daemon=True).start()
    sockets = []
    for address in sys.argv[1:] or ["127.0.0.1"]:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((address, PORT))
        sockets.append(sock)
    print(f"Practice dashboard: http://localhost:{PORT}/?token=practice", flush=True)
    uvicorn.Server(uvicorn.Config(api.create_app(settings, service), log_level="warning")).run(sockets=sockets)


if __name__ == "__main__":
    main()
