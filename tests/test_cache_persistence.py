"""The SQL cache store, against real Nautilus objects rather than stand-ins.

A store tested with a hand-made object tests the hand-made object: the fields
that matter here - `Price`, `Quantity`, `Money`, an enum that stringifies to
"BUY" - are all Nautilus types whose shape is the thing most likely to be got
wrong. So the orders below come from `OrderFactory` and the positions from a
real fill.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import PositionId, StrategyId, TraderId
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node.persistence import SqlCacheStore


@pytest.fixture
def store(tmp_path):
    s = SqlCacheStore(tmp_path / "cache.db")
    yield s
    s.close()


@pytest.fixture
def factory():
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory

    return OrderFactory(
        trader_id=TraderId("TESTER-001"),
        strategy_id=StrategyId("S-001"),
        clock=TestClock(),
    )


def _order(factory, instrument):
    return factory.market(
        instrument_id=instrument.id,
        order_side=OrderSide.BUY,
        quantity=instrument.make_qty(Decimal("1")),
    )


def test_an_order_lands_in_columns_and_not_a_blob(store, factory):
    """The whole reason this is SQL and not `Cache.add(key, bytes)`: a column
    can be grouped, and a serialised order cannot."""
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    store.add_order(order)

    row = store.db.execute(
        "SELECT client_order_id, instrument_id, side, quantity, status FROM orders"
    ).fetchone()
    assert row[0] == str(order.client_order_id)
    assert row[1] == str(instrument.id)
    assert row[2] == "BUY"
    assert row[3] == pytest.approx(1.0)
    assert row[4] == "INITIALIZED"


def test_the_same_order_twice_updates_rather_than_duplicates(store, factory):
    """**An order is written on every event it has.** A market order that is
    submitted, accepted and filled arrives three times; three rows would make
    `COUNT(*)` a count of events wearing the name of a count of orders."""
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    store.add_order(order)
    order.apply(TestEventStubs.order_submitted(order))
    store.add_order(order)

    assert store.counts()["orders"] == 1
    status = store.db.execute("SELECT status FROM orders").fetchone()[0]
    assert status == "SUBMITTED", "the later write must win, not the earlier"


def test_a_position_records_what_it_opened_at(store, factory):
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId("P-1"))
    position = Position(instrument=instrument, fill=fill)
    store.add_position(position)

    row = store.db.execute(
        "SELECT position_id, instrument_id, side, quantity, is_open FROM positions"
    ).fetchone()
    assert row[0] == "P-1"
    assert row[1] == str(instrument.id)
    assert row[2] == "LONG"
    assert row[3] == pytest.approx(1.0)
    assert row[4] == 1


def test_a_general_object_keeps_its_kind_and_time(store):
    """`Cache.add(key, value)` is key-to-bytes. The two extra columns are what
    make a decision answerable - "how many decisions last Tuesday" is a query
    here and a full scan with a deserialiser anywhere else."""
    store.add("decision:1", b'{"p": 0.73}', kind="decision", ts=1_700_000_000)
    store.add("decision:2", b'{"p": 0.44}', kind="decision", ts=1_700_000_001)
    store.add("note:1", b"ping", kind="note", ts=1_700_000_002)

    assert store.load("decision:1") == b'{"p": 0.73}'
    n = store.db.execute("SELECT COUNT(*) FROM objects WHERE kind='decision'").fetchone()
    assert n[0] == 2


def test_a_reopened_store_keeps_what_was_written(tmp_path, factory):
    """The point of the exercise: survive the process that wrote it."""
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    first = SqlCacheStore(tmp_path / "cache.db")
    first.add_order(_order(factory, instrument))
    first.close()

    second = SqlCacheStore(tmp_path / "cache.db")
    assert second.counts()["orders"] == 1
    second.close()


def test_the_schema_is_created_under_a_path_that_does_not_exist(tmp_path):
    """`.data/cache/` will not exist on a fresh host, and an actor that raises
    in `on_start` takes the node down with it."""
    store = SqlCacheStore(tmp_path / "nowhere" / "deeper" / "cache.db")
    assert store.counts() == {"orders": 0, "positions": 0, "accounts": 0, "objects": 0}
    store.close()


# ---- the join between what was risked and what was made ----


def test_an_order_records_the_position_it_belongs_to(store, factory):
    """**The join this store existed without.** `risk_money` is a tag on the
    entry order and `realized_pnl` is on the position, so without a key
    between them `realised / risk_money` - an R, the only unit a rule can be
    judged in - is not computable from this store at all.
    """
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId("P-1"))
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(fill)
    store.add_order(order)

    row = store.db.execute("SELECT position_id FROM orders").fetchone()
    assert row[0] == "P-1", "the order does not name its position"


def test_a_position_records_the_orders_that_opened_and_closed_it(store, factory):
    """The reverse direction, so the join reads either way - and so an exit's
    order type is reachable from the position, which is the only handle on
    *why* a trade ended that this schema has."""
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId("P-2"))
    position = Position(instrument=instrument, fill=fill)
    store.add_position(position)

    row = store.db.execute("SELECT opening_order_id, closing_order_id FROM positions").fetchone()
    assert row[0] == str(order.client_order_id)
    assert row[1] is None, "an open position has not been closed by anything"


def test_the_two_sides_actually_join(store, factory):
    """Written separately, read back as one row. This is the query a rule's
    R comes from, so it is the thing to pin rather than either column."""
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = factory.market(
        instrument_id=instrument.id,
        order_side=OrderSide.BUY,
        quantity=instrument.make_qty(Decimal("1")),
        tags=["risk_money=250.0", "rule=breakout"],
    )
    fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId("P-3"))
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(fill)
    position = Position(instrument=instrument, fill=fill)

    store.add_order(order)
    store.add_position(position)

    row = store.db.execute(
        """SELECT o.tags, p.realized_pnl, p.position_id
             FROM orders o JOIN positions p ON o.position_id = p.position_id"""
    ).fetchone()
    assert row is not None, "the join found nothing, so an R cannot be computed"
    assert "risk_money=250.0" in row[0]
    assert row[2] == "P-3"


def test_the_whole_event_is_kept_beside_the_columns(store, factory):
    """The module docstring promised this and the writer passed a literal
    `None`, so every `raw` column was empty while the docstring said the
    schema's opinion about what matters could be survived."""
    import json

    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    order = _order(factory, instrument)
    store.add_order(order)

    row = store.db.execute("SELECT raw FROM orders").fetchone()
    assert row[0], "raw is empty, so nothing survives the schema"
    held = json.loads(row[0])
    assert held["client_order_id"] == str(order.client_order_id)


def test_an_object_that_will_not_serialise_does_not_stop_the_write(store):
    """A record that cannot be written must not take down the order it
    describes. This store records; it does not trade."""

    class Awkward:
        client_order_id = "O-1"
        venue_order_id = None
        instrument_id = "X.Y"
        strategy_id = None
        side = "BUY"
        order_type = "MARKET"
        quantity = 1.0
        filled_qty = 0.0
        avg_px = None
        status = "INITIALIZED"
        tags = ()
        position_id = None
        ts_init = 0
        ts_last = 0

        def to_dict(self):
            raise RuntimeError("not serialisable")

    store.add_order(Awkward())

    row = store.db.execute("SELECT client_order_id, raw FROM orders").fetchone()
    assert row[0] == "O-1", "the row was lost because its blob could not be built"
    assert row[1] is None


def test_orders_written_from_two_threads_at_once_are_all_kept(store, factory):
    """A Nautilus timer fires on a Rust thread, so a cancel made from one publishes its
    order event there while the event loop writes another. Unserialised, sqlite3 refused
    hundreds of 3,000 writes with "bad parameter or other API misuse", and each row kept
    its older state. Every write here must land and none may raise."""
    import threading

    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    halves = [[_order(factory, instrument) for _ in range(1500)] for _ in range(2)]
    start = threading.Barrier(2)
    failed: list[Exception] = []

    def write(orders) -> None:
        start.wait()
        for order in orders:
            try:
                store.add_order(order)
            except Exception as error:
                failed.append(error)

    threads = [threading.Thread(target=write, args=(half,)) for half in halves]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failed == []
    assert store.counts()["orders"] == 3000


def test_a_nautilus_timer_fires_off_the_thread_that_set_it():
    """Why the store needs a lock at all: if Nautilus ever runs timer callbacks on the
    thread that set them, the order events of a timed cancel come back to the loop and
    this fails, saying the lock is no longer what keeps writes apart."""
    import asyncio
    import threading
    from datetime import timedelta

    from nautilus_trader.common.component import LiveClock

    fired: set[int] = set()

    async def run() -> None:
        clock = LiveClock()
        clock.set_timer(
            "t", timedelta(milliseconds=20), callback=lambda _: fired.add(threading.get_ident())
        )
        await asyncio.sleep(0.3)
        clock.cancel_timers()

    asyncio.run(run())
    assert fired
    assert threading.get_ident() not in fired
