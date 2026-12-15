"""Buys a Deriv rise/fall contract on a conformal band touch: a CALL below the centre, a PUT above.

The touch is `conformal_reversion`'s (`_conformal`). An entry is the touch starting, one
contract per touch. The exit is the expiry, `expiry_bars` bars later, or a sale back
once price is through the centre. Both contracts must be listed on the venue
(`TRADING_DERIV_CONTRACTS`, e.g. `R_75:CALL:5m,R_75:PUT:5m`) or the rule stays idle.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import SimpleMovingAverage
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderDenied, OrderRejected
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, PositionId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from till_infinity.indicators.conformal import OnlineConformal

from .._conformal import replay, touch
from .._record import guarded
from .._warm import warm

KINDS = {1: "CALL", -1: "PUT"}


class ConformalBinaryConfig(StrategyConfig, frozen=True):
    """Prices are per unit of payout, 0..1."""

    instrument_id: InstrumentId
    bar_type: BarType
    #: The stake, which is the most a contract loses. Deriv's minimum is 0.35.
    stake: Decimal = Decimal("1")
    #: The contract's life in bars of `bar_type`: 5 on 1m buys the 5-minute contracts.
    expiry_bars: int = 5
    #: The venue refuses a buy whose quote has moved above this. At 0.55 a win must
    #: come 55% of the time to break even.
    max_price: float = 0.55
    #: Sell back once the close is through the centre, the reversion's own target.
    #: Off holds every contract to expiry.
    sell_at_centre: bool = True
    centre_period: int = 20
    target: float = 0.1
    window: int = 250
    gamma: float = 0.02
    warm_bars: int = 300


class ConformalBinary(Strategy):
    def __init__(self, config: ConformalBinaryConfig) -> None:
        super().__init__(config)
        self.centre = SimpleMovingAverage(config.centre_period)
        self.calibrator = OnlineConformal(
            target=config.target, window=config.window, gamma=config.gamma
        )
        self.contracts: dict[int, Instrument] = {}
        self.selling: dict[ClientOrderId, PositionId] = {}
        self._inside = True
        self._live = False

    def on_start(self) -> None:
        cfg = self.config
        seconds = cfg.expiry_bars * cfg.bar_type.spec.timedelta.total_seconds()
        listed = {
            (i.info or {}).get("contract_type"): i
            for i in self.cache.instruments(venue=cfg.instrument_id.venue)
            if (i.info or {}).get("underlying") == cfg.instrument_id.symbol.value
            and float((i.info or {}).get("seconds") or 0) == seconds
        }
        self.contracts = {side: listed[k] for side, k in KINDS.items() if k in listed}
        if len(self.contracts) < 2:
            spec = ",".join(
                f"{cfg.instrument_id.symbol}:{k}:{int(seconds)}s" for k in KINDS.values()
            )
            self.log.error(f"list {spec} on the venue; without both this rule buys nothing")
        self.register_indicator_for_bars(cfg.bar_type, self.centre)
        self.subscribe_bars(cfg.bar_type)
        warm(self, cfg.bar_type, cfg.warm_bars, self._warmed)

    def _warmed(self, request: object) -> None:
        if self._live:
            self.log.warning(f"{request} arrived after a live bar; the band warms live")
            return
        closes = [float(b.close) for b in reversed(self.cache.bars(self.config.bar_type))]
        fed = replay(self.calibrator, closes, self.config.centre_period)
        self.log.info(f"{request} warmed the band on {fed} deviations: {self.calibrator.band}")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        self._live = True
        if not self.centre.initialized:
            return
        close, centre = float(bar.close), float(self.centre.value)
        side = touch(close, centre, self.calibrator.band)
        try:
            self._sell_through_centre(close, centre)
            if side and self._inside:
                self._buy(side, close, centre)
        finally:
            # After the decision, every bar: see `conformal_reversion`'s docstring.
            self._inside = side == 0
            self.calibrator.observe(abs(close - centre))

    def _held(self) -> list:
        return [
            p
            for c in self.contracts.values()
            for p in self.cache.positions_open(instrument_id=c.id, strategy_id=self.id)
        ]

    def _buy(self, side: int, close: float, centre: float) -> None:
        contract = self.contracts.get(side)
        if contract is None:
            return
        if self._held() or self.cache.orders_inflight(strategy_id=self.id):
            self.log.info(f"conformal_binary {KINDS[side]} touch skipped: a contract is held")
            return
        order = self.order_factory.market(
            contract.id,
            OrderSide.BUY,
            Quantity(self.config.stake, 2),
            quote_quantity=True,
            tags=[f"direction:{'long' if side > 0 else 'short'}"],
        )
        self.submit_order(order, params={"max_price": self.config.max_price})
        self.log.info(f"conformal_binary {KINDS[side]} at {close}, centre {centre:.6g}")

    def _sell_through_centre(self, close: float, centre: float) -> None:
        if not self.config.sell_at_centre:
            return
        for position in self._held():
            side = (
                1
                if self.contracts.get(1) and position.instrument_id == self.contracts[1].id
                else -1
            )
            through = close >= centre if side > 0 else close <= centre
            if not through or position.id in self.selling.values():
                continue
            order = self.order_factory.market(
                position.instrument_id, OrderSide.SELL, position.quantity, reduce_only=True
            )
            self.submit_order(order, position_id=position.id)
            self.selling[order.client_order_id] = position.id

    def on_order_rejected(self, event: OrderRejected) -> None:
        """A refused sale (Deriv sells nothing before the entry tick) is tried next bar."""
        self.selling.pop(event.client_order_id, None)

    def on_order_denied(self, event: OrderDenied) -> None:
        self.selling.pop(event.client_order_id, None)

    def on_reset(self) -> None:
        self.centre.reset()
        self.calibrator = OnlineConformal(
            target=self.config.target, window=self.config.window, gamma=self.config.gamma
        )
        self.selling.clear()
        self._inside = True
        self._live = False
