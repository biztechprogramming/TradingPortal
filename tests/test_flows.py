"""Deposits must never read as profit, however the values were obtained."""

from __future__ import annotations

import threading
from datetime import date, datetime

import pytest

from trading import orchestrator
from trading.backfill import PriceLookup, reconstruct_nav_series
from trading.brokers.schwab import SchwabBroker, _parse_transaction
from trading.brokers.simulated import ShadowBroker
from trading.flows import FlowStore, apply_flows, daily_flows, from_first_funded
from trading.funds import EASTERN
from trading.models import Transaction
from trading.orchestrator import TradingService
from trading.performance import NavPoint, return_index, time_weighted_return
from tests.conftest import make_broker, make_settings


def pt(day, nav, flow=0.0):
    return NavPoint(date=day, nav=nav, external_flow=flow)


def raw(kind, net, *items, description=""):
    return {"type": kind, "tradeDate": "2026-12-04T09:30:00+0000", "netAmount": net,
            "description": description,
            "transferItems": [
                {"instrument": {"assetType": a, "symbol": s}, "amount": q,
                 "cost": c, "price": p} for a, s, q, c, p in items]}


def test_sweeps_cancel_and_a_real_deposit_stays():
    cash = ("CURRENCY", "CURRENCY_USD", 0, 0, 0)
    txns = [_parse_transaction(raw("JOURNAL", net, cash))
            for net in (14047.22, -14047.22, 14047.22)]
    assert daily_flows(txns) == {"2026-12-04": 14047.22}
    assert daily_flows(txns[:2]) == {}


def test_a_money_fund_sweep_takes_its_sign_from_the_cost():
    txn = _parse_transaction(
        raw("TRADE", 500.0, ("CASH_EQUIVALENT", "SWGXX", 500.0, -500.0, 1.0)))
    assert (txn.quantity, txn.net_amount, txn.external_flow) == (500.0, -500.0, 0.0)


def test_a_system_transfer_is_money_moved_in():
    txn = _parse_transaction(
        raw("TRADE", 0.0, ("CASH_EQUIVALENT", "SWGXX", 5008.49, 5008.49, 1.0)))
    assert (txn.net_amount, txn.external_flow) == (0.0, 5008.49)


def test_a_flow_lands_on_the_first_value_that_includes_it():
    points = apply_flows(
        [pt("2026-12-03", 100), pt("2026-12-07", 210)], {"2026-12-04": 100.0})
    assert [p.external_flow for p in points] == [0.0, 100.0]
    assert time_weighted_return(points) == pytest.approx(10.0)
    assert return_index(points) == [100.0, pytest.approx(110.0)]


def test_flows_replace_what_a_reconstruction_had_and_never_double_it():
    points = apply_flows(
        [pt("2026-12-03", 100), pt("2026-12-04", 200, flow=100)], {"2026-12-04": 100.0})
    assert points[1].external_flow == 100.0


def test_a_flow_before_or_after_the_series_changes_nothing():
    points = [pt("2026-12-03", 100), pt("2026-12-04", 100)]
    assert apply_flows(points, {"2026-12-01": 5.0, "2026-12-09": 7.0}) == points


def test_empty_days_before_the_account_was_funded_are_dropped():
    points = [pt("2026-12-02", 0.02), pt("2026-12-03", 100), pt("2026-12-04", 0)]
    assert from_first_funded(points) == points[1:]
    assert from_first_funded(points[:1]) == []


def test_an_account_before_its_first_deposit_is_exactly_empty():
    series = reconstruct_nav_series(
        current_positions={}, current_cash=0.3, prices=PriceLookup(),
        transactions=[
            Transaction(date="2026-12-04", type="TRANSFER", net_amount=v, external_flow=v)
            for v in (0.1, 0.2)
        ] + [Transaction(date="2026-12-03", type="OTHER")],
        start=date(2026, 12, 1), end=date(2026, 12, 4))
    assert [p.nav for p in series] == [0.0, 0.3]


def test_store_keeps_flows_the_broker_no_longer_lists(tmp_path):
    store = FlowStore(tmp_path)
    assert store.get("a") is None
    assert store.update("a", {"2026-01-05": 10.0, "2026-06-05": 20.0}, date(2026, 1, 1))
    assert not store.update("a", {"2026-06-05": 20.0}, date(2026, 6, 1))
    assert store.update("a", {}, date(2026, 6, 1))        # a correction
    assert FlowStore(tmp_path).get("a") == {"2026-01-05": 10.0}


# --- through the service -----------------------------------------------------


def service(tmp_path, *names):
    s = make_settings(tmp_path)
    brokers = {n: make_broker(s, n, cash=1_000) for n in names}
    for broker in brokers.values():
        broker.broker_type = "schwab"
    return TradingService(s, brokers=brokers)


def at(monkeypatch, hour):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 4, hour, 30, tzinfo=EASTERN)
    monkeypatch.setattr(orchestrator, "datetime", Clock)


def test_a_deposit_into_a_measured_account_is_not_a_gain(tmp_path):
    svc = service(tmp_path, "schwab:1", "schwab:2")
    for name in svc.brokers:
        svc.nav.record(name, pt("2026-12-03", 100))
        svc.nav.record(name, pt("2026-12-04", 150 if name == "schwab:1" else 100))
    svc.brokers["schwab:1"].get_transactions = lambda start, end: [
        Transaction(date="2026-12-04", type="TRANSFER", net_amount=50, external_flow=50)]
    svc.backfiller.backfill = lambda *a, **k: 0

    combined = svc.performance()["combined"]
    assert [p["index"] for p in combined["series"]] == [100.0, 100.0]
    assert combined["series"][-1]["external_flow"] == 50


def test_fund_accounts_are_reported_apart(tmp_path):
    svc = service(tmp_path, "schwab:1", "schwab:2", "schwab:3")
    svc.fund_accounts.set("schwab:2", True)
    svc.status()
    kinds = {k["kind"]: k for k in svc.performance(backfill=False)["by_kind"]}
    assert kinds["etf"]["accounts"] == ["schwab:1", "schwab:3"]
    assert kinds["funds"]["accounts"] == ["schwab:2"]
    assert kinds["funds"]["current_nav"] == 1_000


def test_the_closing_value_replaces_the_first_reading(tmp_path, monkeypatch):
    svc = service(tmp_path, "schwab:1", "schwab:2")
    svc.fund_accounts.set("schwab:2", True)
    seen = {}
    for hour, cash in ((9, 1_000), (12, 1_100), (17, 1_200), (22, 1_300)):
        at(monkeypatch, hour)
        for broker in svc.brokers.values():
            broker.set_cash(cash)
        svc._account_reads.clear()
        svc.status()
        seen[hour] = [svc.nav.series(n)[-1].nav for n in ("schwab:1", "schwab:2")]
    assert seen == {9: [1_000, 1_000], 12: [1_000, 1_000], 17: [1_200, 1_200],
                    22: [1_200, 1_300]}       # only the funds publish at night


def test_dry_run_values_are_never_recorded(tmp_path):
    s = make_settings(tmp_path)
    shadow = ShadowBroker(make_broker(s, "schwab:1", cash=1_000), s)
    svc = TradingService(s, brokers={"schwab:1": shadow})
    svc.status()
    assert svc.nav.series("schwab:1") == []


def test_a_year_of_transactions_is_read_in_pieces_without_gaps(tmp_path):
    broker = SchwabBroker(make_settings(tmp_path))
    spans = []
    broker._transactions_between = lambda a, b: spans.append((a, b)) or []
    broker.get_transactions(date(2025, 12, 17), date(2026, 12, 24))
    broker.close()
    assert spans[0][0] == date(2025, 12, 17) and spans[-1][1] == date(2026, 12, 24)
    assert all((b - a).days < 180 for a, b in spans)
    assert all((n[0] - p[1]).days == 1 for p, n in zip(spans, spans[1:]))


def test_the_dashboard_does_not_wait_for_history(tmp_path):
    svc = service(tmp_path, "schwab:1")
    svc.nav.record("schwab:1", pt("2026-12-03", 100))
    asked, release = threading.Event(), threading.Event()
    svc.backfiller.backfill = lambda *a, **k: (asked.set(), release.wait(5))
    try:
        assert svc.performance(wait=False)["combined"]["current_nav"] == 100
        assert asked.wait(5)
    finally:
        release.set()


def test_accounts_share_one_price_download(tmp_path):
    svc = service(tmp_path, "schwab:1", "schwab:2")
    calls = []
    for broker in svc.brokers.values():
        broker.set_position("QQQ", 1, 500.0)
        broker.get_transactions = lambda start, end: []
        broker.get_price_history = lambda sym, a, b: calls.append(sym) or {"2026-12-01": 500.0}
        svc.backfiller.backfill(broker)
    assert calls == ["QQQ"]
