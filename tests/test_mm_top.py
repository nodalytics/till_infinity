"""`_quoting.top` at depth 1 reads the book's best levels instead of listing every level.

The listing cost 63us a call on a 50-level Bybit book and ran on every delta, so the fast
path exists for speed alone: these tests hold it to the levels the book itself lists.
"""

from __future__ import annotations

import random

import pytest
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import BookOrder
from nautilus_trader.model.enums import BookType, OrderSide
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.strategies.mm._quoting import top

INST = TestInstrumentProvider.btcusdt_binance()


def _listed(book):
    """The top as the book lists it: what `top` returned before the fast path."""
    bids, asks = book.bids(), book.asks()
    if not bids or not asks or float(asks[0].price) <= float(bids[0].price):
        return None
    return (float(bids[0].price), float(asks[0].price), bids[0].size(), asks[0].size())


def _random_book(rng: random.Random, book_type: BookType, crossed: bool = False) -> OrderBook:
    book = OrderBook(INST.id, book_type=book_type)
    mid = rng.uniform(1_000.0, 90_000.0)
    order_id = 1
    for side in (OrderSide.BUY, OrderSide.SELL):
        for _ in range(rng.randint(0, 50)):
            away = rng.uniform(0.01, 50.0) * (-1 if (side == OrderSide.BUY) != crossed else 1)
            price = Price(round(mid + away, 2), 2)
            size = Quantity(round(rng.uniform(0.000001, 5.0), 6), 6)
            order = BookOrder(side, price, size, order_id)
            if book_type == BookType.L1_MBP:
                book.update(order, 0, 0)
            else:
                book.add(order, 0, 0)
            order_id += 1
    return book


@pytest.mark.parametrize("book_type", [BookType.L1_MBP, BookType.L2_MBP])
def test_the_best_levels_match_the_listed_levels(book_type):
    """Two thousand random books, empty sides and crossed ones included: a level size
    or a None that differs from the listing would change every quote built on it."""
    rng = random.Random(20261226)
    seen = {"none": 0, "some": 0}
    for k in range(2_000):
        book = _random_book(rng, book_type, crossed=k % 7 == 0)
        want = _listed(book)
        got = top(book)
        seen["none" if want is None else "some"] += 1
        if want is None:
            assert got is None
        else:
            assert (got.bid, got.ask, got.bid_size, got.ask_size) == want
    assert seen["none"] > 50
    assert seen["some"] > 500


def test_a_level_holding_several_orders_takes_the_listing():
    """L3 levels hold several orders, where a summed float and the book's own total can
    differ in the last bit, so depth 1 on L3 still sums the listing. The control is the
    sum itself: two orders at the best bid must both be counted."""
    book = OrderBook(INST.id, book_type=BookType.L3_MBO)
    for oid, size in ((1, "0.1"), (2, "0.2")):
        book.add(BookOrder(OrderSide.BUY, Price(100.0, 2), Quantity.from_str(size), oid), 0, 0)
    book.add(BookOrder(OrderSide.SELL, Price(101.0, 2), Quantity.from_str("1.0"), 3), 0, 0)
    got = top(book)
    assert got.bid_size == book.bids()[0].size()
    assert got.bid_size == pytest.approx(0.3)


@pytest.mark.parametrize("book_type", [BookType.L1_MBP, BookType.L2_MBP])
def test_a_locked_book_has_no_top(book_type):
    """Bid equal to ask is no market to quote inside; a tick apart is the control."""
    for ask, want in ((100.0, None), (100.01, (100.0, 100.01))):
        book = OrderBook(INST.id, book_type=book_type)
        put = book.update if book_type == BookType.L1_MBP else book.add
        put(BookOrder(OrderSide.BUY, Price(100.0, 2), Quantity.from_str("1"), 1), 0, 0)
        put(BookOrder(OrderSide.SELL, Price(ask, 2), Quantity.from_str("1"), 2), 0, 0)
        got = top(book)
        assert (None if got is None else (got.bid, got.ask)) == want
