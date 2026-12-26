"""One bid and one ask about the mid, the side that sheds inventory tightened in proportion
to it, refreshed every `quote_interval_seconds` and once the mid is `requote_threshold` from
the quoted one, at most once per `requote_min_seconds`. Each side rests at least half of
`fee_spread` from the mid. On spot `SpotStock` holds `stock_levels` quote sizes, its stock and
resting bid together `mm_share()` of free cash, and restocks post-only at the touch.
"""

from collections import Counter
from datetime import timedelta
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

from ...risk.universe import roster
from .._record import guarded
from ._quoting import (
    FallGuard,
    Idle,
    LossLimit,
    Quote,
    Quoter,
    Top,
    close_all,
    depth,
    fee_spread,
    on_grid,
    top,
)

#: The most either side may be tightened, as a fraction of the half-spread.
MAX_SKEW = Decimal("0.5")

TIMER = "quote_timer"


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
    requote_threshold: float | None = 0.001
    #: Seconds from one quote to a book-driven re-quote, which moves at most one order a side:
    #: a coin sends at most two amends per this, against Bybit spot's per-account order rate.
    requote_min_seconds: float = 5.0
    #: Maker fee per side, a fraction of price; 0.0002 is Bybit's VIP 0 perpetual rate. On
    #: spot the venue's own, 0.1% on Bybit, is used where it is higher.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee`: the narrowest bid-to-ask distance, and half of it the nearest
    #: either side may rest to the mid. 0.002 holds each side 10 bps past its own fee.
    fee_margin: float = 0.002
    #: Seconds without a book update before quotes are withdrawn: a break, not a widening.
    stale_book_seconds: float = 30.0
    #: On spot, the quote sizes held as stock; the bid may take the holding to twice this.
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
    #: On spot: this desk's loss on its coin, fees in and coin marked at the bid, past this
    #: fraction of the free quote balance its size was taken from, sells the coin at market
    #: and quotes nothing for `loss_cooloff_seconds`, across restarts. 0 or None turns it off.
    loss_limit_fraction: float | None = 0.01
    loss_cooloff_seconds: float | None = 86400.0
    book_depth: int = 50
    close_positions_on_stop: bool = True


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
        self.loss: LossLimit | None = None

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
        if self._quoter.stock is not None:
            self.loss = LossLimit(
                self.instrument, cfg.loss_limit_fraction, cfg.loss_cooloff_seconds
            )
        self.subscribe_order_book_deltas(
            instrument_id=self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, cfg.book_depth),
        )
        self.clock.set_timer(
            name=TIMER,
            interval=timedelta(seconds=cfg.quote_interval_seconds),
            callback=self._on_quote_timer,
        )
        self.log.info(
            f"inventory_skew started | spread {self.spread_pct} | full skew at "
            f"{self._threshold()} | limit {self.max_inventory} | "
            f"every {cfg.quote_interval_seconds}s"
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        """Tracks the mid only; quotes move on the timer."""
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
            if self._moved(self.clock.timestamp_ns()):
                self.counts["book_requotes"] += 1
                self._refresh()

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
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
            close_all(self, self.instrument_id)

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
        if self._lost(now, at) or self._paused(now):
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
        """Trip or release the fall guard; not read while the coin sits out a loss limit."""
        if self.loss is not None and self.loss.until is not None and now < self.loss.until:
            return
        if not self.fall.changed(now):
            return
        fell = f"{self.instrument_id} mid {self.fall.fall(now):.2%} under its "
        window = self.config.guard_window_seconds
        if self.fall.on:
            self.counts["fall_guard"] += 1
            self.log.warning(f"fall guard: {fell}{window}s high; bid pulled")
        else:
            self.counts["fall_guard_released"] += 1
            self.log.info(f"fall guard released: {fell}{window}s high")

    def _lost(self, now: int, at: Top) -> bool:
        """Past the loss limit, or inside its cool-off: sell what is held, quote nothing.
        Read before the idle pause, so a paused desk holding its stock still trips."""
        loss, quoter, cfg = self.loss, self._quoter, self.config
        if loss is None or quoter is None or quoter.stock is None:
            return False
        loss.base = quoter.stock.cash
        if loss.tripped(now, at.bid):
            self.counts["loss_limit"] += 1
            self.log.warning(
                f"loss limit on {self.instrument_id}: lost {-loss.pnl(at.bid):.2f} past "
                f"{loss.limit():.2f} ({cfg.loss_limit_fraction:g} of {loss.base:.2f}); selling "
                f"out at market, out for {cfg.loss_cooloff_seconds}s"
            )
        if not loss.out(now):
            return False
        self.idle.resume()
        if quoter.quoting:
            quoter.withdraw()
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
        half_spread = self.spread_pct / Decimal(2)
        bid_spread = ask_spread = half_spread
        if position > 0:
            ask_spread -= half_spread * skew_fraction
        elif position < 0:
            bid_spread -= half_spread * skew_fraction
        floor = fee_spread(self._quoter.fee(self.config.maker_fee), self.config.fee_margin)
        nearest = Decimal(str(floor / 2.0))
        bid_spread = max(bid_spread, nearest)
        ask_spread = max(ask_spread, nearest)
        quote = on_grid(
            Quote(
                float(self._current_mid * (Decimal(1) - bid_spread)),
                float(self._current_mid * (Decimal(1) + ask_spread)),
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
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid if bid_ok else None} / {quote.ask if ask_ok else None} | "
            f"mid {self._current_mid} position {position} skew {skew_fraction:.3f} | "
            f"spreads {bid_spread:.5f} / {ask_spread:.5f} | limit {self.max_inventory}"
        )
        self._quoter.place(quote, buy=not self.fall.on, touch=at)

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
