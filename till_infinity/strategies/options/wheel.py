"""The wheel: a cash-secured put, and covered calls once the coin is held.

Short vega with a long-underlying bias: it ends up owning the coin after falls.
Bybit's USDT options settle in cash, so assignment is emulated with a spot trade
at settlement. A put needs free cash for its strike; a call needs the coin.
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
from ._legs import NS, Contract, Greeks, Leg, by_delta, contracts_at, nearest_expiry, stress_loss

TIMER = "wheel_settle"


def plan(
    coin: float, short_calls: float, short_puts: float, cash: float, strike: float, qty: float
) -> tuple[OptionKind | None, float, str]:
    """Which leg to sell next and how many, or None and why. All quantities in coins, unsigned.

    A call is never larger than the coin held; a put needs free cash for its strike.
    """
    if short_calls or short_puts:
        return None, 0.0, "holding"
    if coin > 0:
        return OptionKind.CALL, min(coin, qty), "covered"
    if cash < strike * qty:
        return None, 0.0, "uncollateralised"
    return OptionKind.PUT, qty, "secured"


def assignment(contract: Contract, sold: float, settle: float) -> float:
    """The spot trade that emulates physical delivery of `sold` short contracts, signed."""
    if contract.kind == OptionKind.PUT and settle < contract.strike:
        return sold
    if contract.kind == OptionKind.CALL and settle > contract.strike:
        return -sold
    return 0.0


class WheelConfig(StrategyConfig, frozen=True):
    """Quantities are in coins; one option contract is one coin."""

    #: The spot pair the wheel owns, at the option venue.
    instrument_id: InstrumentId
    option_family: str
    trade_size: Decimal = Decimal("1")
    allocation: float = 1.0
    #: Fraction of the allocation a `stress_move` fall may cost the put. 0 sizes flat.
    risk: float = 0.0
    stress_move: float = 0.30
    put_delta: float = -0.25
    call_delta: float = 0.25
    min_days_to_expiry: float = 7.0
    settle_check_seconds: int = 60
    enter_wheel: bool = False


class Wheel(Strategy):
    """One short option at a time; which one is decided by `plan`."""

    def __init__(self, config: WheelConfig) -> None:
        super().__init__(config)
        self.instrument: Instrument | None = None
        self.spot: Instrument | None = None
        self.chain: list[Contract] = []
        self.readings: dict[object, Greeks] = {}
        self.quotes: dict[object, QuoteTick] = {}
        self.sold: dict[Contract, float] = {}
        self.last_reason = ""
        self.counts: Counter[str] = Counter()

    def on_start(self) -> None:
        cfg = self.config
        self.spot = self.cache.instrument(cfg.instrument_id)
        self.chain = nearest_expiry(
            contracts_at(self.cache, cfg.instrument_id.venue),
            cfg.option_family,
            self.clock.timestamp_ns(),
            int(cfg.min_days_to_expiry * 86_400 * NS),
        )
        if self.spot is None or not self.chain:
            self.log.error(f"no spot {cfg.instrument_id} or no {cfg.option_family} chain")
            self.stop()
            return
        self.subscribe_quote_ticks(self.spot.id)
        for contract in self.chain:
            self.subscribe_option_greeks(contract.id)
            self.subscribe_quote_ticks(contract.id)
        self.clock.set_timer(
            TIMER, timedelta(seconds=cfg.settle_check_seconds), callback=self._on_timer
        )

    @guarded
    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes[tick.instrument_id] = tick

    @guarded
    def on_option_greeks(self, reading: OptionGreeks) -> None:
        self.readings[reading.instrument_id] = Greeks.of(reading)
        if self.config.enter_wheel:
            self.step()

    def step(self) -> None:
        cfg = self.config
        if self.spot is None or any(c.id not in self.readings for c in self.chain):
            return
        put = by_delta(self.chain, self.readings, OptionKind.PUT, cfg.put_delta)
        call = by_delta(self.chain, self.readings, OptionKind.CALL, cfg.call_delta)
        spot = self.quotes.get(self.spot.id)
        if put is None or call is None or spot is None:
            return
        self.instrument = self.cache.instrument(put.id)
        mid = float(spot.bid_price + spot.ask_price) / 2
        qty = quantity_for(self, stress_loss([Leg(put, -1.0)], mid, cfg.stress_move))
        if qty is None:
            self.counts["unsized"] += 1
            return
        coin = float(self.portfolio.net_position(self.spot.id))
        account = self.portfolio.account(self.spot.id.venue)
        cash = float(account.balance_free(self.spot.quote_currency)) if account else 0.0
        short = {k: sum(q for c, q in self.sold.items() if c.kind == k) for k in OptionKind}
        kind, amount, why = plan(
            coin, short[OptionKind.CALL], short[OptionKind.PUT], cash, put.strike, float(qty)
        )
        self.counts[why] += 1
        if kind is None:
            if why not in ("holding", self.last_reason):
                self.log.warning(f"not selling: {why} (coin {coin}, cash {cash:.0f})")
            self.last_reason = why
            return
        leg = put if kind == OptionKind.PUT else call
        size = qty if kind == OptionKind.PUT else self.instrument.make_qty(amount)
        quote = self.quotes.get(leg.id)
        if quote is None or size.as_double() <= 0:
            return
        order = self.order_factory.limit(
            leg.id, OrderSide.SELL, size, quote.bid_price, time_in_force=TimeInForce.GTC
        )
        self.submit_order(order)
        self.sold[leg] = float(size)
        self.log.info(f"sold {size} {leg.id} ({why})")

    @guarded
    def _on_timer(self, _event: object) -> None:
        if self.spot is None:
            return
        now = self.clock.timestamp_ns()
        for contract, sold in list(self.sold.items()):
            if contract.expiry_ns > now:
                continue
            reading = self.readings.get(contract.id)
            if reading is None or reading.underlying is None:
                self.counts["unsettled"] += 1
                self.log.warning(f"{contract.id} expired with no underlying price; not settling")
                continue
            trade = assignment(contract, sold, reading.underlying)
            del self.sold[contract]
            if trade:
                side = OrderSide.BUY if trade > 0 else OrderSide.SELL
                qty = self.spot.make_qty(abs(trade))
                self.submit_order(self.order_factory.market(self.spot.id, side, qty))
                self.log.info(f"{contract.id} settled in the money: {side.name} {qty} coin")

    def on_stop(self) -> None:
        if TIMER in self.clock.timer_names:
            self.clock.cancel_timer(TIMER)
        for contract in self.chain:
            self.cancel_all_orders(contract.id)
