"""The low that launched a break, retested after it: enter where the move began.

**The level is the swing low, not the high that broke.** A higher or lower low
pushes price through the prior high - the break is on a close, from
`turns.broke_up` - and the retest looked for is the return to *that low*, which
is the origin of the displacement rather than its breakout point.

Unmeasured in this exact form. Not in the default book.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import ExponentialMovingAverage
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..indicators.candles import Candles, confirms
from ..indicators.turns import TurningPoints
from ._activity import Activity
from ._exit import Trailing, advance_to, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class RetestConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field.

    `instrument_id` and `bar_type` carry no default so `unfed()` can report a
    rule it cannot feed.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: The slower clock TP2 is read from. `None` turns TP2 off and takes the
    #: whole position at TP1, because a fresh breakout high has no confirmed
    #: level above it on its own clock to aim at.
    htf_bar_type: BarType | None = None
    #: Pivot confirmation: `right` bars must close before a pivot is published,
    #: so every reading here is `right` bars late and cannot be lookahead.
    left: int = 3
    right: int = 3
    atr_len: int = 14

    #: How near the broken level a return must come, in ATR. The operator's
    #: "or close to it": 0 demands the exact level, which no bar obliges.
    tolerance_atr: Decimal = Decimal("0.25")
    #: Bars after the break within which the retest must arrive. Past this the
    #: level is stood down rather than held forever.
    patience: int = 20
    #: Least distance from the launching low to the level it broke, in ATR.
    #: This is "pushed the price up so much that a BOS happened": without it
    #: any low preceding any break qualifies, and a measured study found the
    #: unfiltered version restates the break's own definition.
    least_push_atr: Decimal = Decimal("1.0")
    #: Bars to wait before a retest counts, so the breaking bar's own range
    #: cannot be read as its retest.
    settle: int = 1
    #: Least fraction of the confirming bar that must be the rejecting wick.
    #: 0 accepts any shape `confirms` names.
    wick: float = 0.5

    #: Which ordering before the break to accept. "higher" demands a rising
    #: low into it, "lower" a falling one, "either" takes both. Both are asked
    #: for, and they are different setups wearing one entry.
    ordering: str = "either"

    #: Require the close on the trade's side of an EMA. 0 turns it off; it is
    #: untested here, and an EMA12/EMA26 relation is `ema_cross`, not this.
    ema_period: int = 0

    #: Buffer below the rejection candle's extreme, in ATR. **The stop is
    #: structural**: this rule has a price behind it, unlike a crossover.
    stop_buffer_atr: Decimal = Decimal("0.25")
    #: Fraction closed at TP1, the broken level. The rest runs to TP2.
    first_share: float = 0.5
    #: Move the stop to structure after TP1 rather than by a fixed distance.
    #: The measured failure of a fixed-offset trail is why this exists.
    trail_to_levels: bool = True

    #: Fallback stop, used only when the rejection candle gives none.
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may tighten inside the stop.
    #: 0 reproduces the old behaviour, where a 1.0 trail under a 1.5 stop
    #: tightens on the first bar. See `research/docs/exit-geometry.md`.
    arm_atr: Decimal = Decimal("0.0")
    max_stop_atr: Decimal = Decimal("3.0")

    allocation: float = 1.0
    risk: float = 0.0
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


class Retest(Strategy):
    """Enter when a broken level is retested and the candle rejects it."""

    def __init__(self, config: RetestConfig) -> None:
        super().__init__(config)
        if config.ordering not in ("higher", "lower", "either"):
            raise ValueError(f"ordering={config.ordering!r}: higher, lower or either")
        if not 0.0 <= config.wick <= 1.0:
            raise ValueError(f"wick={config.wick!r}: a fraction of the bar")
        if config.patience < 1 or config.settle < 0:
            raise ValueError("patience must be positive and settle cannot be negative")
        self.turns = TurningPoints(left=config.left, right=config.right)
        self.htf = (
            TurningPoints(left=config.left, right=config.right)
            if config.htf_bar_type is not None
            else None
        )
        self.candles = Candles(kept=3)
        self.atr = AverageTrueRange(config.atr_len)
        self.ema = ExponentialMovingAverage(config.ema_period) if config.ema_period else None
        self.activity = Activity(
            vol_ratio=config.vol_ratio,
            volume_ratio=config.volume_ratio,
            span=config.activity_span,
        )
        self.instrument = None
        #: The break being waited on. `_level` is the launching pivot, which is
        #: what gets retested; `_broke` is the level it broke, kept only so one
        #: break is picked up once.
        self._side_watched = 0
        self._level = math.nan
        self._broke = math.nan
        self._ordering_ok = False
        self._side = 0
        #: The live trade's targets and whether TP1 has been taken.
        self._tp1 = math.nan
        self._tp2 = math.nan
        self._took_first = False
        self._position_id = None
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.turns)
        self.register_indicator_for_bars(self.config.bar_type, self.candles)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        if self.ema is not None:
            self.register_indicator_for_bars(self.config.bar_type, self.ema)
        if self.htf is not None and self.config.htf_bar_type is not None:
            self.register_indicator_for_bars(self.config.htf_bar_type, self.htf)
            self.subscribe_bars(self.config.htf_bar_type)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"retest {self.config.left}/{self.config.right} "
            f"ordering={self.config.ordering} on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """One handler for both clocks; the bar type says which this is."""
        if self.config.htf_bar_type is not None and bar.bar_type == self.config.htf_bar_type:
            return
        if self._side:
            self._manage(bar)
        self.activity.observe(
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        if not (self.turns.initialized and self.atr.initialized):
            return
        if self.ema is not None and not self.ema.initialized:
            return
        self._follow()
        if self._side_watched:
            self._judge(bar)

    def _follow(self) -> None:
        """Pick up a fresh break and capture the pivot that launched it.

        Captured now, because the pivots move on: by the time the retest
        arrives `last_low` may be a different low entirely.
        """
        swings = self.turns.swings
        side, broke = swings.break_side, swings.break_level
        if side == 0 or math.isnan(broke):
            return
        if side == self._side_watched and broke == self._broke:
            return
        launch = swings.last_low if side > 0 else swings.last_high
        if math.isnan(launch):
            return
        atr = float(self.atr.value)
        push = abs(broke - launch)
        if atr <= 0.0 or push < float(self.config.least_push_atr) * atr:
            refusal(self, rule="retest", why="push_too_small", side=side, push=push, atr=atr)
            self._stand_down()
            self._broke = broke
            return
        rising = self.turns.higher_low if side > 0 else self.turns.lower_high
        falling = self.turns.lower_low if side > 0 else self.turns.higher_high
        want = self.config.ordering
        self._ordering_ok = (
            rising if want == "higher" else falling if want == "lower" else (rising or falling)
        )
        self._side_watched, self._level, self._broke = side, launch, broke

    def _judge(self, bar: Bar) -> None:
        """Has the retest arrived, and does the candle reject the level?"""
        if not self._arrived():
            return
        atr = float(self.atr.value)
        if atr <= 0.0:
            return
        found = self._rejects(atr)
        if found is None:
            return
        shape, reach = found
        if not self._agrees(bar):
            return
        if not self.activity.admits():
            refusal(self, rule="retest", why="too_quiet", side=self._side_watched)
            return
        self._enter(bar, 1 if self._side_watched > 0 else -1, atr, shape, reach)

    def _arrived(self) -> bool:
        """Whether the clock and the ordering allow a retest to count now."""
        waited = self.turns.since_break
        if waited < self.config.settle:
            return False
        if waited > self.config.patience:
            refusal(self, rule="retest", why="patience", side=self._side_watched, waited=waited)
            self._stand_down()
            return False
        return self._ordering_ok

    def _rejects(self, atr: float) -> tuple[str, float] | None:
        """The confirming shape and its wick fraction, or `None` if neither holds."""
        want_up = self._side_watched > 0
        shape = confirms(
            self.candles.bars,
            self._level,
            want_up,
            tolerance=float(self.config.tolerance_atr) * atr,
        )
        if not shape:
            return None
        last = self.candles.last
        if last is None or last.range <= 0:
            return None
        reach = (last.lower if want_up else last.upper) / last.range
        return None if reach < self.config.wick else (shape, reach)

    def _agrees(self, bar: Bar) -> bool:
        """Whether the EMA filter, when on, is on the trade's side."""
        if self.ema is None:
            return True
        close, mean = float(bar.close), float(self.ema.value)
        against = (close < mean) if self._side_watched > 0 else (close > mean)
        if against:
            refusal(
                self,
                rule="retest",
                why="against_ema",
                side=self._side_watched,
                close=close,
                ema=mean,
            )
            self._stand_down()
            return False
        return True

    def _enter(self, bar: Bar, side: int, atr: float, shape: str, reach: float) -> None:
        """Size, refuse or submit. Nothing reaches the venue before the size."""
        if self._side == side:
            self._stand_down()
            return
        distance = float(self.config.stop_atr) * atr
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="retest",
                why="stop_too_wide",
                side=side,
                atr_multiple=float(self.config.stop_atr),
                limit=float(self.config.max_stop_atr),
            )
            self._stand_down()
            return
        close = float(bar.close)
        # **Below the rejection candle, not a distance from the close.** The
        # candle is the reason for the trade, so a stop inside it is a stop
        # inside the evidence. The ATR arm is only a fallback.
        candle = self.candles.last
        buffer_ = float(self.config.stop_buffer_atr) * atr
        edge = None if candle is None else (candle.low if side > 0 else candle.high)
        if edge is None:
            stop = close - distance if side > 0 else close + distance
        else:
            stop = edge - buffer_ if side > 0 else edge + buffer_
        distance = abs(close - stop)
        if distance <= 0.0:
            refusal(self, rule="retest", why="no_stop_distance", side=side)
            self._stand_down()
            return
        qty = quantity_for(self, distance)
        if qty is None:
            self._stand_down()
            return
        tags = decision(
            self,
            rule="retest",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            level=self._level,
            why=shape,
            wick=round(reach, 3),
            waited=self.turns.since_break,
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
            entry=close,
            arm=float(self.config.arm_atr) * atr,
        )
        self._side = side
        self._stand_down()

    def _beyond(self, tp1: float, side: int) -> float:
        """The nearest confirmed pivot on the slower clock past TP1.

        A fresh breakout high has nothing confirmed above it on its own clock,
        which is why this reads a slower one. `nan` when that clock has no
        level past TP1 either, and the caller then takes everything at TP1.
        """
        if self.htf is None or math.isnan(tp1):
            return math.nan
        sw = self.htf.swings
        pool = (sw.last_high, sw.prev_high) if side > 0 else (sw.last_low, sw.prev_low)
        past = [p for p in pool if not math.isnan(p) and ((p > tp1) if side > 0 else (p < tp1))]
        if not past:
            return math.nan
        return min(past) if side > 0 else max(past)

    def _manage(self, bar: Bar) -> None:
        """Take TP1, then trail to structure, then take TP2."""
        side = self._side
        high, low = float(bar.high), float(bar.low)
        reached = (high >= self._tp1) if side > 0 else (low <= self._tp1)
        if not self._took_first and not math.isnan(self._tp1) and reached:
            self._take(self.config.first_share, "tp1")
            self._took_first = True
        if self._took_first:
            self._trail()
            done = (high >= self._tp2) if side > 0 else (low <= self._tp2)
            if not math.isnan(self._tp2) and done:
                self._take(1.0, "tp2")

    def _trail(self) -> None:
        """Move the stop to the newest confirmed pivot behind the trade.

        A level, not a distance: `advance_to` refuses one that would loosen, so
        a pivot behind the stop is declined here rather than at the venue.
        """
        if not (self.config.trail_to_levels and self._trailing.live):
            return
        atr = float(self.atr.value)
        if atr <= 0.0:
            return
        swings = self.turns.swings
        pivot = swings.last_low if self._side > 0 else swings.last_high
        if math.isnan(pivot):
            return
        buffer_ = float(self.config.stop_buffer_atr) * atr
        want = pivot - buffer_ if self._side > 0 else pivot + buffer_
        advance_to(self, self._trailing, want)

    def _take(self, share: float, why: str) -> None:
        """Close `share` of the position, or all of it at 1.0."""
        if self._position_id is None:
            return
        position = self.cache.position(self._position_id)
        if position is None or position.is_closed:
            self._clear_trade()
            return
        if share >= 1.0:
            self.close_position(position)
            self.log.info(f"retest {why}: closed the rest of {self._position_id}")
            self._clear_trade()
            return
        part = self.instrument.make_qty(float(position.quantity) * share)
        if float(part) <= 0.0:
            return
        self.close_position(position, quantity=part)
        self.log.info(f"retest {why}: took {part} of {position.quantity}")

    def _clear_trade(self) -> None:
        self._side = 0
        self._tp1 = math.nan
        self._tp2 = math.nan
        self._took_first = False
        self._position_id = None

    def _stand_down(self) -> None:
        """Forget the watch, so one break yields at most one entry.

        `_broke` is deliberately kept: it is how a break already handled is
        recognised, and clearing it would re-arm the same break next bar.
        """
        self._side_watched = 0
        self._level = math.nan
        self._ordering_ok = False

    def on_position_opened(self, event: PositionOpened) -> None:
        """Keep the id, because a partial close has to name its position."""
        self._position_id = event.position_id

    def on_position_closed(self, event: PositionClosed) -> None:
        """A stop or a target took the rest: the trade is over either way."""
        if event.position_id == self._position_id:
            self._clear_trade()

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self._clear_trade()
        self._trailing.forget()
        self._stand_down()
        self._broke = math.nan
        self._side = 0
