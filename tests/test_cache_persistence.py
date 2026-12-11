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
