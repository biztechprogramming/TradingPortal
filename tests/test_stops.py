"""Stop-limit orders: placing, moving, cancelling, and staying out of the way."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_broker, make_settings
from tests.test_broker_schwab import broker_with
from trading.errors import ConfirmationRequired, OrderValidationError
from trading.models import Command, OrderState, Side
from trading.order_actions import change_all_order_prices, change_order_price
from trading.orchestrator import TradingService
from trading.stops import cancel_stops, set_stops


@pytest.fixture
def svc(tmp_path):
    settings = make_settings(tmp_path)
    brokers = {
        "a": make_broker(settings, "a", cash=500.0, positions={"PSQ": 1000}),
        "b": make_broker(settings, "b", cash=500.0, positions={"PSQ": 250}),
        "c": make_broker(settings, "c", cash=50_000.0),
    }
    for b in brokers.values():
        b.sim.never_fill = True
    return TradingService(settings, brokers=brokers)


def place(svc, symbol, side, stop, limit, **kw):
    with pytest.raises(ConfirmationRequired) as exc:
        set_stops(svc, symbol, side, stop, limit, **kw)
    return set_stops(svc, symbol, side, stop, limit, confirm_token=exc.value.token, **kw)


def stops(svc, name):
    return [o for o in svc.brokers[name].get_open_orders() if o.is_stop]


def test_exit_stop_covers_each_holding_and_skips_the_rest(svc):
    out = place(svc, "PSQ", "SELL", 31.50, 31.40)
    assert out["status"] == "OK"
    assert {n: r["action"] for n, r in out["results"].items()} == {
        "a": "PLACED", "b": "PLACED", "c": "SKIPPED"}
    (o,) = stops(svc, "a")
    assert (o.side, o.quantity, o.stop_price, o.limit_price) == (Side.SELL, 1000, 31.50, 31.40)


def test_entry_stop_only_where_neither_symbol_is_held(svc):
    out = place(svc, "QQQ", "BUY", 505.0, 505.25)
    assert [n for n, r in out["results"].items() if r["action"] == "PLACED"] == ["c"]
    (o,) = stops(svc, "c")
    assert o.quantity * o.limit_price < 50_000


def test_move_needs_no_token_and_follows_the_shares_held(svc):
    place(svc, "PSQ", "SELL", 31.50, 31.40)
    svc.brokers["a"].set_position("PSQ", 1200)
    svc.settings.max_daily_commands = 1   # used up by placing; moving is free of it
    out = set_stops(svc, "PSQ", "SELL", 31.70, 31.60, move_only=True)
    assert [r["action"] for r in out["results"].values()] == ["MOVED", "MOVED", "SKIPPED"]
    (o,) = stops(svc, "a")
    assert (o.quantity, o.stop_price, o.limit_price) == (1200, 31.70, 31.60)
    again = set_stops(svc, "PSQ", "SELL", 31.70, 31.60, move_only=True)
    assert again["results"]["a"]["action"] == "UNCHANGED"


def test_move_never_adds_a_stop(svc):
    out = set_stops(svc, "PSQ", "SELL", 31.50, 31.40, move_only=True)
    assert out["status"] == "NOTHING_TO_DO"
    assert not stops(svc, "a")


def test_a_token_for_one_price_does_not_place_another(svc):
    with pytest.raises(ConfirmationRequired) as exc:
        set_stops(svc, "PSQ", "SELL", 31.50, 31.40)
    with pytest.raises(ConfirmationRequired):
        set_stops(svc, "PSQ", "SELL", 31.00, 30.90, confirm_token=exc.value.token)
    assert not stops(svc, "a")


@pytest.mark.parametrize("side,stop,limit,why", [
    ("SELL", 32.50, 32.40, "must be below"),      # already past: would trigger now
    ("BUY", 31.50, 31.60, "must be above"),
    ("SELL", 31.50, 31.60, "at or below its stop"),
    ("BUY", 33.00, 32.90, "at or above its stop"),
    ("SELL", 20.00, 19.90, "fat-finger"),
    ("HOLD", 31.50, 31.40, "BUY or SELL"),
    ("SELL", float("nan"), 31.40, "positive"),
])
def test_bad_stops_are_refused(svc, side, stop, limit, why):
    for move in (False, True):
        with pytest.raises(OrderValidationError, match=why):
            set_stops(svc, "PSQ", side, stop, limit, move_only=move)


def test_after_the_close_is_refused_and_premarket_is_not(svc):
    svc.settings.market_hours_guard = True
    evening = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)   # 5pm ET
    with pytest.raises(OrderValidationError, match="regular session is over"):
        set_stops(svc, "PSQ", "SELL", 31.50, 31.40, now=evening)
    morning = datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc)   # 8am ET
    assert place(svc, "PSQ", "SELL", 31.50, 31.40, now=morning)["status"] == "OK"


def test_shares_in_another_sell_are_not_sold_twice(svc):
    svc.brokers["a"].submit_limit_order("PSQ", Side.SELL, 400, 33.0)
    place(svc, "PSQ", "SELL", 31.50, 31.40)
    assert stops(svc, "a")[0].quantity == 600


def test_one_account_failing_leaves_the_others_done(svc):
    svc.brokers["a"].sim.reject_next = "no"
    out = place(svc, "PSQ", "SELL", 31.50, 31.40)
    assert out["status"] == "PARTIAL"
    assert out["results"]["a"]["action"] == "ERROR" and stops(svc, "b")


def test_other_buttons_leave_stops_alone(svc):
    place(svc, "PSQ", "SELL", 31.50, 31.40)
    limit = svc.brokers["a"].submit_limit_order("PSQ", Side.BUY, 1, 30.0)
    (stop,) = stops(svc, "a")
    with pytest.raises(OrderValidationError, match="is a stop"):
        change_order_price(svc, "a", stop.order_id, 31.0)
    change_all_order_prices(svc, {"PSQ": 30.5})
    assert svc.cancel_working_orders()["cancelled"] == 1
    assert not svc.brokers["a"].get_order_status(limit.order_id).state.is_open
    assert [o.order_id for o in stops(svc, "a")] == [stop.order_id]
    assert cancel_stops(svc, "PSQ", "SELL")["status"] == "OK"
    assert not stops(svc, "a") and not stops(svc, "b")


def test_go_flat_clears_the_exit_stop_and_sells(svc):
    place(svc, "PSQ", "SELL", 31.50, 31.40)
    for b in svc.brokers.values():
        b.sim.never_fill = False
    assert svc.execute(Command.GO_FLAT).status == "OK"
    assert not stops(svc, "a") and svc.brokers["a"].get_position("PSQ") is None


def test_go_short_keeps_its_exit_stop_but_not_entry_stops(svc):
    place(svc, "PSQ", "SELL", 31.50, 31.40)
    place(svc, "PSQ", "BUY", 33.0, 33.1)
    for b in svc.brokers.values():
        b.sim.never_fill = False
    svc.execute(Command.GO_SHORT)
    assert stops(svc, "a")
    assert not stops(svc, "c") and svc.brokers["c"].get_position("PSQ").quantity > 0


def test_ladder_will_not_spend_an_entry_stops_cash(svc):
    from trading.ladder import LadderExecutor
    place(svc, "QQQ", "BUY", 505.0, 505.25)
    out = LadderExecutor(svc.settings, svc.audit, "x").place(svc.brokers["c"], "PSQ", 31.0)
    assert not out.ok and "entry stop" in out.errors[0]


def test_simulated_stop_waits_for_its_price(settings):
    b = make_broker(settings, positions={"PSQ": 10})
    o = b.submit_stop_limit_order("PSQ", Side.SELL, 10, 31.50, 31.40)
    for _ in range(5):
        assert b.get_order_status(o.order_id).state is OrderState.WORKING
    b.set_quote("PSQ", 31.45, 31.47)
    for _ in range(5):
        b.get_order_status(o.order_id)
    assert b.get_order_status(o.order_id).state is OrderState.FILLED


def test_routes_confirm_then_place_move_and_cancel(svc):
    from trading.api import create_app
    auth = {"Authorization": "Bearer test-token"}
    body = {"symbol": "PSQ", "side": "SELL", "stop_price": 31.5, "limit_price": 31.4}
    with TestClient(create_app(svc.settings, svc)) as c:
        assert c.post("/api/stops", json=body).status_code == 401
        first = c.post("/api/stops", json=body, headers=auth)
        assert first.status_code == 409 and not stops(svc, "a")
        token = first.json()["confirm_token"]
        assert c.post("/api/stops", json={**body, "confirm_token": token},
                      headers=auth).status_code == 200
        moved = {**body, "stop_price": 31.6, "limit_price": 31.5, "move_only": True}
        assert c.post("/api/stops", json=moved, headers=auth).status_code == 200
        assert stops(svc, "a")[0].stop_price == 31.6
        assert c.post("/api/stops/cancel", json={"symbol": "PSQ", "side": "SELL"},
                      headers=auth).status_code == 200
        assert not stops(svc, "a")
        assert c.get("/stops.js").status_code == 200


# --- what goes to the brokers ---------------------------------------------


def test_schwab_stop_payloads(tmp_path):
    import json
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(201, headers={"Location": "https://x/orders/77"})

    b = broker_with(handler, tmp_path)
    b._account_hash = "HASH"
    order = b.submit_stop_limit_order("PSQ", Side.SELL, 700, 27.0, 26.9)
    b.replace_stop_limit_order(order, 710, 27.05, 26.95)
    assert seen[0][0] == "POST" and seen[1][:2] == ("PUT", "/trader/v1/accounts/HASH/orders/77")
    body = seen[1][2]
    assert body == {
        "orderType": "STOP_LIMIT", "session": "NORMAL", "duration": "DAY",
        "orderStrategyType": "SINGLE", "price": "26.95", "stopPrice": "27.05",
        "orderLegCollection": [{"instruction": "SELL", "quantity": 710,
                                "instrument": {"symbol": "PSQ", "assetType": "EQUITY"}}]}


def test_schwab_reads_a_stop_back():
    from trading.brokers.schwab import _parse_order
    o = _parse_order({"orderId": 1, "orderType": "STOP_LIMIT", "price": 26.9, "stopPrice": 27.0,
                      "quantity": 5, "status": "AWAITING_STOP_CONDITION",
                      "orderLegCollection": [{"instruction": "SELL",
                                              "instrument": {"symbol": "PSQ"}}]}, "s")
    assert o.is_stop and o.stop_price == 27.0 and o.state.is_open and o.to_dict()["is_stop"]
