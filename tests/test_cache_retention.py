"""`node/retention.py` purges closed orders nothing can read, and keeps every other.

Redis loaded 37,530 orders at start-up on 2026-12-26, growing ~15k a day, all held in
memory for good. Each case below is one order the purge must keep, beside the
control it must take.
"""

from __future__ import annotations

from types import SimpleNamespace

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import AccountId, PositionId, StrategyId, TradeId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node.retention import Retention, RetentionConfig, emptied, stale

INST = TestInstrumentProvider.btcusdt_binance()
ACCOUNT = AccountId("BINANCE-001")
HOUR = 3600 * 10**9
DAY = 24 * HOUR


def _book():
    cache = Cache()
    cache.add_instrument(INST)
    clock = TestClock()
    factory = OrderFactory(TraderId("T-001"), StrategyId("S-001"), clock)
    return cache, clock, factory


def _order(cache, factory):
    order = factory.limit(INST.id, OrderSide.BUY, Quantity.from_str("0.01"), Price.from_str("1"))
    cache.add_order(order)
    order.apply(TestEventStubs.order_submitted(order, account_id=ACCOUNT))
    order.apply(TestEventStubs.order_accepted(order, account_id=ACCOUNT))
    return order


def _cancelled(cache, factory, at: int):
    order = _order(cache, factory)
    order.apply(TestEventStubs.order_canceled(order, account_id=ACCOUNT, ts_event=at))
    cache.update_order(order)
    return order


def _filled(cache, factory, at: int, position_id: str):
    order = _order(cache, factory)
    fill = TestEventStubs.order_filled(
        order,
        INST,
        trade_id=TradeId(f"T-{order.client_order_id}"),
        position_id=PositionId(position_id),
        ts_event=at,
    )
    order.apply(fill)
    cache.update_order(order)
    cache.add_position_id(
        PositionId(position_id), INST.id.venue, order.client_order_id, order.strategy_id
    )
    return order, fill


def _shut(cache, factory, at: int, position_id: str):
    """A bought-and-sold position closed at `at`; returns its filled entry order."""
    entry, fill = _filled(cache, factory, at, position_id)
    position = Position(INST, fill)
    position.apply(
        TestEventStubs.order_filled(
            factory.limit(INST.id, OrderSide.SELL, Quantity.from_str("0.01"), Price.from_str("1")),
            INST,
            trade_id=TradeId(f"T-SELL-{position_id}"),
            position_id=PositionId(position_id),
            ts_event=at,
        )
    )
    cache.add_position(position, OmsType.NETTING)
    assert position.is_closed
    return entry


def test_only_closed_orders_nothing_holds_are_stale():
    """A cancel goes after an hour and a closed position's fills after a day; an open
    position's fill never, and a working order never."""
    cache, _, factory = _book()
    now = 10 * DAY
    old_cancel = _cancelled(cache, factory, now - 2 * DAY)
    new_cancel = _cancelled(cache, factory, now - HOUR // 2)
    working = _order(cache, factory)
    held_entry, fill = _filled(cache, factory, now - 3 * DAY, "P-OPEN")
    cache.add_position(Position(INST, fill), OmsType.NETTING)
    closed_entry, fill = _filled(cache, factory, now - 3 * DAY, "P-SHUT")
    shut = Position(INST, fill)
    sell = TestEventStubs.order_filled(
        factory.limit(INST.id, OrderSide.SELL, Quantity.from_str("0.01"), Price.from_str("1")),
        INST,
        trade_id=TradeId("T-SELL"),
        position_id=PositionId("P-SHUT"),
        ts_event=now - 2 * DAY,
    )
    shut.apply(sell)
    cache.add_position(shut, OmsType.NETTING)
    assert shut.is_closed

    two_hours = _cancelled(cache, factory, now - 2 * HOUR)
    recent_entry = _shut(cache, factory, now - 2 * HOUR, "P-RECENT")

    gone = {o.client_order_id for o in stale(cache, now, HOUR, DAY)}
    assert two_hours.client_order_id in gone
    assert recent_entry.client_order_id not in gone
    assert old_cancel.client_order_id in gone
    assert closed_entry.client_order_id in gone
    assert new_cancel.client_order_id not in gone
    assert working.client_order_id not in gone
    assert held_entry.client_order_id not in gone


def test_the_actor_takes_them_out_of_the_cache():
    """Through `purge_order` on the actor's own cache: a purge that returned a count and
    removed nothing would read as working."""
    cache, clock, factory = _book()
    old = _cancelled(cache, factory, 0)
    new = _cancelled(cache, factory, 2 * DAY - HOUR // 2)
    clock.set_time(2 * DAY)
    actor = SimpleNamespace(
        config=RetentionConfig(from_database=False),
        cache=cache,
        clock=clock,
        purged=0,
        log=SimpleNamespace(info=lambda message: None),
    )
    assert Retention.purge(actor) == 1
    assert cache.order(old.client_order_id) is None
    assert cache.order(new.client_order_id) is new
    assert Retention.purge(actor) == 0


def test_the_purge_has_a_switch_of_its_own(monkeypatch):
    """`CACHE_RETENTION_OFF` keeps every order, as before it existed; unset is the control."""
    from till_infinity.node import live

    monkeypatch.setenv("TRADING_STRATEGIES", "level_aware")
    monkeypatch.setenv("ALERTS_OFF", "1")
    assert "Retention" in {type(a).__name__ for a in live._actors()}
    monkeypatch.setenv("CACHE_RETENTION_OFF", "1")
    assert "Retention" not in {type(a).__name__ for a in live._actors()}


def test_a_closed_position_leaves_with_its_last_orders():
    """Kept without its orders, a closed position's instrument has positions and no orders,
    which fails the integrity check at every start. The open position on another
    instrument, its orders and its working order are the control."""
    import uuid

    from nautilus_trader.model.identifiers import Venue
    from test_cached_account_type import _server
    from test_retired_venue_cache import _Book, _cache, _restart

    shut_on = TestInstrumentProvider.default_fx_ccy("EUR/USD", Venue("BYBIT"))
    held_on = TestInstrumentProvider.default_fx_ccy("GBP/USD", Venue("BYBIT"))
    with _server() as where:
        trader = f"RETAIN-{uuid.uuid4().hex[:8]}"
        cache = _cache(where, trader)
        for instrument in (shut_on, held_on):
            cache.add_instrument(instrument)
        book = _Book(cache, trader, "Room-EURUSD_ROOM_BYBIT")
        shut, _ = book.position(shut_on, "P-SHUT", closed=True)
        held, held_orders = book.position(held_on, "P-HELD", closed=False)
        working = book.working(held_on)
        clock = TestClock()
        clock.set_time(2 * DAY)
        actor = SimpleNamespace(
            config=RetentionConfig(),
            cache=cache,
            clock=clock,
            purged=0,
            log=SimpleNamespace(info=lambda message: None),
        )
        assert Retention.purge(actor) == 2
        assert cache.position(shut.id) is None
        cache.dispose()

        after = _restart(where, trader)
        assert after.check_integrity(), "a closed position outlived its orders"
        assert after.position(shut.id) is None
        assert after.position(held.id).is_open
        kept = {o.client_order_id for o in held_orders} | {working.client_order_id}
        assert {o.client_order_id for o in after.orders()} == kept


def test_emptied_keeps_a_position_inside_the_wait():
    """A closed position goes only once past the filled wait with no order left; an open one
    never."""
    cache, _, factory = _book()
    now = 10 * DAY
    old = _shut(cache, factory, now - 2 * DAY, "P-OLD")
    new = _shut(cache, factory, now - HOUR, "P-NEW")
    kept = _shut(cache, factory, now - 2 * DAY, "P-KEPT")
    cache.update_position(cache.position(kept.position_id))
    _, fill = _filled(cache, factory, now - 3 * DAY, "P-OPEN")
    cache.add_position(Position(INST, fill), OmsType.NETTING)
    for order in (old, new):
        cache.update_position(cache.position(order.position_id))  # indexes it as closed
        cache.purge_order(order.client_order_id)
    assert {p.id.value for p in emptied(cache, now, DAY)} == {"P-OLD"}
