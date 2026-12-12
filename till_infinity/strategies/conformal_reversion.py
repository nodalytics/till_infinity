"""Buy a calibrated-band touch below the mean, sell the mirror; ATR stop at venue.

`bb_reversion` with the envelope replaced. Bollinger's band is `k` standard
deviations, which assumes a shape; this one is an `OnlineConformal` quantile of
the realised absolute deviation, so its width is whatever covers `1 - target`
of recent bars.

Two constraints a caller cannot see:

* The band is read **before** the bar is observed, and the bar is observed only
  after the decision. Observing first scores the band against a window holding
  the outcome.
* `band` is `nan` until the calibrator is `ready`, and a comparison against
  `nan` is false, so no entry can fire early. The deviation is also scored on
  every bar, entry or not - a calibrator fed only the bars that fired would
  calibrate on a selected sample.

Unmeasured. Not in the default book; see `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import SimpleMovingAverage
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.indicators.conformal import OnlineConformal

from ._exit import Trailing, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class ConformalReversionConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: The centre the deviation is measured from. `bb_reversion`'s default, so
    #: the two differ only in the band.
    centre_period: int = 20
    #: Miscoverage. 0.1 asks the band to cover 90% of deviations, which makes a
    #: touch a 1-in-10 bar by construction rather than by assumption.
    target: float = 0.1
    #: Scores the quantile is read from.
    window: int = 250
    #: Adaptation step. Zero is not a conservative choice - it freezes the rate
    #: and leaves a plain rolling quantile.
    gamma: float = 0.02
    atr_len: int = 14
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    max_stop_atr: Decimal = Decimal("3.0")
    #: Exit at the centre, which is a target, so it and the stop are live
    #: together. Off makes the stop the only exit.
    exit_at_centre: bool = True

    #: This rule's share of the account, from `node/promotion.Allocation.of`.
    #: **Sizing reads this and not the balance.**
    allocation: float = 1.0
    #: Fraction of the allocation to risk per trade. 0 means the flat
    #: `trade_size`.
    risk: float = 0.0


class ConformalReversion(Strategy):
    """A touch is a deviation at or past the calibrated band."""

    def __init__(self, config: ConformalReversionConfig) -> None:
        super().__init__(config)
        self.centre = SimpleMovingAverage(config.centre_period)
        self.atr = AverageTrueRange(config.atr_len)
        self.calibrator = OnlineConformal(
            target=config.target,
            window=config.window,
            gamma=config.gamma,
        )
        self.instrument = None
        self._side = 0
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.centre)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"conformal_reversion centre {self.config.centre_period}, "
            f"target {self.config.target} on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.centre.initialized and self.atr.initialized):
            return
        close = float(bar.close)
        centre = float(self.centre.value)
        deviation = abs(close - centre)
        band = self.calibrator.band
        try:
            if self._side and self.config.exit_at_centre and self._through_centre(close, centre):
                self.log.info(f"conformal_reversion {self._side:+d} out at the centre")
                self.close_all_positions(self.config.instrument_id)
                self._side = 0
                return
            if math.isnan(band) or deviation < band:
                return
            self._enter(bar, 1 if close < centre else -1, band=band, deviation=deviation)
        finally:
            # Every bar, decision or not, and after the decision: see the
            # module docstring on both.
            self.calibrator.observe(deviation)

    def _through_centre(self, close: float, centre: float) -> bool:
        """Whether an open position's target has arrived."""
        return close >= centre if self._side > 0 else close <= centre

    def _enter(self, bar: Bar, side: int, *, band: float, deviation: float) -> None:
        """Size, refuse or submit. Nothing reaches the venue before the size."""
        if self._side == side:
            return
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule="conformal_reversion", why="no_range", side=side)
            return
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="conformal_reversion",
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
            refusal(self, rule="conformal_reversion", why="unsized", side=side, stop=distance)
            return
        if self._side and self._side != side:
            # The account is hedging: an opposite order opens a second
            # position rather than reducing the first.
            self.close_all_positions(self.config.instrument_id)
        tags = decision(
            self,
            rule="conformal_reversion",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why="band_touch",
            level=float(self.centre.value),
        )
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=tags,
        )
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=float(self.config.trail_atr) * atr,
            side=side,
        )
        self._side = side
        self.log.info(
            f"conformal_reversion {side:+d} at {close:.5f}, deviation {deviation:.5f} "
            f"past band {band:.5f}, coverage {self.calibrator.coverage:.3f}, stop {stop:.5f}"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.centre.reset()
        self.atr.reset()
        self.calibrator = OnlineConformal(
            target=self.config.target,
            window=self.config.window,
            gamma=self.config.gamma,
        )
        self._side = 0
