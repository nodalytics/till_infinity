"""Quotes centred on an imbalance-weighted micro-price rather than the mid.

`fair = mid + lean * (ask - bid) * (I - 1/2)`, with `I` the bid share of the
size on the first `imbalance_depth` levels. `lean = 1` at depth 1 is the
weighted mid, which "The micro-price" (Stoikov) finds noisier than its own
estimated adjustment; that estimate needs tick history this desk does not hold.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import Quote, Quoter, Top, on_grid, top

TIMER = "microprice_quote"


class MicropriceConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    trade_size: Decimal
    #: Neither side quotes if a full fill there would take |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: Each side's distance from the fair price, as a fraction (0.0005 = 5 bps).
    half_spread: float = 0.0005
    #: Dimensionless: 0 quotes around the mid, 1 around the weighted mid.
    lean: float = 1.0
    #: Book levels whose sizes make the imbalance.
    imbalance_depth: int = 1
    #: Dimensionless 0..1: at `max_inventory` the centre moves this many
    #: half-spreads against the position.
    inventory_skew: float = 0.5
    quote_interval_seconds: int = 5
    book_depth: int = 10
    close_positions_on_stop: bool = True


def fair(at: Top, lean: float) -> float:
    """The micro-price in price units. Between bid and ask while `lean` is in 0..1."""
    return at.mid + lean * (at.ask - at.bid) * (at.imbalance - 0.5)


def quotes(
    centre: float, half_spread: float, inventory: float, inventory_skew: float
) -> tuple[float, float]:
    """Bid and ask. `inventory` is position over `max_inventory`, -1..+1."""
    shifted = centre * (1.0 - inventory_skew * half_spread * inventory)
    return shifted - centre * half_spread, shifted + centre * half_spread


class Microprice(Strategy):
    """Leans both quotes toward the heavier side of the book, and away from inventory."""

    def __init__(self, config: MicropriceConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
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
        self.subscribe_order_book_deltas(
            self.instrument.id, book_type=BookType.L2_MBP, depth=self.config.book_depth
        )
        self.clock.set_timer(
            TIMER, timedelta(seconds=self.config.quote_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        if self._book is not None:
            self._book.apply_deltas(deltas)

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
            self._quoter.on_canceled(order.side)

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def refresh(self) -> None:
        if self._book is None or self._quoter is None or self.instrument is None:
            return
        cfg = self.config
        at = top(self._book, cfg.imbalance_depth)
        if at is None:
            self.counts["no_book"] += 1
            self.log.info("not quoting: the book is empty, one-sided or crossed")
            self._quoter.withdraw()
            return
        centre = fair(at, cfg.lean)
        held = float(self._quoter.position() / cfg.max_inventory) if cfg.max_inventory else 0.0
        bid, ask = quotes(centre, cfg.half_spread, held, cfg.inventory_skew)
        quote = on_grid(Quote(bid, ask), float(self.instrument.price_increment), at)
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} | mid {at.mid} fair {centre} "
            f"imbalance {at.imbalance:.2f} held {held:+.2f}"
        )
        self._quoter.place(quote)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            self.close_all_positions(self.config.instrument_id)
