"""Binance refuses a `newClientOrderId` longer than 36 with -1100, so room's tagged ids,
`O-20261227-010544-001-BTCUSDT_ROM_1h_BINANCE-1` at 46, rejected every buy it placed."""

from __future__ import annotations

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.portfolio.portfolio import Portfolio

from till_infinity.node import desks


def _room_ids(monkeypatch, *, uuid: bool | None = None) -> list[str]:
    import msgspec

    monkeypatch.setenv("TRADING_VENUES", "BYBIT,BINANCE")
    monkeypatch.setenv("TRADING_STRATEGIES", "room")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE", "BTCUSDT")
    monkeypatch.setenv("TRADING_SYMBOLS_FOR_ROOM_BINANCE", "BTCUSDT")
    built, _ = desks.build("BINANCE", qualify=True)
    assert built
    ids = []
    for desk in built:
        config = desk.config
        if uuid is not None:
            fields = msgspec.structs.asdict(config)
            config = type(config)(**{**fields, "use_uuid_client_order_ids": uuid})
        strategy = type(desk)(config)
        clock, cache = TestClock(), Cache(database=None)
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        strategy.register(TraderId("TESTER-001"), portfolio, msgbus, cache, clock)
        strategy.order_factory.set_client_order_id_count(99_998)
        order = strategy.order_factory.market(
            strategy.config.instrument_id, OrderSide.BUY, Quantity.from_int(1)
        )
        ids.append(order.client_order_id.value)
    return ids


def test_a_room_desk_on_binance_sends_ids_binance_accepts(monkeypatch) -> None:
    ids = _room_ids(monkeypatch)
    assert max(map(len, ids)) <= desks.ORDER_ID_LIMIT["binance"], ids


def test_the_tagged_id_binance_refused_does_not_fit(monkeypatch) -> None:
    """The control: the tagged ids prod sent fail the same bound."""
    ids = _room_ids(monkeypatch, uuid=False)
    assert min(map(len, ids)) > desks.ORDER_ID_LIMIT["binance"], ids
