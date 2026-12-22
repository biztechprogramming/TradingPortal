"""The connection open pages are pushed through."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import make_broker, make_settings
from trading import push
from trading.api import create_app
from trading.orchestrator import TradingService


@pytest.fixture
def client(tmp_path):
    settings = make_settings(tmp_path)
    broker = make_broker(settings, "a", cash=500.0, positions={"PSQ": 100})
    broker.sim.never_fill = True
    service = TradingService(settings, brokers={"a": broker})
    with TestClient(create_app(settings, service)) as c:
        c.service, c.broker = service, broker
        c.hub = c.app.state.hub
        yield c


def next_of(ws, feed):
    """The next message for ``feed``, passing over others."""
    for _ in range(50):
        m = ws.receive_json()
        if m.get("feed") == feed:
            return m["data"]
    raise AssertionError(f"nothing for {feed}")


def test_a_wrong_token_is_turned_away(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"token": "nope"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == push.BAD_TOKEN


def test_prices_arrive_without_asking_and_only_when_they_change(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"token": "test-token"})
        ws.send_json({"watch": "quotes"})
        assert next_of(ws, "quotes")["symbols"]["PSQ"]["quote"]["bid"] == 32.10
        client.broker.set_quote("PSQ", 32.50, 32.52)
        for _ in range(5):
            if next_of(ws, "quotes")["symbols"]["PSQ"]["quote"]["bid"] == 32.50:
                break
        else:
            raise AssertionError("the new price never arrived")


def test_an_order_is_shown_as_soon_as_it_ends(client):
    auth = {"Authorization": "Bearer test-token"}
    body = {"symbol": "PSQ", "side": "SELL", "stop_price": 31.5, "limit_price": 31.4}
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"token": "test-token"})
        ws.send_json({"watch": "status"})
        assert next_of(ws, "status")["brokers"]["a"]["open_orders"] == []
        token = client.post("/api/stops", json=body, headers=auth).json()["confirm_token"]
        client.post("/api/stops", json={**body, "confirm_token": token}, headers=auth)
        started = time.monotonic()
        while not next_of(ws, "status")["brokers"]["a"]["open_orders"]:
            pass
        assert time.monotonic() - started < 3   # not the 10-second schedule


def test_pages_share_one_read_and_it_stops_with_the_last_page(client, monkeypatch):
    calls = []
    source = client.hub._sources["quotes"]
    client.hub._sources["quotes"] = push.Source(
        lambda: calls.append(1) or {"n": len(calls)}, 0.2)
    with client.websocket_connect("/ws") as one, client.websocket_connect("/ws") as two:
        for ws in (one, two):
            ws.send_json({"token": "test-token"})
            ws.send_json({"watch": "quotes"})
        time.sleep(1.1)
        assert next_of(one, "quotes") and next_of(two, "quotes")
        assert len(calls) <= 7
    time.sleep(0.4)
    after = len(calls)
    time.sleep(0.6)
    assert len(calls) == after and not client.hub._feeds
    client.hub._sources["quotes"] = source


def test_a_page_that_falls_behind_gets_only_the_newest():
    page = push._Page()
    for n in range(100):
        page.put("quotes", str(n))
    assert page.pending == {"quotes": "99"}


def test_a_failing_feed_recovers_and_leaves_the_others_alone(client):
    state = {"fail": True}

    def flaky():
        if state["fail"]:
            raise RuntimeError("broker down")
        return {"ok": 1}

    client.hub._sources["holdings"] = push.Source(flaky, 0.1, kicked=True)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"token": "test-token"})
        ws.send_json({"watch": "holdings"})
        ws.send_json({"watch": "no-such-feed"})
        ws.send_json({"watch": "candles?symbol=EVIL&bar_size=1h&days=3"})
        ws.send_json({"watch": "version"})
        assert next_of(ws, "version")["assets"]
        state["fail"] = False
        ws.send_json({"kick": True})
        assert next_of(ws, "holdings") == {"ok": 1}


def test_a_quiet_connection_still_beats(client, monkeypatch):
    monkeypatch.setattr(push, "HEARTBEAT_SECONDS", 0.2)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"token": "test-token"})
        assert ws.receive_json() == {"beat": 1}
