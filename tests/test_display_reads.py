"""The dashboard shares its broker reads and can never hold up an order."""

from __future__ import annotations

import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from trading import priority
from trading.api import create_app
from trading.brokers.schwab import SchwabBroker
from trading.brokers.schwab_bulk import ReadBudget
from trading.config import ensure_api_token
from trading.display import Shared
from trading.models import Account, Bar
from trading.orchestrator import TradingService
from tests.conftest import make_broker, make_settings

BASE = "https://api.schwabapi.com"


# --- sharing -----------------------------------------------------------------

def test_a_shared_read_is_fetched_once_until_a_trade_happens():
    calls = []
    shared = Shared()
    for _ in range(3):
        shared.get("k", 60, lambda: calls.append(1))
    assert len(calls) == 1
    with priority.trading():
        pass
    shared.get("k", 60, lambda: calls.append(1))
    assert len(calls) == 2, "a read from before the trade was shown after it"


def test_a_failure_is_shared_not_repeated():
    calls = []

    def fail():
        calls.append(1)
        raise RuntimeError("down")

    shared = Shared()
    for _ in range(3):
        with pytest.raises(RuntimeError):
            shared.get("k", 60, fail)
    assert len(calls) == 1


# --- Schwab: one request for every account -----------------------------------

class FakeSchwab:
    def __init__(self, leave_out=()):
        self.paths: list[str] = []
        self.leave_out = leave_out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        numbers = {"111": "H1", "222": "H2"}

        def account(n):
            return {"securitiesAccount": {
                "accountNumber": n, "type": "CASH",
                "currentBalances": {"cashAvailableForTrading": float(n),
                                    "cashBalance": float(n)},
                "positions": [{"instrument": {"symbol": "QQQ"},
                               "longQuantity": float(n)}]}}
        if path.endswith("/accountNumbers"):
            return httpx.Response(200, json=[
                {"accountNumber": n, "hashValue": h} for n, h in numbers.items()])
        if path == "/trader/v1/accounts":
            return httpx.Response(200, json=[
                account(n) for n in numbers if n not in self.leave_out])
        if path == "/trader/v1/orders":
            return httpx.Response(200, json=[
                {"accountNumber": 222, "orderId": 9, "status": "WORKING",
                 "quantity": 5, "price": 1.0, "orderLegCollection": [
                     {"instruction": "BUY", "instrument": {"symbol": "PSQ"}}]}])
        if path.endswith("/orders"):
            return httpx.Response(200, json=[])
        for n, h in numbers.items():
            if path == f"/trader/v1/accounts/{h}":
                return httpx.Response(200, json=account(n))
        return httpx.Response(404, json={})


def schwab_pair(tmp_path, handler):
    settings = make_settings(tmp_path)
    out = []
    for h in ("H1", "H2"):
        b = SchwabBroker(settings, account=Account(h, h), client=httpx.Client(
            transport=httpx.MockTransport(handler), base_url=BASE))
        b._access_token = lambda: "t"
        b._account_hash, b._connected = h, True
        out.append(b)
    return out


def test_every_account_comes_from_one_request(tmp_path):
    fake = FakeSchwab()
    a, b = schwab_pair(tmp_path, fake)
    (pos_a, cash_a, orders_a), (pos_b, cash_b, orders_b) = a.display_state(), b.display_state()
    assert [pos_a[0].quantity, cash_a.cash_available, orders_a] == [111.0, 111.0, []]
    assert [pos_b[0].quantity, cash_b.cash_available] == [222.0, 222.0]
    assert [(o.order_id, o.symbol, o.broker) for o in orders_b] == [("9", "PSQ", b.name)]
    assert fake.paths.count("/trader/v1/accounts") == 1
    assert fake.paths.count("/trader/v1/orders") == 1
    assert len(fake.paths) == 3      # plus the one-off account number lookup


def test_an_account_missing_from_the_shared_answer_is_read_alone(tmp_path):
    fake = FakeSchwab(leave_out=("111",))
    a, _ = schwab_pair(tmp_path, fake)
    positions, cash, _ = a.display_state()
    assert positions[0].quantity == 111.0 and cash.cash_available == 111.0


def test_one_request_quotes_stocks_indexes_and_futures(tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["symbols"])
        q = {"tradeTime": 1_700_000_000_000, "lastPrice": 7.0}
        return httpx.Response(200, json={
            "QQQ": {"quote": {**q, "bidPrice": 6.9, "askPrice": 7.1}},
            "$NDX": {"quote": q}, "/NQH27": {"quote": q},
            "errors": {"invalidSymbols": ["PSQ"]}})

    a, _ = schwab_pair(tmp_path, handler)
    quotes = a.get_quotes(["QQQ", "PSQ", "NDX", "NQ"])
    assert len(seen) == 1 and set(seen[0].split(",")) == {"QQQ", "PSQ", "$NDX", "/NQ"}
    assert set(quotes) == {"QQQ", "NDX", "NQ"}
    assert quotes["NQ"].contract == "NQH7" and quotes["NDX"].last == 7.0


# --- the request limit is kept for orders ------------------------------------

def test_dashboard_requests_wait_at_the_cap_but_orders_do_not(tmp_path, monkeypatch):
    monkeypatch.setattr(ReadBudget, "PER_MINUTE", 2)
    monkeypatch.setattr(ReadBudget, "MAX_WAIT_SECONDS", 0.3)
    a, _ = schwab_pair(tmp_path, lambda r: httpx.Response(200, json={}))
    a._request("GET", "/x")
    a._request("GET", "/x")
    t0 = time.monotonic()
    with priority.trading():
        for _ in range(5):
            a._request("GET", "/x")
    assert time.monotonic() - t0 < 0.2
    t0 = time.monotonic()
    a._request("GET", "/x")
    assert time.monotonic() - t0 >= 0.25


def test_a_429_holds_the_dashboard_back_not_the_orders():
    budget = ReadBudget()
    budget.MAX_WAIT_SECONDS = 0.3
    budget.pause(5)
    t0 = time.monotonic()
    budget.record()                      # what an order's request does
    assert time.monotonic() - t0 < 0.1
    budget.wait()
    assert time.monotonic() - t0 >= 0.25


# --- the service -------------------------------------------------------------

@pytest.fixture
def service(tmp_path):
    settings = make_settings(tmp_path, health_check_interval_seconds=0)
    return TradingService(settings, brokers={"sim": make_broker(settings, "sim", cash=1e4)})


def test_status_holdings_and_ladder_share_one_account_read(service, monkeypatch):
    broker = service.brokers["sim"]
    calls = []
    real = broker.get_positions
    monkeypatch.setattr(broker, "get_positions", lambda: calls.append(1) or real())
    service.status()
    service.holdings()
    service.ladder()
    assert len(calls) == 1


def test_a_chart_is_answered_while_its_download_hangs(service, monkeypatch):
    now = int(time.time()) // 3600 * 3600
    service.candle_store.upsert([Bar("QQQ", now - 3600, 1, 2, 0.5, 1.5, 0)], bar_size="1h")
    release = threading.Event()
    monkeypatch.setattr(service.candles, "refresh",
                        lambda *a, **k: release.wait(10) and {} or {})
    try:
        t0 = time.monotonic()
        body = service.candle_series("QQQ", refresh=True, bar_size="1h")
        assert time.monotonic() - t0 < 1.0
        assert len(body["bars"]) == 1 and body["refreshing"] is True
    finally:
        release.set()


def test_downloads_are_spaced_and_never_start_during_a_trade(service, monkeypatch):
    service.candle_store.upsert(
        [Bar("QQQ", int(time.time()) - 3600, 1, 1, 1, 1, 0)], bar_size="1h")
    calls = []
    monkeypatch.setattr(service.candles, "refresh", lambda *a, **k: calls.append(1) or {})
    refresher = service.refresher
    with priority.trading():
        refresher.request("QQQ", "1h", 5)
    assert calls == []
    for _ in range(4):
        refresher.request("QQQ", "1h", 5)
        time.sleep(0.05)
    assert len(calls) == 1


def test_recent_candles_cover_every_timeframe_on_whole_bars(service, monkeypatch):
    monkeypatch.setattr(service.candles, "refresh", lambda *a, **k: {})
    now = int(time.time())
    minute = now // 60 * 60
    service.candle_store.upsert(
        [Bar("QQQ", minute - 60 * i, 1, 2, 0.5, 1.5, 1) for i in range(200)], bar_size="1min")
    series = service.recent_candles("QQQ", 3)["series"]
    assert set(series) == {"5min", "15min", "30min", "1h", "2h", "4h", "1d", "1w", "1mo"}
    assert all(row[0] % 300 == 0 for row in series["5min"])


# --- an order gets through a server full of stuck dashboard reads ------------

def test_an_order_is_served_while_every_shared_thread_is_stuck(service, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(service, "holdings", lambda: release.wait(20) and {} or {})
    monkeypatch.setattr(service, "cancel_working_orders",
                        lambda source: {"status": "OK"})
    app = create_app(service.settings, service)
    headers = {"Authorization": f"Bearer {ensure_api_token(service.settings)}"}
    with TestClient(app) as client:
        threads = [threading.Thread(
            target=lambda: client.get("/api/holdings", headers=headers), daemon=True)
            for _ in range(45)]          # the shared pool holds 40
        try:
            for t in threads:
                t.start()
            time.sleep(0.7)
            t0 = time.monotonic()
            assert client.post("/api/cancel-orders", headers=headers).status_code == 200
            assert time.monotonic() - t0 < 1.0
        finally:
            release.set()
            for t in threads:
                t.join(5)
