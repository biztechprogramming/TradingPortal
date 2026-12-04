"""Mutual-fund-only (PCRA) accounts: their own buttons, their own funds."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from trading.brokers.schwab import build_fund_order_payload
from trading.brokers.simulated import SimulationConfig
from trading.errors import MarketClosed
from trading.funds import check_fund_hours
from trading.models import Command, Exposure, Side
from trading.orchestrator import TradingService
from tests.conftest import make_broker, make_settings


def build(tmp_path, *, fund_cash=10_000.0, fund_positions=None, **overrides):
    settings = make_settings(tmp_path, **overrides)
    brokers = {
        "etf": make_broker(settings, "etf", cash=50_000.0),
        "pcra": make_broker(settings, "pcra", cash=fund_cash,
                            positions=fund_positions),
    }
    svc = TradingService(settings, brokers=brokers)
    svc.set_fund_only("pcra", True)
    return svc, brokers["etf"], brokers["pcra"]


def test_etf_commands_skip_fund_accounts(tmp_path):
    svc, etf, pcra = build(tmp_path)
    result = svc.execute(Command.GO_SHORT)

    assert [r.broker for r in result.results] == ["etf"]
    assert result.status == "OK"
    assert etf.get_position("PSQ").quantity > 0
    assert pcra.submitted_orders == []


def test_fund_short_buys_the_short_fund_with_the_cash(tmp_path):
    svc, etf, pcra = build(tmp_path)
    result = svc.execute(Command.FUND_SHORT)

    assert [r.broker for r in result.results] == ["pcra"]
    assert result.status == "OK", result.to_dict()
    assert etf.submitted_orders == []
    [order] = pcra.get_open_orders()
    assert (order.symbol, order.side, order.quantity_type) == ("SOPIX", Side.BUY, "DOLLARS")
    assert order.quantity == 10_000 - 25      # cash less the buffer, whole dollars
    assert result.results[0].orders[0]["symbol"] == "SOPIX"


def test_fund_switch_sells_the_other_fund_and_waits_for_proceeds(tmp_path):
    svc, _, pcra = build(tmp_path, fund_cash=10.0, fund_positions={"IVNQX": 250.5})
    result = svc.execute(Command.FUND_SHORT)

    r = result.results[0]
    assert r.ok, r.errors
    assert r.exposure_before is Exposure.LONG
    [sell] = pcra.get_open_orders()
    assert (sell.symbol, sell.side, sell.quantity, sell.quantity_type) == (
        "IVNQX", Side.SELL, 250.5, "ALL_SHARES")
    assert any("sale proceeds arrive" in w for w in r.warnings)

    # Tonight's NAV fills the sale; pressing again tomorrow buys SOPIX.
    pcra.price_funds({"IVNQX": 40.0})
    result = svc.execute(Command.FUND_SHORT, force=True)
    [buy] = pcra.get_open_orders()
    assert (buy.symbol, buy.side) == ("SOPIX", Side.BUY)
    assert buy.quantity == int(10 + 250.5 * 40.0 - 25)


def test_pending_buy_of_the_target_fund_is_left_alone(tmp_path):
    svc, _, pcra = build(tmp_path)
    first = pcra.submit_fund_order("SOPIX", Side.BUY, dollars=5_000)
    stale = pcra.submit_fund_order("IVNQX", Side.BUY, dollars=1_000)

    result = svc.execute(Command.FUND_SHORT)

    r = result.results[0]
    assert r.ok, r.errors
    assert [o.order_id for o in pcra.get_open_orders()] == [first.order_id]
    assert stale.order_id in pcra.cancelled_orders
    assert any("left pending" in w for w in r.warnings)


def test_fund_flat_sells_both_funds(tmp_path):
    svc, _, pcra = build(tmp_path, fund_positions={"IVNQX": 10, "SOPIX": 20})
    result = svc.execute(Command.FUND_FLAT)

    assert result.status == "OK"
    sells = {(o.symbol, o.side) for o in pcra.get_open_orders()}
    assert sells == {("IVNQX", Side.SELL), ("SOPIX", Side.SELL)}


def test_a_broker_rejection_is_reported(tmp_path):
    svc, _, pcra = build(tmp_path)
    pcra.sim = SimulationConfig(reject_next="DO0857|No trades are currently allowed")
    result = svc.execute(Command.FUND_LONG)

    assert result.status == "FAILED"
    assert "No trades are currently allowed" in result.results[0].errors[0]


def test_fund_commands_take_no_limit(tmp_path):
    svc, _, _ = build(tmp_path)
    with pytest.raises(Exception, match="no limit price"):
        svc.execute(Command.FUND_LONG, limit_prices={"QQQ": 500})


def test_fund_only_marks_persist_and_show_on_status(tmp_path):
    svc, _, _ = build(tmp_path)
    again = TradingService(svc.settings, brokers=dict(svc.brokers))
    assert again.fund_accounts.names() == {"pcra"}
    status = again.status()
    assert status["brokers"]["pcra"]["fund_only"] is True
    assert status["brokers"]["etf"]["fund_only"] is False

    again.set_fund_only("pcra", False)
    assert again.fund_brokers == {}
    with pytest.raises(Exception, match="unknown account"):
        again.set_fund_only("nope", True)


def test_fund_orders_close_at_the_cutoff(tmp_path):
    s = make_settings(tmp_path, market_hours_guard=True)
    # Friday 2026-12-04: 15:59 ET is in, 16:00 ET is out, Saturday is out.
    check_fund_hours(s, datetime(2026, 12, 4, 20, 59, tzinfo=timezone.utc))
    with pytest.raises(MarketClosed, match="16:00"):
        check_fund_hours(s, datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc))
    with pytest.raises(MarketClosed, match="trading days"):
        check_fund_hours(s, datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc))


def test_schwab_fund_payloads():
    # Schwab's API takes only EQUITY instruments in SHARES.
    buy = build_fund_order_payload("sopix", Side.BUY, 123)
    leg = buy["orderLegCollection"][0]
    assert buy["orderType"] == "MARKET" and "price" not in buy
    assert leg == {"instruction": "BUY", "quantity": 123,
                   "instrument": {"symbol": "SOPIX", "assetType": "EQUITY"}}
    sell = build_fund_order_payload("IVNQX", Side.SELL, 12.3456)
    assert sell["orderLegCollection"][0]["quantity"] == 12.346
    with pytest.raises(ValueError):
        build_fund_order_payload("SOPIX", Side.BUY, 0)


def test_schwab_fund_buy_is_sized_in_whole_shares_off_the_nav(monkeypatch):
    from trading.brokers import schwab as S

    sent = {}

    class Resp:
        headers = {"Location": "/orders/42"}

    broker = S.SchwabBroker.__new__(S.SchwabBroker)
    broker._account_hash = "H"
    broker.name = "schwab:x"
    monkeypatch.setattr(broker, "get_fund_nav", lambda sym: 20.0, raising=False)
    monkeypatch.setattr(broker, "_request",
                        lambda m, path, json_body=None, **k: sent.update(body=json_body) or Resp(),
                        raising=False)
    order = broker.submit_fund_order("SOPIX", Side.BUY, dollars=10_000)
    # 10000 / (20 * 1.03) = 485.4 -> 485 whole shares
    assert sent["body"]["orderLegCollection"][0]["quantity"] == 485
    assert (order.order_id, order.quantity, order.quantity_type) == ("42", 485, "SHARES")
