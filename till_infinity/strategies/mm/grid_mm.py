"""A geometric grid of resting quotes, after NautilusTrader's dYdX grid market maker tutorial.

Rung `n` sits at `centre * (1 -/+ step)^n`, the centre moved against inventory;
the grid is replaced only when the mid has moved `requote_threshold`. A sweep
fills up to `num_levels` rungs at successively better prices, where a one-level
quote fills once. `step` scales with volatility; the maker-fee floor moves the
first rung out, never removes one. On spot an ask sells only what this rule's
own buys left in the wallet, and the bids spend `_spot.entry_share()` of cash.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled, OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from ...utils.dust import dust
from .. import _spot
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


def spot_rung(
    instrument: Any, trade_size: Decimal, levels: int, cash: float, mid: float, share: float
) -> Decimal | None:
    """One rung's quantity on spot: `levels` bids together spend `share` of `cash`, no rung
    more than `trade_size`, floored to the lot. None when that is under the venue's minimum."""
    if cash <= 0.0 or mid <= 0.0 or levels < 1:
        return None
    most = Decimal(str(share * cash / (mid * levels * (1.0 + float(instrument.maker_fee)))))
    step = instrument.size_increment.as_decimal()
    qty = (min(trade_size, most) / step).to_integral_value(rounding=ROUND_DOWN) * step
    if qty <= 0 or dust(instrument, qty, mid):
        return None
    return qty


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
        self.spot = False
        self.size: Decimal | None = None

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}; not quoting")
            self.stop()
            return
        self.spot = _spot.spot(self, self.instrument.id)
        if not self.spot:
            self.size = self.instrument.make_qty(self.config.trade_size).as_decimal()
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
            self._fill()
            return
        self._requote(at)

    def _requote(self, at: Top) -> None:
        if self._quoter is None or self.instrument is None:
            return
        cfg = self.config
        if self.size is None and not self._size_spot(at.mid):
            return
        q = lots(self._quoter.position(), self.size)
        spacing = step(self.vol.variance, cfg)
        centre = at.mid * (1.0 - cfg.skew_per_lot * q)
        tick = float(self.instrument.price_increment)
        fee = cfg.maker_fee
        if self.spot:
            # The default is a perpetual's rate; Bybit spot charges 0.1% at VIP 0.
            fee = max(fee, float(self.instrument.maker_fee))
        floor = fee_spread(fee, cfg.fee_margin)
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

    def _size_spot(self, mid: float) -> bool:
        """Fix the spot rung from the free quote balance at the first quote."""
        assert self.instrument is not None
        venue, quote = self.instrument.id.venue, self.instrument.quote_currency
        cash = _spot.free(self, venue, quote) or 0.0
        share = _spot.entry_share()
        cfg = self.config
        self.size = spot_rung(self.instrument, cfg.trade_size, cfg.num_levels, cash, mid, share)
        if self.size is None:
            self.counts["unsized"] += 1
            if self.counts["unsized"] == 1:
                self.log.warning(
                    f"not quoting: a {share:g} share of {cash} {quote} is under one rung"
                )
            return False
        self.log.info(f"spot rung {self.size}: a {share:g} share of {cash} {quote} over the bids")
        return True

    def _bound(self) -> Decimal:
        """The most this rule may hold long; on spot also every bid filled at once."""
        assert self.size is not None
        if self.spot:
            return min(self.config.max_inventory, self.size * self.config.num_levels)
        return self.config.max_inventory

    def _unsold(self, working: list) -> Decimal:
        """Coin this rule's buys left that no working sell already offers, within the free
        coin: Bybit refuses a sell past the wallet whole (170131) and locks a resting one."""
        assert self.instrument is not None
        held = self.cache.positions_open(instrument_id=self.instrument.id, strategy_id=self.id)
        ours = sum((min(p.quantity.as_decimal(), _spot.holding(p)) for p in held), Decimal(0))
        offered = sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.SELL)
        left = ours - offered
        venue, coin = self.instrument.id.venue, self.instrument.base_currency
        free = _spot.free(self, venue, coin)
        if free is not None:
            left = min(left, Decimal(str(free)))
        return max(left, Decimal(0))

    def _fill(self) -> None:
        """Submit each wanted rung whose worst-case fill keeps inventory in bounds.

        Worst case counts every working order, cancel-pending ones too: a cancel in
        flight can still fill. Blocked rungs are retried as cancels confirm.
        """
        if self._quoter is None or self.instrument is None or not self._wanted:
            return
        if self.size is None:
            return
        working = self._working()
        size = self.size
        bound = self._bound()
        held = self._quoter.position()
        long = held + sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.BUY)
        short = held - sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.SELL)
        unsold = self._unsold(working) if self.spot else Decimal(0)
        live = {(o.side, float(o.price)) for o in working if not o.is_pending_cancel}
        left: list[tuple[OrderSide, float]] = []
        for side, price in self._wanted:
            if any(s == side and math.isclose(p, price) for s, p in live):
                continue
            qty = size
            if side == OrderSide.BUY and long + size > bound:
                self.counts["bid_at_limit"] += 1
                left.append((side, price))
                continue
            if side == OrderSide.SELL and self.spot:
                qty = self._lot(min(size, unsold))
                if qty <= 0 or dust(self.instrument, qty, price):
                    self.counts["ask_unheld"] += 1
                    left.append((side, price))
                    continue
            elif side == OrderSide.SELL and short - size < -bound:
                self.counts["ask_at_limit"] += 1
                left.append((side, price))
                continue
            order = self.order_factory.limit(
                instrument_id=self.instrument.id,
                order_side=side,
                quantity=self.instrument.make_qty(qty),
                price=self.instrument.make_price(price),
                post_only=True,
            )
            self.submit_order(order)
            if side == OrderSide.BUY:
                long += qty
            else:
                short -= qty
                unsold -= qty
        self._wanted = left

    def _lot(self, qty: Decimal) -> Decimal:
        assert self.instrument is not None
        step = self.instrument.size_increment.as_decimal()
        return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if not self.config.close_positions_on_stop:
            return
        if not self.spot:
            self.close_all_positions(self.config.instrument_id)
            return
        # Sells only the free coin: an ask still cancelling locks its part, and no event
        # reaches a stopped rule to sell it after. The persisted cache carries that part.
        for position in self.cache.positions_open(
            instrument_id=self.config.instrument_id, strategy_id=self.id
        ):
            _spot.close(self, position)
