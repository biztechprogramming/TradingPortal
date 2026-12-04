"""Mutual-fund-only (PCRA) accounts: the FUND buttons show orders to enter
by hand, since Schwab's API cannot place mutual fund orders."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from trading.funds import FundPlanner
from trading.models import Command, Side
from trading.orchestrator import TradingService
from tests.conftest import make_broker, make_settings


def build(tmp_path, *, fund_cash=10_000.0, fund_positions=None, **overrides):
    settings = make_settings(tmp_path, **overrides)
    brokers = {
        "etf": make_broker(settings, "etf", cash=50_000.0),
        "pcra": make_broker(settings, "pcra", cash=fund_cash,
                            positions=fund_positions),
    }
    for b in brokers.values():
        b.set_quote("IVNQX", 40.0, 40.0)
        b.set_quote("SOPIX", 20.0, 20.0)
    svc = TradingService(settings, brokers=brokers)
    svc.set_fund_only("pcra", True)
    return svc, brokers["etf"], brokers["pcra"]


def steps(plan):
    [acct] = plan["accounts"]
    return [(s["action"], s["symbol"], s.get("dollars"), s.get("shares"))
            for s in acct["steps"]]


def test_etf_commands_skip_fund_accounts(tmp_path):
    svc, etf, pcra = build(tmp_path)
    result = svc.execute(Command.GO_SHORT)

    assert [r.broker for r in result.results] == ["etf"]
    assert result.status == "OK"
    assert etf.get_position("PSQ").quantity > 0
    assert pcra.submitted_orders == []


def test_fund_short_plans_a_buy_with_the_cash_and_places_nothing(tmp_path):
    svc, etf, pcra = build(tmp_path)
    plan = svc.fund_plan("short")

    assert plan["target"] == "SOPIX"
    # cash less the $25 buffer, whole dollars; 9975 / 20 = 498.75 shares
    assert steps(plan) == [("BUY", "SOPIX", 9_975, 498.75)]
    assert pcra.submitted_orders == [] and etf.submitted_orders == []


def test_fund_switch_sells_the_other_fund_and_notes_the_proceeds(tmp_path):
    svc, _, pcra = build(tmp_path, fund_cash=10.0, fund_positions={"IVNQX": 250.5})
    plan = svc.fund_plan("short")

    [(action, sym, dollars, shares)] = steps(plan)
    assert (action, sym, shares) == ("SELL", "IVNQX", 250.5)
    assert dollars > 0
    assert any("proceeds" in n for n in plan["accounts"][0]["notes"])


def test_fund_flat_sells_both_funds(tmp_path):
    svc, _, _ = build(tmp_path, fund_positions={"IVNQX": 10, "SOPIX": 20})
    plan = svc.fund_plan("flat")
    assert {(a, s) for a, s, _, _ in steps(plan)} == {("SELL", "IVNQX"), ("SELL", "SOPIX")}


def test_already_flat_and_too_little_cash(tmp_path):
    svc, _, _ = build(tmp_path, fund_cash=50.0)
    assert steps(svc.fund_plan("flat")) == []
    plan = svc.fund_plan("long")
    assert steps(plan) == []
    assert any("minimum" in n for n in plan["accounts"][0]["notes"])


def test_cutoff_is_flagged(tmp_path):
    svc, _, _ = build(tmp_path)
    planner = FundPlanner(svc.settings)
    # Friday 2026-12-04: 15:59 ET is before, 16:00 ET is after.
    before = planner.plan("long", svc.fund_brokers, datetime(2026, 12, 4, 20, 59, tzinfo=timezone.utc))
    after = planner.plan("long", svc.fund_brokers, datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc))
    assert not before["after_cutoff"] and after["after_cutoff"]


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



def test_summary_splits_etf_and_fund_accounts(tmp_path):
    svc, _, pcra = build(tmp_path, fund_positions={"SOPIX": 100, "SWGXX": 500})
    pcra.set_quote("SWGXX", 1.0, 1.0)
    g = svc.status()["combined"]["groups"]

    assert (g["etf"]["accounts"], g["funds"]["accounts"], g["all"]["accounts"]) == (1, 1, 2)
    assert g["funds"]["short_shares"] == 100
    # The SWGXX sweep is cash, not a position; account value counts it once.
    assert g["funds"]["positions_market_value"] == 100 * 20.0
    assert g["funds"]["account_value"] == 10_000 + 100 * 20.0 + 500
    assert g["all"]["account_value"] == g["etf"]["account_value"] + g["funds"]["account_value"]


def test_fund_account_cash_is_net_of_pending_fund_buys(tmp_path):
    from trading.models import Order, OrderState, Side

    svc, _, pcra = build(tmp_path)
    real = pcra.get_open_orders
    pending = Order(order_id="F1", symbol="SOPIX", side=Side.BUY, quantity=4_000.0,
                    limit_price=0.0, state=OrderState.WORKING, order_type="MARKET",
                    quantity_type="DOLLARS")
    pcra.get_open_orders = lambda: real() + [pending]

    status = svc.status()
    assert status["brokers"]["pcra"]["balances"]["cash_available"] == 6_000.0
    assert status["combined"]["groups"]["funds"]["cash_available"] == 6_000.0
    assert status["combined"]["groups"]["funds"]["account_value"] == 10_000.0


def test_ibkr_cash_is_net_of_working_buys(tmp_path):
    svc, etf, _ = build(tmp_path)
    etf.submit_limit_order("PSQ", Side.BUY, 100, 30.00)   # rests below the ask
    assert svc.status()["brokers"]["etf"]["balances"]["cash_available"] == 50_000.0

    svc2 = TradingService(svc.settings, brokers=dict(svc.brokers))
    etf.reserves_cash_for_buys = False                     # as IBKR
    assert svc2.status()["brokers"]["etf"]["balances"]["cash_available"] == 47_000.0
