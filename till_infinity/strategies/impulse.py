"""`VI_M15_imp_H4sq`: the rule whose exit is a clock.

Six steps, all of them here. A four-hour **squeeze** - the range of the last
24 finished bins over the four-hour ATR(14), in the bottom 20% of the last 750
bins. A 15-minute **impulse** of at least 3.0x a frozen HAR forecast. **Entry**
in the impulse's direction at market, outside the cut-off hours. **Exit on the
clock**, 16 M15 bars, no stop and no target. The five **markets** with a frozen
model. And **1R is the trigger distance**, which the size is risked against.

`DonchianChannel(24)` and `AverageTrueRange(14)` on the four-hour bar type
replace production's hand-rolled binner; both bar types arrive at one `on_bar`
and the bar says which it is. What stays this rule's own is the trailing rank,
the coefficients in `facts/har.py`, and one `in`.

**The squeeze is read strictly before the bar it admits.** The four-hour bar
and a signal bar ending at the same instant arrive in an order the engine
chooses, so the rank is stamped with its bin's close and used only on a bar
closing strictly after it. The guarantee is then independent of arrival order,
where an assumption about that order would not be.

**No stop and no target is the rule, not an omission.** Step 4 is a clock, so
`protective_stop` is False and the venue-held stop of ADR 0006 has nothing to
do here. A stop at 1R would be a different rule with a different hit rate.

**It cannot fire for 125 days from cold.** The rank needs 750 finished
four-hour bins and this subscribes rather than requesting history, so a
backtest over the 76-day catalogue produces zero signals by construction -
which is not a null. Also absent: the per-branch counters that tell a cold
window from a quiet market, and the `raw_range` arm of the ATR-denominator
ambiguity. `_clock` closes a position
once; production's `ManagedExit` follows one until it is flat.

**It claims nothing about the edge.** `research/docs/impulse-vol.md` found the
multi-timeframe version added nothing: `d_rv` +0.225 against +0.226
unconditional, USDCAD -0.228 over 12 bars.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange, DonchianChannel
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionOpened
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts import costs

# One table, read by this rule and the one it replaces.
from till_infinity.facts.har import HAR, Har
from till_infinity.facts.har import HAR_LAGS as LAGS
from till_infinity.facts.har import for_symbol as har_for

from ._booking import refused
from ._record import decision, guarded, refusal
from ._sizing import equity_of, quantity_for


class ImpulseConfig(StrategyConfig, frozen=True):
    """Production's `VolImpulseProfile` ClassVars, as typed fields."""

    instrument_id: InstrumentId
    #: The signal clock. Every lag and the hold are counted in bars of it, so a
    #: desk on another interval is a different rule wearing this name.
    bar_type: BarType
    #: The squeeze's clock. A second subscription rather than a composite bar
    #: type, so an engine aggregating internally and a venue that serves
    #: four-hour bars are the same rule here.
    slow_bar_type: BarType
    squeeze_bins: int = 24
    squeeze_window: int = 750
    squeeze_share: float = 0.20
    squeeze_atr: int = 14
    impulse_mult: float = 3.0
    #: Signal-clock bars a position is held. Four hours.
    hold_bars: int = 16
    #: UTC hours in which no fill is taken, read off the signal bar's close -
    #: the hour the fill lands in except in its last minute. The rule's "no
    #: entries 19:00-23:00 UTC" read as the half-open window `[19, 23)`: four
    #: hours, not five - one constant is the whole difference between the two
    #: readings of the same sentence.
    no_fill_hours: tuple[int, ...] = (19, 20, 21, 22)
    #: False drops the squeeze and leaves the impulse alone, which is the arm
    #: that decides the rule's central claim: if the impulse alone reads the
    #: same, the slow leg contributes nothing and this is the single-timeframe
    #: rule wearing a longer name. A field on the rule and not a copy in a
    #: harness, so the arm and the rule are one detector.
    require_squeeze: bool = True
    #: Share of equity risked against the trigger distance, this rule's 1R.
    #:
    #: **No notional cap, deliberately.** On this geometry one would bind on
    #: every trade - a 20-pip trigger at 0.5% of 10,000 asks for 25,000 units,
    #: 3x equity - so the cap would decide every size and the risk budget
    #: none, and the R reported would not be the R specified. Book-level
    #: limits belong in `risk/`, per ADR 0006.
    risk: float = 0.005
    #: The share of 1R a round trip may cost. `facts/costs.py` holds the desk's
    #: one measured cost limit and it is used unchanged; here the risk *is* the
    #: trigger, so the gate reads "a round trip may not exceed 16% of one
    #: impulse".
    cost_share: float = costs.MAX_SPREAD_RISK_FRACTION

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0


class Impulse(Strategy):
    """Trade a 15-minute impulse out of a four-hour squeeze, for four hours."""

    def __init__(self, config: ImpulseConfig) -> None:
        super().__init__(config)
        self.span = DonchianChannel(config.squeeze_bins)
        self.slow_atr = AverageTrueRange(config.squeeze_atr)
        self.har: Har | None = None
        self.instrument = None
        #: `|r|` for the last `max(LAGS)` signal bars, oldest first.
        self.moves: deque[float] = deque(maxlen=max(LAGS))
        #: The statistic each finished four-hour bin produced, for the rank.
        self.stats: deque[float] = deque(maxlen=config.squeeze_window)
        self.rank = 1.0
        #: The close of the bin `rank` belongs to. See `_slow_declines`.
        self.ranked_at = 0
        self.previous = 0.0
        #: Signal bars seen, which is the clock `_clock` holds a position on.
        self.bars = 0
        self.opened_on: dict[PositionId, int] = {}

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.har = har_for(self.config.instrument_id.symbol.value)
        if self.har is None:
            # Refused out loud rather than left to sit inert: a rule with no
            # model for its feed and a quiet market read identically in a log,
            # and on 2026-11-07 twenty-six of thirty-two desks could never fire
            # with nothing saying so.
            self.log.error(f"no frozen HAR for {self.config.instrument_id}; have {sorted(HAR)}")
            self.stop()
            return
        for indicator in (self.span, self.slow_atr):
            self.register_indicator_for_bars(self.config.slow_bar_type, indicator)
        self.subscribe_bars(self.config.slow_bar_type)
        self.subscribe_bars(self.config.bar_type)
        # Subscribed for the cache, not for a handler: the entry is at the ask
        # on a buy and the bid on a sell, and the cost gate divides the spread
        # by 1R. There is deliberately no `on_quote_tick` - an order moved off
        # a tick handler is what this migration exists to stop.
        self.subscribe_quote_ticks(self.config.instrument_id)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """One handler for both clocks; the bar type says which this is."""
        if bar.bar_type == self.config.slow_bar_type:
            self._rank_bin(bar)
            return
        self.bars += 1
        self._clock()
        move, sigma = self._fold(bar)
        side = self.side(move, sigma, self.config.impulse_mult)
        if side == 0:
            return
        if why := self._slow_declines(bar.ts_event):
            self.log.info(f"impulse {side:+d} declined: {why}")
            return
        hour = self.utc_hour(bar.ts_event)
        if hour in self.config.no_fill_hours:
            # Declined here and not inside `side`, so an impulse the clock cut
            # is still an impulse: a cut trade must not read as a quiet market.
            self.log.info(f"impulse {side:+d} declined: no fill at {hour:02d} UTC")
            return
        if self.cache.positions_open(instrument_id=self.config.instrument_id):
            return  # one position at a time; the cache is the state
        self._enter(side, sigma)

    # ------------------------------------------------------------- the slow leg

    def _rank_bin(self, bar: Bar) -> None:
        """Score the four-hour bin that just closed and rank it in the window.

        `AverageTrueRange` defaults to a simple mean rather than Wilder's,
        which is what the rule names: a smoothed average is a different
        lookback wearing the same number. One difference from production, at
        the start of history only - Nautilus has no previous close for its
        first bar and uses that bar's own range, where `Fold._atr` needs
        `atr_bins + 1` rows and discards the first. It moves 14 of the window's
        750 statistics and nothing after.
        """
        if not (self.span.initialized and self.slow_atr.initialized):
            return
        atr = float(self.slow_atr.value)
        if atr <= 0.0:
            return  # a dead bin is not a squeeze
        self.stats.append((float(self.span.upper) - float(self.span.lower)) / atr)
        self.rank = self.share_at_or_below(self.stats[-1], self.stats)
        self.ranked_at = bar.ts_event

    @staticmethod
    def share_at_or_below(stat: float, window: Sequence[float]) -> float:
        """The share of `window` at or below `stat`: a **trailing** rank.

        Trailing, not a global quantile, which would label the past with the
        future. The statistic is inside its own window, so the smallest rank a
        full window can produce is `1 / len(window)`.
        """
        if not window:
            return 1.0
        return sum(1 for value in window if value <= stat) / len(window)

    def _slow_declines(self, ts_event: int) -> str:
        """Why the slow leg refuses this bar, or empty where it does not.

        A cold window refuses in the `require_squeeze=False` arm too, so both
        arms judge the same bars: an arm that traded 750 bins earlier than the
        rule would not be the same detector.
        """
        if len(self.stats) < self.config.squeeze_window:
            return f"cold window, {len(self.stats)}/{self.config.squeeze_window} bins"
        if self.ranked_at >= ts_event:
            return "the newest bin closed with this bar, so it cannot rank it"
        if self.config.require_squeeze and self.rank > self.config.squeeze_share:
            return f"rank {self.rank:.3f} is not the bottom {self.config.squeeze_share:.0%}"
        return ""

    # -------------------------------------------------------------- the impulse

    def _fold(self, bar: Bar) -> tuple[float, float]:
        """This bar's log return, and the frozen HAR's forecast for it.

        The components are the bars **before** this one - the deque is read
        before the append - so a forecast never sees its own bar.
        """
        close = float(bar.close)
        previous, self.previous = self.previous, close
        if previous <= 0.0 or close <= 0.0:
            return 0.0, 0.0
        move = math.log(close) - math.log(previous)
        rows = list(self.moves)
        self.moves.append(abs(move))
        if self.har is None or len(rows) < max(LAGS):
            return move, 0.0
        return move, self.har.forecast([sum(rows[-lag:]) / lag for lag in LAGS])

    @staticmethod
    def side(move: float, sigma: float, mult: float) -> int:
        """Which way the bar reads: +1, -1, or 0 for neither.

        Pure, with its inputs explicit, because both ways it can be wrong are
        silent: a trigger compared against the *signed* move takes only the up
        side and reads as a market that stopped selling, and a missing forecast
        treated as a small one fires on every bar. `Actor.config` is not
        writable from Python either, so a version reading `self.config` could
        not be tested at all.
        """
        if sigma <= 0.0 or mult <= 0.0 or abs(move) / sigma < mult:
            return 0
        return 1 if move > 0.0 else (-1 if move < 0.0 else 0)

    @staticmethod
    def utc_hour(ts_event: int) -> int:
        """The UTC hour a bar closed in, from its **nanosecond** stamp.

        Its own function because the unit is the mistake: a seconds reading of
        a nanosecond stamp is hour 0 for the next three centuries, which is a
        cut that silently never cuts.
        """
        return int(ts_event // 1_000_000_000 // 3_600) % 24

    # ------------------------------------------------------- the order and size

    def _enter(self, side: int, sigma: float) -> None:
        """A market order at the quote, sized against the trigger distance.

        No protective order and no target, which is step 4: this rule exits on
        a clock, and `risk` below is a sizing distance with nothing sent to the
        venue to defend it.
        """
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None:
            self.log.info(f"impulse {side:+d} declined: no quote to fill against")
            return
        entry = float(quote.ask_price if side > 0 else quote.bid_price)
        risk = self.config.impulse_mult * sigma * entry
        if risk <= 0.0:
            self.log.info(f"impulse {side:+d} declined: entry {entry}, sigma {sigma:.3g}")
            return
        spread = float(quote.ask_price) - float(quote.bid_price)
        if dear := costs.too_expensive(spread, risk, self.config.cost_share):
            self.log.info(f"impulse {side:+d} declined: {dear}")
            return
        qty = quantity_for(self, risk)
        if qty is None:
            self.log.info(f"impulse {side:+d} declined: no size against a {risk:.5f} trigger")
            refusal(self, rule="impulse", why="unsized", side=side, stop=risk)
            return
        if refused(self, self.config.instrument_id, side):
            return
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                tags=decision(
                    self,
                    rule="vol-impulse",
                    side=side,
                    stop_distance=0.0,
                    why="impulse",
                ),
            )
        )
        self.log.info(
            f"impulse {side:+d} out of a squeeze at rank {self.rank:.3f}, 1R {risk:.5f}, "
            f"qty {qty}, holding {self.config.hold_bars} bars"
        )

    def _equity(self) -> float:
        """The account equity at this instrument's venue, or zero."""
        return equity_of(self, self.config.instrument_id.venue)

    @staticmethod
    def size_for(equity: float, risk_share: float, risk_px: float) -> float:
        """Units to buy, or 0.0 where the inputs permit no size.

        **The distance is the trigger and not a stop**, which is what makes
        `realised / risk_money` R in the unit the rule is written in: the
        budget is one further impulse-sized step, and no order defends it.

        **Kept static, and no longer what the rule calls.** This answers what a
        risk fraction buys against a distance for a hypothetical account, and
        its tests ask it on the class. The rule's entry path goes through
        `sizing.quantity_for`, which adds what this cannot see: the venue's
        tick value and volume grid, the minimum-size refusal, and the
        allocation - so the rule no longer sizes against the whole balance.
        The two agree to within one volume step on every case measured.
        """
        if min(equity, risk_share, risk_px) <= 0.0:
            return 0.0
        return risk_share * equity / risk_px

    # ----------------------------------------------------------------- the exit

    def _clock(self) -> None:
        """Close anything that has run out of bars. **Step 4, as a bar count.**

        A bar count and not a deadline in seconds: the two differ by whatever
        the feed's gaps are worth. A seconds deadline falling inside a weekend
        put three FX exits on the Sunday reopen quote.

        Run before this bar's own signal, so the slot a closing trade holds is
        free for an impulse on this bar - which is what a greedy one-position
        rule does, and the only way a measurement's non-overlap and the desk's
        agree.
        """
        for position_id, opened in list(self.opened_on.items()):
            held = self.bars - opened
            if held < self.config.hold_bars:
                continue
            self.opened_on.pop(position_id, None)
            position = self.cache.position(position_id)
            if position is None or position.is_closed:
                continue
            self.close_position(position)
            self.log.info(f"closed {position_id} after {held} bars, which is its whole rule")

    def on_position_opened(self, event: PositionOpened) -> None:
        """Stamp the signal bar the position opened on, for `_clock`."""
        self.opened_on[event.position_id] = self.bars

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
