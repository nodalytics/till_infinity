"""Enter when RSI crosses back through a threshold; ATR stop at the venue.

The signal is the cross, not the level: a reading that sits below 30 for forty
bars is one signal. The stop is a chosen ATR multiple, as there is no price in
a threshold cross to put one behind.

Unmeasured. Not in the default book; see `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import RelativeStrengthIndex
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ._activity import Activity
from ._exit import Trailing, advance, held_side, submit_protected
from ._oscillator import AdaptiveLevels, percent
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class RSIConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field.

    The venue's own identifier types, not `str`: parsing them in `__init__`
    moves a malformed identifier from config validation to the first bar.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    rsi_period: int = 14
    oversold: float = 30.0
    overbought: float = 70.0
    atr_len: int = 14

    #: Calibrate the thresholds to the reading's own distribution. 30/70 is
    #: Wilder's 1978 convention and encodes a drift: on a drifting series it
    #: gives 2.6% of bars below and 31.9% above, so the rule shorts twelve
    #: times more often than it buys. **Off by default**, P&L unmeasured.
    adaptive_thresholds: bool = False
    #: Fraction of bars to leave beyond each adaptive threshold.
    threshold_tail: float = 0.10
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    #: At 1.0 with a 1.0 trail the first tightening lands at breakeven.
    arm_atr: Decimal = Decimal("1.0")
    max_stop_atr: Decimal = Decimal("3.0")

    #: This rule's share of the account, from `node/promotion.Allocation.of`.
    #: **Sizing reads this and not the balance.**
    allocation: float = 1.0
    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005

    #: Activity floors, each a multiple of that reading's own trailing median.
    #: **Either one admits a bar**, so turning both on is a union and not an
    #: intersection. 0.0 is off, which is the default and changes nothing.
    #: What `volume` counts is the venue's business; see `_activity`.
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


class RSI(Strategy):
    """Cross up through oversold to go long, down through overbought to short."""

    def __init__(self, config: RSIConfig) -> None:
        super().__init__(config)
        self.rsi = RelativeStrengthIndex(config.rsi_period)
        self.levels = (
            AdaptiveLevels(tail=config.threshold_tail) if config.adaptive_thresholds else None
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.instrument = None
        #: The previous reading, so a threshold cross is a change of state.
        self._was: float | None = None
        self._side = 0
        self.activity = Activity(
            vol_ratio=config.vol_ratio,
            volume_ratio=config.volume_ratio,
            span=config.activity_span,
        )
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        if not self.config.oversold < self.config.overbought:
            # Crossed thresholds make every bar both signals at once.
            self.log.error(
                f"oversold {self.config.oversold} is not below overbought {self.config.overbought}"
            )
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.rsi)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"rsi {self.config.rsi_period} on {self.config.instrument_id}, "
            f"{self.config.oversold}/{self.config.overbought}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.rsi.initialized and self.atr.initialized):
            return
        # Tightened before the bar is used for anything else.
        advance(self, self._trailing, float(bar.close))
        self._side = held_side(self, self.config.instrument_id, self._side)
        # Fed on every bar, not only on signal bars: the medians must
        # describe the market and not the rule's own entries.
        self.activity.observe(
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        now = percent(float(self.rsi.value))
        was, self._was = self._was, now
        if was is None:
            return
        try:
            low, high = self._thresholds()
            side = _crossed(was, now, low=low, high=high)
            if side:
                self._enter(bar, side)
        finally:
            # After the decision, every bar: see `_oscillator.AdaptiveLevels`.
            if self.levels is not None:
                self.levels.observe(now)

    def _thresholds(self) -> tuple[float, float]:
        """The pair to cross, calibrated or configured.

        Falls back to the configured pair while the calibrator warms, which is
        the honest default: a `nan` threshold would make `_crossed` return 0
        on every bar and read as a quiet market.
        """
        if self.levels is None:
            return self.config.oversold, self.config.overbought
        low, high = self.levels.levels
        if math.isnan(low) or math.isnan(high):
            return self.config.oversold, self.config.overbought
        return low, high

    def _enter(self, bar: Bar, side: int) -> None:
        """Size, refuse or submit. Nothing reaches the venue before the size."""
        if self._side == side:
            return
        if self._side:
            # The account is hedging: an opposite order opens a second
            # position beside the first, so the first is closed here.
            self.close_all_positions(self.config.instrument_id)
            self._side = 0
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule="rsi", why="no_range", side=side)
            return
        if not self.activity.admits():
            refusal(self, rule="rsi", why="too_quiet", side=side)
            return
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="rsi",
                why="stop_too_wide",
                side=side,
                atr_multiple=float(self.config.stop_atr),
                limit=float(self.config.max_stop_atr),
            )
            return
        distance = float(self.config.stop_atr) * atr
        close = float(bar.close)
        stop = close - distance if side > 0 else close + distance
        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule="rsi", why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule="rsi",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why="threshold_cross",
            level=float(self.config.oversold if side > 0 else self.config.overbought),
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
        self.log.info(f"rsi {side:+d} at {percent(float(self.rsi.value)):.1f}, stop {stop:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self.rsi.reset()
        self.atr.reset()
        self._was = None
        self._side = 0


def _crossed(was: float, now: float, *, low: float, high: float) -> int:
    """+1 crossing up through `low`, -1 crossing down through `high`, else 0.

    A free function because it is the whole claim of the rule, and a crossing
    test is where an off-by-one lives: `was < low <= now` fires once, while
    `now >= low` fires on every bar the reading stays above.
    """
    if was < low <= now:
        return 1
    if was > high >= now:
        return -1
    return 0
