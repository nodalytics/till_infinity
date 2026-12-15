"""Join a trend when its short-term momentum turns back up; swing stop at the venue.

Long when fast momentum (rate of change) crosses above zero while slow momentum has
been positive and the fast EMA above the slow one on each of the last `hold_bars`
bars; the mirror short. It buys strength in a trend that has already held, where
`macd_pullback` buys the dip and `bands` the turn. The stop trails; no target.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import DonchianChannel, ExponentialMovingAverage, RateOfChange
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..risk.overlap import signalled
from ._cross import crossed, sign
from ._exit import Trailing, advance, held_side, submit_protected
from ._record import closed, decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm

RULE = "acceleration"


class AccelerationConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field, so the node can fill it."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: Momentum and EMA periods share these two lengths.
    fast_period: int = 10
    slow_period: int = 34
    #: Bars the slow momentum and the EMA order must have held, this bar included.
    hold_bars: int = 10
    swing_bars: int = 10
    swing_buffer_atr: Decimal = Decimal("0.1")
    #: A swing closer than this is widened to it; one wider than `max_stop_atr` is refused.
    min_stop_atr: Decimal = Decimal("0.5")
    max_stop_atr: Decimal = Decimal("3.0")
    atr_len: int = 14
    trail_atr: Decimal = Decimal("1.0")
    arm_atr: Decimal = Decimal("1.0")
    allocation: float = 1.0
    risk: float = 0.005
    warm_bars: int = 200


class Acceleration(Strategy):
    def __init__(self, config: AccelerationConfig) -> None:
        super().__init__(config)
        self.fast_mom = RateOfChange(config.fast_period)
        self.slow_mom = RateOfChange(config.slow_period)
        self.fast = ExponentialMovingAverage(config.fast_period)
        self.slow = ExponentialMovingAverage(config.slow_period)
        self.atr = AverageTrueRange(config.atr_len)
        self.swing = DonchianChannel(config.swing_bars)
        self.trend: deque[int] = deque(maxlen=config.hold_bars)
        self._was: int | None = None
        self._side = 0
        self._trailing = Trailing()
        self.instrument = None

    def _parts(self) -> tuple:
        return (self.fast_mom, self.slow_mom, self.fast, self.slow, self.atr, self.swing)

    def on_start(self) -> None:
        # `quantity_for` sizes from it.
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for indicator in self._parts():
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars)

    def on_position_closed(self, event) -> None:
        position = self.cache.position(event.position_id)
        if position is not None:
            closed(self, position, rule=RULE)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not all(i.initialized for i in self._parts()):
            return
        advance(self, self._trailing, float(bar.close))
        self._side = held_side(self, self.config.instrument_id, self._side)
        slow = sign(float(self.slow_mom.value))
        order = sign(float(self.fast.value) - float(self.slow.value))
        self.trend.append(slow if slow == order else 0)
        now = sign(float(self.fast_mom.value))
        was, self._was = self._was, now
        held = self.held()
        # The trend, not the trigger: a basket hold resets once the trend has broken.
        signalled(self.cache, self.config.instrument_id, held, self.id, self.clock.timestamp_ns())
        side = crossed(was, now)
        if side and side == held:
            self._enter(bar, side)

    def held(self) -> int:
        """+1 or -1 when every one of the last `hold_bars` bars read that trend, else 0."""
        if len(self.trend) < self.trend.maxlen:
            return 0
        first = self.trend[0]
        return first if first and all(t == first for t in self.trend) else 0

    def _enter(self, bar: Bar, side: int) -> None:
        if self._side == side:
            return
        if self._side:
            self.close_all_positions(self.config.instrument_id)
            self._side = 0
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule=RULE, why="no_range", side=side)
            return
        close = float(bar.close)
        buffer = float(self.config.swing_buffer_atr) * atr
        # The channel includes this bar: the dip that triggers is usually the extreme.
        swing = self.swing.lower - buffer if side > 0 else self.swing.upper + buffer
        distance = max(side * (close - swing), float(self.config.min_stop_atr) * atr)
        if distance > float(self.config.max_stop_atr) * atr:
            refusal(self, rule=RULE, why="stop_too_wide", side=side, stop=distance)
            return
        stop = close - side * distance
        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule=RULE, why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule=RULE,
            side=side,
            stop_distance=distance,
            stop_vol=distance / atr,
            why="momentum_resumes",
            level=swing,
        )
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=tags,
        )
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=float(self.config.trail_atr) * atr,
            side=side,
            entry=close,
            arm=float(self.config.arm_atr) * atr,
        )
        self._side = side
        self.log.info(f"{RULE} {side:+d} at {close:.5f}, swing stop {stop:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        for indicator in self._parts():
            indicator.reset()
        self.trend.clear()
        self._was = None
        self._side = 0
