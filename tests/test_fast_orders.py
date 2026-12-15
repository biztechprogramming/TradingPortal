"""Getting orders in fast: shared quotes, no repeated reads, the dashboard
waits, and an unfilled chosen price moves toward the market."""

from __future__ import annotations

import threading
import time

from trading import priority
from trading.brokers.simulated import SimulationConfig
from trading.execution import ExecutionEngine, LegRequest, SharedQuotes
from trading.models import Command, Side
from trading.orchestrator import TradingService
from tests.conftest import make_broker, make_settings


def _settings(tmp_path, **kw):
    kw.setdefault("chase_interval_seconds", 0.01)
    kw.setdefault("order_fill_timeout_seconds", 2.0)
    return make_settings(tmp_path, health_check_interval_seconds=0, **kw)


class Counting:
    """Wraps a broker and counts calls by method name."""

    def __init__(self, broker):
        self._b = broker
        self.calls: dict[str, int] = {}

    def __getattr__(self, name):
        attr = getattr(self._b, name)
        if not callable(attr):
            return attr

        def counted(*a, **k):
            self.calls[name] = self.calls.get(name, 0) + 1
            return attr(*a, **k)
        return counted


# --- 1. one quote per symbol, shared by every account ------------------------

def test_accounts_share_one_quote(tmp_path, audit):
    s = _settings(tmp_path)
    shared = SharedQuotes(ttl=5.0)
    a, b = Counting(make_broker(s, "a")), Counting(make_broker(s, "b"))
    for broker in (a, b):
        ExecutionEngine(s, audit, "c1", shared_quotes=shared).fresh_quote(broker, "PSQ")
    assert a.calls.get("get_quote", 0) + b.calls.get("get_quote", 0) == 1


def test_go_flat_across_accounts_fetches_each_quote_once(tmp_path):
    s = _settings(tmp_path)
    brokers = {n: Counting(make_broker(s, n, positions={"PSQ": 100}))
               for n in ("a", "b", "c")}
    svc = TradingService(s, brokers=brokers)          # type: ignore[arg-type]
    result = svc.execute(Command.GO_FLAT)
    assert all(r.ok for r in result.results), [r.errors for r in result.results]
    psq_quotes = sum(b.calls.get("get_quote", 0) for b in brokers.values())
    # one prefetch per symbol, plus at most a refresh per second of trading
    assert psq_quotes <= 4


# --- 2. read once, in parallel, then sell -----------------------------------

def test_go_flat_does_not_read_holdings_twice(tmp_path):
    s = _settings(tmp_path)
    b = Counting(make_broker(s, "a", positions={"PSQ": 100}))
    svc = TradingService(s, brokers={"a": b})          # type: ignore[arg-type]
    r = svc.execute(Command.GO_FLAT).results[0]
    assert r.ok, r.errors
    # one pre-command read and one post-command read; no extra lookups
    assert b.calls.get("get_positions") == 2
    assert "get_position" not in b.calls
    assert b.calls.get("get_open_orders_for", 0) == 2


def test_holdings_are_reread_after_cancelling_a_working_order(tmp_path):
    s = _settings(tmp_path)
    raw = make_broker(s, "a", positions={"PSQ": 100})
    raw.submit_limit_order("PSQ", Side.SELL, 100, 40.00)   # far above: rests
    b = Counting(raw)
    svc = TradingService(s, brokers={"a": b})          # type: ignore[arg-type]
    r = svc.execute(Command.GO_FLAT).results[0]
    assert r.ok, r.errors
    assert b.calls.get("get_position", 0) >= 1        # fresh after the cancel


# --- 3. the dashboard waits while a command trades ---------------------------

def test_dashboard_reads_wait_for_order_work():
    released = threading.Event()
    done = []

    def dashboard():
        priority.wait_turn(max_wait=5.0)
        done.append(released.is_set())

    with priority.trading():
        priority.wait_turn()                 # order work itself never waits
        t = threading.Thread(target=dashboard)
        t.start()
        time.sleep(0.1)
        assert done == []                    # still held
        released.set()
    t.join(2.0)
    assert done == [True]


def test_dashboard_wait_is_bounded():
    with priority.trading():
        t0 = time.monotonic()
        out = []
        t = threading.Thread(target=lambda: out.append(priority.wait_turn(0.05)))
        t.start()
        t.join(2.0)
        assert out == [None] and time.monotonic() - t0 < 1.0


def test_pool_threads_carry_the_mark():
    with priority.trading():
        fn = priority.carry(lambda: priority._marked())
        out = []
        t = threading.Thread(target=lambda: out.append(fn()))
        t.start()
        t.join()
    assert out == [True]


# --- 4. an unfilled chosen price moves only if you tick CHASE ---------------------

def test_unfilled_sell_steps_down_to_the_bid_and_fills(tmp_path):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 5.0})
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=27.27, psq_ask=27.28)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 27.31},
                    chase=["PSQ"]).results[0]
    assert r.ok, r.errors
    (fill,) = r.fills
    assert fill.complete and fill.average_price == 27.27
    assert b.get_position("PSQ") is None or b.get_position("PSQ").quantity == 0


def test_chase_never_goes_past_the_limit_you_set(tmp_path):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 3.0})
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=27.00, psq_ask=27.01)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 27.31},
                    chase=["PSQ"]).results[0]
    assert r.ok, r.errors
    working = [o for o in b._orders.values() if o.state.is_open]
    assert [o.limit_price for o in working] == [27.28]   # 3 cents, no further
    assert "working at $27.28" in " ".join(r.warnings)
    assert b.get_position("PSQ").quantity == 100


def test_chase_steps_a_tick_when_the_bid_has_not_moved(tmp_path, audit):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 5.0})
    b = make_broker(s, "a", positions={"PSQ": 100},
                    sim=SimulationConfig(never_fill=True),
                    psq_bid=27.31, psq_ask=27.32)
    engine = ExecutionEngine(s, audit, "c1")
    fill = engine.place_resting_leg(b, LegRequest(
        symbol="PSQ", side=Side.SELL, quantity=100, position_quantity=100,
        fixed_limit=27.31, chase=True))
    prices = [p for _, p in b.replaced_orders]
    assert prices == [27.30, 27.29, 27.28, 27.27, 27.26]
    assert fill.working_limit == 27.26


def test_buy_chase_stops_when_the_budget_runs_out(tmp_path, audit):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"QQQ": 10.0})
    b = make_broker(s, "a", sim=SimulationConfig(never_fill=True),
                    qqq_bid=500.00, qqq_ask=500.04)
    engine = ExecutionEngine(s, audit, "c1")
    fill = engine.place_resting_leg(b, LegRequest(
        symbol="QQQ", side=Side.BUY, quantity=10, budget=10 * 500.04,
        fixed_limit=500.00, chase=True))
    # straight to the ask; a cent more would not fit the budget
    assert [p for _, p in b.replaced_orders] == [500.04]
    assert fill.working_limit == 500.04
    assert "cash budget" in " ".join(fill.notes)


def test_chase_off_places_your_price_exactly(tmp_path):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 0.0})
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=27.27, psq_ask=27.28)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 27.31}).results[0]
    assert r.ok, r.errors
    assert [o.limit_price for o in b._orders.values()] == [27.31]


def test_without_the_chase_box_your_price_never_moves(tmp_path, audit):
    # 2026-12-15: a GO FLAT at 28.78 was moved to 28.73 without being asked.
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 5.0})
    b = make_broker(s, "a", positions={"PSQ": 100},
                    sim=SimulationConfig(never_fill=True),
                    psq_bid=28.72, psq_ask=28.73)
    engine = ExecutionEngine(s, audit, "c1")
    fill = engine.place_resting_leg(b, LegRequest(
        symbol="PSQ", side=Side.SELL, quantity=100, position_quantity=100,
        fixed_limit=28.78))
    assert b.replaced_orders == []
    assert fill.working_limit == 28.78


def test_go_flat_without_chase_places_your_price_exactly(tmp_path):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 5.0})
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=28.72, psq_ask=28.73)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 28.78}).results[0]
    assert r.ok, r.errors
    assert [o.limit_price for o in b._orders.values()] == [28.78]


def test_chase_box_for_one_symbol_does_not_chase_the_other(tmp_path):
    s = _settings(tmp_path, chase_max_ticks_by_symbol={"PSQ": 5.0})
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=28.72, psq_ask=28.73)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 28.78},
                    chase=["QQQ"]).results[0]
    assert r.ok, r.errors
    assert [o.limit_price for o in b._orders.values()] == [28.78]
