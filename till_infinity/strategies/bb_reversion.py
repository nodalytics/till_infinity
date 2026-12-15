"""Buy a lower-band touch with RSI oversold, sell the mirror; ATR stop at venue.

Both conditions are required: either alone is a different and far more frequent
rule. The exit is the middle band, which is a target, so it and the stop are
live together and whichever arrives first ends the trade.

Unmeasured here, and **negative as published** - the tutorial it came from
reports 1,089 positions for -1,287 USD and states it has no edge. It carries a
stop, which that version lacked. No regime filter is added: one chosen to
repair a known loss is fitted to it. See `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import BollingerBands, RelativeStrengthIndex
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.indicators.conformal import OnlineConformal

from ._activity import Activity
from ._exit import Trailing, advance, held_side, submit_protected
from ._impulse import Impulse, Reentry
from ._oscillator import AdaptiveLevels, percent
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class BBReversionConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field.

    Defaults are the published ones, BB(20, 2.0) and RSI(14) at 30/70, so a
    run here is comparable before anything is changed.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    bb_period: int = 20
    bb_std: float = 2.0
    rsi_period: int = 14
    oversold: float = 30.0
    overbought: float = 70.0
    atr_len: int = 14
    #: Without a stop the position is held until price returns to the middle
    #: band, which is an unbounded loss against a bounded target.
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    #: At 1.0 with a 1.0 trail the first tightening lands at breakeven.
    arm_atr: Decimal = Decimal("1.0")
    max_stop_atr: Decimal = Decimal("3.0")
    #: Exit at the middle band, which is the rule's own exit. Off makes the
    #: stop the only exit, which is the arm that isolates what the target did.
    exit_at_middle: bool = True

    #: Let `k` move so the band keeps its stated coverage. A fixed `k` does
    #: not: 1.645 claims 90% and delivers 67-72%. **Off by default** - it
    #: changes the entry rate and the P&L is unmeasured either way.
    #: `quant-research/research/docs/indicator-rules.md` has the measurements.
    adaptive_k: bool = False
    #: Miscoverage the adaptive band aims at. 0.10 keeps 90% inside, which is
    #: what `k` = 1.645 claims and does not deliver.
    coverage: float = 0.10

    #: Calibrate the RSI thresholds too, same argument on the other gate:
    #: 30/70 gave 2.6% and 31.9% of bars on a drifting series. Off by default.
    adaptive_thresholds: bool = False
    #: Fraction of bars to leave beyond each adaptive threshold.
    threshold_tail: float = 0.10

    #: Refuse a fade pushed against by a move of this many sigma over
    #: `impulse_span` bars. Zero is off. **It is an extension filter, not an
    #: impulse filter**: it gained as much on a burst-free control, so what it
    #: selects is shallower deviations, which return more often.
    impulse_sigma: float = 0.0
    #: Bars the impulse is measured over, in the band's own sigma units.
    impulse_span: int = 5
    #: Enter when price closes back inside the band rather than on the touch.
    #: Measured negative on a synthetic: it gives up more of the move than the
    #: trades it avoids. Here to be measured, not because it is ready.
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


class BBReversion(Strategy):
    """Both signals at once, or no trade."""

    def __init__(self, config: BBReversionConfig) -> None:
        super().__init__(config)
        self.bands = BollingerBands(config.bb_period, config.bb_std)
        self.rsi = RelativeStrengthIndex(config.rsi_period)
        # Only when asked for: a calibrator that never scores is dead weight,
        # and `OnlineConformal` raises on gamma 0 rather than degrading.
        self.calibrator = OnlineConformal(target=config.coverage) if config.adaptive_k else None
        self.levels = (
            AdaptiveLevels(tail=config.threshold_tail) if config.adaptive_thresholds else None
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.impulse = Impulse(span=config.impulse_span) if config.impulse_sigma > 0.0 else None
        self.reentry = Reentry(patience=config.reentry_patience) if config.require_reentry else None
        self.instrument = None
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
            self.log.error(
                f"oversold {self.config.oversold} is not below overbought {self.config.overbought}"
            )
            self.stop()
            return
        if self.config.bb_std <= 0.0:
            # At or below zero the bands collapse onto the mean and every bar
            # touches both, so the rule fires on its own middle line.
            self.log.error(f"bb_std {self.config.bb_std} is not above zero")
            self.stop()
            return
        for indicator in (self.bands, self.rsi, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"bb_reversion {self.config.bb_period}/{self.config.bb_std}sd with "
            f"rsi {self.config.rsi_period} at {self.config.oversold}/"
            f"{self.config.overbought} on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.bands.initialized and self.rsi.initialized and self.atr.initialized):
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
        try:
            if self._side and self.config.exit_at_middle and self._through_middle(close):
                self.log.info(f"bb_reversion {self._side:+d} out at the middle band {close:.5f}")
                self.close_all_positions(self.config.instrument_id)
                self._side = 0
                return
            side = self._decide(close)
            if side:
                self._enter(bar, side)
        finally:
            # Every bar, decision or not, and **after** the decision: scoring
            # first would widen the band using the outcome it is about to be
            # judged against.
            if self.calibrator is not None:
                score = self._score(close)
                if not math.isnan(score):
                    self.calibrator.observe(score)
            if self.levels is not None:
                self.levels.observe(percent(float(self.rsi.value)))
            if self.impulse is not None:
                self.impulse.observe(close)

    def _through_middle(self, close: float) -> bool:
        """Whether an open position's target has arrived.

        The rule's own exit, and it is a target: a long closes at or above the
        middle band and a short at or below it.
        """
        middle = float(self.bands.middle)
        return close >= middle if self._side > 0 else close <= middle

    def _edges(self) -> tuple[float, float]:
        """The band to test the close against: lower, upper.

        With `adaptive_k` off these are the indicator's own. With it on, the
        half-width is the calibrated quantile of the standardised deviation
        times the current sigma - so the band tracks a volatility change at
        sigma's speed rather than the calibration window's.

        Sigma is recovered from the indicator rather than recomputed, because a
        second estimate on the same window is a second thing to drift.
        """
        middle = float(self.bands.middle)
        lower, upper = float(self.bands.lower), float(self.bands.upper)
        if self.calibrator is None:
            return lower, upper
        k = self.calibrator.band
        if math.isnan(k):
            # Not yet calibrated: the fixed band, which is the honest fallback.
            return lower, upper
        sigma = (upper - middle) / self.config.bb_std
        return middle - k * sigma, middle + k * sigma

    def _score(self, close: float) -> float:
        """The standardised deviation the calibrator is scored on.

        `nan` when sigma is zero, which `observe` must not be handed.
        """
        middle = float(self.bands.middle)
        sigma = self._sigma()
        return abs(close - middle) / sigma if sigma > 0 else float("nan")

    def _signal(self, close: float) -> int:
        """+1 on an oversold lower touch, -1 on an overbought upper touch, else 0.

        Both conditions, which is the whole rule. The two readings co-move,
        so the pair is not two independent confirmations of one thing.
        """
        reading = percent(float(self.rsi.value))
        lower, upper = self._edges()
        oversold, overbought = self._thresholds()
        if close <= lower and reading < oversold:
            return 1
        if close >= upper and reading > overbought:
            return -1
        return 0

    def _decide(self, close: float) -> int:
        """The side to take now, after both conditional gates. 0 for none.

        A touch says price is extreme, not that it is turning. `impulse_sigma`
        refuses one being pushed against; `require_reentry` waits for price
        back inside the band, which is the turn observed rather than predicted.
        """
        touch = self._signal(close)
        pushed = (
            touch
            and self.impulse is not None
            and self.impulse.pushes(touch, self._sigma(), self.config.impulse_sigma)
        )
        if pushed:
            refusal(self, rule="bb_reversion", why="impulse", side=touch)
            return 0
        if self.reentry is None:
            return touch
        self.reentry.arm(touch)
        lower, upper = self._edges()
        # Called on every bar, touch or not: the arm expires on bar count and a
        # re-entry is by definition a bar that is not itself a touch.
        return self.reentry.fires(inside=lower < close < upper)

    def _sigma(self) -> float:
        """The band's own sigma, recovered from the indicator rather than refit."""
        middle = float(self.bands.middle)
        return (float(self.bands.upper) - middle) / self.config.bb_std

    def _thresholds(self) -> tuple[float, float]:
        """The RSI pair to gate on, calibrated or configured.

        Falls back to the configured pair while the calibrator warms. A `nan`
        here would make both comparisons false and read as a quiet market.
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
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule="bb_reversion", why="no_range", side=side)
            return
        if not self.activity.admits():
            refusal(self, rule="bb_reversion", why="too_quiet", side=side)
            return
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="bb_reversion",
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
            refusal(self, rule="bb_reversion", why="unsized", side=side, stop=distance)
            return
        if self._side and self._side != side:
            # The account is hedging: an opposite order opens a second
            # position rather than reducing the first.
            self.close_all_positions(self.config.instrument_id)
        tags = decision(
            self,
            rule="bb_reversion",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why="band_touch",
            level=float(self.bands.lower if side > 0 else self.bands.upper),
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
            f"bb_reversion {side:+d} at {close:.5f}, rsi {percent(float(self.rsi.value)):.1f}, "
            f"stop {stop:.5f}"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self.bands.reset()
        self.rsi.reset()
        self.atr.reset()
        if self.impulse is not None:
            self.impulse.reset()
        if self.reentry is not None:
            self.reentry.reset()
        self._side = 0
