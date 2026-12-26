"""A geometric grid of resting quotes, after NautilusTrader's dYdX grid market maker tutorial.

Rung `n` sits at `centre * (1 -/+ step)^n`, the centre moved against inventory;
the grid is replaced only when the mid has moved `requote_threshold`. A sweep
fills up to `num_levels` rungs at successively better prices, where a one-level
quote fills once. `step` scales with volatility; the maker-fee floor moves the
first rung out, never removes one. On spot `SpotStock` buys the asks' coin at the first
quote, and bids and asks rest together or not at all; the stock and every rebalance rest
post-only at the touch, going at market only past `rebalance_wait_seconds` or
`rebalance_max_drift`. With no quote filled for `idle_requote_seconds` the grid is re-centred
anyway, and after `idle_requotes_before_pause` of those in a row the quotes come out for
`idle_pause_seconds`; the stock is kept through a pause. Off spot, with `TRADING_MM_PERP_SHARE`
set, the rung size and bound come from that share of the free quote balance; the fall guard
is mirrored for a rise, which pulls the asks, and the loss limit closes the position.
"""

from __future__ import annotations

import math
from collections import Counter
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide, OrderType
from nautilus_trader.model.events import OrderCanceled, OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from ...risk.universe import roster
from ...utils.dust import dust
from .. import _spot
from .._record import guarded
from ._quoting import (
    KEEP,
    FallGuard,
    Idle,
    LossLimit,
    MidVolatility,
    Quote,
    Quoter,
    SpotStock,
    Top,
    budget,
    cancel_stale,
    close_on_stop,
    depth,
    fee_spread,
    flatten,
    floor_lot,
    lots,
    on_grid,
    pace,
    perp_share,
    set_phased_timer,
    top,
)

TIMER = "grid_mm_quote"


class GridMmConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; sizes are in the instrument's quantity units."""

    instrument_id: InstrumentId
    #: Size of every rung.
    trade_size: Decimal
    #: Worst case - position plus every working order on a side - never passes this.
    max_inventory: Decimal = Decimal("5")
    num_levels: int = 3
    #: The rung step's floor, a fraction of price (0.002 = 20 bps). With the margin below it
    #: puts Bybit spot's inner rungs 20 bps from the mid: at 10 bps a filled pair earned
    #: exactly its two 0.1% maker fees.
    min_step: float = 0.002
    #: Dimensionless: the step is at least this many sigmas over `vol_horizon_seconds`.
    step_vol_multiplier: float = 1.0
    #: Assumed: the time a rung is expected to rest before the next one is reached.
    vol_horizon_seconds: float = 60.0
    #: Fraction of price the mid must move before the whole grid is replaced.
    requote_threshold: float = 0.0005
    #: And at least this many inner-rung distances: a grid re-centred before the mid
    #: reaches its first rung follows the price and never fills.
    requote_rungs: float = 2.0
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
    #: 0.002 holds each inner rung 10 bps past its own fee, whatever the coin's fee is.
    fee_margin: float = 0.002
    #: Seconds without a book update before every rung is withdrawn.
    stale_book_seconds: float = 30.0
    #: On spot, seconds a stock or rebalance order rests post-only at the touch before it is
    #: sent at market; None sends it at market at once.
    rebalance_wait_seconds: float | None = 120.0
    #: And the fraction of price the mid may move against it before it goes at market.
    rebalance_max_drift: float = 0.005
    close_positions_on_stop: bool = True
    #: Seconds with no fill of a grid quote before the grid is re-centred on the mid, moved
    #: or not. A stock or rebalance fill does not count. 0 or None turns idling off.
    idle_requote_seconds: float | None = 300.0
    #: Idle requotes in a row, no quote filled between, before the desk pauses.
    idle_requotes_before_pause: int | None = 3
    #: Seconds a paused desk rests no quote; the stock is kept, then a fresh grid goes up.
    idle_pause_seconds: float | None = 1800.0
    #: Fraction the mid may fall from its high of the last `guard_window_seconds` before the
    #: bids come out; asks keep quoting and no stock or restock buys until it is back under
    #: two thirds of it. 0 or None turns the guard off.
    guard_drop: float | None = 0.03
    guard_window_seconds: float | None = 3600.0
    #: This desk's loss on its coin, fees in, past this fraction of the free quote balance
    #: its size was taken from - off spot without a budget, of `max_inventory` at the mid -
    #: closes it at market and quotes nothing for `loss_cooloff_seconds`, across restarts.
    #: Funding is not in it. 0 or None turns it off.
    loss_limit_fraction: float | None = 0.01
    loss_cooloff_seconds: float | None = 86400.0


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
        self._quoter: Quoter | None = None
        self.vol = MidVolatility(config.vol_window, config.vol_sample_seconds)
        self.anchor: float | None = None
        self._wanted: list[tuple[OrderSide, float]] = []
        self.counts: Counter[str] = Counter()
        self.spot = False
        self.size: Decimal | None = None
        self.stock: SpotStock | None = None
        self._inner = 0.0
        #: The grid last placed, and whether the pace held back an amend toward it.
        self._grid: list[tuple[OrderSide, float]] = []
        self._behind = False
        self.idle = Idle(
            config.idle_requote_seconds,
            config.idle_requotes_before_pause,
            config.idle_pause_seconds,
        )
        self.fall = FallGuard(config.guard_drop, config.guard_window_seconds)
        self.loss: LossLimit | None = None
        self.bound: Decimal = config.max_inventory
        self.share: float | None = None

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}; not quoting")
            self.stop()
            return
        self.spot = _spot.spot(self, self.instrument.id)
        if self.spot:
            cfg = self.config
            self.stock = SpotStock(
                self,
                self.instrument,
                cfg.num_levels,
                cfg.rebalance_wait_seconds,
                cfg.rebalance_max_drift,
            )
        else:
            self.fall.mirror = True
            self.share = perp_share()
            if self.share is None:
                self.size = self.instrument.make_qty(self.config.trade_size).as_decimal()
        self.loss = LossLimit(
            self.instrument, self.config.loss_limit_fraction, self.config.loss_cooloff_seconds
        )
        self.loss.replay(
            self.cache.positions_open(instrument_id=self.instrument.id, strategy_id=self.id),
            self.clock.timestamp_ns(),
        )
        self._quoter = Quoter(
            self, self.instrument, self.config.trade_size, self.config.max_inventory
        )
        cancel_stale(self, self.instrument.id)
        self.subscribe_order_book_deltas(
            self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=depth(self.instrument.id, self.config.book_depth),
        )
        set_phased_timer(self, TIMER, self.config.quote_interval_seconds, self._on_timer)

    def _book(self) -> Any:
        """The data engine's book, which it updates from each delta before this strategy
        is handed it (its handler subscribes at priority 10). None before the subscription."""
        return self.cache.order_book(self.config.instrument_id)

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        if self.instrument is None:
            return
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)
        book = self._book()
        at = top(book) if book is not None else None
        if at is not None:
            self.vol.update(deltas.ts_event, at.mid)
            self.fall.update(deltas.ts_event, at.mid)

    @guarded
    def on_order_canceled(self, _event: OrderCanceled) -> None:
        self._fill()

    @guarded
    def on_order_filled(self, event: OrderFilled) -> None:
        if self.loss is not None:
            self.loss.fill(event)
        if self._quote(self.cache.order(event.client_order_id)):
            self.idle.filled(self.clock.timestamp_ns())
        self._fill()

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def _working(self) -> list:
        iid, sid = self.config.instrument_id, self.id
        found = self.cache.orders_open(instrument_id=iid, strategy_id=sid)
        found += self.cache.orders_inflight(instrument_id=iid, strategy_id=sid)
        return list({order.client_order_id: order for order in found}.values())

    def _rungs(self) -> list:
        """The working limit orders: a stock order in flight is working and has no price."""
        return [o for o in self._working() if o.order_type == OrderType.LIMIT]

    @staticmethod
    def _quote(order: Any) -> bool:
        """A grid rung: stock, rebalance and closing orders are tagged `MM_` or at market."""
        if order is None or order.order_type != OrderType.LIMIT:
            return False
        return not any(t.startswith("MM_") for t in order.tags or [])

    def _withdraw(self) -> None:
        """Cancel the grid, by a cancel-all: on Bybit spot a single cancel is never confirmed
        and a cancel-all is read back. No stock or rebalance order works while a grid rests,
        so none is caught by it; sent again only for a rung not already cancelling."""
        self._wanted = []
        self.anchor = None
        if any(self._quote(o) and o.is_open and not o.is_pending_cancel for o in self._rungs()):
            self.cancel_all_orders(self.config.instrument_id)

    def _paused(self) -> bool:
        """While an idle pause runs no rung rests and no rebalance starts; a leaving desk
        ends it, so its stock is sold as on any other leave."""
        if self.idle.until is None:
            return False
        if self.stock is not None and roster.leaving(self.cache, self.id):
            self.idle.resume()
            return False
        if self.idle.paused(self.clock.timestamp_ns()):
            self._withdraw()
            return True
        self.idle.resume()
        self.log.info(
            f"resuming {self.config.instrument_id}: idle pause of "
            f"{self.config.idle_pause_seconds}s over, quoting a fresh grid"
        )
        return False

    def _pause(self) -> None:
        cfg = self.config
        self.counts["idle_pauses"] += 1
        self.idle.pause(self.clock.timestamp_ns())
        self.log.info(
            f"pausing {cfg.instrument_id} for {cfg.idle_pause_seconds}s: no quote filled through "
            f"{cfg.idle_requotes_before_pause} idle requotes of {cfg.idle_requote_seconds}s; "
            "the stock is kept"
        )
        self._withdraw()

    def _lost(self, at: Top) -> bool:
        """Past the loss limit, or inside its cool-off: close what is held, quote nothing.
        Read before the idle pause, so a paused desk holding its stock still trips."""
        loss, cfg = self.loss, self.config
        if loss is None:
            return False
        now = self.clock.timestamp_ns()
        if self.stock is not None:
            loss.base = self.stock.cash
        elif loss.base is None and self.size is not None:
            loss.base = float(self.bound) * at.mid
        mark = at.bid if loss.coin >= 0 else at.ask
        if loss.tripped(now, mark):
            self.counts["loss_limit"] += 1
            self.log.warning(
                f"loss limit on {cfg.instrument_id}: lost {-loss.pnl(mark):.2f} past "
                f"{loss.limit():.2f} ({cfg.loss_limit_fraction:g} of {loss.base:.2f}); closing "
                f"at market, out for {cfg.loss_cooloff_seconds}s"
            )
        if self.stock is None and loss.until is not None:
            self._wanted, self.anchor = [], None
            if not flatten(self, cfg.instrument_id):
                return True  # read before `out`, which would zero the P&L of a held position
        if not loss.out(now):
            return False
        self._wanted, self.anchor = [], None
        self.idle.resume()
        if self.stock is not None:
            self.stock.leave()
        return True

    def _guard(self) -> None:
        """Trip or release the fall guard, and its mirror off spot, and replace the grid at
        once; not read while the coin sits out a loss limit, where nothing is quoted."""
        now, cfg = self.clock.timestamp_ns(), self.config
        if self.loss is not None and self.loss.until is not None and now < self.loss.until:
            return
        was = (self.fall.on, self.fall.up)
        if not self.fall.changed(now):
            return
        self.anchor = None
        window = cfg.guard_window_seconds
        if self.fall.on != was[0]:
            fell = f"{cfg.instrument_id} mid {self.fall.fall(now):.2%} under its {window}s high"
            if self.fall.on:
                self.counts["fall_guard"] += 1
                self.log.warning(f"fall guard: {fell}; bids pulled")
            else:
                self.counts["fall_guard_released"] += 1
                self.log.info(f"fall guard released: {fell}")
        if self.fall.up != was[1]:
            rose = f"{cfg.instrument_id} mid {self.fall.rise(now):.2%} over its {window}s low"
            if self.fall.up:
                self.counts["rise_guard"] += 1
                self.log.warning(f"rise guard: {rose}; asks pulled")
            else:
                self.counts["rise_guard_released"] += 1
                self.log.info(f"rise guard released: {rose}")

    def _pull(self, key: str, why: str) -> None:
        self.counts[key] += 1
        self.log.info(f"not quoting: {why}")
        self._wanted = []
        self.anchor = None
        self.cancel_all_orders(self.config.instrument_id)

    def _leaving(self) -> bool:
        return self.stock is None and roster.leaving(self.cache, self.id)

    def _retiring(self) -> bool:
        """Off spot, a desk the scan is retiring, or one past its loss limit, quotes nothing
        and closes until flat; read before any book check, which a stale book would stop."""
        if self.stock is None and self.loss is not None and self.loss.until is not None:
            self._wanted, self.anchor = [], None
            if not flatten(self, self.config.instrument_id):
                return True
        if not self._leaving():
            return False
        self._wanted, self.anchor = [], None
        self.idle.stop()
        flatten(self, self.config.instrument_id)
        return True

    def refresh(self) -> None:
        if self._quoter is None or self.instrument is None:
            return
        if self._retiring():
            return
        self._refresh()

    def _refresh(self) -> None:
        assert self._quoter is not None
        if self._quoter.stale(self.clock.timestamp_ns(), self.config.stale_book_seconds):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {self.config.stale_book_seconds}s")
            self._wanted = []
            self.anchor = None
            self.idle.stop()
            self._quoter.withdraw()
            return
        book = self._book()
        at = top(book) if book is not None else None
        if at is None:
            self.idle.stop()
            self._pull("no_book", "the book is empty, one-sided or crossed")
            return
        self._guard()
        unsized = self.stock is None and not self._budgeted(at)
        if unsized or self._lost(at) or self._paused():
            return
        if self.stock is not None and not self._stocked(at):
            self.idle.stop()
            return
        if self.anchor is not None and self._working():
            due = self.idle.due(self.clock.timestamp_ns())
            if due == "pause":
                self._pause()
                return
            if due == "requote":
                self.counts["idle_requotes"] += 1
                self.idle.requoted(self.clock.timestamp_ns())
                self.log.info(
                    f"idle requote {self.idle.run} on {self.config.instrument_id}: "
                    f"no quote filled in {self.config.idle_requote_seconds}s"
                )
                self._requote(at)
                return
        threshold = max(self.config.requote_threshold, self.config.requote_rungs * self._inner)
        moved = self.anchor is not None and abs(at.mid / self.anchor - 1.0) >= threshold
        if self._behind and not moved:
            self._wanted = self._move(self._grid)
        if self.anchor is not None and not moved and self._working():
            self.counts["held"] += 1
            self._fill()
            return
        self._requote(at)

    def _requote(self, at: Top) -> None:
        if self._quoter is None or self.instrument is None:
            return
        cfg = self.config
        if self.size is None:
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
        self._inner = inner
        for pair in rungs(centre, inner, spacing, cfg.num_levels):
            placed = on_grid(pair, tick, at, floor)
            for side, price in ((OrderSide.BUY, placed.bid), (OrderSide.SELL, placed.ask)):
                if price is not None and (side, price) not in wanted:
                    wanted.append((side, price))
        if self.fall.on:
            wanted = [(side, price) for side, price in wanted if side != OrderSide.BUY]
        if self.fall.up:
            wanted = [(side, price) for side, price in wanted if side != OrderSide.SELL]
        self._wanted = []
        if self.stock is None:
            self.cancel_all_orders(cfg.instrument_id)
        else:
            self._grid = wanted
            wanted = self._move(wanted)
        self._wanted = wanted
        self.anchor = at.mid
        self.idle.start(self.clock.timestamp_ns())
        self.counts["requoted"] += 1
        self.log.info(
            f"grid at mid {at.mid} step {spacing:.3g} q {q:+.2f} | "
            f"{sum(s == OrderSide.BUY for s, _ in wanted)} bids "
            f"{sum(s == OrderSide.SELL for s, _ in wanted)} asks"
        )
        self._fill()

    def _stocked(self, at: Top) -> bool:
        """On spot: quote only once the stock backs the asks; leaving, sell it instead."""
        assert self.stock is not None
        if roster.leaving(self.cache, self.id):
            self._wanted, self.anchor = [], None
            self.stock.leave()
            return False
        if not self.stock.ready(at.mid, at, buy=not self.fall.on):
            self._wanted, self.anchor = [], None
            return False
        self.size = self.stock.size
        return True

    def _budgeted(self, at: Top) -> bool:
        """Off spot with a budget, size the rungs from it once; under the minimum, quote none."""
        if self.size is not None or self.share is None or self.instrument is None:
            return self.size is not None
        size, cash = budget(self, self.instrument, at.mid, self.config.num_levels, self.share)
        if size is None:
            self.counts["unsized"] += 1
            return False
        self.size, self.bound = size, size * self.config.num_levels
        if self.loss is not None:
            self.loss.base = cash
        self.log.info(
            f"quote size {size}, bound {self.bound}: a {self.share:g} share of {cash:.2f}"
        )
        return True

    def _move(self, wanted: list[tuple[OrderSide, float]]) -> list[tuple[OrderSide, float]]:
        """On spot, amend resting rungs to the new grid, nearest first, and cancel the rest;
        returns the rungs still to place. A cancel would leave a side empty until confirmed."""
        assert self.instrument is not None
        left: list[tuple[OrderSide, float]] = []
        self._behind = False
        for side in (OrderSide.BUY, OrderSide.SELL):
            near = side == OrderSide.BUY
            olds = sorted(
                (o for o in self._rungs() if o.side == side and o.is_open),
                key=lambda o: float(o.price),
                reverse=near,
            )
            olds = [o for o in olds if not o.is_pending_cancel]
            news = sorted((p for s, p in wanted if s == side), reverse=near)
            for i, price in enumerate(news):
                old = olds[i] if i < len(olds) else None
                if old is None or (
                    side == OrderSide.BUY and old.quantity.as_decimal() != self.size
                ):
                    left.append((side, price))
                    if old is not None:
                        self.cancel_order(old)
                    continue
                new = self.instrument.make_price(price)
                if old.is_pending_update or old.price == new:
                    continue
                if not pace(self).take(1, self.clock.timestamp_ns(), keep=KEEP):
                    self.counts["paced"] += 1
                    self._behind = True
                    continue
                self.modify_order(old, price=new)
                self.counts["amended"] += 1
            for old in olds[len(news) :]:
                self.cancel_order(old)
        return left

    def _bound(self) -> Decimal:
        assert self.size is not None
        if self.stock is not None:
            return self.stock.bound()
        return self.bound

    def _fill(self) -> None:
        """Submit each wanted rung whose worst-case fill keeps inventory in bounds.

        Worst case counts every working order, cancel-pending ones too: a cancel in
        flight can still fill. Blocked rungs are retried as cancels confirm, and rungs past
        the node's `pace` on the next tick.
        """
        if self._quoter is None or self.instrument is None or not self._wanted or self._leaving():
            return
        if self.size is None:
            return
        working = self._working()
        size = self.size
        bound = self._bound()
        held = self._quoter.position()
        long = held + sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.BUY)
        short = held - sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.SELL)
        coin = Decimal(0)
        if self.stock is not None:
            offered = sum(o.leaves_qty.as_decimal() for o in working if o.side == OrderSide.SELL)
            coin = self.stock.held() - offered
        live = {
            (o.side, float(o.price))
            for o in working
            if o.order_type == OrderType.LIMIT and not o.is_pending_cancel
        }
        left: list[tuple[OrderSide, float]] = []
        batch: list[tuple[OrderSide, float, Decimal]] = []
        for side, price in self._wanted:
            if any(s == side and math.isclose(p, price) for s, p in live):
                continue
            qty = size
            if side == OrderSide.BUY and self.fall.on:
                continue
            if side == OrderSide.SELL and self.fall.up:
                continue
            if side == OrderSide.BUY and long + size > bound:
                self.counts["bid_at_limit"] += 1
                left.append((side, price))
                continue
            if side == OrderSide.SELL and self.stock is not None:
                qty = floor_lot(self.instrument, min(size, coin))
                if qty <= 0 or dust(self.instrument, qty, price):
                    self.counts["ask_unheld"] += 1
                    left.append((side, price))
                    continue
            elif side == OrderSide.SELL and short - size < -bound:
                self.counts["ask_at_limit"] += 1
                left.append((side, price))
                continue
            batch.append((side, price, qty))
            if side == OrderSide.BUY:
                long += qty
            else:
                short -= qty
                coin -= qty
        sent = pace(self).take(len(batch), self.clock.timestamp_ns()) if batch else 0
        if sent < len(batch):
            self.counts["paced"] += len(batch) - sent
            left += [(side, price) for side, price, _ in batch[sent:]]
        for side, price, qty in batch[:sent]:
            order = self.order_factory.limit(
                instrument_id=self.instrument.id,
                order_side=side,
                quantity=self.instrument.make_qty(qty),
                price=self.instrument.make_price(price),
                post_only=True,
            )
            self.submit_order(order)
        self._wanted = left

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        self.cancel_all_orders(self.config.instrument_id)
        if self.config.close_positions_on_stop:
            # On spot this sells only free coin: an ask still cancelling locks its part.
            close_on_stop(self, self.config.instrument_id)
