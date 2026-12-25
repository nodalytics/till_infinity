"""Two-leg market making: quote a coin's spot and linear-perp books, and keep net delta near zero.

Net delta is spot plus perp position, in coin units. Past `hedge_soft` the
flatter leg leans its offsetting quote toward the touch, to hedge as a maker.
Past `hedge_hard` the excess is crossed with a taker order on the cheaper leg.
The profit sought is spread on both books; basis between the legs is a risk.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import FundingRateUpdate, OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import Quote, Quoter, Top, depth, fee_spread, on_grid, top

TIMER = "spot_perp_quote"


class SpotPerpConfig(StrategyConfig, frozen=True):
    """Distances are fractions of price; quantities are coin units on both legs."""

    spot_id: InstrumentId
    perp_id: InstrumentId
    #: Quote size on each leg, coin units.
    trade_size: Decimal
    #: Neither leg quotes a side whose fill would take its |position| past this.
    max_inventory: Decimal = Decimal("5")
    #: Each side's distance from the leg's centre before the fee floor (5 bps).
    half_spread: float = 0.0005
    #: |net delta| in coin units past which the flatter leg leans to hedge as a maker.
    hedge_soft: Decimal = Decimal("1")
    #: |net delta| in coin units past which the excess is crossed with a taker order.
    hedge_hard: Decimal = Decimal("3")
    #: False quotes both books with no hedge: the control, never a live setting.
    hedging: bool = True
    #: Dimensionless 0..1: at `hedge_soft` the centre moves this many half-spreads
    #: per `max_inventory` away from each leg's target.
    inventory_skew: float = 0.5
    #: Per side, fractions of price. Bybit VIP 0 ("Bybit Trading Fee Structure",
    #: updated 2026-12-07): spot maker and taker 0.1000%, perp maker 0.0200%, taker 0.0550%.
    spot_maker_fee: float = 0.001
    spot_taker_fee: float = 0.001
    perp_maker_fee: float = 0.0002
    perp_taker_fee: float = 0.00055
    fee_margin: float = 0.0
    #: Lean resting inventory to long spot, short perp when funding per 8h exceeds this.
    carry: bool = False
    #: Fraction of notional per 8 hours (0.0001 = 0.01%, Bybit's usual baseline rate).
    funding_threshold: float = 0.0001
    #: Coin units held long spot and short perp while the carry is on.
    carry_size: Decimal = Decimal("1")
    quote_interval_seconds: int = 5
    book_depth: int = 10
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True


def lean(excess: float, soft: float, hard: float) -> float:
    """How far the hedging quote moves toward the touch, 0 at `soft` to 1 at `hard`."""
    if excess <= soft:
        return 0.0
    return 1.0 if hard <= soft else min(1.0, (excess - soft) / (hard - soft))


def per_8h(rate: float, interval_minutes: int | None) -> float:
    """A funding rate per settlement interval as a rate per 8 hours; None means 8 hours."""
    return rate if not interval_minutes else rate * 480.0 / interval_minutes


def targets(carry: bool, rate_8h: float, threshold: float, size: float) -> tuple[float, float]:
    """Spot and perp inventory targets, coin units.

    Positive funding past the threshold pays a short perp, so the book leans long
    spot and short perp at zero net delta. Negative funding would want short spot,
    which this rule does not take, so it stays flat.
    """
    if carry and rate_8h > threshold:
        return size, -size
    return 0.0, 0.0


def crossing_cost(at: Top, taker_fee: float) -> float:
    """Half the touch spread plus the taker fee, as a fraction of the mid."""
    return (at.ask - at.bid) / 2.0 / at.mid + taker_fee


@dataclass(slots=True)
class Leg:
    instrument_id: InstrumentId
    maker_fee: float
    taker_fee: float
    book: OrderBook | None = None
    quoter: Quoter | None = None


class SpotPerp(Strategy):
    """Quotes spot and perp, hedging one with the other: passively first, by taker past a limit."""

    def __init__(self, config: SpotPerpConfig) -> None:
        super().__init__(config)
        self.spot = Leg(config.spot_id, config.spot_maker_fee, config.spot_taker_fee)
        self.perp = Leg(config.perp_id, config.perp_maker_fee, config.perp_taker_fee)
        self.rate_8h = 0.0
        #: Funding the short or long perp would have received, quote currency. An
        #: estimate from each rate update: the backtest venue settles no funding.
        self.funding_estimate = 0.0
        self.taker_fees = 0.0
        self.counts: Counter[str] = Counter()

    def _legs(self) -> tuple[Leg, Leg]:
        return self.spot, self.perp

    def on_start(self) -> None:
        cfg = self.config
        for leg in self._legs():
            instrument = self.cache.instrument(leg.instrument_id)
            if instrument is None:
                self.log.error(f"no instrument {leg.instrument_id}; not quoting")
                self.stop()
                return
            leg.book = OrderBook(instrument.id, book_type=BookType.L2_MBP)
            leg.quoter = Quoter(self, instrument, cfg.trade_size, cfg.max_inventory)
            self.subscribe_order_book_deltas(
                instrument.id, book_type=BookType.L2_MBP, depth=depth(instrument.id, cfg.book_depth)
            )
        if cfg.carry:
            self.subscribe_funding_rates(cfg.perp_id)
        self.clock.set_timer(
            TIMER, timedelta(seconds=cfg.quote_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        for leg in self._legs():
            if leg.instrument_id == deltas.instrument_id and leg.book is not None:
                leg.book.apply_deltas(deltas)
                if leg.quoter is not None:
                    leg.quoter.saw_book(deltas.ts_init)

    @guarded
    def on_funding_rate(self, update: FundingRateUpdate) -> None:
        self.rate_8h = per_8h(float(update.rate), update.interval)
        if self.perp.quoter is not None and self.perp.book is not None:
            at = top(self.perp.book)
            if at is not None:
                held = float(self.perp.quoter.position())
                self.funding_estimate += -held * at.mid * float(update.rate)
        self.log.info(
            f"funding {self.rate_8h:+.5f}/8h, carry "
            f"{'on' if self.rate_8h > self.config.funding_threshold else 'off'}, "
            f"estimate received {self.funding_estimate:+.4f}"
        )

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if order is None:
            return
        for leg in self._legs():
            if leg.instrument_id == order.instrument_id and leg.quoter is not None:
                leg.quoter.on_canceled(order.side)

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.refresh()

    def delta(self) -> Decimal:
        """Spot plus perp position, coin units."""
        return sum(
            (leg.quoter.position() for leg in self._legs() if leg.quoter is not None),
            Decimal(0),
        )

    def _withdraw(self, key: str, why: str) -> None:
        self.counts[key] += 1
        self.log.warning(f"withdrawing both legs: {why}")
        for leg in self._legs():
            if leg.quoter is not None:
                leg.quoter.withdraw()

    def refresh(self) -> None:
        spot, perp = self.spot, self.perp
        if spot.quoter is None or perp.quoter is None or spot.book is None or perp.book is None:
            return
        cfg = self.config
        now = self.clock.timestamp_ns()
        if spot.quoter.stale(now, cfg.stale_book_seconds) or perp.quoter.stale(
            now, cfg.stale_book_seconds
        ):
            self._withdraw("stale_book", f"a leg's book is older than {cfg.stale_book_seconds}s")
            return
        tops = {spot.instrument_id: top(spot.book), perp.instrument_id: top(perp.book)}
        if None in tops.values():
            self._withdraw("no_book", "a leg's book is empty, one-sided or crossed")
            return
        held = {leg.instrument_id: leg.quoter.position() for leg in (spot, perp)}
        delta = held[spot.instrument_id] + held[perp.instrument_id]
        if cfg.hedging and abs(delta) > cfg.hedge_hard and self._taker_hedge(delta, tops, held):
            return
        goal = dict(
            zip(
                (spot.instrument_id, perp.instrument_id),
                targets(cfg.carry, self.rate_8h, cfg.funding_threshold, float(cfg.carry_size)),
                strict=True,
            )
        )
        off = {i: abs(float(held[i]) - goal[i]) for i in goal}
        hedger = spot if off[spot.instrument_id] < off[perp.instrument_id] else perp
        pull = (
            lean(abs(float(delta)), float(cfg.hedge_soft), float(cfg.hedge_hard))
            if cfg.hedging
            else 0.0
        )
        for leg in (spot, perp):
            at = tops[leg.instrument_id]
            excess = (float(held[leg.instrument_id]) - goal[leg.instrument_id]) / float(
                cfg.max_inventory
            )
            centre = at.mid * (1.0 - cfg.inventory_skew * cfg.half_spread * excess)
            bid, ask = centre - at.mid * cfg.half_spread, centre + at.mid * cfg.half_spread
            if leg is hedger and pull > 0.0:
                if delta > 0:
                    ask = ask + (at.ask - ask) * pull
                else:
                    bid = bid + (at.bid - bid) * pull
            if leg is spot and held[spot.instrument_id] < cfg.trade_size:
                ask = None
            instrument = self.cache.instrument(leg.instrument_id)
            quote = on_grid(
                Quote(bid, ask),
                float(instrument.price_increment),
                at,
                fee_spread(leg.maker_fee, cfg.fee_margin),
            )
            leg.quoter.place(quote)
        if pull > 0.0:
            self.counts["passive_hedge"] += 1
        self.counts["quoted"] += 1
        s, p = tops[spot.instrument_id], tops[perp.instrument_id]
        self.log.info(
            f"delta {delta} (spot {held[spot.instrument_id]}, perp {held[perp.instrument_id]}) | "
            f"basis {(p.mid - s.mid) / s.mid * 1e4:+.2f} bps | hedge lean {pull:.2f} on "
            f"{hedger.instrument_id} | funding {self.rate_8h:+.5f}/8h"
        )

    def _taker_hedge(self, delta: Decimal, tops: dict, held: dict) -> bool:
        """Cross the excess past `hedge_soft` on the cheaper leg. True if an order went out."""
        cfg = self.config
        sid = self.id
        for leg in self._legs():
            if self.cache.orders_inflight(instrument_id=leg.instrument_id, strategy_id=sid):
                return False
        side = OrderSide.SELL if delta > 0 else OrderSide.BUY
        quantity = abs(delta) - cfg.hedge_soft
        options = []
        for leg in self._legs():
            if leg is self.spot and side == OrderSide.SELL and held[leg.instrument_id] < quantity:
                continue
            options.append((crossing_cost(tops[leg.instrument_id], leg.taker_fee), leg))
        if not options:
            self.counts["taker_hedge_unavailable"] += 1
            self.log.warning(f"delta {delta} past {cfg.hedge_hard} and no leg can cross it")
            return False
        cost, leg = min(options, key=lambda option: option[0])
        instrument = self.cache.instrument(leg.instrument_id)
        order = self.order_factory.market(
            instrument_id=leg.instrument_id,
            order_side=side,
            quantity=instrument.make_qty(quantity),
            time_in_force=TimeInForce.IOC,
        )
        mid = tops[leg.instrument_id].mid
        self.taker_fees += float(quantity) * mid * leg.taker_fee
        self.counts["taker_hedge"] += 1
        self.log.info(
            f"taker hedge {side.name} {quantity} on {leg.instrument_id}: delta {delta} past "
            f"{cfg.hedge_hard}, crossing cost {cost * 1e4:.2f} bps, "
            f"taker fees {self.taker_fees:.4f} so far"
        )
        self.submit_order(order)
        return True

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for leg in self._legs():
            self.cancel_all_orders(leg.instrument_id)
            if self.config.close_positions_on_stop:
                self.close_all_positions(leg.instrument_id)
