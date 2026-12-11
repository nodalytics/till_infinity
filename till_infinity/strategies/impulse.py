"""`VI_M15_imp_H4sq` as one Nautilus strategy: the rule whose gate is a clock.

Production is `class VolImpulseEdge(VolImpulse, ManagedExit, EdgeEntry)` over
`WarmFromHistory` and the 1,557-line `Desk`, reaching a decision through a
hand-rolled four-hour binner, a payload dict and a `decide()` that parses the
dict back out. `strategies_old/volimpulse.py` is 894 lines of that.

The rule is six steps and all six are here: a four-hour **squeeze** - the range
of the last 24 finished bins over the four-hour ATR(14), in the bottom 20% of
the last 750 bins of the same statistic; a 15-minute **impulse** of at least
3.0 times what a **frozen** HAR forecast; **entry** in the impulse's own
direction at market, outside the cut-off hours; **exit on the clock alone**, 16
M15 bars, no stop and no target; the five **markets** with a frozen model; and
**1R is the trigger distance**, which is what the size is risked against.

## Two of the four moving parts are the framework's

`Fold._finish`, `_fill`, `_span` and `_atr` are 60 lines that aggregate M15
bars into four-hour calendar bins, take the 24-bin range and average the true
range over 14. Nautilus delivers a four-hour bar when it closes, and
`DonchianChannel(24)` and `AverageTrueRange(14)` registered on *that* bar type
are the range and the denominator - registered, never driven. Both bar types
arrive at one `on_bar` and the bar says which it is, as `identity.py`'s three
instruments do. What stays this rule's own is six lines of trailing rank, five
rows of frozen coefficients and one `in`.

**The squeeze is read strictly before the bar it admits.** Production's causal
guarantee is that the bin an impulse sits inside never contributes to the rank
that admitted it, earned by closing a bin on the first bar of the next one.
Here the four-hour bar and the signal bar that end at the same instant both
arrive at this `on_bar` and the order between them is the engine's, so the rank
is stamped with its bin's close and used only on a bar closing strictly after
it. That makes the property independent of arrival order, which an assumption
about arrival order would not.

## No stop and no target, which is the rule and not an omission

`VolImpulseProfile.protective_stop` is `False` because step 4 is a clock. So
the facility ADR 0006 is mostly about - a venue-held trailing stop - has
nothing to do here, and that is a reading about this rule rather than about the
shape: of the 1,533 lines of `exits.py` it reached, it wanted a position book
and a bar count. A stop at 1R would be a different rule with a different hit
rate, and it would be the better-looking one. The trigger distance is still
here because step 6 is denominated in it: it sizes the trade, and nothing is
sent to the venue to defend it.

## What this does not do that production does

**The warm-up, which is an operational fact rather than a detail.** The rank
needs 750 finished four-hour bins, so a cold desk cannot fire for 125 calendar
days. Production requests 12,100 bars through `strategies_old/warming.py` and
folds them without acting; this subscribes and waits, so a backtest over the
76-day catalogue produces zero signals by construction - which is not a null.
Also absent: journalling, refusal accounting, the per-branch counters that tell
a cold window from a quiet market, and the `raw_range` arm of the
specification's ambiguity about the ATR denominator. And `_clock` closes a
position **once** - production's `ManagedExit` follows one until it is flat, so
a close the venue rejects here leaves a position that only `on_stop` closes.

**It claims nothing about the edge.** `research/docs/impulse-vol.md` measured
this conditioning over 8 markets and reported the multi-timeframe version
adding nothing - `d_rv` +0.225 against +0.226 for no condition at all - with
USDCAD at -0.228 of a forecast unit over 12 bars, a *reversion* against the
continuation this rule takes.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.volatility import AverageTrueRange, DonchianChannel
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionOpened
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts import costs

#: The HAR components as signal-bar counts: one hour, one day and one week at
#: 15 minutes. From the fit rather than chosen here - the coefficients below
#: mean nothing against another three windows.
LAGS = (4, 96, 480)


@dataclass(frozen=True, slots=True)
class Har:
    """A frozen HAR forecast of the next bar's **mean absolute** return.

    Mean absolute and not a standard deviation: the two differ by 1.25 for a
    normal, and this desk has made that substitution once already.
    """

    const: float
    weights: tuple[float, ...]
    #: `mean(|r|) / mean(exp(fit))` over the fitting sample, frozen with the
    #: coefficients. The regression is on `log|r|`, so its exponential
    #: forecasts the *geometric* mean - 1.59 to 1.69 times too small on these
    #: feeds, which would make a trigger of 3.0 an effective 1.9.
    scale: float
    #: The last timestamp in the fitting sample, so a reader can see the model
    #: was frozen before the period it is scored on.
    until: str

    def forecast(self, parts: Sequence[float]) -> float:
        """The forecast from the lagged mean absolute returns, or 0.0 for none.

        Zero rather than a raise on a zero component - a run of identical
        closes, which this venue produces on a quiet synthetic - because
        `log(0)` is not a number a threshold can use.
        """
        if len(parts) != len(self.weights) or any(part <= 0.0 for part in parts):
            return 0.0
        fit = self.const + sum(w * math.log(p) for w, p in zip(self.weights, parts, strict=True))
        return self.scale * math.exp(fit)


#: The frozen HAR per feed, fitted on 15-minute bars **before 2026-02**.
#:
#: Written down rather than fitted at start-up for the reason the date is in
#: the rule at all: a model refitted on the period it trades is look-ahead, and
#: one refitted at every deploy is a different rule on every deploy.
#:
#: **Copied from `strategies_old/volimpulse.HAR`, which this layer may not
#: import**: `tests/test_service_boundaries.py` allows `strategies` only
#: `indicators` and the infrastructure packages, and a dependency on the
#: package this migration exists to delete is the wrong direction to write. So
#: the copy is pinned instead - `tests/test_rules_impulse.py` compares it
#: against production's table row by row, which is what an edited coefficient
#: has to fail, because the only other symptom is a changed firing rate on a
#: feed nobody was watching.
HAR: dict[str, Har] = {
    "eurusd": Har(-0.993985, (0.480183, 0.164227, 0.281414), 1.591974, "2026-02-01"),
    "usdjpy": Har(-1.051027, (0.387861, 0.365304, 0.165887), 1.594576, "2026-02-01"),
    "gbpusd": Har(-1.055897, (0.502547, 0.143602, 0.272333), 1.692497, "2026-02-01"),
    "usdcad": Har(-1.099654, (0.445277, 0.168905, 0.300033), 1.619267, "2026-02-01"),
    "xauusd": Har(-0.908968, (0.400155, 0.322289, 0.214609), 1.640173, "2026-02-01"),
}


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
    #: hours, not five. `strategies_old/structure.py` cuts five, and that one
    #: constant is the whole difference between the two cuts.
    no_fill_hours: tuple[int, ...] = (19, 20, 21, 22)
    #: False drops the squeeze and leaves the impulse alone, which is the arm
    #: that decides the rule's central claim: if the impulse alone reads the
    #: same, the slow leg contributes nothing and this is the single-timeframe
    #: rule wearing a longer name. A field on the rule and not a copy in a
    #: harness, so the arm and the rule are one detector.
    require_squeeze: bool = True
    #: Share of equity risked against the trigger distance, this rule's 1R.
    #:
    #: **No notional or leverage cap here, deliberately.** `bands.py` carries
    #: one at 0.25 of equity, and on this rule's geometry that cap binds on
    #: every trade - a 20-pip trigger on 10,000 of equity at 0.5% risk asks for
    #: 25,000 units of EURUSD, which is 3x equity - so a quarter-of-equity
    #: notional would decide every size and the risk budget would decide none,
    #: making the R this rule reports a different unit from the R it is
    #: specified in. A leverage bound is book-level and ADR 0006 puts
    #: book-level concerns in `risk/` as an `ExecAlgorithm`.
    risk: float = 0.005
    #: The share of 1R a round trip may cost. `facts/costs.py` holds the desk's
    #: one measured cost limit and it is used unchanged; here the risk *is* the
    #: trigger, so the gate reads "a round trip may not exceed 16% of one
    #: impulse".
    cost_share: float = costs.MAX_SPREAD_RISK_FRACTION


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
        self.har = HAR.get(self.config.instrument_id.symbol.value.lower()[:6])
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
        size = self.size_for(self._equity(), self.config.risk, risk)
        qty = self.instrument.make_qty(size) if size > 0.0 else None
        if qty is None or qty.as_double() <= 0.0:
            self.log.info(f"impulse {side:+d} declined: no size against a {risk:.5f} trigger")
            return
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
            )
        )
        self.log.info(
            f"impulse {side:+d} out of a squeeze at rank {self.rank:.3f}, 1R {risk:.5f}, "
            f"qty {qty}, holding {self.config.hold_bars} bars"
        )

    def _equity(self) -> float:
        """The account equity at this instrument's venue, or zero."""
        equity = self.portfolio.equity(self.config.instrument_id.venue)
        if isinstance(equity, dict):
            equity = equity.get(USD)
        return float(equity.as_double()) if equity is not None else 0.0

    @staticmethod
    def size_for(equity: float, risk_share: float, risk_px: float) -> float:
        """Units to buy, or 0.0 where the inputs permit no size.

        **The distance is the trigger and not a stop**, which is what makes
        `realised / risk_money` R in the unit the rule is written in: the
        budget is one further impulse-sized step, and no order defends it.
        """
        if min(equity, risk_share, risk_px) <= 0.0:
            return 0.0
        return risk_share * equity / risk_px

    # ----------------------------------------------------------------- the exit

    def _clock(self) -> None:
        """Close anything that has run out of bars. **Step 4, as a bar count.**

        A bar count and not a deadline in seconds: the two differ by whatever
        the feed's gaps are worth, and `strategies_old/structure.py` records
        three FX exits that landed on the Sunday reopen quote because a seconds
        deadline fell inside a weekend.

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
