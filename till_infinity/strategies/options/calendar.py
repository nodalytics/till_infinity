"""A calendar: short the near expiry, long a far one, one strike, one for one, delta-hedged.

It trades the term structure. At one strike the far leg has more vega, so a 1:1
calendar is long vega; flat vega would need surplus near shorts, which are naked.
An inversion (near IV rising past far) loses `vega_near*d_near - vega_far*d_far`.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.enums import OptionKind, OrderSide, TimeInForce
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from .._sizing import quantity_for
from ._hedge import Hedger
from ._legs import NS, Contract, Greeks, Leg, at_expiry, atm, contracts_at, expiries, over_cap

TIMER = "calendar_rehedge"


class CalendarConfig(StrategyConfig, frozen=True):
    """Deltas are per unit of the underlying; quantities are in contracts (1 = 1 coin)."""

    #: The hedge perpetual. Sizing reads its venue's equity.
    instrument_id: InstrumentId
    option_family: str
    use_calls: bool = True
    trade_size: Decimal = Decimal("1")
    allocation: float = 1.0
    #: Fraction of the allocation the debit may be. 0 sizes flat at `trade_size`.
    risk: float = 0.0
    max_contracts: Decimal = Decimal("1")
    min_days_to_near: float = 7.0
    #: The far expiry is the first at least this many days past the near one.
    min_days_between: float = 21.0
    rehedge_delta_band: float = 0.2
    rehedge_interval_seconds: int = 30
    greeks_stale_seconds: int = 60
    feed_stale_seconds: int = 30
    enter_calendar: bool = False


class Calendar(Strategy):
    """Buys the far leg, sells the near one once the far is held, then hedges delta."""

    def __init__(self, config: CalendarConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.hedge: Instrument | None = None
        self.near: Contract | None = None
        self.far: Contract | None = None
        self.readings: dict[object, Greeks] = {}
        self.quotes: dict[object, QuoteTick] = {}
        self.size: Quantity | None = None
        self.near_sent = False
        self.entered = False
        self.counts: Counter[str] = Counter()
        self.hedger: Hedger | None = None

    def on_start(self) -> None:
        cfg = self.config
        self.hedge = self.cache.instrument(cfg.instrument_id)
        if self.hedge is None:
            self.log.error(f"no hedge instrument {cfg.instrument_id}; not trading")
            self.stop()
            return
        self.subscribe_quote_ticks(self.hedge.id)
        self.hedger = Hedger(
            self,
            self.hedge,
            cfg.rehedge_delta_band,
            cfg.greeks_stale_seconds,
            cfg.feed_stale_seconds,
            self.counts,
        )
        self.clock.set_timer(
            TIMER, timedelta(seconds=cfg.rehedge_interval_seconds), callback=self._on_timer
        )

    def choose(self, spot: float) -> bool:
        """Pick the near and far contracts at the strike nearest `spot`, or refuse."""
        cfg = self.config
        kind = OptionKind.CALL if cfg.use_calls else OptionKind.PUT
        contracts = contracts_at(self.cache, cfg.instrument_id.venue)
        now = self.clock.timestamp_ns()
        near_at = expiries(
            contracts, cfg.option_family, now + int(cfg.min_days_to_near * 86_400 * NS)
        )
        if not near_at:
            return False
        gap = int(cfg.min_days_between * 86_400 * NS)
        far_at = expiries(contracts, cfg.option_family, near_at[0] + gap - 1)
        near = atm(at_expiry(contracts, cfg.option_family, near_at[0]), kind, spot)
        if near is None or not far_at:
            self.counts["no_far_expiry"] += 1
            self.log.warning(f"no expiry {cfg.min_days_between}d past the near one; no calendar")
            return False
        far_chain = at_expiry(contracts, cfg.option_family, far_at[0])
        far = next((c for c in far_chain if c.kind == kind and c.strike == near.strike), None)
        if far is None:
            self.counts["no_far_strike"] += 1
            return False
        self.near, self.far = near, far
        self.instrument = self.cache.instrument(far.id)
        for contract in (near, far):
            self.subscribe_option_greeks(contract.id)
            self.subscribe_quote_ticks(contract.id)
        return True

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick
        is_hedge = self.hedge is not None and tick.instrument_id == self.hedge.id
        if is_hedge and not self.entered and self.near is None:
            self.entered = not self.choose(float(tick.bid_price + tick.ask_price) / 2)
        if self.config.enter_calendar and not self.entered:
            self.enter()

    @guarded
    def on_option_greeks(self, reading: OptionGreeks) -> None:
        self.readings[reading.instrument_id] = Greeks.of(reading)
        self.rehedge()

    @guarded
    def _on_timer(self, _event: object) -> None:
        self.rehedge()

    def legs(self) -> list[Leg]:
        return [
            Leg(c, float(self.portfolio.net_position(c.id)))
            for c in (self.near, self.far)
            if c is not None
        ]

    def enter(self) -> None:
        cfg = self.config
        if self.near is None or self.far is None:
            return
        near_q, far_q = self.quotes.get(self.near.id), self.quotes.get(self.far.id)
        near_g, far_g = self.readings.get(self.near.id), self.readings.get(self.far.id)
        if near_q is None or far_q is None or near_g is None or far_g is None:
            return
        debit = float(far_q.ask_price) - float(near_q.bid_price)
        self.entered = True
        if debit <= 0:
            self.counts["no_debit"] += 1
            self.log.warning(f"not entering: the calendar pays {-debit:.2f}, a mispriced surface")
            return
        qty = quantity_for(self, debit)
        if qty is None:
            self.counts["unsized"] += 1
            return
        for leg in self.legs():
            if over_cap(leg.quantity, float(qty), float(cfg.max_contracts)):
                self.counts["capped"] += 1
                self.log.warning(f"not entering: {leg.contract.id} at the cap")
                return
        self.size = qty
        self.log.info(
            f"calendar {self.near.strike}: debit {debit:.2f} a unit, the most it loses at near "
            f"expiry; vega {far_g.vega - near_g.vega:+.2f} a unit (long)"
        )
        order = self.order_factory.limit(
            self.far.id, OrderSide.BUY, qty, far_q.ask_price, time_in_force=TimeInForce.GTC
        )
        self.submit_order(order)
        self.counts["far_sent"] += 1

    @guarded
    def on_order_filled(self, _event: OrderFilled) -> None:
        if self.near_sent or self.size is None or self.far is None or self.near is None:
            return
        if float(self.portfolio.net_position(self.far.id)) < float(self.size):
            return
        self.near_sent = True
        bid = self.quotes[self.near.id].bid_price
        order = self.order_factory.limit(
            self.near.id, OrderSide.SELL, self.size, bid, time_in_force=TimeInForce.GTC
        )
        self.submit_order(order)
        self.counts["near_sent"] += 1

    def rehedge(self) -> None:
        if self.hedger is not None and self.hedge is not None:
            self.hedger.check(self.legs(), self.readings, self.quotes.get(self.hedge.id))

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for contract in (self.near, self.far):
            if contract is not None:
                self.cancel_all_orders(contract.id)
        if self.hedge is not None:
            self.cancel_all_orders(self.hedge.id)
        self.log.warning("stopped: the calendar and its hedge stay open")
