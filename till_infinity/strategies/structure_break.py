"""`smc_bos_c_L50|M15|N20|time` as one Nautilus strategy: a causal break of structure.

The rule as specified, and nothing else:

1. **Swings.** On M15 bars, a swing high is a bar whose high is the highest of
   the 50 bars on each side; a swing low is the mirror, so a swing is only
   *known* once the fiftieth bar after it has closed.
2. **Trend.** A higher high **and** a higher low is an uptrend; a lower high
   **and** a lower low a downtrend; anything else keeps the previous label.
3. **The break.** A bar must *close* beyond the latest unbroken swing - a wick
   is not enough - and each swing may trigger once.
4. **Direction.** With the trend a break is a BOS and is traded; against it it
   is a CHoCH, which is **not traded** but flips the label.
5. **Entry.** At market, so the fill lands on the first minute after the close,
   at the ask on a buy and the bid on a sell.
6. **Stop.** The wider of one M15 ATR and 20 spreads - the `N20`.
7. **Exit.** No target. Out after 1,440 one-minute bars unless the stop is hit
   first - the `time`.

Production is `class StructureEdge(Structure, ManagedExit, EdgeEntry)` over
`WarmFromHistory` and the 1,557-line `Desk`, reaching a decision through a
payload dict, a `wants()` and a `decide()` that parses the dict back out - and
holding the stop with `exits.py`'s own quote-tick handler, 1,533 lines whose
gap is where `statespace-surprise` lost $2,552.

**The detector is imported, not retyped.** `facts/structure.Fold` is the same
object the production rule folds and `smc-zones` gates on, because the
causality claim *is* the rule: a fold that reads a bar which has not closed
does not raise, it reports a better number. See that module for the two
variants this one exists to be distinguishable from.

**Entry is a transition, and the fold is where the transition lives.** The
trend label is a *state* - it holds `+1` for days - so entering on it would be
fifty entries for one setup. What fires once is the break: `Fold` marks a
confirmed swing live and the close beyond it spends the swing, so `signal()`
reads an event that cannot repeat. The ADR's rule is met by the detector rather
than by a remembered side.

**No target, because the rule has none**, so this cannot use
`order_factory.bracket()`, which requires a `tp_price`. The entry and a
reduce-only `STOP_MARKET` go in as one order list, which the adapter turns
into a single MT5 request with `sl` on the entry, and this process tightens
that stop from `on_bar` - see `_exit.py`. The trail is production's shape
rather than a new behaviour: it runs this rule through `TRADING_TRAIL_SIGMAS`
and the measured movement at 0.5 and 0.0 was **0.00 on `smc-bos-causal`**, so
the trail is not what this rule's edge rests on.

**What this port does not do, and production does.** Position sizing, which
`Desk.consider` spends 62 lines on - so `trade_size` is fixed here and the
stop distance decides no size, as in `zones` and `identity`. Journalling and
refusal accounting: the reasons below are log lines, not `Refusal` rows. It
takes no break off the final warm bar, where production's `warm_fresh_bars = 1`
takes one, so the blind spot after a deploy is one bar wide rather than closed.
And it keeps no `Closed` record of its own: the position carries the money, and
without sizing there is no risk budget to divide it by.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.structure import HOLD_MINUTES, REACH, SPREADS, Event, Fold
from till_infinity.facts.timeframes import seconds_of

from ._exit import Trailing, advance, submit_protected
from ._record import decision, refusal
from ._sizing import quantity_for


class StructureBreakConfig(StrategyConfig, frozen=True):
    """The numbers the rule's name states, as typed fields. Production's
    equivalent is a `StructureProfile` of ClassVars over a 1,814-line
    `config.py` and a `Tuning` class that reads the environment."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    #: Bars each side of a swing - the `L50`.
    reach: int = REACH
    #: Spreads the stop clears where one ATR is tighter - the `N20`.
    spreads: float = SPREADS
    #: Multiples of one ATR the stop clears. The rule says one.
    atr_mult: float = 1.0
    #: **Not in the specification.** "One M15 ATR" names neither a period nor a
    #: smoothing, so 14 and the framework's `AverageTrueRange` are this port's
    #: two choices, named here rather than inlined.
    atr_period: int = 14
    #: True admits a swing on a tie, which is how the rule's reference
    #: statement reads (`high[j] == max(...)`). False is the default because a
    #: tie lets a flat run nominate every bar in it; measured on this
    #: catalogue, 0 breaks of 94 moved.
    tie_is_a_swing: bool = False
    #: UTC hours in which no fill is taken, read off the signal bar's close
    #: stamp. The rule's later variants cut 19:00-23:59, judged on the fill,
    #: which is the same hour except in its last minute.
    no_fill_hours: tuple[int, ...] = (19, 20, 21, 22, 23)
    #: Minutes a trade is held before the clock closes it - the `time`. Kept
    #: in minutes rather than in bars because that is what the rule states and
    #: the bars it converts to depend on the clock this desk runs; see
    #: `Structure.hold_bars`.
    hold_minutes: int = HOLD_MINUTES
    #: Bars of history to fold before trading, and **not a tuning knob.** A
    #: swing needs `2 * reach + 1` bars and a *break* needs a trend label,
    #: which needs two swings a side: replayed cold on production M15 bars the
    #: first swing landed at bar 102-147, the first label at 375-548 and the
    #: **first BOS at 508-939** - five to ten days after every deploy.
    warm_bars: int = 1_000

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of this rule's allocation to risk per trade. **0 means use the
    #: flat `trade_size`**, which is what every port shipped with, so this
    #: changes nothing until a number is set.
    risk: float = 0.0


class StructureBreak(Strategy):
    """Trade a causal break of structure in the direction of the trend."""

    def __init__(self, config: StructureBreakConfig) -> None:
        super().__init__(config)
        self.fold = Fold(reach=config.reach, strict=not config.tie_is_a_swing)
        self.atr = AverageTrueRange(config.atr_period)
        self.instrument = None
        self.bars = 0
        self.due = 0
        #: The close stamp of the newest bar folded, so a bar delivered as
        #: history **and** then live is folded once; see `_fold`.
        self.newest = 0
        #: The bar this rule had folded when its position opened, for step 7.
        self.opened_on: int | None = None
        #: What the fold has produced, by kind. **A trade count of zero cannot
        #: tell "no setups" from "no swings yet"**: on 2026-11-07 all 32
        #: production feeds had zero confirmed swings after 7.8 hours and
        #: nothing said so.
        self.seen: dict[str, int] = {}
        #: Bars refused by `_fold`, by reason. Both reasons are measured
        #: delivery shapes rather than hypotheses - see `_fold`.
        self.skipped: dict[str, int] = {"foreign": 0, "repeat": 0}
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        span = seconds_of(self.config.bar_type)
        self.due = self.hold_bars(span, self.config.hold_minutes)
        if not str(self.config.bar_type.spec).startswith("15-MINUTE"):
            # Said out loud rather than refused: a sweep may deliberately run
            # the rule on another clock, and a deploy that did so by accident
            # is the failure this names. `L50` is 12.5 hours a side on M15 and
            # four days a side at 4h.
            self.log.error(
                f"smc_bos_c_L50|M15|N20|time is an M15 rule and this desk is on "
                f"{self.config.bar_type}: the reach is {self.config.reach} bars of "
                f"whatever this clock is, and the hold is {self.due} of them"
            )
        # Nautilus feeds the ATR; nothing here calls `update` by hand.
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        # For the spread the stop floor is measured in, and for nothing else:
        # this rule has no quote handler, because a stop moved from one is the
        # 1,533 lines the port exists to delete.
        self.subscribe_quote_ticks(self.config.instrument_id)
        self._warm(span)

    def _warm(self, span: float) -> None:
        """Ask for history, so the first break does not wait a week.

        A composite bar type cannot be requested - Nautilus refuses
        `request_bars` for one outright and says to use `request_aggregated_bars`
        - and these rules are configured both ways: a live desk runs a standard
        M15 bar type while a backtest may aggregate M15 from an M1 feed.
        """
        if self.config.warm_bars <= 0 or span <= 0.0:
            return
        start = self.clock.utc_now() - timedelta(seconds=span * self.config.warm_bars)

        def done(request: Any) -> None:
            """What the fold holds once the response is in. A desk that reports
            healthy and cannot produce a signal for a week is what a cold fold
            looks like, and `swings 0/0` is how it says so."""
            self.log.info(
                f"{request} warmed {self.bars} bars, swings "
                f"{self.fold.highs}/{self.fold.lows}, trend {self.fold.trend:+d}, "
                f"breaks {self.seen}, skipped {self.skipped}"
            )

        if self.config.bar_type.is_composite():
            self.request_aggregated_bars(
                [self.config.bar_type],
                start,
                limit=self.config.warm_bars,
                callback=done,
                include_external_data=False,
            )
            return
        self.request_bars(self.config.bar_type, start, limit=self.config.warm_bars, callback=done)

    def on_historical_data(self, data: Any) -> None:
        """Fold the warm request and trade none of it.

        No log line per bar: Nautilus delivers a `request_bars` response one
        bar per call rather than as a batch, and a running total here measured
        **38,748 lines** on a 32-feed production start.
        """
        rows = data if isinstance(data, (list, tuple)) else [data]
        for row in rows:
            if isinstance(row, Bar):
                self._fold(row, live=False)

    def on_bar(self, bar: Bar) -> None:
        """One closed bar through the fold, and any BOS it produced.

        **Called with closed bars only.** Nautilus delivers an aggregated bar
        when the interval ends, so the close this reads is final; a partial bar
        would be variant `a` by accident.
        """
        # The stop is tightened before the bar is used for anything else, so a
        # signal that closes the position cannot cancel the stop this bar had
        # already earned.
        advance(self, self._trailing, float(bar.close))
        self._fold(bar, live=True)

    def _fold(self, bar: Bar, *, live: bool) -> None:
        """One bar into the detector, from either delivery path."""
        if bar.bar_type != self.config.bar_type:
            # **A desk is delivered history it never asked for.** Measured on
            # the live instance on 2026-11-10: responses arrive per bar type
            # rather than per requester, and interleaving the three legs of one
            # triangle took an ATR from 0.00132 to 0.62083, a factor of 470.
            self.skipped["foreign"] += 1
            return
        if bar.ts_event <= self.newest:
            # The same bar arrives as history and then live - the request
            # window ends at `utc_now()` - and folding it twice shifts every
            # swing window by one bar, which is a changed detector rather than
            # a duplicate trade. Production dedupes the *proposal* instead.
            self.skipped["repeat"] += 1
            return
        self.newest = bar.ts_event
        self.bars += 1
        if live:
            # Before the fold's own events, so the slot a closing trade holds
            # is free for a break on this bar - what a greedy one-position rule
            # does, and what production's `_clock` does in the same place.
            self._clock()
        for event in self.fold.update(float(bar.high), float(bar.low), float(bar.close)):
            self.seen[event.kind] = self.seen.get(event.kind, 0) + 1
            side = self.signal(event.kind, event.side.sign)
            if side != 0 and live:
                self._consider(side, event, bar)

    @staticmethod
    def signal(kind: str, sign: int) -> int:
        """Which way a break reads: `+1`, `-1`, or `0` for one not traded.

        Pure, and it takes the event's two fields rather than reading
        `self.config`, because `Actor.config` is not writable from Python and a
        method that reads it cannot be unit-tested at all.

        **A `bos` only.** A `choch` has a side and is not traded - it is the
        break *against* the trend, and its job is to flip the label - while an
        `unlabelled` break is one that arrived before any trend was named.
        Taking either would trade the fold's own bookkeeping.
        """
        if kind != "bos":
            return 0
        return 1 if sign > 0 else (-1 if sign < 0 else 0)

    @staticmethod
    def hold_bars(span: float, hold_minutes: int = HOLD_MINUTES) -> int:
        """Step 7 in bars of **this** clock, from the bar span in seconds.

        Production's profile divides 1,440 minutes by 15 because the rule was
        specified and measured on M15. That division is a property of the clock
        and not of the rule, so a desk on another clock has to redo it: at 5m
        those 96 bars are **eight hours against the twenty-four the rule
        specifies**, and it was live on eight symbols before anyone converted
        it. Identical at 15m, so no existing deploy changes.

        A span of zero is an activity clock - a tick bar has no minutes - where
        converting a hold expressed in minutes is not meaningful, so the
        measured M15 count is the better of two imperfect answers.
        """
        if span <= 0.0:
            return hold_minutes * 60 // 900
        return max(1, round(hold_minutes * 60.0 / span))

    @staticmethod
    def stop_for(
        side: int,
        close: float,
        entry: float,
        atr: float,
        spread: float,
        atr_mult: float,
        spreads: float,
    ) -> float:
        """Step 6: the wider of one ATR and 20 spreads, each from its own anchor.

        The ATR leg is measured from the **signal bar's close** and the spread
        floor from the **fill**, which is how the rule states it and what
        production's `stop_from_close` names. On this catalogue the two anchors
        differ by half a spread, because the modelled quote *is* the bar's
        close, so nothing here can measure the real gap.

        The wider of the two is a `min` on a buy - a stop further below is a
        wider one - and that inversion is what this is pinned against: a `max`
        here would trade a stop tighter than either leg on every buy, which
        reads as a rule with an unusually good hit rate.
        """
        reach, floor = atr_mult * atr, spreads * spread
        if side > 0:
            return min(close - reach, entry - floor)
        return max(close + reach, entry + floor)

    def _consider(self, side: int, event: Event, bar: Bar) -> None:
        """Place the break, or log the reason there is no trade.

        **The reason is this rule's own.** Every line here was a `Refusal`
        returned to `Desk.consider` for a base class to journal, and the gate
        it named was counted centrally; what is lost in the move is the count,
        which is on the port's own list of what it does not do.
        """
        swing = f"{event.swing:.5g}"
        hour = (bar.ts_event // 3_600_000_000_000) % 24
        if hour in self.config.no_fill_hours:
            # Refused here and not in the fold, so the break is still counted
            # and still spends its swing: a cut trade must not free the
            # one-position slot for a different one, and must not leave the
            # swing live to break again.
            self.log.info(f"BOS {side:+d} through {swing} declined: no fill at {hour:02d} UTC")
            return
        if self.cache.positions_open(instrument_id=self.config.instrument_id):
            self.log.info(f"BOS {side:+d} through {swing} declined: already holding")
            return
        if not self.atr.initialized:
            # The ATR is warm long before the first swing can be confirmed - 14
            # bars against 101 - so this is a guard and not a path the rule
            # trades through.
            self.log.info(f"BOS {side:+d} through {swing} declined: the ATR is cold")
            return
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None:
            self.log.info(f"BOS {side:+d} through {swing} declined: no quote")
            return
        entry = float(quote.ask_price if side > 0 else quote.bid_price)
        stop = self.stop_for(
            side,
            float(bar.close),
            entry,
            float(self.atr.value),
            # The quote's own spread, never the spread *column*, whose
            # conversion is a measured 476% error on this desk.
            float(quote.ask_price) - float(quote.bid_price),
            self.config.atr_mult,
            self.config.spreads,
        )
        risk = abs(entry - stop)
        if risk <= 0.0:
            self.log.info(f"BOS {side:+d} through {swing} declined: a zero stop distance")
            return
        self._enter(side, stop, risk, swing)

    def _enter(self, side: int, stop: float, risk: float, swing: str) -> None:
        """A market entry and a trailing stop the venue holds. No target."""
        quantity = quantity_for(self, risk)
        if quantity is None:
            refusal(self, rule="structure_break", why="unsized", side=side, swing=swing)
            return
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=quantity,
            tags=decision(
                self,
                rule="smc-bos-causal",
                side=side,
                stop_distance=risk,
                why=f"bos-{swing}",
            ),
        )
        # **One submission.** The adapter sets `sl` on the entry request, so
        # the broker holds the stop from the moment it holds the order.
        protect = submit_protected(self, entry=entry, side=side, qty=quantity, stop=stop)
        self._trailing.hold(order_id=protect.client_order_id, at=stop, offset=risk, side=side)
        self.log.info(f"BOS {side:+d} through {swing}, stop {stop:.5f} trailing {risk:.5f}")

    def _clock(self) -> None:
        """Step 7, the `time` in the rule's name, as a bar count.

        **A bar count and not a deadline in seconds.** The two differ by
        whatever the feed's gaps are worth: three of the 31 FX trades measured
        on this catalogue exited at 49.0h and 56.8h because an 86,400-second
        deadline fell inside a weekend and the exit landed on the first quote
        at the Sunday reopen, which is the one place a survivorship confound
        lives in this rule's numbers.

        The stop is cancelled before the position is closed, because a
        `reduce_only` order outliving the position it reduces is an order
        waiting to open the next one.
        """
        if self.opened_on is None or self.due <= 0:
            return
        held = self.bars - self.opened_on
        if held < self.due:
            return
        self.log.info(f"out on the clock: held {held} bars and the rule allows {self.due}")
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_position_opened(self, event: Any) -> None:
        self.opened_on = self.bars
        self.log.info(f"{event.position_id} opened on bar {self.bars} of the fold")

    def on_position_closed(self, event: Any) -> None:
        self.opened_on = None
        self.log.info(f"{event.position_id} closed, {self.skipped} bars skipped so far")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
