"""What the market-making rules in `mm/` share: the book's top, two estimators,
the grid, and one working order per side.

Every price here is a float in the instrument's quote currency and every
distance a **fraction of price** unless a name says otherwise.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.enums import AggressorSide, BookType, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument

from ...risk.universe import roster
from ...utils import shutdown
from ...utils.dust import dust
from .. import _spot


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
    if depth == 1 and book.book_type != BookType.L3_MBO:
        return _best(book)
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


def _best(book: Any) -> Top | None:
    """`top` at depth 1 from the book's own accessors, without listing every level.

    One order per level outside L3, so a level's size is that order's: the same float.
    """
    bid, ask = book.best_bid_price(), book.best_ask_price()
    if bid is None or ask is None:
        return None
    if float(ask) <= float(bid):
        return None
    return Top(
        bid=float(bid),
        ask=float(ask),
        bid_size=float(book.best_bid_size()),
        ask_size=float(book.best_ask_size()),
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


#: The book depths each Bybit stream serves; any other is subscribed to and never sent.
BYBIT_DEPTHS = {"spot": (1, 50, 200, 1000), "other": (1, 50, 200, 500)}


def depth(instrument_id: InstrumentId, wanted: int) -> int:
    """`wanted`, or on Bybit the shallowest depth it streams that covers it."""
    from ... import venues

    if venues.kind(instrument_id.venue.value) != "bybit":
        return wanted
    served = BYBIT_DEPTHS["spot" if instrument_id.symbol.value.endswith("-SPOT") else "other"]
    return next((d for d in served if d >= wanted), served[-1])


def floor_lot(instrument: Any, qty: Decimal) -> Decimal:
    step = instrument.size_increment.as_decimal()
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def spot_rung(
    instrument: Any, trade_size: Decimal, levels: int, cash: float, mid: float, share: float
) -> Decimal | None:
    """One bid's quantity on spot: `levels` bids together spend `share` of `cash`, none more
    than `trade_size`, floored to the lot. None when that is under the venue's minimum."""
    if cash <= 0.0 or mid <= 0.0 or levels < 1:
        return None
    most = Decimal(str(share * cash / (mid * levels * (1.0 + float(instrument.maker_fee)))))
    qty = floor_lot(instrument, min(trade_size, most))
    if qty <= 0 or dust(instrument, qty, mid):
        return None
    return qty


#: Share of the free quote balance one spot maker desk spends, bids and stock together;
#: `TRADING_MM_SPOT_SHARE` overrides it. The operator's choice, 2025-12-25: 2% a coin.
MM_SHARE = 0.02


def perp_share() -> float | None:
    """`TRADING_MM_PERP_SHARE` in (0, 1], else None. Off spot it sizes a desk from the free
    quote balance, its whole inventory bound that share of it, so 1x at most."""
    raw = (os.environ.get("TRADING_MM_PERP_SHARE") or "").strip()
    try:
        share = float(raw) if raw else 0.0
    except ValueError:
        return None
    return share if 0.0 < share <= 1.0 else None


def budget(strategy: Any, instrument: Any, mid: float, quotes: int, share: float) -> tuple:
    """Off spot: one quote's size when `quotes` of them spend `share` of the free quote
    balance, and that balance. The size is None under the venue's minimum."""
    cash = _spot.free(strategy, instrument.id.venue, instrument.quote_currency) or 0.0
    return spot_rung(instrument, Decimal("Infinity"), quotes, cash, mid, share), cash


#: How long a failed stock or rebalance order waits before the next try.
RETRY_NS = 60 * 10**9
#: Ticks a quote steps out after post-only refusals; past it the side waits for the next quote.
MAX_STEPS = 3
#: A step out holds this long after its side's last refusal, then the model's price is tried.
STEP_HOLD_NS = 60 * 10**9


#: The share of the risk engine's order-submit rate the market makers' quotes may take
#: together; the rest is left for stock orders and every other desk. Past that rate the
#: engine's throttler drops a SubmitOrder outright, and a start places every grid at once.
PACE_SHARE = 0.6


def submit_rate() -> tuple[int, int]:
    """`RISK_ORDER_RATE` as the risk engine parses it: orders, and the interval in ns."""
    import pandas as pd

    count, _, interval = os.environ.get("RISK_ORDER_RATE", "10/00:00:01").partition("/")
    return int(count), int(pd.to_timedelta(interval).value)


class Pace:
    """A sliding window over the node's quote submits: at most `limit` in any `interval_ns`."""

    def __init__(self, limit: int, interval_ns: int) -> None:
        self.limit = max(1, limit)
        self.interval_ns = interval_ns
        self.sent: deque[int] = deque()
        self.cache: Any = None

    def take(self, n: int, now: int, keep: int = 0) -> int:
        """How many of `n` submits may go now: all, or none while fewer than all are free; a
        batch over `limit` gets what is free. A desk's grid goes up whole or waits a tick.
        `keep` slots stay free for others: an amend keeps `KEEP` for a desk's first quotes."""
        if self.sent and now < self.sent[-1]:
            self.sent.clear()
        while self.sent and now - self.sent[0] >= self.interval_ns:
            self.sent.popleft()
        free = max(0, self.limit - len(self.sent) - keep)
        granted = min(n, free) if n > self.limit else (n if n <= free else 0)
        self.sent.extend([now] * granted)
        return granted


_PACES: dict[str, Pace] = {}


def pace(strategy: Any) -> Pace:
    """The pace every market maker on `strategy`'s node shares: one node, one cache. Another
    node under the same trader id - a second backtest in one process - starts a fresh one."""
    key = str(getattr(strategy, "trader_id", None))
    cache = getattr(strategy, "cache", None)
    found = _PACES.get(key)
    if found is None or found.cache is not cache:
        count, interval_ns = submit_rate()
        found = _PACES[key] = Pace(math.floor(count * PACE_SHARE), interval_ns)
        found.cache = cache
    return found


#: An amend takes the pace only while this many slots stay free: a desk's two first quotes,
#: which go together, so amends on other coins can never keep a new desk one-sided.
KEEP = 2


def phase_ns(strategy: Any, interval_ns: int) -> int:
    """This desk's offset into its timer's interval, from a hash of its id: desks started
    together then fire spread across the interval rather than on one tick."""
    digest = hashlib.blake2b(str(strategy.id).encode(), digest_size=8).digest()
    return int.from_bytes(digest) * interval_ns >> 64


def set_phased_timer(
    strategy: Any, name: str, seconds: float, callback: Callable[[Any], None]
) -> None:
    """A repeating timer every `seconds`, first firing `phase_ns` after now; a phase of 0
    fires a whole interval after now."""
    import pandas as pd

    interval = int(seconds * 1e9)
    first = strategy.clock.timestamp_ns() + (phase_ns(strategy, interval) or interval)
    strategy.clock.set_timer(
        name,
        timedelta(seconds=seconds),
        start_time=pd.Timestamp(first - interval, unit="ns", tz="UTC"),
        callback=callback,
    )


def mm_share() -> float:
    """`TRADING_MM_SPOT_SHARE` in (0, 1], else `MM_SHARE`."""
    raw = (os.environ.get("TRADING_MM_SPOT_SHARE") or "").strip()
    try:
        share = float(raw) if raw else MM_SHARE
    except ValueError:
        return MM_SHARE
    return share if 0.0 < share <= 1.0 else MM_SHARE


def smallest(instrument: Any, mid: float) -> Decimal:
    """The least quantity the venue takes at `mid`: its minimum, and its minimum notional."""
    step = instrument.size_increment.as_decimal()
    least = instrument.min_quantity.as_decimal() if instrument.min_quantity else step
    if instrument.min_notional is not None and mid > 0:
        need = instrument.min_notional.as_decimal() / Decimal(str(mid))
        least = max(least, (need / step).to_integral_value(rounding=ROUND_CEILING) * step)
    return least


def refused_post_only(order: Any) -> bool:
    """A post-only order the venue refused unfilled. The cause is not checked: on Bybit spot
    reconciliation rejects an order the venue has no record of as `UNKNOWN`, which is how a
    post-only order that would have taken arrives here, never as `due_post_only`."""
    return bool(order.is_post_only) and order.status == OrderStatus.REJECTED


class SpotStock:
    """A spot maker's inventory, so its bids and asks rest together or not at all.

    Spot cannot short, so an ask sells coin this desk bought: at the first quote it buys
    one quote size a level (`levels` asks), and the bids take the same again, the whole of
    it `mm_share()` of free cash. A side that cannot rest is rebalanced back to that stock,
    quotes pulled first: at market, or with `wait_seconds` resting post-only at the touch.
    """

    def __init__(
        self,
        strategy: Any,
        instrument: Any,
        levels: int,
        wait_seconds: float | None = None,
        max_drift: float = 0.005,
    ) -> None:
        self._s = strategy
        self._i = instrument
        self.levels = levels
        self.size: Decimal | None = None
        #: The free quote balance the size was taken from: the loss limit's base.
        self.cash: float | None = None
        self.order_id: Any = None
        self._retry_ns = 0
        self.why = ""
        self.wait_ns = None if wait_seconds is None else int(wait_seconds * 1e9)
        self.max_drift = max_drift
        self._began: tuple[int, float] | None = None
        self._out = 0
        self._market = False
        self._quoted = False
        self.counts = {
            "stock": 0,
            "rebalance_buy": 0,
            "rebalance_sell": 0,
            "failed": 0,
            "post_only_refused": 0,
            "repegged": 0,
            "to_market": 0,
        }

    def held(self) -> Decimal:
        """Coin this desk's own fills left, after any fee taken in the coin."""
        mine = self._s.cache.positions_open(instrument_id=self._i.id, strategy_id=self._s.id)
        held = sum((min(p.quantity.as_decimal(), _spot.holding(p)) for p in mine if p.is_long), 0)
        return floor_lot(self._i, Decimal(held))

    def ask_qty(self, mid: float, held: Decimal | None = None) -> Decimal:
        """One ask: a quote size, or what is held if less; zero under the venue's minimum."""
        if self.size is None:
            return Decimal(0)
        qty = floor_lot(self._i, min(self.size, self.held() if held is None else held))
        return qty if qty > 0 and not dust(self._i, qty, mid) else Decimal(0)

    def bound(self) -> Decimal:
        assert self.size is not None
        return 2 * self.levels * self.size

    def _say(self, why: str) -> None:
        if why != self.why:
            self.why = why
            if why:
                self._s.log.warning(f"not quoting {self._i.id}: {why}")

    def _working(self) -> list:
        cache, iid, sid = self._s.cache, self._i.id, self._s.id
        return cache.orders_open(instrument_id=iid, strategy_id=sid) + cache.orders_inflight(
            instrument_id=iid, strategy_id=sid
        )

    def _sized(self, mid: float) -> bool:
        if self.size is None:
            cash = _spot.free(self._s, self._i.id.venue, self._i.quote_currency) or 0.0
            # A stock kept across a restart was bought from this cash: counted back, the quote
            # size is the one it was bought at, and the kept stock is the stock again.
            cash += float(self.held()) * mid
            share = mm_share()
            levels = 2 * self.levels
            # The budget alone sizes a quote: a rule's `trade_size` is in coin, so one
            # number cannot fit coins priced 0.1 and 100,000.
            self.size = spot_rung(self._i, Decimal("Infinity"), levels, cash, mid, share)
            self.cash = cash
            if self.size is None:
                self._say(f"a {share:g} share of {cash} over {levels} quotes is under the minimum")
                return False
            self._s.log.info(f"spot quote size {self.size}: a {share:g} share of {cash}")
        return True

    def _closed(self, order: Any, now: int) -> None:
        """A stock order ended unfilled: refused post-only steps out a tick and goes again at
        once, a limit cancelled goes again, anything else waits `RETRY_NS`."""
        self.order_id = None
        if order.filled_qty.as_decimal() != 0:
            return
        if refused_post_only(order):
            self._out += 1
            self.counts["post_only_refused"] += 1
        elif order.order_type != OrderType.LIMIT or order.status == OrderStatus.REJECTED:
            self.counts["failed"] += 1
            self._retry_ns = now + RETRY_NS

    def ready(self, mid: float, touch: Top | None = None, buy: bool = True) -> bool:
        """Whether both sides may rest now; otherwise starts what makes them able to.
        With `touch` and `wait_seconds`, the stock order rests post-only at it. With `buy`
        False no stock or restock buys, and one working is cancelled; a trim still sells."""
        if not self._sized(mid):
            return False
        assert self.size is not None
        now = self._s.clock.timestamp_ns()
        order = self._s.cache.order(self.order_id) if self.order_id is not None else None
        if order is not None and not order.is_closed:
            if not buy and order.side == OrderSide.BUY:
                if order.is_open and not order.is_pending_cancel:
                    self._s.cancel_order(order)
                return False
            self._tend(order, now, mid, touch)
            return False
        if order is not None:
            self._closed(order, now)
        held = self.held()
        short = self.ask_qty(mid, held) == 0
        long = held + self.size > self.bound()
        if not short and not long:
            self._began, self._out, self._market = None, 0, False
            self._quoted = True
            self._say("")
            return True
        if short and not buy:
            self._say("sold out while falling; no restock until the fall guard releases")
            if self._working():
                self._s.cancel_all_orders(self._i.id)
            return False
        if now < self._retry_ns:
            self._say("a stock order failed; waiting to retry")
            return False
        if self._working():
            self._s.cancel_all_orders(self._i.id)
            return False
        target = self.levels * self.size
        least = smallest(self._i, mid)
        if short:
            qty, side, key = max(target - held, least), OrderSide.BUY, "rebalance_buy"
            if not self._quoted and held == 0:
                key = "stock"
        else:
            qty, side, key = min(held, max(held - target, least)), OrderSide.SELL, "rebalance_sell"
        if self._began is None:
            self._began = (now, mid)
        if self.wait_ns is not None and not self._market and self._overdue(side, now, mid):
            self._market = True
            self.counts["to_market"] += 1
        self._send(side, floor_lot(self._i, qty) if side == OrderSide.SELL else qty, key, touch)
        return False

    def _send(self, side: OrderSide, qty: Decimal, key: str, touch: Top | None) -> None:
        if not pace(self._s).take(1, self._s.clock.timestamp_ns()):
            return
        quantity = self._i.make_qty(qty)
        tags = [f"MM_{key.upper()}"]
        if self.wait_ns is None or touch is None or self._market:
            order = self._s.order_factory.market(
                instrument_id=self._i.id, order_side=side, quantity=quantity, tags=tags
            )
            how = "at market"
        else:
            order = self._s.order_factory.limit(
                instrument_id=self._i.id,
                order_side=side,
                quantity=quantity,
                price=self._at(side, touch),
                post_only=True,
                tags=tags,
            )
            how = f"post-only at {order.price}"
        self._s.submit_order(order)
        self.order_id = order.client_order_id
        self.counts[key] += 1
        self._say(f"{key} {order.side_string()} {order.quantity} {how}; quotes resume after")

    def _at(self, side: OrderSide, touch: Top) -> Any:
        """The near touch, one tick further out per post-only refusal: the venue's own book
        can sit a tick or two from the feed that priced the order."""
        tick = float(self._i.price_increment)
        if side == OrderSide.BUY:
            return self._i.make_price(touch.bid - self._out * tick)
        return self._i.make_price(touch.ask + self._out * tick)

    def _overdue(self, side: OrderSide, now: int, mid: float) -> bool:
        """Rested `wait_seconds`, or the mid moved `max_drift` against the missing stock."""
        assert self._began is not None
        assert self.wait_ns is not None
        since, start = self._began
        against = mid / start - 1.0 if side == OrderSide.BUY else 1.0 - mid / start
        return now - since >= self.wait_ns or against >= self.max_drift

    def _tend(self, order: Any, now: int, mid: float, touch: Top | None) -> None:
        """Keep a resting stock order at the touch, or cancel it to go at market once overdue."""
        if order.order_type != OrderType.LIMIT or not order.is_open or self._began is None:
            return
        if order.is_pending_cancel or order.is_pending_update:
            return
        if self._overdue(order.side, now, mid):
            self._market = True
            self.counts["to_market"] += 1
            self._s.cancel_order(order)
            return
        if touch is None:
            return
        price = self._at(order.side, touch)
        behind = price > order.price if order.side == OrderSide.BUY else price < order.price
        if behind and pace(self._s).take(1, now):
            self._s.modify_order(order, price=price)
            self.counts["repegged"] += 1

    def leave(self) -> None:
        """Cancel every quote, then sell what is held; called while the desk is leaving."""
        if self._working():
            self._s.cancel_all_orders(self._i.id)
            return
        close_all(self._s, self._i.id)


#: A tripped `FallGuard` releases once the fall is back under this share of its trip: 2%
#: for a 3% trip, so a mid hovering at the trip does not pull and restore the bids each second.
RELEASE = 2.0 / 3.0


class FallGuard:
    """Whether a coin is falling: its mid `drop` or more under its high of the last
    `window_seconds`, read from one sample a second. From the high, not the window's first
    mid, so a crash that has started to bounce, or followed a rise, still reads as one.
    With `mirror`, `up` is the same reading of a rise over the window's low, for a maker
    that can be short."""

    def __init__(
        self, drop: float | None, window_seconds: float | None, mirror: bool = False
    ) -> None:
        self.drop = drop or 0.0
        self.window_ns = int((window_seconds or 0) * 1e9)
        self.mirror = mirror
        self._highs: deque[tuple[int, float]] = deque()
        self._lows: deque[tuple[int, float]] = deque()
        self._last_ns: int | None = None
        self.mid: float | None = None
        self.on = False
        self.up = False

    def update(self, ts_ns: int, mid: float) -> None:
        if not self.drop or not self.window_ns or mid <= 0.0:
            return
        if self._last_ns is not None and ts_ns - self._last_ns < 1_000_000_000:
            return
        self._last_ns, self.mid = ts_ns, mid
        while self._highs and self._highs[-1][1] <= mid:
            self._highs.pop()
        self._highs.append((ts_ns, mid))
        if self.mirror:
            while self._lows and self._lows[-1][1] >= mid:
                self._lows.pop()
            self._lows.append((ts_ns, mid))

    def _age(self, extremes: deque[tuple[int, float]], now_ns: int) -> float | None:
        while extremes and now_ns - extremes[0][0] > self.window_ns:
            extremes.popleft()
        return extremes[0][1] if extremes and self.mid is not None else None

    def fall(self, now_ns: int) -> float:
        """How far the last sampled mid is under the window's high, a fraction; 0 unknown."""
        high = self._age(self._highs, now_ns)
        return 0.0 if high is None or self.mid is None else 1.0 - self.mid / high

    def rise(self, now_ns: int) -> float:
        """How far the last sampled mid is over the window's low, a fraction; 0 unknown."""
        low = self._age(self._lows, now_ns)
        return 0.0 if low is None or self.mid is None else self.mid / low - 1.0

    @staticmethod
    def _latch(on: bool, move: float, drop: float) -> bool:
        if not on and move > drop:
            return True
        if on and move < drop * RELEASE:
            return False
        return on

    def changed(self, now_ns: int) -> bool:
        """Re-read the fall, and the rise with `mirror`; True when either has just tripped
        or released."""
        if not self.drop or not self.window_ns:
            return False
        was = (self.on, self.up)
        self.on = self._latch(self.on, self.fall(now_ns), self.drop)
        if self.mirror:
            self.up = self._latch(self.up, self.rise(now_ns), self.drop)
        return (self.on, self.up) != was


#: Coins a loss limit sold out of, `{instrument_id: until_ns}`; `TILL_MM_LOSS_OUT` moves it.
#: A file, not the cache: the cache is in memory unless Redis backs it, and a cool-off must
#: outlast a restart. Written only where its folder exists.
LOSS_OUT = ".data/live/mm-loss-out.json"


def _loss_path() -> str:
    return os.environ.get("TILL_MM_LOSS_OUT") or LOSS_OUT


def loss_outs() -> dict[str, int]:
    try:
        with open(_loss_path()) as f:
            return {str(k): int(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _keep_out(instrument_id: Any, until_ns: int, now_ns: int) -> None:
    path = _loss_path()
    if not os.path.isdir(os.path.dirname(path) or "."):
        return
    outs = {k: v for k, v in loss_outs().items() if v > now_ns}
    outs[str(instrument_id)] = until_ns
    with open(path + ".tmp", "w") as f:
        json.dump(outs, f)
    os.replace(path + ".tmp", path)


class LossLimit:
    """A desk's P&L on its coin from its own fills: cash, fees, and held coin marked at the
    bid. Past `fraction` of `base` lost it trips, and the coin stays out `cooloff_seconds`,
    kept across restarts; 0 or None keeps it out until the desk stops. `base` is the caller's."""

    def __init__(
        self, instrument: Any, fraction: float | None, cooloff_seconds: float | None
    ) -> None:
        self._i = instrument
        self.fraction = fraction or 0.0
        self.cooloff_ns = int((cooloff_seconds or 0) * 1e9)
        self.base: float | None = None
        self.cash = 0.0
        self.coin = 0.0
        self.until: int | None = loss_outs().get(str(instrument.id)) if self.fraction else None

    def fill(self, event: Any) -> None:
        qty, px = float(event.last_qty), float(event.last_px)
        sign = 1.0 if event.order_side == OrderSide.BUY else -1.0
        self.coin += sign * qty
        self.cash -= sign * qty * px
        fee = event.commission
        if fee is not None and fee.currency == self._i.quote_currency:
            self.cash -= fee.as_double()
        elif fee is not None and fee.currency == self._i.base_currency:
            self.coin -= fee.as_double()

    def replay(self, positions: Any, now_ns: int) -> None:
        """Fold the fills of positions kept across a restart. A sell leaving only dust starts
        the count again, so a stock sold out before the restart does not carry its loss. A
        cool-off that ended while the node was down is dropped first: `out` would otherwise
        zero the folded count on the first refresh, and the limit run blind on held coin."""
        if self.until is not None and self.until <= now_ns:
            self.until = None
        for position in positions:
            for event in position.events:
                self.fill(event)
                coin = Decimal(str(self.coin))
                sold = event.order_side == OrderSide.SELL and coin >= 0
                if sold and dust(self._i, coin, event.last_px):  # a perp short is not sold out
                    self.cash, self.coin = 0.0, 0.0

    def pnl(self, bid: float) -> float:
        return self.cash + self.coin * bid

    def limit(self) -> float | None:
        """The loss that trips it, in the quote currency; None while off or unsized."""
        return self.fraction * self.base if self.fraction and self.base else None

    def out(self, now_ns: int) -> bool:
        """Inside a cool-off. Once it has run out the P&L starts again from flat."""
        if self.until is None:
            return False
        if now_ns < self.until:
            return True
        self.until, self.cash, self.coin = None, 0.0, 0.0
        return False

    def tripped(self, now_ns: int, bid: float) -> bool:
        """True once, when the loss first passes the limit; `out` holds from then."""
        limit = self.limit()
        if limit is None or self.until is not None or self.pnl(bid) >= -limit:
            return False
        if not self.cooloff_ns:
            self.until = 2**63 - 1
            return True
        self.until = now_ns + self.cooloff_ns
        _keep_out(self._i.id, self.until, now_ns)
        return True


class Idle:
    """Time since a desk's own quotes last filled, on the strategy clock, in ns. Past
    `requote_seconds` the grid is due a requote; once `before_pause` such requotes have run
    in a row it is due a pause of `pause_seconds` instead. 0 or None switches a step off."""

    def __init__(
        self, requote_seconds: float | None, before_pause: int | None, pause_seconds: float | None
    ) -> None:
        self.requote_ns = int((requote_seconds or 0) * 1e9)
        self.before_pause = before_pause or 0
        self.pause_ns = int((pause_seconds or 0) * 1e9)
        self.since: int | None = None
        self.run = 0
        self.until: int | None = None

    def start(self, now: int) -> None:
        """Quotes are resting: the clock runs from here unless it already is."""
        if self.since is None:
            self.since = now

    def stop(self) -> None:
        """Nothing is quoted, so nothing can be idle; the run of requotes is kept."""
        self.since = None

    def filled(self, now: int) -> None:
        if self.since is not None:
            self.since = now
        self.run = 0

    def due(self, now: int) -> str:
        """`requote`, `pause`, or empty when neither is due."""
        if not self.requote_ns or self.since is None or now - self.since < self.requote_ns:
            return ""
        if self.pause_ns and self.before_pause and self.run >= self.before_pause:
            return "pause"
        return "requote"

    def requoted(self, now: int) -> None:
        self.run += 1
        self.since = now

    def pause(self, now: int) -> None:
        self.until = now + self.pause_ns
        self.since = None
        self.run = 0

    def paused(self, now: int) -> bool:
        return self.until is not None and now < self.until

    def resume(self) -> None:
        self.until = None
        self.since = None


def close_all(strategy: Any, instrument_id: InstrumentId) -> None:
    """`close_all_positions`, or on spot a sell of each held long's free coin; a spot short
    is coin sold from inventory, which is not bought back."""
    if not _spot.spot(strategy, instrument_id):
        strategy.close_all_positions(instrument_id)
        return
    cache, sid = strategy.cache, strategy.id
    asks = [
        o
        for o in cache.orders_open(instrument_id=instrument_id, strategy_id=sid)
        if o.side == OrderSide.SELL and o.order_type == OrderType.LIMIT
    ]
    locked = sum((o.leaves_qty.as_decimal() for o in asks), Decimal(0))
    for position in cache.positions_open(instrument_id=instrument_id, strategy_id=sid):
        if position.is_long:
            _locked(strategy, position, locked)


def cancel_stale(strategy: Any, instrument_id: InstrumentId) -> None:
    """At start, cancel the orders the cache kept from before it: a cancel sent while the
    node stopped can be cut off by the disconnect, and the cache then holds a quote the
    venue no longer does. The cancel-all is read back, so each one closes."""
    cache, sid = strategy.cache, strategy.id
    stale = cache.orders_open(instrument_id=instrument_id, strategy_id=sid)
    stale += cache.orders_inflight(instrument_id=instrument_id, strategy_id=sid)
    if stale:
        strategy.log.info(f"{len(stale)} {instrument_id} orders from before the start: cancelling")
        strategy.cancel_all_orders(instrument_id)


def close_on_stop(strategy: Any, instrument_id: InstrumentId) -> None:
    """`close_all`, except on spot while the node itself stops: the coin stays in the wallet
    and the desk that starts next on it takes the holding as its stock."""
    if _spot.spot(strategy, instrument_id) and shutdown.stopping(strategy.cache):
        strategy.log.info(f"node stopping: {instrument_id} quotes cancelled, its stock kept")
        return
    close_all(strategy, instrument_id)


def flatten(strategy: Any, instrument_id: InstrumentId) -> bool:
    """Off spot: cancel this desk's quotes, then, once none works or is in flight, close what
    it holds reduce-only; a close in flight is waited for, never doubled. Call it every tick
    until it returns True, flat with nothing working: one close can be refused."""
    cache, sid = strategy.cache, strategy.id
    found = cache.orders_open(instrument_id=instrument_id, strategy_id=sid)
    found += cache.orders_inflight(instrument_id=instrument_id, strategy_id=sid)
    working = list({o.client_order_id: o for o in found}.values())
    held = cache.positions_open(instrument_id=instrument_id, strategy_id=sid)
    quotes = [o for o in working if not o.is_reduce_only]
    for order in quotes:
        if not order.is_pending_cancel and not order.is_closed:
            strategy.cancel_order(order)
    if quotes:
        return False
    if held and not working:
        strategy.close_all_positions(instrument_id)
    return not held and not working


def _locked(strategy: Any, position: Any, locked: Decimal) -> None:
    """Sell the free coin, then what this desk's own asks lock as a second order, which waits
    for their cancel. Bybit's spot wallet reports no coin locked by a resting ask, so the free
    coin is the holding less the asks: a sell sized to the wallet's free was refused whole."""
    instrument = strategy.cache.instrument(position.instrument_id)
    free = _spot.sellable(strategy, position)
    held = floor_lot(instrument, min(position.quantity.as_decimal(), _spot.holding(position)))
    first = floor_lot(instrument, min(free.as_decimal() if free else Decimal(0), held - locked))
    rest = floor_lot(instrument, min(locked, held - max(first, Decimal(0))))
    price = float(position.avg_px_open)
    for qty, tags in ((first, None), (rest, ["MM_STOP_LOCKED"])):
        if qty <= 0 or dust(instrument, qty, price):
            continue
        order = strategy.order_factory.market(
            instrument_id=position.instrument_id,
            order_side=OrderSide.SELL,
            quantity=instrument.make_qty(qty),
            reduce_only=True,
            tags=tags,
        )
        strategy.submit_order(order, position_id=position.id)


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
        levels: int = 1,
        wait_seconds: float | None = None,
        max_drift: float = 0.005,
    ) -> None:
        self._strategy = strategy
        self._instrument = instrument
        self._size = instrument.make_qty(trade_size)
        self._trade_size = trade_size
        self._max = max_inventory
        self._wanted = Quote(None, None)
        self._book_ns: int | None = None
        self.submitted = {OrderSide.BUY: 0, OrderSide.SELL: 0}
        self.amended = 0
        self.paced = 0
        #: Sides whose amend or submit the pace held back; `retry` sends them.
        self.deferred: set[OrderSide] = set()
        #: Slots taken for a two-sided submit; -1 when the pace refused the pair.
        self._prepaid = 0
        self.out = {OrderSide.BUY: 0, OrderSide.SELL: 0}
        self.refused = {OrderSide.BUY: 0, OrderSide.SELL: 0}
        self._refused_ns = {OrderSide.BUY: 0, OrderSide.SELL: 0}
        self.spot = _spot.spot(strategy, instrument.id)
        self.stock = (
            SpotStock(strategy, instrument, levels, wait_seconds, max_drift) if self.spot else None
        )

    def fee(self, configured: float) -> float:
        """The maker fee a floor must clear: on spot at least the venue's, 0.1% on Bybit,
        where every rule's default is a perpetual's 0.02%."""
        return max(configured, float(self._instrument.maker_fee)) if self.spot else configured

    def resize(self, size: Decimal, bound: Decimal) -> None:
        """Off spot: the quote size and the inventory bound, from a budget."""
        self._size = self._instrument.make_qty(size)
        self._trade_size = size
        self._max = bound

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

    def inventory(self) -> Decimal:
        """What a model reads as inventory, in the rule's units: `position()` off spot. On
        spot the holding is the stock, so it reads the distance from the stock, with one quote
        size read as `trade_size`: a full stock is flat, sold out is short one quote."""
        if self.stock is None or self.stock.size is None:
            return self.position()
        off = self.stock.held() - self.stock.levels * self.stock.size
        return off / self.stock.size * self._trade_size

    def allowed(self, side: OrderSide) -> bool:
        """Whether a full fill on `side` keeps |position| within `max_inventory`. On spot a bid
        only while the holding plus one quote stays inside `SpotStock.bound`: a bid re-placed
        on a cancel, before the stock is checked again, would otherwise buy past it."""
        if self.stock is not None:
            if side == OrderSide.SELL or self.stock.size is None:
                return True
            return self.stock.held() + self.stock.size <= self.stock.bound()
        size = self._size.as_decimal()
        after = self.position() + (size if side == OrderSide.BUY else -size)
        return abs(after) <= self._max

    def _working(self, side: OrderSide) -> list[Any]:
        cache, sid = self._strategy.cache, self._strategy.id
        found = cache.orders_open(instrument_id=self.instrument_id, strategy_id=sid, side=side)
        found += cache.orders_inflight(instrument_id=self.instrument_id, strategy_id=sid, side=side)
        return list({order.client_order_id: order for order in found}.values())

    def place(
        self,
        quote: Quote,
        size: Decimal | None = None,
        buy: bool = True,
        touch: Top | None = None,
        sell: bool = True,
    ) -> None:
        """`size` replaces the quote size from here on; None keeps the current one. On spot
        the size is the stock's, and a quote missing a side, or a stock not ready, is none.
        `buy` False drops the bid and any restock: a `FallGuard` that is on; `sell` False
        drops the ask, its mirror. With `touch` a stock or rebalance order rests post-only
        there, as `SpotStock.ready`."""
        if size is not None:
            self._size = self._instrument.make_qty(size)
        now = self._strategy.clock.timestamp_ns()
        for side, ns in self._refused_ns.items():
            if self.out[side] and now - ns > STEP_HOLD_NS:
                self.out[side] = 0
        if self.stock is not None:
            if roster.leaving(self._strategy.cache, self._strategy.id):
                self._wanted = Quote(None, None)
                self.stock.leave()
                return
            if quote.bid is None or quote.ask is None:
                quote = Quote(None, None)
            elif not self.stock.ready((quote.bid + quote.ask) / 2.0, touch, buy=buy):
                self._wanted = Quote(None, None)
                return
            assert self.stock.size is not None
            self._size = self._instrument.make_qty(self.stock.size)
            quote = self._outside(quote)
        if not buy:
            quote = Quote(None, quote.ask)
        if not sell:
            quote = Quote(quote.bid, None)
        self._wanted = quote
        self.deferred.clear()
        self._both((OrderSide.BUY, OrderSide.SELL))

    def retry(self) -> None:
        """Send what the pace held back, toward the quote last placed; the order it would have
        moved keeps resting meanwhile."""
        sides = tuple(self.deferred)
        self.deferred.clear()
        self._both(sides)

    def _both(self, sides: tuple[OrderSide, ...]) -> None:
        """Two empty sides take the pace together or wait together, so no desk rests a bid
        for want of a slot for its ask."""
        wanted = self._wanted.bid is not None and self._wanted.ask is not None
        if len(sides) == 2 and wanted and not any(map(self._working, sides)):
            now = self._strategy.clock.timestamp_ns()
            self._prepaid = pace(self._strategy).take(2, now) or -1
        try:
            for side in sides:
                self._side(side, cancel=True)
        finally:
            self._prepaid = 0

    def _outside(self, quote: Quote) -> Quote:
        """Spot: a bid at most a tick under the best ask, an ask at least a tick over the best
        bid. A post-only quote that would cross is rejected whole, and the side left empty."""
        book = self._strategy.cache.order_book(self.instrument_id)
        if quote.bid is None or quote.ask is None or book is None:
            return quote
        tick = float(self._instrument.price_increment)
        bid, ask = book.best_bid_price(), book.best_ask_price()
        top = quote.bid if ask is None else min(quote.bid, float(ask) - tick)
        bottom = quote.ask if bid is None else max(quote.ask, float(bid) + tick)
        return Quote(top, bottom)

    @property
    def quoting(self) -> bool:
        """Whether a quote is wanted on either side: not while a stock order works."""
        return self._wanted.bid is not None or self._wanted.ask is not None

    def on_canceled(self, side: OrderSide) -> None:
        self._side(side, cancel=False)

    def on_rejected(self, order: Any) -> None:
        """A post-only refusal re-places its side at once, a tick further out, up to `MAX_STEPS`
        ticks; never at market. The venue's book can sit a tick or two from the feed's."""
        if not refused_post_only(order) or order.instrument_id != self.instrument_id:
            return
        if any(t.startswith("MM_") for t in order.tags or []):
            # A stock or rebalance order: `SpotStock` steps its own refusals out.
            return
        side = order.side
        self.refused[side] += 1
        self._refused_ns[side] = self._strategy.clock.timestamp_ns()
        if self.out[side] < MAX_STEPS:
            self.out[side] += 1
            self._side(side, cancel=False)

    def stop_quoting(self) -> None:
        """Want no quote, so no cancel confirmation re-places one; cancels nothing."""
        self._wanted = Quote(None, None)
        self.deferred.clear()

    def withdraw(self) -> None:
        self._wanted = Quote(None, None)
        self.deferred.clear()
        self._strategy.cancel_all_orders(self.instrument_id)

    def _amend(self, working: list[Any], price: Any, size: Any) -> bool:
        """On spot, move the side's one order to `price` rather than cancel it: a cancel
        leaves the side empty until it is confirmed, and an ask's coin stays locked till then.
        True when the side is handled: amended, or an amend already in flight."""
        if len(working) != 1 or not working[0].is_open or working[0].is_pending_cancel:
            return False
        order = working[0]
        if order.is_pending_update:
            return True
        if order.side == OrderSide.BUY and order.quantity != size:
            return False
        if not pace(self._strategy).take(1, self._strategy.clock.timestamp_ns(), keep=KEEP):
            self.paced += 1
            self.deferred.add(order.side)
            return True
        self._strategy.modify_order(order, price=price)
        self.amended += 1
        return True

    def _side(self, side: OrderSide, *, cancel: bool) -> None:
        price = self._wanted.bid if side == OrderSide.BUY else self._wanted.ask
        if price is not None and not self.allowed(side):
            price = None
        if price is not None and self.out[side]:
            step = self.out[side] * float(self._instrument.price_increment)
            price = price - step if side == OrderSide.BUY else price + step
        working = self._working(side)
        wanted = None if price is None else self._instrument.make_price(price)
        size = self._size
        if self.stock is not None and side == OrderSide.SELL and wanted is not None:
            qty = self.stock.ask_qty(price)
            if qty <= 0:
                wanted = None
            else:
                size = self._instrument.make_qty(qty)
        if (
            wanted is not None
            and len(working) == 1
            and working[0].is_open
            and not working[0].is_pending_cancel
            and working[0].price == wanted
            and (working[0].quantity == size or side == OrderSide.SELL)
        ):
            return
        if self.stock is not None and wanted is not None and self._amend(working, wanted, size):
            return
        if cancel:
            for order in working:
                if order.is_open and not order.is_pending_cancel:
                    self._strategy.cancel_order(order)
        if wanted is None or working:
            return
        if self._prepaid > 0:
            self._prepaid -= 1
        elif self._prepaid < 0 or not pace(self._strategy).take(
            1, self._strategy.clock.timestamp_ns()
        ):
            self.paced += 1
            self.deferred.add(side)
            return
        order = self._strategy.order_factory.limit(
            instrument_id=self.instrument_id,
            order_side=side,
            quantity=size,
            price=wanted,
            post_only=True,
        )
        self._strategy.submit_order(order)
        self.submitted[side] += 1
