"""The basket monitor prices a position from whatever the venue publishes.

On Deriv it judged nothing: it read only quote ticks, and Deriv publishes trades and bars
for an underlying, so every position read as unpriced ("13 of 13 position(s) have not
quoted") and the book's loss guard was blind.
"""

from __future__ import annotations

from types import SimpleNamespace

from nautilus_trader.cache.cache import Cache
from nautilus_trader.model.data import Bar, BarType, QuoteTick, TradeTick
from nautilus_trader.model.enums import AggressorSide
from nautilus_trader.model.identifiers import TradeId, Venue
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.risk.basket import BasketExit
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

R75 = parse_deriv_symbol(
    {"underlying_symbol": "R_75", "market": "synthetic_index", "pip_size": 0.0001}, Venue("DERIV")
)
SIZE = Quantity(1, R75.size_precision)


def _price(cache: Cache):
    return BasketExit._last_price(SimpleNamespace(cache=cache), R75.id)


def _cache() -> Cache:
    cache = Cache()
    cache.add_instrument(R75)
    return cache


def test_a_position_is_priced_from_a_trade_when_there_is_no_quote():
    cache = _cache()
    assert _price(cache) is None  # the control: nothing published, nothing priced
    tick = TradeTick(
        R75.id, Price(44_000.5, 4), SIZE, AggressorSide.NO_AGGRESSOR, TradeId("1"), 1, 1
    )
    cache.add_trade_tick(tick)
    assert float(_price(cache)) == 44_000.5


def test_from_the_newest_bar_when_there_is_neither_quote_nor_trade():
    cache = _cache()
    bar_type = BarType.from_str("R_75.DERIV-3-MINUTE-LAST-EXTERNAL")
    for ts, close in ((1, 44_000.0), (2, 44_010.0)):
        px = Price(close, 4)
        cache.add_bar(Bar(bar_type, px, px, px, px, SIZE, ts, ts))
    assert float(_price(cache)) == 44_010.0


def test_a_quote_still_wins_where_there_is_one():
    cache = _cache()
    cache.add_trade_tick(
        TradeTick(R75.id, Price(1.0, 4), SIZE, AggressorSide.NO_AGGRESSOR, TradeId("1"), 1, 1)
    )
    cache.add_quote_tick(QuoteTick(R75.id, Price(10.0, 4), Price(12.0, 4), SIZE, SIZE, 2, 2))
    assert float(_price(cache)) == 11.0
