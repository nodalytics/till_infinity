"""`node/retired_venues.py` deletes what a venue the node no longer runs left in Redis.

Nautilus checks the cache at every start and logged ~200 integrity errors for what Deriv
left: closed positions whose orders retention purged, and order-to-position index entries
whose order was gone. A running venue's positions and orders are the control."""

from __future__ import annotations

import uuid

import msgspec
from nautilus_trader.cache.cache import Cache
from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.cache.database import CacheDatabaseAdapter
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.config import DatabaseConfig, pyo3_config_json
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import (
    AccountId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
    Venue,
)
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from test_cached_account_type import _server

from till_infinity.node import retired_venues

DERIV = TestInstrumentProvider.default_fx_ccy("EUR/USD", Venue("DERIV"))
BYBIT = TestInstrumentProvider.default_fx_ccy("EUR/USD", Venue("BYBIT"))


def _config(where: str) -> CacheConfig:
    host, _, port = where.partition(":")
    return CacheConfig(
        database=DatabaseConfig(type="redis", host=host, port=int(port)),
        flush_on_start=False,
        use_instance_id=False,
    )


def _cache(where: str, trader: str) -> Cache:
    serializer = MsgSpecSerializer(encoding=msgspec.msgpack, timestamps_as_str=True)
    adapter = CacheDatabaseAdapter(TraderId(trader), UUID4(), serializer, _config(where))
    return Cache(database=adapter)


def _restart(where: str, trader: str) -> Cache:
    """What `ExecutionEngine.load_cache` reads at start."""
    cache = _cache(where, trader)
    cache.cache_currencies()
    cache.cache_instruments()
    cache.cache_orders()
    cache.cache_positions()
    cache.build_index()
    return cache


class _Book:
    def __init__(self, cache: Cache, trader: str) -> None:
        self.cache = cache
        self.factory = OrderFactory(TraderId(trader), StrategyId("S-001"), TestClock())

    def working(self, instrument):
        order = self.factory.limit(
            instrument.id, OrderSide.BUY, Quantity.from_int(1000), Price.from_str("1.00000")
        )
        self.cache.add_order(order)
        account = AccountId(f"{instrument.id.venue}-001")
        for event in (TestEventStubs.order_submitted, TestEventStubs.order_accepted):
            order.apply(event(order, account_id=account))
            self.cache.update_order(order)
        return order

    def fill(self, instrument, side, position_id: str):
        order = self.factory.market(instrument.id, side, Quantity.from_int(1000))
        self.cache.add_order(order)
        account = AccountId(f"{instrument.id.venue}-001")
        for event in (TestEventStubs.order_submitted, TestEventStubs.order_accepted):
            order.apply(event(order, account_id=account))
            self.cache.update_order(order)
        fill = TestEventStubs.order_filled(
            order,
            instrument,
            trade_id=TradeId(f"T-{order.client_order_id}"),
            position_id=PositionId(position_id),
            account_id=account,
        )
        order.apply(fill)
        self.cache.update_order(order)
        self.cache.add_position_id(
            PositionId(position_id), instrument.id.venue, order.client_order_id, order.strategy_id
        )
        return order, fill

    def position(self, instrument, position_id: str, *, closed: bool):
        entry, fill = self.fill(instrument, OrderSide.BUY, position_id)
        position = Position(instrument, fill)
        self.cache.add_position(position, OmsType.NETTING)
        orders = [entry]
        if closed:
            exit_, fill = self.fill(instrument, OrderSide.SELL, position_id)
            position.apply(fill)
            self.cache.update_position(position)
            orders.append(exit_)
        return position, orders


def _seed(where: str, trader: str) -> dict:
    """Deriv as production left it: a closed position whose orders retention purged, one
    whose order key is gone beside its index entry, an open position and a working order;
    Bybit with a closed position, an open one and a working order."""
    cache = _cache(where, trader)
    cache.add_instrument(DERIV)
    cache.add_instrument(BYBIT)
    book = _Book(cache, trader)
    _, purged = book.position(DERIV, "P-DERIV-PURGED", closed=True)
    for order in purged:
        cache.purge_order(order.client_order_id, purge_from_database=True)
    _, lost = book.position(DERIV, "P-DERIV-LOST", closed=True)
    seeded = {
        "deriv_open": book.position(DERIV, "P-DERIV-OPEN", closed=False)[0].id,
        "deriv_working": book.working(DERIV).client_order_id,
        "bybit_closed": book.position(BYBIT, "P-BYBIT-SHUT", closed=True)[0].id,
        "bybit_open": book.position(BYBIT, "P-BYBIT-OPEN", closed=False)[0].id,
        "bybit_working": book.working(BYBIT).client_order_id,
    }
    cache.dispose()  # closing the adapter drains its queued writes
    backing = nautilus_pyo3.RedisCacheDatabase(
        trader_id=nautilus_pyo3.TraderId(trader),
        instance_id=nautilus_pyo3.UUID4.from_str(UUID4().value),
        config_json=pyo3_config_json(_config(where)),
    )
    backing.delete(f"orders:{lost[0].client_order_id.value}", None)
    backing.close()
    return seeded


def test_a_retired_venue_leaves_nothing_and_a_running_one_is_untouched():
    """Without it every start logs the errors again; dropping by state rather than by venue
    would take Bybit's open position and working order with them."""
    with _server() as where:
        trader = f"RETIRED-{uuid.uuid4().hex[:8]}"
        seeded = _seed(where, trader)
        cache = _restart(where, trader)
        assert not cache.check_integrity(), "the stale state does not fail the check"
        bybit_orders = {
            o.client_order_id for o in cache.orders() if o.instrument_id.venue == BYBIT.id.venue
        }
        bybit_positions = {
            p.id for p in cache.positions() if p.instrument_id.venue == BYBIT.id.venue
        }

        said: list[str] = []
        positions, _, dangling = retired_venues.drop(
            cache, trader, _config(where), {"BYBIT"}, said.append
        )

        assert {p.id.value for p in positions} == {
            "P-DERIV-PURGED",
            "P-DERIV-LOST",
            "P-DERIV-OPEN",
        }
        assert len(dangling) == 1
        assert cache.check_integrity()
        after = _restart(where, trader)
        assert after.check_integrity(), "the next start still reads the Deriv entries"
        for reloaded in (cache, after):
            assert not [p for p in reloaded.positions() if p.instrument_id.venue == DERIV.id.venue]
            assert not [o for o in reloaded.orders() if o.instrument_id.venue == DERIV.id.venue]
            assert {p.id for p in reloaded.positions()} == bybit_positions
            assert {o.client_order_id for o in reloaded.orders()} == bybit_orders
            assert reloaded.position(seeded["bybit_open"]).is_open
            assert reloaded.order(seeded["bybit_working"]).is_open
        opened = [line for line in said if str(seeded["deriv_open"]) in line]
        assert len(opened) == 1
        assert "LONG 1000 EUR/USD.DERIV" in opened[0]
        assert any(str(seeded["deriv_working"]) in line for line in said)
        assert not any("EUR/USD.BYBIT" in line for line in said)


def test_a_venue_still_named_keeps_everything():
    """Naming Deriv again keeps its positions: what is dropped follows the names, not the
    state, so an open position is never lost to a venue that is only refused for a deploy."""
    with _server() as where:
        trader = f"RETIRED-{uuid.uuid4().hex[:8]}"
        _seed(where, trader)
        cache = _restart(where, trader)
        before = {p.id for p in cache.positions()}
        said: list[str] = []
        positions, orders, _ = retired_venues.drop(
            cache, trader, _config(where), {"BYBIT", "DERIV"}, said.append
        )
        assert positions == []
        assert orders == []
        assert said == []
        assert {p.id for p in _restart(where, trader).positions()} == before


def test_the_live_node_runs_it_with_every_named_venue(monkeypatch):
    """`live.build` wires it, and passes the venues named rather than those connected."""
    import asyncio

    from till_infinity.node import live

    calls: list = []
    monkeypatch.setattr(retired_venues, "drop", lambda *args: calls.append(args))
    monkeypatch.setenv("TRADING_VENUES", "BINANCE")
    monkeypatch.setenv("TRADING_BINANCE_API_KEY", "placeholder-not-a-real-key")
    monkeypatch.setenv("TRADING_BINANCE_API_SECRET", "placeholder-not-a-real-secret")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE", "ETHUSDT-PERP")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.delenv("TRADING_CACHE_REDIS", raising=False)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = live.build()
    try:
        assert len(calls) == 1
        cache, trader, _, named, _ = calls[0]
        assert cache is node.cache
        assert trader == node.trader_id.value
        assert named == {"BINANCE"}
    finally:
        node.dispose()
        loop.close()
