"""Avellaneda-Stoikov quoting, after "High-frequency trading in a limit order book".

Reservation price `r = s (1 - q gamma sigma^2 tau)`, total spread
`gamma sigma^2 tau + (2 / gamma) ln(1 + gamma / k)`, both as fractions of the
mid `s`, with `q` the position in quote sizes and `sigma^2` the rolling
variance of the log mid per second.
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
    close_on_stop,
    depth,
    fee_spread,
    lots,
    on_grid,
    top,
)

TIMER = "avellaneda_stoikov_quote"


class AvellanedaStoikovConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    trade_size: Decimal
    #: Neither side quotes if a full fill there would take |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: Risk aversion, per fraction of price per quote size of inventory.
    gamma: float = 30.0
    #: Fill-intensity decay, per fraction of price: 2000 means intensity falls
    #: by e for every 5 bps a quote sits from the mid.
    k: float = 2000.0
    #: `T - t`, held constant. A continuous market has no close to run down to,
    #: so the horizon rolls; this is a choice, not an estimate.
    horizon_seconds: float = 300.0
    #: Returns in the variance estimate, each at least `vol_sample_seconds` apart.
    vol_window: int = 60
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


def quotes(
    mid: float, q: float, variance: float, gamma: float, k: float, horizon: float
) -> tuple[float, float]:
    """Bid and ask in price units. `variance` per second, `horizon` in seconds."""
    risk = gamma * variance * horizon
    reservation = mid * (1.0 - q * risk)
    half = (risk + (2.0 / gamma) * math.log1p(gamma / k)) / 2.0
    return reservation - mid * half, reservation + mid * half


class AvellanedaStoikov(Strategy):
    """Both quotes move against inventory together; the spread widens with variance."""

    def __init__(self, config: AvellanedaStoikovConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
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
        q = lots(self._quoter.inventory(), cfg.trade_size)
        bid, ask = quotes(at.mid, q, variance, cfg.gamma, cfg.k, cfg.horizon_seconds)
        quote = on_grid(
            Quote(bid, ask),
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(self.config.maker_fee), self.config.fee_margin),
        )
        for side, key in ((OrderSide.BUY, "bid_at_limit"), (OrderSide.SELL, "ask_at_limit")):
            if not self._quoter.allowed(side):
                self.counts[key] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid} / {quote.ask} | mid {at.mid} q {q:+.2f} "
            f"sigma {math.sqrt(variance):.3g}/s^0.5 | bid ok {self._quoter.allowed(OrderSide.BUY)} "
            f"ask ok {self._quoter.allowed(OrderSide.SELL)}"
        )
        self._quoter.place(quote)

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            close_on_stop(self, self.config.instrument_id)
