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

Unmeasured. Not in the default book; see `research/docs/indicator-rules.md`. The same
touch buys rise/fall contracts in `options/conformal_binary`.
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

from ..risk.overlap import signalled
from ._activity import Activity
from ._conformal import replay, touch
from ._exit import Trailing, advance, held_side, submit_protected
from ._impulse import Impulse, Reentry
from ._record import decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm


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
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    #: At 1.0 with a 1.0 trail the first tightening lands at breakeven.
    arm_atr: Decimal = Decimal("1.0")
    max_stop_atr: Decimal = Decimal("3.0")
    #: Exit at the centre, which is a target, so it and the stop are live
    #: together. Off makes the stop the only exit.
    exit_at_centre: bool = True

    #: Refuse a fade pushed against by its own impulse, in **band widths** over
    #: `impulse_span` bars - this rule's scale unit, not `bb_reversion`'s sigma,
    #: which is why the field is named differently. Zero is off. The band
    #: cannot answer this: coverage is marginal, so an impulse makes touches.
    impulse_bands: float = 0.0
    #: Bars the impulse is measured over.
    impulse_span: int = 5
    #: Enter when the deviation falls back inside the band rather than on the
    #: touch. Measured negative on a synthetic: it gives up more of the move
    #: than the trades it avoids. Here to be measured, not because it is ready.
    require_reentry: bool = False
    #: Bars an armed touch waits for that re-entry before it expires.
    reentry_patience: int = 20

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
    #: Bars of history fed to the averages and the calibrator at start. The band needs
    #: `window` deviations, so without them it is nan for 250 live bars after a restart.
    warm_bars: int = 300


class ConformalReversion(Strategy):
    """A touch is a deviation at or past the calibrated band."""

    def __init__(self, config: ConformalReversionConfig) -> None:
        super().__init__(config)
        self.centre = SimpleMovingAverage(config.centre_period)
        self.atr = AverageTrueRange(config.atr_len)
        self.impulse = Impulse(span=config.impulse_span) if config.impulse_bands > 0.0 else None
        self.reentry = Reentry(patience=config.reentry_patience) if config.require_reentry else None
        self.calibrator = OnlineConformal(
            target=config.target,
            window=config.window,
            gamma=config.gamma,
        )
        self.instrument = None
        self._side = 0
        self.activity = Activity(
            vol_ratio=config.vol_ratio,
            volume_ratio=config.volume_ratio,
            span=config.activity_span,
        )
        self._trailing = Trailing()
        self._live = False

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.centre)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars, self._warmed)
        self.log.info(
            f"conformal_reversion centre {self.config.centre_period}, "
            f"target {self.config.target} on {self.config.instrument_id}"
        )

    def _warmed(self, request: object) -> None:
        if self._live:
            self.log.warning(f"{request} arrived after a live bar; the band warms live")
            return
        bars = self.cache.bars(self.config.bar_type)
        closes = [float(b.close) for b in reversed(bars)]
        fed = replay(self.calibrator, closes, self.config.centre_period)
        self.log.info(f"{request} warmed the band on {fed} deviations: {self.calibrator.band}")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        self._live = True
        if not (self.centre.initialized and self.atr.initialized):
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
        close = float(bar.close)
        centre = float(self.centre.value)
        deviation = abs(close - centre)
        band = self.calibrator.band
        signalled(
            self.cache,
            self.config.instrument_id,
            touch(close, centre, band),
            self.id,
            self.clock.timestamp_ns(),
        )
        try:
            if self._side and self.config.exit_at_centre and self._through_centre(close, centre):
                self.log.info(f"conformal_reversion {self._side:+d} out at the centre")
                self.close_all_positions(self.config.instrument_id)
                self._side = 0
                return
            if math.isnan(band):
                return
            side = self._decide(close, centre, band=band, inside=deviation < band)
            if side:
                self._enter(bar, side, band=band, deviation=deviation)
        finally:
            # Every bar, decision or not, and after the decision: see the
            # module docstring on both.
            self.calibrator.observe(deviation)
            if self.impulse is not None:
                self.impulse.observe(close)

    def _decide(self, close: float, centre: float, *, band: float, inside: bool) -> int:
        """The side to take now, after both conditional gates. 0 for none.

        A touch says the deviation is extreme, not that it is turning. The
        impulse is scaled by the band, which is this rule's own statement of a
        normal deviation, so the limit is in band widths.
        """
        side = 0 if inside else touch(close, centre, band)
        pushed = (
            side
            and self.impulse is not None
            and self.impulse.pushes(side, band, self.config.impulse_bands)
        )
        if pushed:
            refusal(self, rule="conformal_reversion", why="impulse", side=side)
            return 0
        if self.reentry is None:
            return side
        self.reentry.arm(side)
        return self.reentry.fires(inside=inside)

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
        if not self.activity.admits():
            refusal(self, rule="conformal_reversion", why="too_quiet", side=side)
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
        self.log.info(
            f"conformal_reversion {side:+d} at {close:.5f}, deviation {deviation:.5f} "
            f"past band {band:.5f}, coverage {self.calibrator.coverage:.3f}, stop {stop:.5f}"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self.centre.reset()
        self.atr.reset()
        if self.impulse is not None:
            self.impulse.reset()
        if self.reentry is not None:
            self.reentry.reset()
        self.calibrator = OnlineConformal(
            target=self.config.target,
            window=self.config.window,
            gamma=self.config.gamma,
        )
        self._side = 0
        self._live = False
