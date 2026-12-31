"""One long per coin across venues: Bybit's desk and Binance's each check only their own
markets, so on 2026-12-31 both bought ZK at 07:03 and 07:05. `coin_held` sees the coin on
any market of any venue; room passes on it only with `TRADING_ROOM_ONE_BET_PER_COIN` on."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, TraderId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.risk.overlap import coin_held
from till_infinity.strategies.room.room import Room

BYBIT_ROOM = StrategyId("Room-BTCUSDT_SPOT_ROM_1h_BYBIT")
BINANCE_ROOM = StrategyId("Room-BTCUSDT_ROM_1h_BINANCE")
ZK_BINANCE_PERP = InstrumentId.from_str("ZKUSDT-PERP.BINANCEFUT")
ZK_BYBIT_PERP = InstrumentId.from_str("ZKUSDT-LINEAR.BYBIT")


def _cache(instrument: InstrumentId, side: OrderSide, reduce_only: bool = False) -> Cache:
    """An order resting for Binance's desk, as its 07:05 ZK entry did."""
    cache = Cache(database=None)
    factory = OrderFactory(TraderId("TESTER-001"), BINANCE_ROOM, TestClock())
    order = factory.limit(
        instrument, side, Quantity.from_str("1213"), Price.from_str("0.0300"),
        reduce_only=reduce_only,
    )  # fmt: skip
    cache.add_order(order)
    return cache


def test_a_coin_another_desk_is_entering_on_another_venue_is_held():
    """Binance's perp entry holds ZK against Bybit's long, whatever the market's spelling."""
    held = coin_held(_cache(ZK_BINANCE_PERP, OrderSide.BUY), ZK_BYBIT_PERP, 1, BYBIT_ROOM)
    assert held == f"{BINANCE_ROOM} on {ZK_BINANCE_PERP}"


@pytest.mark.parametrize(
    ("instrument", "side", "reduce_only", "me"),
    [
        (InstrumentId.from_str("IMXUSDT-PERP.BINANCEFUT"), OrderSide.BUY, False, BYBIT_ROOM),
        (ZK_BINANCE_PERP, OrderSide.SELL, False, BYBIT_ROOM),
        (ZK_BINANCE_PERP, OrderSide.SELL, True, BYBIT_ROOM),
        (ZK_BINANCE_PERP, OrderSide.BUY, False, BINANCE_ROOM),
    ],
    ids=["another-coin", "the-other-side", "a-stop", "the-desk-s-own"],
)
def test_what_does_not_hold_the_coin(instrument, side, reduce_only, me):
    """The controls: another coin, the short side, a stop, and the asking desk's own order."""
    assert coin_held(_cache(instrument, side, reduce_only), ZK_BYBIT_PERP, 1, me) is None


def _room(on: bool, cache: Cache) -> SimpleNamespace:
    logged: list[str] = []
    return SimpleNamespace(
        cache=cache, id=BYBIT_ROOM, one_bet_per_coin=on, counts={},
        log=SimpleNamespace(info=logged.append), logged=logged,
    )  # fmt: skip


def test_on_the_later_desk_passes_and_off_it_buys_and_counts():
    """On, Bybit's long is passed over naming who holds ZK; off, it is bought (no reason),
    counted `coin_would_rest` and logged, the forward record of what the switch would do."""
    on = _room(True, _cache(ZK_BINANCE_PERP, OrderSide.BUY))
    why = Room._coin_elsewhere(on, ZK_BYBIT_PERP, "ZKUSDT", "A")
    assert why == f"{BINANCE_ROOM} on {ZK_BINANCE_PERP} already holds this coin"
    assert on.counts == {"coin_rest": 1}

    off = _room(False, _cache(ZK_BINANCE_PERP, OrderSide.BUY))
    assert Room._coin_elsewhere(off, ZK_BYBIT_PERP, "ZKUSDT", "A") == ""
    assert off.counts == {"coin_would_rest": 1}
    assert "would rest" in off.logged[0]


def test_unset_the_switch_is_off(monkeypatch):
    from till_infinity.strategies.room._settings import one_bet_per_coin

    monkeypatch.delenv("TRADING_ROOM_ONE_BET_PER_COIN", raising=False)
    assert one_bet_per_coin() is False
    monkeypatch.setenv("TRADING_ROOM_ONE_BET_PER_COIN", "1")
    assert one_bet_per_coin() is True


def test_the_public_card_names_no_desk_or_market():
    """The refusal names the holding desk and market for the log; the signals channel is
    public, so its card says only that another rule holds the coin."""
    from till_infinity.strategies.room import _signal

    on = _room(True, _cache(ZK_BINANCE_PERP, OrderSide.BUY))
    said = _signal.plain(Room._coin_elsewhere(on, ZK_BYBIT_PERP, "ZKUSDT", "A"))
    assert said == "another rule already holds or is buying this coin"
    assert str(BINANCE_ROOM) not in said
    assert "BINANCEFUT" not in said
