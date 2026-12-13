"""A geometric grid of resting quotes, after NautilusTrader's dYdX grid market maker tutorial.

Rung `n` sits at `centre * (1 -/+ step)^n`, the centre moved against inventory;
the grid is replaced only when the mid has moved `requote_threshold`. A sweep
fills up to `num_levels` rungs at successively better prices, where a one-level
quote fills once. `step` scales with volatility; the maker-fee floor moves the
first rung out, never removes one.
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
from nautilus_trader.model.events import OrderCanceled, OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import MidVolatility, Quote, Quoter, Top, fee_spread, lots, on_grid, top

TIMER = "grid_mm_quote"


class GridMmConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    #: Size of every rung.
    trade_size: Decimal
    #: Worst case - position plus every working order on a side - never passes this.
    max_inventory: Decimal = Decimal("5")
    num_levels: int = 3
    #: The rung step's floor, a fraction of price (0.001 = 10 bps).
    min_step: float = 0.001
    #: Dimensionless: the step is at least this many sigmas over `vol_horizon_seconds`.
    step_vol_multiplier: float = 1.0
    #: Assumed: the time a rung is expected to rest before the next one is reached.
    vol_horizon_seconds: float = 60.0
    #: Fraction of price the mid must move before the whole grid is replaced.
    requote_threshold: float = 0.0005
    #: Fraction of price the centre moves down per quote size held long.
    skew_per_lot: float = 0.0
    vol_window: int = 30
    vol_sample_seconds: float = 1.0
    #: How often the requote test runs, seconds.
    quote_interval_seconds: int = 1
    book_depth: int = 10
    #: Maker fee per side, a fraction of price; 0.0002 is Bybit's VIP 0 perpetual rate.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee`: the narrowest distance between paired rungs, a fraction.
    fee_margin: float = 0.0
    #: Seconds without a book update before every rung is withdrawn.
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True


def step(variance: float | None, cfg: GridMmConfig) -> float:
    """Rung spacing, a fraction of price. `variance` per second; None reads as zero."""
    moved = math.sqrt((variance or 0.0) * cfg.vol_horizon_seconds)
    return max(cfg.min_step, cfg.step_vol_multiplier * moved)


def rungs(centre: float, inner: float, spacing: float, levels: int) -> list[Quote]:
    """Paired rungs, innermost first, `inner` then `spacing` apart, compounding.

    With `inner == spacing` this is the tutorial's `centre * (1 -/+ spacing)^n`.
    """
    return [
        Quote(
            centre * (1.0 - inner) * (1.0 - spacing) ** (n - 1),
            centre * (1.0 + inner) * (1.0 + spacing) ** (n - 1),
        )
        for n in range(1, levels + 1)
    ]


class GridMm(Strategy):
    """Rests `num_levels` rungs a side and replaces the grid only past a mid move."""

    def __init__(self, config: GridMmConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
        self.anchor: float | None = None
        self._wanted: list[tuple[OrderSide, float]] = []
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
        if self._book is None:
            return
        self._book.apply_deltas(deltas)
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)
        at = top(self._book)
        if at is not None:
            self.vol.update(deltas.ts_event, at.mid)

    @guarded
    def on_order_canceled(self, _event: OrderCanceled) -> None:
        self._fill()

    @guarded
    def on_order_filled(self, _event: OrderFilled) -> None:
        self._fill()

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def _working(self) -> list:
        iid, sid = self.config.instrument_id, self.id
        found = self.cache.orders_open(instrument_id=iid, strategy_id=sid)
        found += self.cache.orders_inflight(instrument_id=iid, strategy_id=sid)
        return list({order.client_order_id: order for order in found}.values())

    def _pull(self, key: str, why: str) -> None:
        self.counts[key] += 1
        self.log.info(f"not quoting: {why}")
        self._wanted = []
        self.anchor = None
        self.cancel_all_orders(self.config.instrument_id)

    def refresh(self) -> None:
        if self._book is None or self._quoter is None or self.instrument is None:
            return
        if self._quoter.stale(self.clock.timestamp_ns(), self.config.stale_book_seconds):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {self.config.stale_book_seconds}s")
            self._wanted = []
            self.anchor = None
            self._quoter.withdraw()
            return
        at = top(self._book)
        if at is None:
            self._pull("no_book", "the book is empty, one-sided or crossed")
            return
        moved = self.anchor is not None and abs(at.mid / self.anchor - 1.0) >= (
            self.config.requote_threshold
        )
        if self.anchor is not None and not moved and self._working():
            self.counts["held"] += 1
            return
        self._requote(at)

    def _requote(self, at: Top) -> None:
        if self._quoter is None or self.instrument is None:
            return
        cfg = self.config
        q = lots(self._quoter.position(), cfg.trade_size)
        spacing = step(self.vol.variance, cfg)
        centre = at.mid * (1.0 - cfg.skew_per_lot * q)
        tick = float(self.instrument.price_increment)
        floor = fee_spread(cfg.maker_fee, cfg.fee_margin)
        wanted: list[tuple[OrderSide, float]] = []
        inner = max(spacing, floor / 2.0)
        for pair in rungs(centre, inner, spacing, cfg.num_levels):
            placed = on_grid(pair, tick, at, floor)
            for side, price in ((OrderSide.BUY, placed.bid), (OrderSide.SELL, placed.ask)):
                if price is not None and (side, price) not in wanted:
                    wanted.append((side, price))
        self._wanted = []
        self.cancel_all_orders(cfg.instrument_id)
        self._wanted = wanted
        self.anchor = at.mid
        self.counts["requoted"] += 1
        self.log.info(
            f"grid at mid {at.mid} step {spacing:.3g} q {q:+.2f} | "
            f"{sum(s == OrderSide.BUY for s, _ in wanted)} bids "
            f"{sum(s == OrderSide.SELL for s, _ in wanted)} asks"
        )
        self._fill()

    def _fill(self) -> None:
        """Submit each wanted rung whose worst-case fill keeps inventory in bounds.

        Worst case counts every working order, cancel-pending ones too: a cancel in
        flight can still fill. Blocked rungs are retried as cancels confirm.
        """
        if self._quoter is None or self.instrument is None or not self._wanted:
            return
        working = self._working()
        size = self.instrument.make_qty(self.config.trade_size)
        held = self._quoter.position()
        long = held + sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.BUY)
        short = held - sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.SELL)
        live = {(o.side, float(o.price)) for o in working if not o.is_pending_cancel}
        left: list[tuple[OrderSide, float]] = []
        for side, price in self._wanted:
            if any(s == side and math.isclose(p, price) for s, p in live):
                continue
            if side == OrderSide.BUY and long + size.as_decimal() > self.config.max_inventory:
                self.counts["bid_at_limit"] += 1
                left.append((side, price))
                continue
            if side == OrderSide.SELL and short - size.as_decimal() < -self.config.max_inventory:
                self.counts["ask_at_limit"] += 1
                left.append((side, price))
                continue
            order = self.order_factory.limit(
                instrument_id=self.instrument.id,
                order_side=side,
                quantity=size,
                price=self.instrument.make_price(price),
                post_only=True,
            )
            self.submit_order(order)
            if side == OrderSide.BUY:
                long += size.as_decimal()
            else:
                short -= size.as_decimal()
        self._wanted = left

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            self.close_all_positions(self.config.instrument_id)
