"""Quotes that widen near a confirmed swing level, and can lean toward its bounce side.

The desk's own design, drawing on "Evidence and Behaviour of Support and
Resistance Levels in Financial Time Series" (Chung and Bellotti, arXiv
2101.07410) for two things: a level is a recent extreme, and its width is the
mean absolute price increment. The paper states no quoting rule.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import Bar, BarType, OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled, OrderRejected
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from ...facts.structure import Fold
from .._record import guarded
from ._quoting import Quote, Quoter, close_on_stop, depth, fee_spread, on_grid, top

TIMER = "level_aware_quote"


class LevelAwareConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price unless named in level widths; sizes in quantity units."""

    instrument_id: InstrumentId
    #: Closed bars the swings are confirmed on. The paper used one-minute prices.
    bar_type: BarType
    trade_size: Decimal
    #: Neither side quotes if a full fill there would take |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: Each side's distance from the centre with no level near (0.0005 = 5 bps).
    half_spread: float = 0.0005
    #: Bars each side of a swing, as `facts.structure.Fold` confirms one.
    swing_reach: int = 10
    #: Bars in the level width: the mean absolute close-to-close change, which
    #: is the paper's equation (1) made causal and rolling.
    width_window: int = 100
    #: Level widths over which proximity falls by e. Proximity is 1 at a level.
    decay_widths: float = 2.0
    #: Dimensionless: at a level both half-spreads are `1 + level_widening` times.
    level_widening: float = 1.0
    #: Dimensionless 0..1: at a level, the inventory target as a share of
    #: `max_inventory` on the bounce side. Off by default: the desk's 40-seed
    #: twin found no bounce premium at swing levels (quant-research twin-seeds.md).
    bounce_lean: float = 0.0
    #: Dimensionless 0..1: at `max_inventory` off target the centre moves this
    #: many half-spreads against the excess.
    inventory_skew: float = 0.5
    quote_interval_seconds: int = 5
    book_depth: int = 10
    #: Maker fee per side, a fraction of price. 0.0002 is Bybit's VIP 0 perpetual
    #: rate ("Bybit Trading Fee Structure", updated 2026-12-07); spot is 0.001.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee` to give the narrowest bid-to-ask distance, a fraction.
    fee_margin: float = 0.0
    #: Seconds without a book update before quotes are withdrawn: a break, not a widening.
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True


class Width:
    """Mean absolute close-to-close change over the last `window` bars, in price units."""

    def __init__(self, window: int) -> None:
        if window < 1:
            raise ValueError(f"window must be at least 1, got {window}")
        self._steps: deque[float] = deque(maxlen=window)
        self._last: float | None = None

    def update(self, close: float) -> None:
        if self._last is not None:
            self._steps.append(abs(close - self._last))
        self._last = close

    @property
    def value(self) -> float | None:
        if len(self._steps) < (self._steps.maxlen or 0):
            return None
        mean = sum(self._steps) / len(self._steps)
        return mean if mean > 0.0 else None


def proximity(level: float | None, mid: float, width: float, decay_widths: float) -> float:
    """1 at the level, e^-1 at `decay_widths` widths from it, 0 with no level.

    Price through the level reads as at it, until `Fold` drops the level on a
    close beyond it.
    """
    if level is None:
        return 0.0
    return math.exp(-abs(level - mid) / width / decay_widths)


def quotes(
    mid: float,
    half_spread: float,
    held: float,
    support: float,
    resistance: float,
    *,
    widening: float,
    lean: float,
    inventory_skew: float,
) -> tuple[float, float]:
    """Bid and ask. `held` is position over `max_inventory`; `support` and
    `resistance` are proximities, 0..1."""
    half = half_spread * (1.0 + widening * max(support, resistance))
    target = lean * (support - resistance)
    centre = mid * (1.0 - inventory_skew * half_spread * (held - target))
    return centre - mid * half, centre + mid * half


class LevelAware(Strategy):
    """Widens both quotes near the latest live swing high or low; leans only if told to."""

    def __init__(self, config: LevelAwareConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.fold = Fold(reach=config.swing_reach)
        self.width = Width(config.width_window)
        self.counts: Counter[str] = Counter()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}; not quoting")
            self.stop()
            return
        self._book = OrderBook(self.instrument.id, book_type=BookType.L2_MBP)
        self._quoter = Quoter(
            self, self.instrument, self.config.trade_size, self.config.max_inventory
        )
        self.subscribe_bars(self.config.bar_type)
        self.subscribe_order_book_deltas(
            self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, self.config.book_depth),
        )
        self.clock.set_timer(
            TIMER, timedelta(seconds=self.config.quote_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        self.fold.update(float(bar.high), float(bar.low), float(bar.close))
        self.width.update(float(bar.close))

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        if self._book is not None:
            self._book.apply_deltas(deltas)
            if self._quoter is not None:
                self._quoter.saw_book(deltas.ts_init)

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
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def levels(self, mid: float) -> tuple[float, float]:
        """Proximity to the live swing low below and the live swing high above, 0..1."""
        width = self.width.value
        if width is None:
            return 0.0, 0.0
        cfg, fold = self.config, self.fold
        low = fold.low if fold.low_live else None
        high = fold.high if fold.high_live else None
        return (
            proximity(low, mid, width, cfg.decay_widths),
            proximity(high, mid, width, cfg.decay_widths),
        )

    def refresh(self) -> None:
        if self._book is None or self._quoter is None or self.instrument is None:
            return
        if self._quoter.stale(self.clock.timestamp_ns(), self.config.stale_book_seconds):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {self.config.stale_book_seconds}s")
            self._quoter.withdraw()
            return
        at = top(self._book)
        if at is None:
            self.counts["no_book"] += 1
            self.log.info("not quoting: the book is empty, one-sided or crossed")
            self._quoter.withdraw()
            return
        cfg = self.config
        if self.width.value is None:
            self.counts["levels_warming"] += 1
        support, resistance = self.levels(at.mid)
        held = float(self._quoter.inventory() / cfg.max_inventory) if cfg.max_inventory else 0.0
        bid, ask = quotes(
            at.mid,
            cfg.half_spread,
            held,
            support,
            resistance,
            widening=cfg.level_widening,
            lean=cfg.bounce_lean,
            inventory_skew=cfg.inventory_skew,
        )
        quote = on_grid(
            Quote(bid, ask),
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(cfg.maker_fee), cfg.fee_margin),
        )
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        if max(support, resistance) >= 0.5:
            self.counts["near_level"] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} | mid {at.mid} support {support:.2f} "
            f"resistance {resistance:.2f} width {self.width.value} held {held:+.2f}"
        )
        self._quoter.place(quote)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.config.instrument_id)
