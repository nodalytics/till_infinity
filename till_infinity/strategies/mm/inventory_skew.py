"""One bid and one ask about the mid, the side that sheds inventory tightened in proportion
to it, refreshed every `quote_interval_seconds` and once the mid is `requote_threshold` from
the quoted one, at most once per `requote_min_seconds`. Each side rests at least half of
`fee_spread` from the mid. On spot `SpotStock` holds `stock_levels` quote sizes, its stock and
resting bid together `mm_share()` of free cash, and restocks post-only at the touch. Off spot,
with `TRADING_MM_PERP_SHARE` set, `stock_levels + 1` quotes spend that share of free cash; the
fall guard is mirrored for a rise, which pulls the ask, and the loss limit closes the position.
"""

import math
from collections import Counter
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide, OrderType
from nautilus_trader.model.events import OrderCanceled, OrderFilled, OrderRejected
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from ...facts.ranges import RangeState, Reading
from ...risk.universe import roster
from .._record import guarded
from ._quoting import (
    FallGuard,
    Idle,
    LossLimit,
    Quote,
    Quoter,
    Top,
    budget,
    cancel_stale,
    close_on_stop,
    depth,
    fee_spread,
    flatten,
    on_grid,
    perp_share,
    set_phased_timer,
    top,
)

#: The most either side may be tightened, as a fraction of the half-spread.
MAX_SKEW = Decimal("0.5")

TIMER = "quote_timer"


def spreads(
    position: Decimal, skew: Decimal, spread_pct: Decimal, floor: float
) -> tuple[Decimal, Decimal]:
    """Bid and ask distances from the mid, fractions of price: the side that sheds `position`
    tightened by `skew` of the half-spread, neither nearer than half of `floor`."""
    half = spread_pct / Decimal(2)
    bid = ask = half
    if position > 0:
        ask -= half * skew
    elif position < 0:
        bid -= half * skew
    nearest = Decimal(str(floor / 2.0))
    return max(bid, nearest), max(ask, nearest)


def widened(reading: Reading, bid: Decimal, ask: Decimal, factor: float) -> tuple[Decimal, Decimal]:
    """Out of the box, the side a break runs into `factor` times as far; both with no break."""
    if factor == 1.0 or not reading.out:
        return bid, ask
    f = Decimal(str(factor))
    if reading.broke > 0:
        return bid, ask * f
    if reading.broke < 0:
        return bid * f, ask
    return bid * f, ask * f


class InventorySkewConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    trade_size: Decimal
    #: Bid-to-ask distance before skew: 0.006 rests each side 30 bps from the mid.
    spread_pct: Decimal = Decimal("0.006")
    #: Off spot, the position at which the skew is full. On spot it is `stock_levels` quotes.
    inventory_threshold: Decimal = Decimal("5.0")
    #: Off spot, a side is not quoted if a full fill would take |position| past it. None
    #: means `inventory_threshold + trade_size`. On spot `SpotStock.bound` is the limit.
    max_inventory: Decimal | None = None
    quote_interval_seconds: int = 30
    #: Re-quote as soon as the mid is this fraction from the mid the quotes were priced at,
    #: not only on the timer: a quote left 30 s on a moved mid filled 6-13 bp from the mid
    #: against 30 bp asked. 0 or None leaves the timer alone.
    requote_threshold: float | None = 0.002
    #: Seconds from one quote to a book-driven re-quote, which moves at most one order a side:
    #: a coin sends at most two amends per this. Eleven coins at 5 s and 10 bp drew Bybit's
    #: "Too many visits" rate-limit refusals on the shared account.
    requote_min_seconds: float = 15.0
    #: Maker fee per side, a fraction of price; 0.0002 is Bybit's VIP 0 perpetual rate. On
    #: spot the venue's own, 0.1% on Bybit, is used where it is higher.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee`: the narrowest bid-to-ask distance, and half of it the nearest
    #: either side may rest to the mid. 0.002 holds each side 10 bps past its own fee.
    fee_margin: float = 0.002
    #: Seconds without a book update before quotes are withdrawn: a break, not a widening.
    stale_book_seconds: float = 30.0
    #: On spot, the quote sizes held as stock; the bid may take the holding to twice this.
    #: Off spot with a budget, the position at which the skew is full, in quote sizes.
    stock_levels: int = 3
    #: On spot, seconds a stock or rebalance order rests post-only at the touch before it goes
    #: at market; None sends it at market at once.
    rebalance_wait_seconds: float | None = 120.0
    #: And the fraction of price the mid may move against it before it goes at market.
    rebalance_max_drift: float = 0.005
    #: Seconds with no quote filled that count as one idle period; 0 or None turns idling off.
    idle_requote_seconds: float | None = 300.0
    #: Idle periods in a row, no quote filled between, before the quotes come out.
    idle_requotes_before_pause: int | None = 3
    #: Seconds a paused desk rests no quote; the stock is kept.
    idle_pause_seconds: float | None = 1800.0
    #: Fraction the mid may fall from its high of the last `guard_window_seconds` before the
    #: bid comes out; the ask keeps quoting and no stock or restock buys until it is back under
    #: two thirds of it. 0 or None turns the guard off.
    guard_drop: float | None = 0.03
    guard_window_seconds: float | None = 3600.0
    #: This desk's loss on its coin, fees in, past this fraction of the free quote balance
    #: its size was taken from - off spot without a budget, of `max_inventory` at the mid -
    #: closes it at market and quotes nothing for `loss_cooloff_seconds`, across restarts.
    #: Funding is not in it. 0 or None turns it off.
    loss_limit_fraction: float | None = 0.01
    loss_cooloff_seconds: float | None = 86400.0
    book_depth: int = 50
    close_positions_on_stop: bool = True
    #: `facts.ranges.RangeState` over 1-minute bars of the mid, logged on every quote. Measured in
    #: quant-research `research/docs/mm-range-drift.md`.
    range_reach: int = 5
    range_window: int = 30
    #: On spot, past this efficiency only the side that sheds the position quotes: a year of 18
    #: coins beat the same pause at random times on every coin. None turns it off.
    efficiency_gate: float | None = 0.30
    #: The same off spot. Off: on perps it beat the random pause on bars and lost to it on ticks.
    perp_efficiency_gate: float | None = None
    #: Out of the box, the side a break runs into is this many times as far; 1.0 is off, as
    #: measured - it did not beat a random-time widening.
    range_widening: float = 1.0
    #: The quote centre moves by this many bars of shrunk drift; 0 is off, as measured - leaning
    #: with the drift lost to leaning against it, t -2 to -7.6 over a year.
    drift_bars: float = 0.0


class InventorySkew(Strategy):
    """Long, the ask moves toward the mid by `|q| / threshold * MAX_SKEW` of the half-spread;
    short, the bid does. `Quoter` checks the bound at every submit."""

    def __init__(self, config: InventorySkewConfig) -> None:
        super().__init__(config)
        self.instrument_id = config.instrument_id
        self.trade_size = config.trade_size
        self.spread_pct = config.spread_pct
        self.inventory_threshold = config.inventory_threshold
        self.max_inventory = (
            config.max_inventory
            if config.max_inventory is not None
            else config.inventory_threshold + config.trade_size
        )
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self._current_mid: Decimal | None = None
        #: The mid and time the resting quotes were priced at; None while none is wanted.
        self._quoted: tuple[Decimal, int] | None = None
        self.counts: Counter[str] = Counter()
        self.idle = Idle(
            config.idle_requote_seconds,
            config.idle_requotes_before_pause,
            config.idle_pause_seconds,
        )
        self.fall = FallGuard(config.guard_drop, config.guard_window_seconds)
        self.range = RangeState(config.range_reach, config.range_window)
        self.loss: LossLimit | None = None
        self.share: float | None = None
        self.sized = True

    def on_start(self) -> None:
        cfg = self.config
        self.instrument = self.cache.instrument(self.instrument_id)
        if self.instrument is None:
            self.log.error(f"Could not find instrument {self.instrument_id}")
            self.stop()
            return
        self._book = OrderBook(instrument_id=self.instrument.id, book_type=BookType.L2_MBP)
        self._quoter = Quoter(
            self,
            self.instrument,
            self.trade_size,
            self.max_inventory,
            levels=cfg.stock_levels,
            wait_seconds=cfg.rebalance_wait_seconds,
            max_drift=cfg.rebalance_max_drift,
        )
        if self._quoter.stock is None:
            self.fall.mirror = True
            self.share = perp_share()
            self.sized = self.share is None
        self.loss = LossLimit(self.instrument, cfg.loss_limit_fraction, cfg.loss_cooloff_seconds)
        self.loss.replay(
            self.cache.positions_open(instrument_id=self.instrument.id, strategy_id=self.id),
            self.clock.timestamp_ns(),
        )
        cancel_stale(self, self.instrument.id)
        self.subscribe_order_book_deltas(
            instrument_id=self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, cfg.book_depth),
        )
        set_phased_timer(self, TIMER, cfg.quote_interval_seconds, self._on_quote_timer)
        self.log.info(
            f"inventory_skew started | spread {self.spread_pct} | full skew at "
            f"{self._threshold()} | limit {self.max_inventory} | "
            f"every {cfg.quote_interval_seconds}s"
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        """Tracks the mid; quotes move on the timer, a moved mid, or a paced order's retry."""
        if not self._book:
            return
        self._book.apply_deltas(deltas)
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)
        bid = self._book.best_bid_price()
        ask = self._book.best_ask_price()
        if bid and ask:
            self._current_mid = Decimal((bid + ask) / 2)
            self.fall.update(deltas.ts_event, float(self._current_mid))
            self.range.observe(deltas.ts_event, float(self._current_mid))
            if self._moved(self.clock.timestamp_ns()):
                self.counts["book_requotes"] += 1
                self._refresh()
            elif self._quoter is not None and self._quoter.deferred:
                self._quoter.retry()

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._closing():
            flatten(self, self.instrument_id)  # the close follows the last cancel it waited on
            return
        if self._quoter is not None and order is not None and not self._leaving():
            self._quoter.on_canceled(order.side)

    @guarded
    def on_order_rejected(self, event: OrderRejected) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
            self._quoter.on_rejected(order)

    @guarded
    def on_order_filled(self, event: OrderFilled) -> None:
        if self.loss is not None:
            self.loss.fill(event)
        if self._quote(self.cache.order(event.client_order_id)):
            self.idle.filled(self.clock.timestamp_ns())

    @staticmethod
    def _quote(order: Any) -> bool:
        """A quote: stock, rebalance and closing orders are tagged `MM_` or at market."""
        if order is None or order.order_type != OrderType.LIMIT:
            return False
        return not any(t.startswith("MM_") for t in order.tags or [])

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.instrument_id)

    def _moved(self, now: int) -> bool:
        """The mid is `requote_threshold` from the quoted one and `requote_min_seconds` passed."""
        cfg = self.config
        if not cfg.requote_threshold or self._quoted is None or self._current_mid is None:
            return False
        mid, at = self._quoted
        if now - at < cfg.requote_min_seconds * 1e9:
            return False
        return abs(self._current_mid / mid - 1) >= Decimal(str(cfg.requote_threshold))

    @guarded
    def _on_quote_timer(self, _event: object) -> None:
        self._refresh()

    def _refresh(self) -> None:
        """Refresh quotes. The Quoter replaces a side only once its cancel is confirmed."""
        self._quoted = None
        if self._quoter is None or self._book is None or self.instrument is None:
            return
        if self._leaving() or self._closing():
            self._quoter.stop_quoting()
            self.idle.stop()
            flatten(self, self.instrument_id)
            return
        self._on_quote()

    def _on_quote(self) -> None:
        assert self._quoter is not None
        assert self._book is not None
        assert self.instrument is not None
        if not self._current_mid:
            self.counts["no_book"] += 1
            self.log.warning("Cannot quote - no mid price available")
            return
        now = self.clock.timestamp_ns()
        stale = self.config.stale_book_seconds
        if self._quoter.stale(now, stale):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {stale}s")
            self.idle.stop()
            self._quoter.withdraw()
            return
        at = top(self._book)
        if at is None:
            self.counts["no_book"] += 1
            self.log.info("not quoting: the book is one-sided or crossed")
            self.idle.stop()
            self._quoter.withdraw()
            return
        self._guard(now)
        if not self._budgeted(at) or self._lost(now, at) or self._paused(now):
            return
        due = self.idle.due(now)
        if due == "pause":
            self._pause(now)
            return
        if due == "requote":
            # Every refresh re-prices about the mid already; an idle period is only counted.
            self.counts["idle_requotes"] += 1
            self.idle.requoted(now)
        self._place_orders(at)
        if self._quoter.quoting:
            self.idle.start(now)
            self._quoted = (self._current_mid, now)
        else:
            self.idle.stop()

    def _guard(self, now: int) -> None:
        """Trip or release the fall guard, and its mirror off spot; not read while the coin
        sits out a loss limit."""
        if self.loss is not None and self.loss.until is not None and now < self.loss.until:
            return
        was = (self.fall.on, self.fall.up)
        if not self.fall.changed(now):
            return
        window = self.config.guard_window_seconds
        if self.fall.on != was[0]:
            fell = f"{self.instrument_id} mid {self.fall.fall(now):.2%} under its {window}s high"
            if self.fall.on:
                self.counts["fall_guard"] += 1
                self.log.warning(f"fall guard: {fell}; bid pulled")
            else:
                self.counts["fall_guard_released"] += 1
                self.log.info(f"fall guard released: {fell}")
        if self.fall.up != was[1]:
            rose = f"{self.instrument_id} mid {self.fall.rise(now):.2%} over its {window}s low"
            if self.fall.up:
                self.counts["rise_guard"] += 1
                self.log.warning(f"rise guard: {rose}; ask pulled")
            else:
                self.counts["rise_guard_released"] += 1
                self.log.info(f"rise guard released: {rose}")

    def _closing(self) -> bool:
        """Off spot, past the loss limit with a position or an order still to clear."""
        loss, sid = self.loss, self.id
        if self._quoter is None or self._quoter.stock is not None or loss is None:
            return False
        if loss.until is None:
            return False
        iid = self.instrument_id
        return bool(
            self.cache.positions_open(instrument_id=iid, strategy_id=sid)
            or self.cache.orders_open(instrument_id=iid, strategy_id=sid)
            or self.cache.orders_inflight(instrument_id=iid, strategy_id=sid)
        )

    def _leaving(self) -> bool:
        """Off spot, a desk the scan is retiring; on spot `Quoter.place` sells the stock."""
        return (
            self._quoter is not None
            and self._quoter.stock is None
            and roster.leaving(self.cache, self.id)
        )

    def _budgeted(self, at: Top) -> bool:
        """Off spot with a budget, size the quotes from it once; under the minimum, none."""
        if self.sized or self.share is None or self._quoter is None or self.instrument is None:
            return self.sized
        levels = self.config.stock_levels
        size, cash = budget(self, self.instrument, at.mid, levels + 1, self.share)
        if size is None:
            self.counts["unsized"] += 1
            return False
        self.trade_size, self.inventory_threshold = size, size * levels
        self.max_inventory = size * (levels + 1)
        self._quoter.resize(size, self.max_inventory)
        if self.loss is not None:
            self.loss.base = cash
        self.sized = True
        self.log.info(
            f"quote size {size}, limit {self.max_inventory}: {self.share:g} of {cash:.2f}"
        )
        return True

    def _lost(self, now: int, at: Top) -> bool:
        """Past the loss limit, or inside its cool-off: close what is held, quote nothing.
        Read before the idle pause, so a paused desk holding its stock still trips."""
        loss, quoter, cfg = self.loss, self._quoter, self.config
        if loss is None or quoter is None:
            return False
        if quoter.stock is not None:
            loss.base = quoter.stock.cash
        elif loss.base is None:
            loss.base = float(self.max_inventory) * at.mid
        mark = at.bid if loss.coin >= 0 else at.ask
        if loss.tripped(now, mark):
            self.counts["loss_limit"] += 1
            self.log.warning(
                f"loss limit on {self.instrument_id}: lost {-loss.pnl(mark):.2f} past "
                f"{loss.limit():.2f} ({cfg.loss_limit_fraction:g} of {loss.base:.2f}); closing "
                f"at market, out for {cfg.loss_cooloff_seconds}s"
            )
        if quoter.stock is None and loss.until is not None:
            quoter.stop_quoting()
            if not flatten(self, self.instrument_id):
                return True  # read before `out`, which would zero the P&L of a held position
        if not loss.out(now):
            return False
        self.idle.resume()
        if quoter.quoting:
            quoter.withdraw()
        if quoter.stock is not None:
            quoter.stock.leave()
        return True

    def _paused(self, now: int) -> bool:
        """No quote rests through a pause; a leaving desk ends it, to sell its stock."""
        if self.idle.until is None:
            return False
        if roster.leaving(self.cache, self.id):
            self.idle.resume()
            return False
        if self.idle.paused(now):
            return True
        self.idle.resume()
        self.log.info(f"resuming {self.instrument_id}: idle pause over")
        return False

    def _pause(self, now: int) -> None:
        cfg = self.config
        assert self._quoter is not None
        self.counts["idle_pauses"] += 1
        self.idle.pause(now)
        self.log.info(
            f"pausing {self.instrument_id} for {cfg.idle_pause_seconds}s: no quote filled in "
            f"{cfg.idle_requotes_before_pause} idle periods of {cfg.idle_requote_seconds}s; "
            "the stock is kept"
        )
        self._quoter.withdraw()

    def _threshold(self) -> Decimal:
        """On spot `Quoter.inventory` reads one quote size as `trade_size`, and the stock is
        `stock_levels` of them."""
        if self._quoter is not None and self._quoter.stock is not None:
            return self.config.stock_levels * self.trade_size
        return self.inventory_threshold

    def _place_orders(self, at: Top) -> None:
        assert self._quoter is not None
        assert self.instrument is not None
        assert self._current_mid is not None
        position = self._get_position()
        skew_fraction = self._calculate_skew(position)
        floor = fee_spread(self._quoter.fee(self.config.maker_fee), self.config.fee_margin)
        bid_spread, ask_spread = spreads(position, skew_fraction, self.spread_pct, floor)
        reading = self.range.reading
        cfg = self.config
        bid_spread, ask_spread = widened(reading, bid_spread, ask_spread, cfg.range_widening)
        centre = self._current_mid
        if cfg.drift_bars:
            centre *= Decimal(str(math.exp(reading.shrunk_drift() * cfg.drift_bars)))
        quote = on_grid(
            Quote(
                float(centre * (Decimal(1) - bid_spread)),
                float(centre * (Decimal(1) + ask_spread)),
            ),
            float(self.instrument.price_increment),
            at,
            floor,
        )
        bid_ok = self._quoter.allowed(OrderSide.BUY)
        ask_ok = self._quoter.allowed(OrderSide.SELL)
        if not bid_ok:
            self.counts["bid_at_limit"] += 1
        if not ask_ok:
            self.counts["ask_at_limit"] += 1
        buy, sell = not self.fall.on, not self.fall.up
        if self._trending(reading):
            self.counts["efficiency_gate"] += 1
            buy, sell = buy and position < 0, sell and position > 0
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid if bid_ok and buy else None} / "
            f"{quote.ask if ask_ok and sell else None} | "
            f"mid {self._current_mid} position {position} skew {skew_fraction:.3f} | "
            f"spreads {bid_spread:.5f} / {ask_spread:.5f} | limit {self.max_inventory} | "
            + " ".join(f"{k} {v:.6g}" for k, v in reading.features().items())
        )
        self._quoter.place(quote, buy=buy, touch=at, sell=sell)

    def _trending(self, reading: Reading) -> bool:
        """Past this product's efficiency gate; a warming reading never is."""
        assert self._quoter is not None
        cfg = self.config
        gate = cfg.efficiency_gate if self._quoter.stock is not None else cfg.perp_efficiency_gate
        return gate is not None and reading.efficiency is not None and reading.efficiency > gate

    def _calculate_skew(self, position: Decimal) -> Decimal:
        """The fraction of the half-spread the reducing side is tightened by, 0 to `MAX_SKEW`."""
        threshold = self._threshold()
        if threshold == 0:
            return Decimal(0)
        return min(abs(position) / threshold * MAX_SKEW, MAX_SKEW)

    def _get_position(self) -> Decimal:
        """This rule's own signed position, or on spot its distance from the stock."""
        assert self._quoter is not None
        return self._quoter.inventory()
