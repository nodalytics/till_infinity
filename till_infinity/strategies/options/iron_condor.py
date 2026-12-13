"""A short iron condor: short strangle at a delta target, long wings further out.

Short vega and short gamma between the short strikes, with a loss capped at the
wing width less the credit. Wings are bought first and the shorts go out only once
both wings are held, so no fill order leaves a naked short.
"""

from __future__ import annotations

from collections import Counter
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
from ._legs import (
    NS,
    Contract,
    Greeks,
    Leg,
    beyond,
    by_delta,
    contracts_at,
    max_loss,
    nearest_expiry,
    over_cap,
)


class IronCondorConfig(StrategyConfig, frozen=True):
    """Deltas are venue deltas; quantities are in contracts (1 = 1 coin)."""

    #: Any instrument at the option venue; sizing reads that venue's equity.
    instrument_id: InstrumentId
    option_family: str
    trade_size: Decimal = Decimal("1")
    allocation: float = 1.0
    #: Fraction of the allocation the condor's maximum loss may be. 0 sizes flat.
    risk: float = 0.0
    max_contracts: Decimal = Decimal("1")
    min_days_to_expiry: float = 7.0
    short_call_delta: float = 0.20
    short_put_delta: float = -0.20
    #: Each wing sits this many listed strikes beyond its short strike.
    wing_steps: int = 2
    enter_condor: bool = False


class IronCondor(Strategy):
    """Sells one condor per session, wings first."""

    def __init__(self, config: IronCondorConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.chain: list[Contract] = []
        self.readings: dict[object, Greeks] = {}
        self.quotes: dict[object, QuoteTick] = {}
        self.shorts: list[Contract] = []
        self.wings: list[Contract] = []
        self.size: Quantity | None = None
        self.shorts_sent = False
        self.entered = False
        self.counts: Counter[str] = Counter()

    def on_start(self) -> None:
        cfg = self.config
        self.chain = nearest_expiry(
            contracts_at(self.cache, cfg.instrument_id.venue),
            cfg.option_family,
            self.clock.timestamp_ns(),
            int(cfg.min_days_to_expiry * 86_400 * NS),
        )
        if not self.chain:
            self.log.error(f"no {cfg.option_family} chain {cfg.min_days_to_expiry}d out")
            self.stop()
            return
        for contract in self.chain:
            self.subscribe_option_greeks(contract.id)
            self.subscribe_quote_ticks(contract.id)

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick

    @guarded
    def on_option_greeks(self, reading: OptionGreeks) -> None:
        self.readings[reading.instrument_id] = Greeks.of(reading)
        if self.config.enter_condor and not self.entered:
            self.enter()

    def build(self) -> tuple[list[Leg], float] | None:
        """The four legs per unit and the credit, or None while a leg or quote is missing."""
        cfg = self.config
        if any(c.id not in self.readings for c in self.chain):
            return None
        short_call = by_delta(self.chain, self.readings, OptionKind.CALL, cfg.short_call_delta)
        short_put = by_delta(self.chain, self.readings, OptionKind.PUT, cfg.short_put_delta)
        if short_call is None or short_put is None:
            return None
        long_call = beyond(self.chain, short_call, cfg.wing_steps)
        long_put = beyond(self.chain, short_put, cfg.wing_steps)
        legs = [Leg(short_call, -1.0), Leg(short_put, -1.0)]
        legs += [Leg(w, 1.0) for w in (long_call, long_put) if w is not None]
        quotes = [self.quotes.get(leg.contract.id) for leg in legs]
        if None in quotes:
            return None
        credit = sum(
            float(q.bid_price) if leg.quantity < 0 else -float(q.ask_price)
            for leg, q in zip(legs, quotes, strict=True)
        )
        return legs, credit

    def enter(self) -> None:
        cfg = self.config
        built = self.build()
        if built is None:
            return
        legs, credit = built
        self.entered = True
        worst = max_loss(legs, credit)
        if len(legs) != 4 or worst == float("inf"):
            self.counts["undefined_risk"] += 1
            self.log.warning(f"not selling: {len(legs)} legs, maximum loss {worst}")
            return
        if credit <= 0:
            self.counts["no_credit"] += 1
            self.log.warning(f"not selling: the condor pays {credit:.2f}")
            return
        self.instrument = self.cache.instrument(legs[0].contract.id)
        qty = quantity_for(self, worst)
        if qty is None:
            self.counts["unsized"] += 1
            return
        for leg in legs:
            held = float(self.portfolio.net_position(leg.contract.id))
            if over_cap(held, float(qty), float(cfg.max_contracts)):
                self.counts["capped"] += 1
                self.log.warning(f"not selling: {leg.contract.id} at the cap")
                return
        self.shorts = [leg.contract for leg in legs if leg.quantity < 0]
        self.wings = [leg.contract for leg in legs if leg.quantity > 0]
        self.size = qty
        self.log.info(
            f"condor credit {credit:.2f}, maximum loss {worst:.2f} = "
            f"{worst / credit:.2f}x the premium, {qty} a leg"
        )
        for wing in self.wings:
            ask = self.quotes[wing.id].ask_price
            self.submit_order(
                self.order_factory.limit(
                    wing.id, OrderSide.BUY, qty, ask, time_in_force=TimeInForce.GTC
                )
            )
        self.counts["wings_sent"] += 1

    @guarded
    def on_order_filled(self, _event: OrderFilled) -> None:
        if self.shorts_sent or self.size is None or not self.wings:
            return
        covered = all(
            float(self.portfolio.net_position(w.id)) >= float(self.size) for w in self.wings
        )
        if not covered:
            return
        self.shorts_sent = True
        for short in self.shorts:
            bid = self.quotes[short.id].bid_price
            self.submit_order(
                self.order_factory.limit(
                    short.id, OrderSide.SELL, self.size, bid, time_in_force=TimeInForce.GTC
                )
            )
        self.counts["shorts_sent"] += 1

    def on_stop(self) -> None:
        for contract in self.chain:
            self.cancel_all_orders(contract.id)
        self.log.warning("stopped: the condor stays open to expiry")
