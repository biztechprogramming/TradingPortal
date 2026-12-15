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


# --- 4. a chosen price is never moved ---------------------------------------

def test_your_price_is_placed_exactly_and_never_moved(tmp_path, audit):
    s = _settings(tmp_path)
    b = make_broker(s, "a", positions={"PSQ": 100},
                    sim=SimulationConfig(never_fill=True),
                    psq_bid=28.72, psq_ask=28.73)
    engine = ExecutionEngine(s, audit, "c1")
    fill = engine.place_resting_leg(b, LegRequest(
        symbol="PSQ", side=Side.SELL, quantity=100, position_quantity=100,
        fixed_limit=28.78))
    assert b.replaced_orders == []
    assert [o.limit_price for o in b._orders.values()] == [28.78]
    assert fill.working_limit == 28.78


def test_go_flat_places_your_price_exactly(tmp_path):
    s = _settings(tmp_path)
    b = make_broker(s, "a", positions={"PSQ": 100}, psq_bid=27.27, psq_ask=27.28)
    svc = TradingService(s, brokers={"a": b})
    r = svc.execute(Command.GO_FLAT, limit_prices={"PSQ": 27.31}).results[0]
    assert r.ok, r.errors
    assert [o.limit_price for o in b._orders.values()] == [27.31]
