"""A short OTM strangle, delta-hedged with the perpetual on a band in coin units.

Short gamma and short vega: it earns theta and loses on realised moves past the
strikes and on implied volatility rising. The worst case is a gap through a short
strike between hedges, unbounded on the call side; `max_contracts` caps the slope
and sizing prices a `stress_move` gap against the risk budget.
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
from ._legs import (
    BYBIT_OPTION_FEE_CAP,
    BYBIT_OPTION_TAKER,
    BYBIT_PERP_TAKER,
    NS,
    Contract,
    Greeks,
    Leg,
    book_delta,
    book_greek,
    by_percentile,
    hedge_size,
    index_fee,
    nearest_expiry,
    stale,
    stress_loss,
)

TIMER = "delta_neutral_rehedge"


class DeltaNeutralConfig(StrategyConfig, frozen=True):
    """Deltas are per unit of the underlying; quantities are in contracts (1 = 1 coin)."""

    #: The hedge perpetual. Sizing reads its venue's equity.
    instrument_id: InstrumentId
    #: The underlying's code on the venue's option instruments, "BTC".
    option_family: str
    trade_size: Decimal = Decimal("1")
    allocation: float = 1.0
    #: Fraction of the allocation one `stress_move` gap may cost. 0 sizes flat at `trade_size`.
    risk: float = 0.0
    #: The gap sizing prices, as a fraction of spot. An assumption, not a measured tail.
    stress_move: float = 0.30
    #: Hard cap on |contracts| held per leg, prior sessions included.
    max_contracts: Decimal = Decimal("1")
    target_call_delta: float = 0.20
    target_put_delta: float = -0.20
    #: |book delta| in coins that triggers a hedge back to zero.
    rehedge_delta_band: float = 0.5
    rehedge_interval_seconds: int = 30
    #: Greeks older than this on any leg pause hedging; so does a stale hedge quote.
    greeks_stale_seconds: int = 60
    feed_stale_seconds: int = 30
    enter_strangle: bool = False
    #: Vol points below mark IV to sell at, as a fraction (0.02 = 2 points).
    entry_iv_offset: float = 0.0
    iv_param_key: str = "order_iv"


class DeltaNeutral(Strategy):
    """Sells the strangle once, then holds book delta inside the band with market hedges."""

    def __init__(self, config: DeltaNeutralConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.hedge: Instrument | None = None
        self.call: Contract | None = None
        self.put: Contract | None = None
        self.readings: dict[object, Greeks] = {}
        self.quotes: dict[object, QuoteTick] = {}
        self.entered = False
        self.counts: Counter[str] = Counter()

    def on_start(self) -> None:
        cfg = self.config
        self.hedge = self.cache.instrument(cfg.instrument_id)
        if self.hedge is None:
            self.log.error(f"no hedge instrument {cfg.instrument_id}; not trading")
            self.stop()
            return
        contracts = [
            c
            for c in (Contract.of(i) for i in self.cache.instruments(venue=cfg.instrument_id.venue))
            if c is not None
        ]
        chain = nearest_expiry(contracts, cfg.option_family, self.clock.timestamp_ns())
        self.call = by_percentile(chain, OptionKind.CALL, 1.0 - cfg.target_call_delta)
        self.put = by_percentile(chain, OptionKind.PUT, abs(cfg.target_put_delta))
        if self.call is None or self.put is None:
            self.log.error(f"no {cfg.option_family} option chain at {cfg.instrument_id.venue}")
            self.stop()
            return
        self.instrument = self.cache.instrument(self.call.id)
        self.log.info(
            f"call {self.call.id} put {self.put.id}, hedge {self.hedge.id}, "
            f"band {cfg.rehedge_delta_band} coins, cap {cfg.max_contracts} a leg"
        )
        for contract in (self.call, self.put):
            self.subscribe_option_greeks(contract.id)
            self.subscribe_quote_ticks(contract.id)
        self.subscribe_quote_ticks(self.hedge.id)
        self.clock.set_timer(
            TIMER, timedelta(seconds=cfg.rehedge_interval_seconds), callback=self._on_timer
        )

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick

    @guarded
    def on_option_greeks(self, reading: OptionGreeks) -> None:
        self.readings[reading.instrument_id] = Greeks.of(reading)
        if self.config.enter_strangle and not self.entered:
            self.enter()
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
        if self.call is None or self.put is None or self.hedge is None:
            return
        quotes = [self.quotes.get(c.id) for c in (self.call, self.put)]
        readings = [self.readings.get(c.id) for c in (self.call, self.put)]
        spot = self.quotes.get(self.hedge.id)
        if None in quotes or None in readings or spot is None:
            return
        mid = float(spot.bid_price + spot.ask_price) / 2
        unit = [Leg(self.call, -1.0), Leg(self.put, -1.0)]
        qty = quantity_for(self, stress_loss(unit, mid, cfg.stress_move))
        if qty is None:
            self.counts["unsized"] += 1
            return
        self.entered = True
        for leg in self.legs():
            if abs(Decimal(str(leg.quantity))) + qty.as_decimal() > cfg.max_contracts:
                self.counts["capped"] += 1
                self.log.warning(
                    f"not selling the strangle: {leg.contract.id} holds {leg.quantity}, "
                    f"+{qty} would pass the {cfg.max_contracts} cap"
                )
                return
        for contract, quote, reading in zip((self.call, self.put), quotes, readings, strict=True):
            params = None
            if reading.iv is not None:
                params = {cfg.iv_param_key: f"{max(0.0, reading.iv - cfg.entry_iv_offset):.4f}"}
            fee = index_fee(
                BYBIT_OPTION_TAKER, mid, float(quote.bid_price), float(qty), BYBIT_OPTION_FEE_CAP
            )
            self.log.info(f"sell {qty} {contract.id} at {quote.bid_price}, fee ~{fee:.2f} {params}")
            order = self.order_factory.limit(
                contract.id, OrderSide.SELL, qty, quote.bid_price, time_in_force=TimeInForce.GTC
            )
            self.submit_order(order, params=params)
        self.counts["entered"] += 1

    def rehedge(self) -> None:
        cfg = self.config
        if self.hedge is None:
            return
        now = self.clock.timestamp_ns()
        legs = self.legs()
        if not any(leg.quantity for leg in legs):
            return
        old = stale(legs, self.readings, now, cfg.greeks_stale_seconds)
        if old:
            self.counts["paused_greeks"] += 1
            self.log.warning(f"not hedging: greeks missing or stale on {old}")
            return
        quote = self.quotes.get(self.hedge.id)
        if quote is None or now - quote.ts_event > cfg.feed_stale_seconds * NS:
            self.counts["paused_feed"] += 1
            self.log.warning(
                f"not hedging: no quote on {self.hedge.id} for {cfg.feed_stale_seconds}s"
            )
            return
        if self.cache.orders_inflight(instrument_id=self.hedge.id) or self.cache.orders_open(
            instrument_id=self.hedge.id
        ):
            return
        held = float(self.portfolio.net_position(self.hedge.id))
        delta = book_delta(legs, self.readings, held)
        if delta is None:
            return
        size = hedge_size(delta, cfg.rehedge_delta_band, float(self.hedge.size_increment))
        if size == 0.0:
            self.counts["inside_band"] += 1
            return
        price = float(quote.ask_price if size > 0 else quote.bid_price)
        gamma, vega, theta = (
            book_greek(legs, self.readings, g) for g in ("gamma", "vega", "theta")
        )
        self.log.info(
            f"hedge {size:+} at ~{price} | delta {delta:+.3f} gamma {gamma:+.6f} "
            f"vega {vega:+.2f} theta {theta:+.2f} fee ~{abs(size) * price * BYBIT_PERP_TAKER:.2f}"
        )
        side = OrderSide.BUY if size > 0 else OrderSide.SELL
        self.submit_order(
            self.order_factory.market(self.hedge.id, side, self.hedge.make_qty(abs(size)))
        )
        self.counts["hedged"] += 1

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for contract in (self.call, self.put):
            if contract is not None:
                self.cancel_all_orders(contract.id)
        if self.hedge is not None:
            self.cancel_all_orders(self.hedge.id)
        self.log.warning("stopped: option and hedge positions stay open and are no longer hedged")
