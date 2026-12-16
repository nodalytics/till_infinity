"""Buy a dip inside an uptrend, sell a rally inside a downtrend; swing stop at the venue.

A slow MACD sets the trend, a fast MACD on the other side of zero says price is pulled
back against it, and a stochastic turning out of its extreme is the trigger: long when
slow > 0, fast < 0 and %K crosses above %D from under `oversold`; the mirror short.
The stop sits beyond the recent swing and trails; there is no target.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import (
    DonchianChannel,
    MovingAverageConvergenceDivergence,
    Stochastics,
)
from nautilus_trader.indicators.averages import MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..risk.overlap import signalled
from ._cross import sign
from ._exit import Trailing, advance, held_side, submit_protected
from ._record import closed, decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm

RULE = "macd_pullback"


class MACDPullbackConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field, so the node can fill it."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    fast_short: int = 13
    fast_long: int = 21
    slow_short: int = 34
    slow_long: int = 144
    #: Stochastic %K lookback, its slowing, and %D; all simple means, as MT5 draws it.
    stoch_k: int = 7
    stoch_slowing: int = 3
    stoch_d: int = 3
    #: The stochastic is 0..100 (`tests/test_indicator_scales.py`).
    oversold: float = 20.0
    swing_bars: int = 7
    #: Beyond the swing extreme, in ATR.
    swing_buffer_atr: Decimal = Decimal("0.1")
    #: A swing closer than this is widened to it; one wider than `max_stop_atr` is refused.
    min_stop_atr: Decimal = Decimal("0.5")
    max_stop_atr: Decimal = Decimal("3.0")
    atr_len: int = 14
    trail_atr: Decimal = Decimal("1.0")
    arm_atr: Decimal = Decimal("1.0")
    allocation: float = 1.0
    risk: float = 0.005
    #: Three of the slow MACD's long periods, so its EMA has settled.
    warm_bars: int = 450


class MACDPullback(Strategy):
    def __init__(self, config: MACDPullbackConfig) -> None:
        super().__init__(config)
        self.fast = MovingAverageConvergenceDivergence(config.fast_short, config.fast_long)
        self.slow = MovingAverageConvergenceDivergence(config.slow_short, config.slow_long)
        self.stoch = Stochastics(
            config.stoch_k,
            config.stoch_d,
            slowing=config.stoch_slowing,
            ma_type=MovingAverageType.SIMPLE,
            d_method="moving_average",
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.swing = DonchianChannel(config.swing_bars)
        self._prev: tuple[float, float, float, float] | None = None
        self._side = 0
        self._trailing = Trailing()
        self.instrument = None

    def on_start(self) -> None:
        # `quantity_for` sizes from it.
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for indicator in (self.fast, self.slow, self.stoch, self.atr, self.swing):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars)

    def on_position_closed(self, event) -> None:
        position = self.cache.position(event.position_id)
        if position is not None:
            closed(self, position, rule=RULE)

    def _ready(self) -> bool:
        parts = (self.fast, self.slow, self.stoch, self.atr, self.swing)
        return all(i.initialized for i in parts)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not self._ready():
            return
        advance(self, self._trailing, float(bar.close))
        self._side = held_side(self, self.config.instrument_id, self._side)
        now = (
            float(self.fast.value),
            float(self.slow.value),
            float(self.stoch.value_k),
            float(self.stoch.value_d),
        )
        # The trend, not the trigger: a basket hold resets once the trend has turned.
        signalled(
            self.cache, self.config.instrument_id, sign(now[1]), self.id, self.clock.timestamp_ns()
        )
        prev, self._prev = self._prev, now
        side = self.side(prev, now, self.config.oversold) if prev else 0
        if side:
            self._enter(bar, side)

    @staticmethod
    def side(prev: tuple, now: tuple, oversold: float) -> int:
        """+1, -1 or 0 from the last two bars' (fast, slow, %K, %D)."""
        fast, slow, k, d = prev
        _, _, k_now, d_now = now
        if slow > 0 > fast and k < oversold and k <= d and k_now > d_now:
            return 1
        if slow < 0 < fast and k > 100 - oversold and k >= d and k_now < d_now:
            return -1
        return 0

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
            why="pullback_turn",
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
        for indicator in (self.fast, self.slow, self.stoch, self.atr, self.swing):
            indicator.reset()
        self._prev = None
        self._side = 0
