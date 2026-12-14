"""What the market-making rules in `mm/` share: the book's top, two estimators,
the grid, and one working order per side.

Every price here is a float in the instrument's quote currency and every
distance a **fraction of price** unless a name says otherwise.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.enums import AggressorSide, OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument


@dataclass(frozen=True, slots=True)
class Top:
    """The best levels, plus the summed size over the first `depth` levels."""

    bid: float
    ask: float
    bid_size: float
    ask_size: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def imbalance(self) -> float:
        """Bid share of the displayed size, 0..1. 0.5 is balanced."""
        total = self.bid_size + self.ask_size
        return 0.5 if total <= 0.0 else self.bid_size / total


def top(book: Any, depth: int = 1) -> Top | None:
    """The book's top, or None when either side is empty or the book is crossed."""
    bids, asks = book.bids(), book.asks()
    if not bids or not asks:
        return None
    bid, ask = float(bids[0].price), float(asks[0].price)
    if ask <= bid:
        return None
    return Top(
        bid=bid,
        ask=ask,
        bid_size=sum(level.size() for level in bids[:depth]),
        ask_size=sum(level.size() for level in asks[:depth]),
    )


@dataclass(frozen=True, slots=True)
class Quote:
    """Wanted prices. None on a side means do not quote it."""

    bid: float | None
    ask: float | None


class MidVolatility:
    """Realised variance of the log mid **per second**: sum of r^2 over summed seconds.

    Fed from the book handler, which no framework indicator hook reaches.
    Samples closer than `min_gap_seconds` are dropped, so a burst of deltas
    does not turn bid-ask flicker into variance.
    """

    def __init__(self, window: int, min_gap_seconds: float) -> None:
        if window < 1:
            raise ValueError(f"window must be at least 1, got {window}")
        self.window = window
        self._gap_ns = int(min_gap_seconds * 1e9)
        self._last: tuple[int, float] | None = None
        self._steps: deque[tuple[float, float]] = deque(maxlen=window)

    def update(self, ts_ns: int, mid: float) -> None:
        if mid <= 0.0:
            return
        if self._last is not None:
            elapsed = ts_ns - self._last[0]
            if elapsed < max(self._gap_ns, 1):
                return
            self._steps.append((math.log(mid / self._last[1]) ** 2, elapsed / 1e9))
        self._last = (ts_ns, mid)

    @property
    def count(self) -> int:
        return len(self._steps)

    @property
    def initialized(self) -> bool:
        return len(self._steps) == self.window

    @property
    def variance(self) -> float | None:
        """Fraction-of-price squared per second; None until `initialized`."""
        if not self.initialized:
            return None
        seconds = sum(dt for _, dt in self._steps)
        return sum(r2 for r2, _ in self._steps) / seconds


class TradeFlow(Indicator):
    """Signed aggressor imbalance over the last `window` trades, by volume: -1..+1.

    +1 is every unit bought at the ask. A trade with no aggressor is skipped.
    """

    def __init__(self, window: int) -> None:
        if window < 1:
            raise ValueError(f"window must be at least 1, got {window}")
        super().__init__([window])
        self.window = window
        self._signed: deque[tuple[int, float]] = deque(maxlen=window)
        self.value = 0.0

    def update(self, sign: int, size: float) -> None:
        self._signed.append((sign, size))
        total = sum(s for _, s in self._signed)
        self.value = 0.0 if total <= 0.0 else sum(g * s for g, s in self._signed) / total
        self._set_has_inputs(True)
        if not self.initialized and len(self._signed) == self.window:
            self._set_initialized(True)

    def handle_trade_tick(self, tick: Any) -> None:
        if tick.aggressor_side == AggressorSide.BUYER:
            self.update(1, float(tick.size))
        elif tick.aggressor_side == AggressorSide.SELLER:
            self.update(-1, float(tick.size))

    def _reset(self) -> None:
        self._signed.clear()
        self.value = 0.0


def fee_spread(maker_fee: float, margin: float) -> float:
    """The narrowest bid-to-ask distance a rule may quote, as a fraction of the mid.

    Both legs of a round trip pay `maker_fee`, so a narrower pair loses on
    every completed round trip in a flat market.
    """
    return 2.0 * maker_fee + margin


def floored(quote: Quote, mid: float, min_spread: float) -> Quote:
    """Widen a pair narrower than `min_spread * mid` about its own centre.

    A lone quote - the other side is at the inventory bound - is held at least
    half of it from the mid. A floor is a distance: it never removes a side.
    """
    need = min_spread * mid
    bid, ask = quote.bid, quote.ask
    if bid is not None and ask is not None:
        if ask - bid < need:
            centre = (bid + ask) / 2.0
            bid, ask = centre - need / 2.0, centre + need / 2.0
    elif bid is not None:
        bid = min(bid, mid - need / 2.0)
    elif ask is not None:
        ask = max(ask, mid + need / 2.0)
    return Quote(bid, ask)


def on_grid(quote: Quote, tick: float, at: Top, min_spread: float = 0.0) -> Quote:
    """Apply the fee floor, round each side away from the mid onto the tick
    grid, then keep it passive.

    A bid is floored and an ask ceiled, so rounding never improves a price, and
    neither may reach the far touch: a post-only order there is rejected.
    """
    quote = floored(quote, at.mid, min_spread)
    bid = ask = None
    if quote.bid is not None and quote.bid > 0.0:
        bid = min(math.floor(quote.bid / tick + 1e-9), round(at.ask / tick) - 1) * tick
    if quote.ask is not None:
        ask = max(math.ceil(quote.ask / tick - 1e-9), round(at.bid / tick) + 1) * tick
    if bid is not None and ask is not None and bid >= ask:
        return Quote(None, None)
    return Quote(bid, ask)


def lots(position: Decimal, trade_size: Decimal) -> float:
    """Inventory in quote sizes, the unit every model's `q` is written in."""
    return float(position / trade_size) if trade_size else 0.0


class Quoter:
    """At most one working order per side, and the inventory bound at every submit.

    A side's new order goes in only once its old one is closed, from
    `on_order_canceled`: a cancel in flight can still fill, and an order beside
    it would let both fill past `max_inventory`.
    """

    def __init__(
        self,
        strategy: Any,
        instrument: Instrument,
        trade_size: Decimal,
        max_inventory: Decimal,
    ) -> None:
        self._strategy = strategy
        self._instrument = instrument
        self._size = instrument.make_qty(trade_size)
        self._max = max_inventory
        self._wanted = Quote(None, None)
        self._book_ns: int | None = None
        self.submitted = {OrderSide.BUY: 0, OrderSide.SELL: 0}

    def saw_book(self, ts_ns: int) -> None:
        self._book_ns = ts_ns

    def stale(self, now_ns: int, seconds: float) -> bool:
        """No book update for `seconds`: a break, so quotes come out rather than widen."""
        return self._book_ns is not None and now_ns - self._book_ns > seconds * 1e9

    @property
    def instrument_id(self) -> InstrumentId:
        return self._instrument.id

    def position(self) -> Decimal:
        """This rule's own signed position; `portfolio.net_position` sums every rule's.

        `Position.signed_qty` is a float, so the sign is taken from the side.
        """
        held = self._strategy.cache.positions_open(
            instrument_id=self.instrument_id, strategy_id=self._strategy.id
        )
        return sum((p.quantity.as_decimal() * (1 if p.is_long else -1) for p in held), Decimal(0))

    def allowed(self, side: OrderSide) -> bool:
        """Whether a full fill on `side` keeps |position| within `max_inventory`."""
        size = self._size.as_decimal()
        after = self.position() + (size if side == OrderSide.BUY else -size)
        return abs(after) <= self._max

    def _working(self, side: OrderSide) -> list[Any]:
        cache, sid = self._strategy.cache, self._strategy.id
        found = cache.orders_open(instrument_id=self.instrument_id, strategy_id=sid, side=side)
        found += cache.orders_inflight(instrument_id=self.instrument_id, strategy_id=sid, side=side)
        return list({order.client_order_id: order for order in found}.values())

    def place(self, quote: Quote, size: Decimal | None = None) -> None:
        """`size` replaces the quote size from here on; None keeps the current one."""
        if size is not None:
            self._size = self._instrument.make_qty(size)
        self._wanted = quote
        for side in (OrderSide.BUY, OrderSide.SELL):
            self._side(side, cancel=True)

    def on_canceled(self, side: OrderSide) -> None:
        self._side(side, cancel=False)

    def withdraw(self) -> None:
        self._wanted = Quote(None, None)
        self._strategy.cancel_all_orders(self.instrument_id)

    def _side(self, side: OrderSide, *, cancel: bool) -> None:
        price = self._wanted.bid if side == OrderSide.BUY else self._wanted.ask
        if price is not None and not self.allowed(side):
            price = None
        working = self._working(side)
        wanted = None if price is None else self._instrument.make_price(price)
        if (
            wanted is not None
            and len(working) == 1
            and working[0].is_open
            and not working[0].is_pending_cancel
            and working[0].price == wanted
            and working[0].quantity == self._size
        ):
            return
        if cancel:
            for order in working:
                if order.is_open and not order.is_pending_cancel:
                    self._strategy.cancel_order(order)
        if wanted is None or working:
            return
        order = self._strategy.order_factory.limit(
            instrument_id=self.instrument_id,
            order_side=side,
            quantity=self._size,
            price=wanted,
            post_only=True,
        )
        self._strategy.submit_order(order)
        self.submitted[side] += 1
