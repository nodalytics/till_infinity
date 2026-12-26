"""A spread that scales with short realised volatility, widened on the side toxic flow hits.

Half-spread `max(min_half_spread, vol_multiplier * sigma * sqrt(interval))`: the
move expected while a quote rests. A signed trade imbalance `s` (-1..+1, a
VPIN-style reading without volume buckets) multiplies the ask's half by
`1 + toxicity_widening * max(s, 0)` and the bid's by the mirror. A distance, never a pause.
"""

from __future__ import annotations

import math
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
from ._quoting import (
    MidVolatility,
    Quote,
    Quoter,
    TradeFlow,
    close_on_stop,
    depth,
    fee_spread,
    on_grid,
    top,
)

TIMER = "flow_guard_quote"


class FlowGuardConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    trade_size: Decimal
    #: Neither side quotes if a full fill there would take |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: The half-spread floor, as a fraction of price (0.0002 = 2 bps).
    min_half_spread: float = 0.0002
    #: Dimensionless: half-spreads per sigma over one quote interval.
    vol_multiplier: float = 2.0
    #: Dimensionless: at a one-sided tape the hit side's half-spread is
    #: `1 + toxicity_widening` times the other's.
    toxicity_widening: float = 2.0
    #: Trades in the imbalance window.
    flow_window: int = 200
    #: Dimensionless 0..1: at `max_inventory` the centre moves this many
    #: half-spreads against the position.
    inventory_skew: float = 0.5
    vol_window: int = 30
    vol_sample_seconds: float = 1.0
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


def half_spreads(
    variance: float,
    interval: float,
    flow: float,
    *,
    floor: float,
    multiplier: float,
    widening: float,
) -> tuple[float, float]:
    """Bid and ask half-spreads, fractions of price. `variance` per second, `flow` -1..+1."""
    base = max(floor, multiplier * math.sqrt(variance * interval))
    return base * (1.0 + widening * max(-flow, 0.0)), base * (1.0 + widening * max(flow, 0.0))


class FlowGuard(Strategy):
    """Widens with volatility, and widens the side a one-sided tape is lifting or hitting."""

    def __init__(self, config: FlowGuardConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
        self.flow = TradeFlow(config.flow_window)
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
        self.register_indicator_for_trade_ticks(self.instrument.id, self.flow)
        self.subscribe_trade_ticks(self.instrument.id)
        self.subscribe_order_book_deltas(
            self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, self.config.book_depth),
        )
        self.clock.set_timer(
            TIMER, timedelta(seconds=self.config.quote_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        if self._book is None:
            return
        self._book.apply_deltas(deltas)
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)
        at = top(self._book)
        if at is not None:
            self.vol.update(deltas.ts_event, at.mid)

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
            self._quoter.on_canceled(order.side)

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def _decline(self, key: str, why: str) -> None:
        self.counts[key] += 1
        self.log.info(f"not quoting: {why}")
        if self._quoter is not None:
            self._quoter.withdraw()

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
            self._decline("no_book", "the book is empty, one-sided or crossed")
            return
        variance = self.vol.variance
        if variance is None:
            self._decline("warming", f"variance warming, {self.vol.count}/{self.vol.window}")
            return
        cfg = self.config
        flow = self.flow.value if self.flow.initialized else 0.0
        below, above = half_spreads(
            variance,
            cfg.quote_interval_seconds,
            flow,
            floor=cfg.min_half_spread,
            multiplier=cfg.vol_multiplier,
            widening=cfg.toxicity_widening,
        )
        held = float(self._quoter.inventory() / cfg.max_inventory) if cfg.max_inventory else 0.0
        centre = at.mid * (1.0 - cfg.inventory_skew * min(below, above) * held)
        raw = Quote(centre - at.mid * below, centre + at.mid * above)
        quote = on_grid(
            raw,
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(self.config.maker_fee), self.config.fee_margin),
        )
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        if flow:
            self.counts["flow_widened"] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} | mid {at.mid} sigma {math.sqrt(variance):.3g}/s^0.5 "
            f"flow {flow:+.2f} ({'live' if self.flow.initialized else 'warming'}) held {held:+.2f}"
        )
        self._quoter.place(quote)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.config.instrument_id)
