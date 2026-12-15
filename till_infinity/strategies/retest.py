"""A break, then a retest of either level it hinges on, and a candle rejecting it.

Up wants a hammer, down a shooting star - one shape mirrored. The level is the
pivot the move began from, or the level it broke and overshot. Measured on 1h
and 15m FX both legs lose in R, and a distance-matched level loses the same.
"""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..indicators.candles import Candles, confirms, touched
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
    #: Which levels a retest may land on. "launch" is the HL/LL the move began
    #: from, "bos" the level it broke, "half" the midpoint between them - the
    #: impulse's own equilibrium. "both" is launch and bos, "all" adds half.
    #: Several are tried in the order price would reach them.
    levels: str = "both"
    #: Demand the break leg left a three-bar imbalance. Practitioners call
    #: the energetic break "displacement" and treat the hole it leaves as what
    #: makes the level worth returning to; a drift through a high is not that.
    require_imbalance: bool = False
    #: How far back to look for the order block - the last candle opposing the
    #: break, which is where the move was actually worked, not the swing tip.
    ob_lookback: int = 40
    #: UTC hours entries are allowed in, comma separated. Empty allows every
    #: hour. Practitioners filter to sessions; an hour gate needs a weekday
    #: control before it is believed, because both carry the same seasonality.
    hours: str = ""
    #: What the stop hides behind. "candle" is the confirming bar's own
    #: extreme; "swing" is the extreme of the whole retest since the break,
    #: which is what a hand placing a stop "below the retest" would use - one
    #: bar's low is not the swing's low.
    stop_from: str = "candle"
    #: A floor on the structural stop, in ATR. A candle with a long wick
    #: leaves a wide stop; an arrival with no wick leaves almost none, so
    #: without a floor the entry test and the risk taken move together and
    #: neither can be read alone. 0 turns the floor off.
    least_stop_atr: Decimal = Decimal("0.0")
    #: What the retrace must do at the level. "candle" wants a rejection
    #: shape - a hammer up, a shooting star down. "touch" takes the arrival
    #: itself, which is the sequence HL/LL-break-retrace with nothing added.
    entry_on: str = "candle"
    #: How much of the entry clock's sequence a slower clock must show.
    #: "ordering" asks only that its pivots point the same way, which is the
    #: loose reading; "break" asks it to have broken that way; "sequence" asks
    #: both. A slower clock need not reproduce the retest or the candle.
    htf_test: str = "ordering"
    #: Which slower clocks are asked: "first" the middle one, "off" none,
    #: "any" either, "all" both. **"off" by default because the bare config has
    #: to build**: "first" needs `htf_bar_type`, which defaults to `None`, so
    #: every default construction raised and the rule could not be registered.
    htf_agree: str = "off"
    #: How many of a slower clock's own bars its break stays fresh for.
    htf_patience: int = 20
    #: Which clocks may confirm the pattern: "both", "entry" or "mid". The
    #: slowest never can, because the stop sits under the confirming candle.
    confirm_clocks: str = "both"
    #: The slower clocks TP2 is read from, nearest level past TP1 winning
    #: across both. A fresh breakout high has nothing confirmed above it on its
    #: own clock, so with neither set the whole position goes at TP1.
    htf_bar_type: BarType | None = None
    htf2_bar_type: BarType | None = None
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

    #: Which directions to take. The rule is symmetric - a down-break launches
    #: from a high and wants a shooting star - but a book may want one side.
    sides: str = "both"

    #: Which ordering before the break to accept. "higher" demands a rising
    #: low into it, "lower" a falling one, "either" takes both. Both are asked
    #: for, and they are different setups wearing one entry.
    ordering: str = "either"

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
    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


def _validate(config: RetestConfig) -> None:
    """Every lever checked before a bar arrives, so a bad one cannot trade."""
    if config.ordering not in ("higher", "lower", "either"):
        raise ValueError(f"ordering={config.ordering!r}: higher, lower or either")
    if config.sides not in ("both", "long", "short"):
        raise ValueError(f"sides={config.sides!r}: both, long or short")
    if not 0.0 <= config.wick <= 1.0:
        raise ValueError(f"wick={config.wick!r}: a fraction of the bar")
    if config.patience < 1 or config.settle < 0:
        raise ValueError("patience must be positive and settle cannot be negative")
    if config.confirm_clocks not in ("both", "entry", "mid"):
        raise ValueError(f"confirm_clocks={config.confirm_clocks!r}: both, entry or mid")
    if config.ob_lookback < 3:
        raise ValueError(f"ob_lookback={config.ob_lookback}: needs three bars")
    for piece in config.hours.split(","):
        if piece.strip() and not (piece.strip().isdigit() and 0 <= int(piece) <= 23):
            raise ValueError(f"hours={config.hours!r}: UTC hours 0-23")
    if config.stop_from not in ("candle", "swing"):
        raise ValueError(f"stop_from={config.stop_from!r}: candle or swing")
    if config.entry_on not in ("candle", "touch"):
        raise ValueError(f"entry_on={config.entry_on!r}: candle or touch")
    if config.levels not in ("launch", "bos", "half", "ob", "both", "all"):
        raise ValueError(f"levels={config.levels!r}: launch, bos, half, ob, both or all")
    if config.htf_agree not in ("off", "first", "any", "all"):
        raise ValueError(f"htf_agree={config.htf_agree!r}: off, first, any or all")
    if config.htf_test not in ("ordering", "break", "sequence"):
        raise ValueError(f"htf_test={config.htf_test!r}: ordering, break or sequence")
    if config.htf_patience <= 0:
        raise ValueError(f"htf_patience={config.htf_patience}: must be positive")
    if config.htf_agree != "off" and config.htf_bar_type is None:
        raise ValueError(
            f"htf_agree={config.htf_agree!r} needs htf_bar_type; "
            f"with no slower clock nothing can agree and nothing would trade"
        )


class Retest(Strategy):
    """Enter when a level the break hinges on is retested and a candle rejects it.

    Two legs, picked by `levels`: the launch leg waits at the pivot the move
    began from and aims at the break then past it; the bos leg waits at the
    broken level, has no target, and leaves on the next break either way.
    """

    def __init__(self, config: RetestConfig) -> None:
        super().__init__(config)
        _validate(config)
        self.turns = TurningPoints(left=config.left, right=config.right)
        self.htf = (
            TurningPoints(left=config.left, right=config.right)
            if config.htf_bar_type is not None
            else None
        )
        self.htf2 = (
            TurningPoints(left=config.left, right=config.right)
            if config.htf2_bar_type is not None
            else None
        )
        self.candles = Candles(kept=3)
        self.history = Candles(kept=config.ob_lookback)
        #: **The pattern may confirm on the entry clock or the middle one,
        #: never the slowest.** The stop sits under the confirming candle, so
        #: the slowest clock's candle would set a stop too wide to carry.
        wants_mid = config.confirm_clocks in ("both", "mid")
        self.mid_candles = (
            Candles(kept=3) if wants_mid and config.htf_bar_type is not None else None
        )
        self.atr = AverageTrueRange(config.atr_len)
        self.mid_atr = AverageTrueRange(config.atr_len)
        # **A clock that does not exist cannot agree**, so asking it would
        # refuse every entry and read exactly like a rule with no setups.
        #: Per slower clock, each as (side, bars since) in that clock's bars:
        #: which way its pivots last pointed, and which way it last broke.
        #: Kept apart so a clock can agree on one without the other.
        #: The retest's own extreme since the break, for the swing anchor.
        self._retest_low = math.nan
        self._retest_high = math.nan
        #: Whether the break leg left an imbalance, judged when it broke.
        self._displaced = False
        self._htf_order: dict[str, tuple[int, int]] = {}
        self._htf_break: dict[str, tuple[int, int]] = {}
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
        #: Set for a bos-level retest, whose exit is the next break event.
        self._exit_on_break = False
        #: The break the trade was entered on, so a later one reads as new.
        self._entered_on = math.nan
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
        self.register_indicator_for_bars(self.config.bar_type, self.history)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        for slower, bars in (
            (self.htf, self.config.htf_bar_type),
            (self.htf2, self.config.htf2_bar_type),
        ):
            if slower is not None and bars is not None:
                self.register_indicator_for_bars(bars, slower)
                self.subscribe_bars(bars)
        if self.mid_candles is not None and self.config.htf_bar_type is not None:
            self.register_indicator_for_bars(self.config.htf_bar_type, self.mid_candles)
            self.register_indicator_for_bars(self.config.htf_bar_type, self.mid_atr)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"retest {self.config.left}/{self.config.right} "
            f"ordering={self.config.ordering} on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """One handler for both clocks; the bar type says which this is."""
        if bar.bar_type != self.config.bar_type:
            # A slower clock. Its indicators were fed by registration; the
            # middle one may also confirm the pattern, the slowest may not.
            self._watch_slower(bar)
            if (
                self.mid_candles is not None
                and bar.bar_type == self.config.htf_bar_type
                and self._side_watched
                and self.mid_atr.initialized
            ):
                self._judge(bar, self.mid_candles, float(self.mid_atr.value))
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
        self._follow()
        if self._side_watched:
            low, high = float(bar.low), float(bar.high)
            self._retest_low = low if math.isnan(self._retest_low) else min(self._retest_low, low)
            self._retest_high = (
                high if math.isnan(self._retest_high) else max(self._retest_high, high)
            )
        if self._side_watched and self.config.confirm_clocks in ("both", "entry"):
            self._judge(bar, self.candles, float(self.atr.value))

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
        if (self.config.sides == "long" and side < 0) or (
            self.config.sides == "short" and side > 0
        ):
            self._broke = broke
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
        # **The mirror.** Long reads lows, short reads highs: "higher" is a
        # higher low going up and a lower high coming down, which are the same
        # shape reflected. `turns` publishes both, so neither is re-derived.
        trending = self.turns.higher_low if side > 0 else self.turns.lower_high
        countering = self.turns.lower_low if side > 0 else self.turns.higher_high
        want = self.config.ordering
        self._ordering_ok = (
            trending
            if want == "higher"
            else countering
            if want == "lower"
            else (trending or countering)
        )
        self._displaced = self._imbalanced(side)
        if self.config.require_imbalance and not self._displaced:
            refusal(self, rule="retest", why="no_imbalance", side=side)
            self._stand_down()
            self._broke = broke
            return
        self._side_watched, self._level, self._broke = side, launch, broke
        self._retest_low = self._retest_high = math.nan

    def _judge(self, bar: Bar, candles: Candles, atr: float) -> None:
        """Has the retest arrived, and does this clock's candle reject the level?

        `candles` and `atr` belong to the clock the bar came from, so the stop
        and the tolerance are that clock's and not the entry clock's.
        """
        if not self._arrived():
            return
        if atr <= 0.0:
            return
        found = self._rejects(candles, atr)
        if found is None:
            return
        which, shape, reach = found
        side_wanted = self._side_watched
        if not self._htf_agrees(side_wanted):
            refusal(self, rule="retest", why="htf_disagrees", side=side_wanted)
            self._stand_down()
            return
        if not self.activity.admits():
            refusal(self, rule="retest", why="too_quiet", side=self._side_watched)
            return
        side = 1 if self._side_watched > 0 else -1
        if not self._in_session(bar):
            refusal(self, rule="retest", why="out_of_session", side=side)
            return
        self._enter(bar, side, atr, shape, reach, candles, which)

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

    def _imbalanced(self, side: int) -> bool:
        """Did the last three bars leave a hole in the break's direction?

        **Computed on geometry alone.** `levels.gaps` keeps only holes nothing
        later traded back into, which reads the future; at the moment of a
        break the only causal question is whether the hole was cut at all.
        """
        bars = self.history.bars
        if len(bars) < 3:
            return False
        before, after = bars[-3], bars[-1]
        if side > 0:
            return float(after.low) > float(before.high)
        return float(after.high) < float(before.low)

    def _order_block(self, side: int) -> float:
        """The proximal edge of the last candle opposing the break.

        Where the move was worked rather than where it turned: going up that
        is the most recent down candle's high, the first price a retrace meets
        on its way into the block. `nan` when the window holds no such candle.
        """
        for bar in reversed(self.history.bars):
            went_up = float(bar.close) > float(bar.open)
            if (side > 0 and not went_up) or (side < 0 and went_up):
                return float(bar.high) if side > 0 else float(bar.low)
        return math.nan

    def _in_session(self, bar: Bar) -> bool:
        """Whether this bar's UTC hour is one entries are allowed in."""
        allowed = self.config.hours.strip()
        if not allowed:
            return True
        hour = (bar.ts_event // 3_600_000_000_000) % 24
        return hour in {int(p) for p in allowed.split(",") if p.strip()}

    def _candidates(self) -> tuple[tuple[str, float], ...]:
        """The levels a retest may land on, nearest the break first.

        That is the order price meets them coming back, so when two sit inside
        one tolerance the nearer one is the retest that actually happened.
        """
        want = self.config.levels
        half = (self._level + self._broke) / 2.0
        side = self._side_watched
        pairs = []
        if want in ("bos", "both", "all"):
            pairs.append(("bos", self._broke))
        if want in ("ob", "all"):
            pairs.append(("ob", self._order_block(side)))
        if want in ("half", "all"):
            pairs.append(("half", half))
        if want in ("launch", "both", "all"):
            pairs.append(("launch", self._level))
        return tuple((k, v) for k, v in pairs if not math.isnan(v))

    def _rejects(self, candles: Candles, atr: float) -> tuple[str, str, float] | None:
        """Which level confirmed, the shape there, and its wick fraction.

        Each candidate level is tried in turn, so a push that overshoots the
        break and comes back to it is the same rule as one that returns to the
        pivot it started from - a different level, not a different sequence.
        """
        want_up = self._side_watched > 0
        last = candles.last
        if last is None or last.range <= 0:
            return None
        reach = (last.lower if want_up else last.upper) / last.range
        touch_only = self.config.entry_on == "touch"
        if not touch_only and reach < self.config.wick:
            return None
        tolerance = float(self.config.tolerance_atr) * atr
        for which, level in self._candidates():
            if touch_only:
                # The sequence alone: arrival at the level, no shape asked for.
                if touched(last, level, tolerance):
                    return which, "touch", reach
                continue
            shape = confirms(candles.bars, level, want_up, tolerance=tolerance)
            if shape:
                return which, shape, reach
        return None

    def _slower_clocks(self) -> tuple:
        """The slower clocks, nearest first, as (indicator, bar_type) pairs."""
        return (
            (self.htf, self.config.htf_bar_type),
            (self.htf2, self.config.htf2_bar_type),
        )

    def _watch_slower(self, bar: Bar) -> None:
        """Record which way this clock's pivots point and which way it broke.

        The two are kept apart and aged in this clock's own bars, so a slower
        clock can vouch for a side by its ordering alone without having to
        reproduce the break, the retrace or the candle.
        """
        key = str(bar.bar_type)
        for slower, bars in self._slower_clocks():
            if slower is None or bars is None or str(bars) != key:
                continue
            for store in (self._htf_order, self._htf_break):
                was = store.get(key)
                if was is not None:
                    store[key] = (was[0], was[1] + 1)
            want = self.config.ordering
            for side in (1, -1):
                trending = slower.higher_low if side > 0 else slower.lower_high
                countering = slower.lower_low if side > 0 else slower.higher_high
                ok = (
                    trending
                    if want == "higher"
                    else countering
                    if want == "lower"
                    else (trending or countering)
                )
                if ok:
                    self._htf_order[key] = (side, 0)
            broke = slower.swings.break_side
            if broke != 0:
                self._htf_break[key] = (broke, 0)
            return

    def _htf_agrees(self, side: int) -> bool:
        """Does a slower clock point this way, by whichever test is asked?

        `htf_test` sets how much is wanted: the ordering alone, a break alone,
        or both. Freshness is counted in that clock's own bars, and a clock
        with nothing recorded cannot agree.
        """
        mode = self.config.htf_agree
        if mode == "off":
            return True
        votes = []
        for _slower, bars in self._slower_clocks():
            if bars is None:
                continue
            votes.append(self._clock_agrees(str(bars), side))
            if mode == "first":
                break
        if not votes:
            return False  # agreement was asked for and no clock could answer
        return all(votes) if mode in ("first", "all") else any(votes)

    def _clock_agrees(self, key: str, side: int) -> bool:
        """One clock's verdict under `htf_test`."""
        test = self.config.htf_test
        stores = []
        if test in ("ordering", "sequence"):
            stores.append(self._htf_order)
        if test in ("break", "sequence"):
            stores.append(self._htf_break)
        fresh = self.config.htf_patience
        return all(
            (got := store.get(key)) is not None and got[0] == side and got[1] <= fresh
            for store in stores
        )

    def _enter(
        self,
        bar: Bar,
        side: int,
        atr: float,
        shape: str,
        reach: float,
        candles: Candles,
        which: str = "launch",
    ) -> None:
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
        candle = candles.last
        buffer_ = float(self.config.stop_buffer_atr) * atr
        edge = None if candle is None else (candle.low if side > 0 else candle.high)
        if self.config.stop_from == "swing":
            swing = self._retest_low if side > 0 else self._retest_high
            if not math.isnan(swing):
                edge = min(edge, swing) if side > 0 else max(edge, swing)
        if edge is None:
            stop = close - distance if side > 0 else close + distance
        else:
            stop = edge - buffer_ if side > 0 else edge + buffer_
        least = float(self.config.least_stop_atr) * atr
        if least > 0.0 and abs(close - stop) < least:
            stop = close - least if side > 0 else close + least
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
        # **The bos leg has no price target.** Entering at the break, the next
        # break is the event worth leaving on, so it trails and exits there
        # instead of aiming at a level it is already standing on.
        self._exit_on_break = which == "bos"
        self._entered_on = self._broke
        if self._exit_on_break:
            self._tp1 = self._tp2 = math.nan
        else:
            beyond = self._beyond(self._broke, side)
            self._tp1 = self._broke
            # No level past the break on any slower clock: all of it at TP1.
            self._tp2 = self._tp1 if math.isnan(beyond) else beyond
        self._took_first = False
        self.log.info(
            f"retest {side:+d} at {close:.5f} on {shape}, level {self._level:.5f}, "
            f"stop {stop:.5f}, tp1 {self._tp1:.5f}, tp2 {self._tp2:.5f}"
        )
        self._stand_down()

    def _beyond(self, tp1: float, side: int) -> float:
        """The nearest confirmed pivot past TP1 on either slower clock.

        A fresh breakout high has nothing confirmed above it on its own clock,
        which is why this reads slower ones. `nan` when neither has a level
        past TP1, and the caller then takes everything at TP1.
        """
        if math.isnan(tp1):
            return math.nan
        past: list[float] = []
        for slower in (self.htf, self.htf2):
            if slower is None:
                continue
            sw = slower.swings
            pool = (sw.last_high, sw.prev_high) if side > 0 else (sw.last_low, sw.prev_low)
            past += [
                p for p in pool if not math.isnan(p) and ((p > tp1) if side > 0 else (p < tp1))
            ]
        if not past:
            return math.nan
        return min(past) if side > 0 else max(past)

    def _manage(self, bar: Bar) -> None:
        """Take TP1, trail to structure, take TP2 - or leave on a new break."""
        side = self._side
        high, low, close = float(bar.high), float(bar.low), float(bar.close)
        if self._exit_on_break:
            # The bos leg: no level to aim at, so the next break is the exit.
            if self._new_break():
                self._take(1.0, "new_bos")
                return
            self._trail(close)
            return
        reached = (high >= self._tp1) if side > 0 else (low <= self._tp1)
        if not self._took_first and not math.isnan(self._tp1) and reached:
            self._take(self.config.first_share, "tp1")
            self._took_first = True
        if self._took_first:
            self._trail(close)
            done = (high >= self._tp2) if side > 0 else (low <= self._tp2)
            if not math.isnan(self._tp2) and done:
                self._take(1.0, "tp2")

    def _new_break(self) -> bool:
        """Has a break fired since the one this trade was entered on?

        Either direction counts. A break the way we are pointing has run the
        move out; one against it has ended the reason for being here.
        """
        swings = self.turns.swings
        if swings.break_side == 0 or math.isnan(swings.break_level):
            return False
        return swings.break_level != self._entered_on

    def _trail(self, close: float | None = None) -> None:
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
        advance_to(self, self._trailing, want, close)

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
        # **`close_position` takes no quantity**, so a partial is a reduce-only
        # market order - and under HEDGING it must name the position it
        # reduces, or the venue refuses it for increasing one.
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.SELL if self._side > 0 else OrderSide.BUY,
                quantity=part,
                reduce_only=True,
                tags=["rule=retest", f"why={why}"],
            ),
            position_id=position.id,
        )
        self.log.info(f"retest {why}: took {part} of {position.quantity}")

    def _clear_trade(self) -> None:
        self._side = 0
        self._tp1 = math.nan
        self._tp2 = math.nan
        self._took_first = False
        self._exit_on_break = False
        self._entered_on = math.nan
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
        self._htf_order.clear()
        self._htf_break.clear()
        self._clear_trade()
        self._trailing.forget()
        self._stand_down()
        self._broke = math.nan
        self._side = 0
