"""A long ATM straddle, delta-hedged on a band: long gamma, long vega, short theta.

The opposite sign to `delta_neutral`. It pays theta every day and earns when the
realised daily move exceeds `breakeven_move(theta, gamma)`, i.e. when realised
volatility beats the implied it bought. The loss is bounded by the premium paid.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import OptionGreeks, QuoteTick
from nautilus_trader.model.enums import OptionKind, OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from .._sizing import quantity_for
from ._hedge import Hedger
from ._legs import (
    NS,
    Contract,
    Greeks,
    Leg,
    atm,
    book_greek,
    breakeven_move,
    contracts_at,
    nearest_expiry,
    over_cap,
)

TIMER = "gamma_scalp_rehedge"


class GammaScalpConfig(StrategyConfig, frozen=True):
    """Deltas are per unit of the underlying; quantities are in contracts (1 = 1 coin)."""

    #: The hedge perpetual. Sizing reads its venue's equity.
    instrument_id: InstrumentId
    option_family: str
    trade_size: Decimal = Decimal("1")
    allocation: float = 1.0
    #: Fraction of the allocation the premium may be. 0 sizes flat at `trade_size`.
    risk: float = 0.0
    max_contracts: Decimal = Decimal("1")
    #: Skip expiries nearer than this: a daily straddle's theta outruns any scalp.
    min_days_to_expiry: float = 7.0
    rehedge_delta_band: float = 0.2
    rehedge_interval_seconds: int = 30
    greeks_stale_seconds: int = 60
    feed_stale_seconds: int = 30
    enter_straddle: bool = False


class GammaScalp(Strategy):
    """Buys the straddle once, then sells rallies and buys dips through the hedge."""

    def __init__(self, config: GammaScalpConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.hedge: Instrument | None = None
        self.call: Contract | None = None
        self.put: Contract | None = None
        self.readings: dict[object, Greeks] = {}
        self.quotes: dict[object, QuoteTick] = {}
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

    def _choose(self, spot: float) -> bool:
        cfg = self.config
        chain = nearest_expiry(
            contracts_at(self.cache, cfg.instrument_id.venue),
            cfg.option_family,
            self.clock.timestamp_ns(),
            int(cfg.min_days_to_expiry * 86_400 * NS),
        )
        self.call = atm(chain, OptionKind.CALL, spot)
        self.put = atm(chain, OptionKind.PUT, spot)
        if self.call is None or self.put is None or self.call.strike != self.put.strike:
            self.log.error(f"no {cfg.option_family} straddle {cfg.min_days_to_expiry}d out")
            self.call = self.put = None
            return False
        self.instrument = self.cache.instrument(self.call.id)
        for contract in (self.call, self.put):
            self.subscribe_option_greeks(contract.id)
            self.subscribe_quote_ticks(contract.id)
        self.log.info(f"straddle {self.call.strike} expiring {self.call.expiry_ns}")
        return True

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick
        if self.hedge is not None and tick.instrument_id == self.hedge.id and self.call is None:
            self._choose(float(tick.bid_price + tick.ask_price) / 2)
        if self.config.enter_straddle and not self.entered:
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
            for c in (self.call, self.put)
            if c is not None
        ]

    def enter(self) -> None:
        cfg = self.config
        if self.call is None or self.put is None:
            return
        quotes = [self.quotes.get(c.id) for c in (self.call, self.put)]
        if None in quotes:
            return
        premium = sum(float(q.ask_price) for q in quotes)
        qty = quantity_for(self, premium)
        if qty is None:
            self.counts["unsized"] += 1
            return
        self.entered = True
        for leg in self.legs():
            if over_cap(leg.quantity, float(qty), float(cfg.max_contracts)):
                self.counts["capped"] += 1
                self.log.warning(f"not buying the straddle: {leg.contract.id} at the cap")
                return
        for contract, quote in zip((self.call, self.put), quotes, strict=True):
            order = self.order_factory.limit(
                contract.id, OrderSide.BUY, qty, quote.ask_price, time_in_force=TimeInForce.GTC
            )
            self.submit_order(order)
        self.log.info(f"bought {qty} straddles for {premium:.2f} a unit, the most it can lose")
        self.counts["entered"] += 1

    def rehedge(self) -> None:
        if self.hedger is None or self.hedge is None:
            return
        legs = self.legs()
        theta = book_greek(legs, self.readings, "theta")
        gamma = book_greek(legs, self.readings, "gamma")
        if gamma:
            self.log.debug(
                f"theta {theta:+.2f}/day, break-even daily move {breakeven_move(theta, gamma):.0f}"
            )
        self.hedger.check(legs, self.readings, self.quotes.get(self.hedge.id))

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for contract in (self.call, self.put):
            if contract is not None:
                self.cancel_all_orders(contract.id)
        if self.hedge is not None:
            self.cancel_all_orders(self.hedge.id)
        self.log.warning("stopped: the straddle and its hedge stay open")
