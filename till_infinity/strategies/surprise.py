"""The statespace-surprise decision, and the strategies it composes into.

**A mixin and not a base class, so a decision and an entry stay independent.**
The old shape was a `Strategy` ABC that a runner consulted: one hierarchy
carrying the decision, the parameters and the helpers together, with the
mechanism chosen elsewhere. That made the pair fixed in the wrong direction -
the decision knew nothing about how it would be placed, and the thing that
placed it knew nothing about what it was.

Here the decision is a mixin with no base of its own, the entry mechanisms are
in `entries.py`, the exit mechanisms are in `exits.py`, and a concrete strategy
is the composition of all three:

    class SurpriseEdge(Surprise, ManagedExit, EdgeEntry): ...
    class SurpriseResting(Surprise, ManagedExit, RestingEntry): ...

Each leaf **is** a `nautilus_trader` `Strategy`, so the framework assigns it a
`strategy_id` and carries it on every order, fill and position. One decision
across three mechanisms is three classes and no flags, and *which* mechanism
took a trade is a fact the engine records rather than something we remember.

**The exit was the half that was only claimed.** This docstring said a free
pairing is "what entries and exits are asymmetric means in code" while the
exit was whatever bracket the entry happened to submit inside `place` -
identical for every decision, with no way for a decision to state one.
`exits.ExitMechanism` is the missing third piece and composes the same way;
`leaves.py` is where every triple this node builds is written out.

## What this decides, and what it does not

It answers one question - *is this proposal worth trading, and where do the
stop and target go* - and nothing else. `Profile` holds the numbers and the
helpers measured on them, `plans` bounds the loss, `risk` decides whether this
account may take another, and Nautilus sends it and reconciles. The last of
those used to be `service.py`, which is the whole reason for the move.

**It claims no edge of its own.** It reads the surprise `statespace` publishes;
what it adds is a threshold on it and the geometry around the entry. A rule
invented here would be an unmeasured one riding on a measured one's reputation.
"""

from __future__ import annotations

from typing import Any, ClassVar

from ..domain import costs
from ..domain.models import Intent, Refusal, Side
from ..statespace.proposing import TRIGGER
from .entries import ArrivalEntry, EdgeEntry, RestingEntry
from .exits import ManagedExit
from .profile import Profile


def _number(value: Any) -> float:
    """A float, or zero. A feature that is absent and one that is unparseable
    are the same thing to a threshold, and neither is a reason to raise."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class SurpriseProfile(Profile):
    """The numbers this decision runs on. Lifted unchanged from `dispersing`."""

    name: ClassVar[str] = "statespace-surprise"
    shape: ClassVar[str] = "statespace"
    #: A target must pay this multiple of the real risk. 1.70 measured.
    reward_floor: ClassVar[float] = 1.70
    #: How surprising a reading has to be. Below it there is nothing to trade.
    #:
    #: **It must not exceed the producer's own trigger.** `proposing.TRIGGER`
    #: was 3.0 when this was written, so at 3.5 every proposal in [3.0, 3.5) was
    #: emitted only to be refused here - a band of work done and thrown away, and a refusal
    #: counter that reads as the market being quiet rather than as two
    #: constants in different modules disagreeing. Measured 2026-11-07:
    #: `|surprise| >= 3.0` on 1.80% of real-market 15m bars, so the discarded
    #: band was not rare.
    #:
    #: Set to the trigger. Raising it again is a decision to refuse what was
    #: asked for, and `test_the_floor_is_not_above_the_producers_trigger`
    #: fails if the two drift apart.
    least_surprise: ClassVar[float] = TRIGGER
    #: The top of the band, past which a reading is not traded. Infinite by
    #: default, which is the behaviour this rule has always had.
    #:
    #: **A ceiling is not an arbitrary bound, and the evidence points the
    #: unintuitive way.** `origin-returns-turn-at-z-one-three` measured returns
    #: turning at **z 1.3 to 1.95** while **non-returners reach 2.2** - so a
    #: larger surprise is *less* likely to come back, not more. If this rule is
    #: a reversion rule, its edge lives at the *low* end of the band and the
    #: big readings are the ones that keep going.
    #:
    #: That also says the current floor of 3.0 may be the expensive part: the
    #: same note records that z 2.5 already misses 85-89% of returns.
    #:
    #: **Measured 2026-11-21, and a ceiling at 3.5 is nearly a no-op.** The
    #: fold clears 1.3 on **29% to 31%** of bars and 3.5 on 0.47% to 0.69%, so
    #: a band of [1.3, 3.5] admits 28.1% to 29.6% - the ceiling removes about
    #: 2% of what the floor lets in. A ceiling meant to do work belongs nearer
    #: **2.2**, where `origin-returns-turn-at-z-one-three` puts the
    #: non-returners, and which would cut 29% to roughly 23.7%.
    #:
    #: The floor is the expensive end: 1.3 is **21x to 27x** today's proposal
    #: flow on the majors and indices, and 38x to 41x on the volatility
    #: indices. `research/docs/surprise-band.md` has the grid and the warning
    #: that at 29% of bars this stops being a dislocation and becomes an
    #: ordinary bar, so a floor that low has to earn its own measurement
    #: rather than inherit the 3.0 one's.
    most_surprise: ClassVar[float] = float("inf")
    #: The share of the move a round trip may cost before the idea is over.
    #:
    #: **Chosen, not measured.** `statespace/deciding.py` cited this as the
    #: place it was measured and nothing here measures it. The measured cost
    #: limit on this desk is `Envelope.max_spread_risk_fraction` at 0.16 of the
    #: *risk*, which is 0.32 volatility units on a 2-vol stop against this
    #: one's 0.40 - so the gate that fires is the looser of the two, and the
    #: tighter one has no production caller. See `COST_SHARE` in
    #: `statespace/deciding.py` for the per-venue measurement and for the 49
    #: trades that passed a reward-denominated test and lost -0.471R.
    cost_share: ClassVar[float] = 0.10
    #
    # **The denominator is the bar's own unsmoothed high-low range, and the
    # choice is load-bearing.** Every number in the `feeds` block below is
    # `2 * spread / (4 * range)` with `range` taken bar by bar. Re-measured on
    # 2026-11-21 across eight definitions, that is the only one that reproduces
    # the recorded band on all ten feeds - audcad 2.94% against a recorded
    # 3.0%, nzdusd 8.33% against 8.6%, and so on.
    #
    # **A Wilder(14) ATR puts nzdusd at 90% of bars inside the gate where the
    # bar range puts it at 62%** - so it would admit a feed this desk rejected,
    # and the verdict on a marginal instrument is decided by the smoothing
    # rather than by the spread. Smoothing averages the quiet bars into the
    # loud ones, which flatters exactly the feeds whose cost problem is that
    # their spread is wide against a *typical* bar.
    #
    # So a cost figure quoted here without its volatility unit is not
    # comparable to these, and re-running this screen with a smoothed ATR
    # would silently widen the book.
    #: Fallbacks where the proposal names neither.
    stop_vol: ClassVar[float] = 2.0
    target_r: ClassVar[float] = 2.0
    #: The feeds it is allowed on, because `TRADING_SYMBOLS` is global and
    #: naming the strategy would otherwise put it on every one of them.
    #:
    #: **Crypto is admitted on a measurement, not on hope.** Replaying the
    #: production fold over 3,941 BTCUSD readouts, `|surprise| >= TRIGGER`
    #: fires on **2.11%** of bars - 83 of them, max 11.43, q99 at 3.49 -
    #: against **1.80%** on the FX and index feeds. Crypto is *more* likely to
    #: clear the trigger than the majors it was measured on, so it needs
    #: nothing but admission.
    #:
    #: **The Deriv synthetics are deliberately still absent.** Over 4,725
    #: readouts on the `Volatility N (1s)` family, `|surprise|` never reached
    #: **2.5**, let alone the trigger: max 2.242. The fold's surprise is a
    #: standardised innovation and these are a known-generator process with a
    #: well-calibrated one-step predictive and thin tails, so the trigger sits
    #: above their entire observed support. Admitting them would add desks that
    #: cannot fire, which is the state 26 of 32 desks were in before this
    #: comment existed. Opening them is a **separate** decision needing a
    #: per-family trigger - gate on the residual deque's empirical quantile at
    #: a target rate rather than on a fixed sigma - and the rate-matched number
    #: to carry into that work is **1.446 on the synthetics is 3.0 on a real
    #: market**. That is a measurement with a planted-effect power check and a
    #: placebo arm, not a constant to edit, and `Volatility N (1s)` is one of
    #: this repository's own structure controls.
    #:
    #: Override with `SURPRISE_FEEDS`, comma-separated, for a sweep that wants
    #: a different scope without a code change. Empty means this default.
    feeds: ClassVar[frozenset[str]] = frozenset(
        {
            # Measured: the majors and gold.
            "eurusd",
            "gbpusd",
            "usdjpy",
            "audusd",
            "usdcad",
            "xauusd",
            # Measured 2026-11-07: 2.11% of bars clear the trigger.
            #
            # **`bnbusd` was admitted here and removed on 2026-11-08**, which
            # is the distinction worth keeping: clearing the trigger is not
            # clearing the **cost gate**. The admission above measured only the
            # trigger. Costed over 521 days at 15m, each crypto against its own
            # quoted round trip:
            #
            #   BTCUSD   4.4% of target,  84% inside the 10% gate, net -0.050
            #   ETHUSD   7.2% of target,  69% inside,              net -0.128
            #   BNBUSD  18.0% of target,  20% inside,              net -0.504
            #
            # Four of five BNBUSD proposals cannot be taken and the rest lose,
            # and it accounts for 18 hours of live refusals reading `27% of
            # target (limit 10%), 55% of risk` - weekend spreads at about
            # double the median. Nothing about its signal; its spread is too
            # large against its own volatility.
            "btcusd",
            "ethusd",
            # 2026-11-20. Four crosses and the Swiss major, admitted on **both**
            # measurements rather than on the trigger alone - which is the
            # distinction `bnbusd` above exists to enforce.
            #
            # They were never excluded on evidence. `TRADING_SYMBOLS` carries
            # them, the fold had never been run over them, and 76 of the 163
            # desk slots the node builds decline to register with the largest
            # group declining here. Excluded by omission, not by measurement.
            #
            # **The trigger**, through `statespace.facade.Desk` - the production
            # fold - over 15m bars at twice a quarter of each bar's log range,
            # the noise level at which the admitted majors reproduce the 1.80%
            # on record. The admitted seven span 1.08% to 1.32% of bars
            # clearing `TRIGGER`:
            #
            #   usdchf 1.49%   audcad 1.27%   audnzd 1.28%   eurcad 1.22%
            #
            # **The cost gate**, each against its own quoted spread over 2,000
            # 15m bars, as a share of a 2R target on a 2-vol stop. The number
            # that matters is the share of bars *inside* the 10% gate, because
            # that is what `bnbusd` failed at 20%; the admitted seven span 90%
            # (ethusd) to 100%:
            #
            #   audcad  3.0% of target, 95% inside
            #   usdchf  3.5% of target, 94% inside
            #   audnzd  4.1% of target, 92% inside
            #   eurcad  4.4% of target, 91% inside
            #
            # **Three measured candidates are deliberately left out**, all of
            # which clear the trigger and none of which clears the gate often
            # enough to give a desk that can act:
            #
            #   euraud  4.7% of target, 85% inside
            #   xagusd  7.3% of target, 71% inside
            #   nzdusd  8.6% of target, 62% inside
            #
            # `nzdusd` at 62% is `bnbusd`'s failure in milder form - a desk
            # refused on cost on more than a third of bars - and `xagusd` is
            # the one whose *trigger* rate is highest of any feed measured
            # (8.22% at the lower noise), which is exactly the trap: the signal
            # fires and the spread eats it.
            #
            # The spreads here are 2,000 bars, about three weeks, against the
            # 521 days the crypto screen used. Weekend widening is what took
            # `bnbusd` from a 18% median to 27% live, so these shares are a
            # floor on cost and not a ceiling.
            "usdchf",
            "audcad",
            "audnzd",
            "eurcad",
            # 2026-11-21. **The Deriv volatility indices, on the operator's
            # call** - *"add volatility 75, 100, 25 to statespace list, let's
            # watch it and see"* - and on the cost gate rather than on the
            # trigger, because the trigger is the weaker of the two here.
            #
            # **The cost gate is where they are strongest.** Each against its
            # own quoted spread over 2,000 15m bars, as a share of a 2R target
            # on a 2-vol stop:
            #
            #   Volatility 75   3.0% of target, 100% inside the 10% gate
            #   Volatility 100  3.0% of target, 100% inside
            #   Volatility 25   3.0% of target, 100% inside
            #
            # 100% inside is better than every admitted real feed but gold and
            # btc, and better than `ethusd` at 91%. A synthetic's spread is
            # constant and its volatility high and stable, so cost over ATR
            # barely moves - which is the opposite of `bnbusd`, admitted on the
            # trigger and removed at 20% inside.
            #
            # **The trigger is the caveat and it is honest to state it.** At the
            # noise level where the admitted majors reproduce the 1.80% on
            # record, the admitted seven span 1.08% to 1.32% of bars clearing
            # `TRIGGER` and these read **0.81%** (Vol 75) and **0.76%**
            # (Vol 25) - two thirds of a real market's rate. So these are desks
            # that fire *less often*, not desks that cannot fire, which is the
            # distinction the `(1s)` family above fails: over 4,725 readouts it
            # never reached 2.5 against a trigger of 3.0.
            #
            # `synthetics-are-a-poor-tail-control` explains the rate
            # mechanically - kurtosis 3.19 against 20.07 traded - so thinner
            # tails give fewer 3-sigma innovations and the shortfall is
            # expected rather than a fault.
            #
            # **Volatility 100 is assumed from its family and not measured.**
            # The lab cache holds 25 and 75 and not 100, so its trigger rate is
            # interpolated from two feeds reading 0.76% and 0.81%. That is the
            # one unmeasured thing in this block.
            #
            # The reason to want them: `synthetics-control-for-news-and-are-traded`
            # measures V75 volatility as orthogonal to EURUSD and gold - +0.006
            # and +0.005 on changes - so these carry a different book's risk,
            # and they have no news to be surprised by.
            "volatility 75 index",
            "volatility 100 index",
            "volatility 25 index",
            # 2026-11-21, on the operator's call. **The only synthetic of 97
            # screened that passes both gates on measurements rather than on
            # interpolation**, which is the distinction the rest of this block
            # is about.
            #
            #   trigger  1.23% of bars clear TRIGGER, against an admitted band
            #            of 1.08% to 1.32% - so it fires as often as a real
            #            major, unlike the volatility indices above at two
            #            thirds the rate
            #   cost     100% of bars inside the 10% gate on either spread
            #            reading (2.54% of target on the wide route, 1.30% on
            #            the narrow one)
            #
            # **The caveat is the exit, not the signal, and it is unmeasured
            # here.** `.secrets/instruments.md` measures stop delivery over the
            # whole journal:
            #
            #   Boom 500 Index        5 stops, median -1.25R, 60% past 1.1R
            #   volatility indices    2 stops, median -1.00R,  0% past 1.1R
            #   everything else      10 stops, median -1.04R,  0% past 1.1R
            #
            # "Deriv's Boom indices are constructed to move in discrete jumps -
            # a spike roughly every 500 ticks, drift between them - so a stop
            # can be leapfrogged rather than filled. The signal is not what is
            # failing; the exit is." A Jump index is the same construction, so
            # the **mechanism is certain and the magnitude is not**: no jump
            # family has a measured overshoot. The volatility indices admitted
            # above deliver their stops, which is why they needed none.
            #
            # So it ships with `TRADING_STOP_OVERSHOOT` carrying
            # `jump_75_index=1.25` - Boom 500's number, borrowed from the
            # nearest measured member of the same mechanism and **stated as
            # borrowed**. It sizes the feed at 0.8 so the trade risks what it
            # said it would, and `sizing-is-reduction-only` means the guess can
            # only ever make the position smaller. Re-take it once this feed has
            # twenty stops of its own, as instruments.md asks for the Boom
            # family.
            "jump 75 index",
            # 2026-11-21, on the operator's call - *"add them, we are testing
            # remember?"* - and these are **not candidates for edge**. They are
            # this repository's own controls, admitted as a **live diagnostic
            # suite with the expected outcome stated in advance**, which is what
            # makes them falsifiable rather than hopeful.
            #
            #   `step index`       the tier-1 **null**. 86,391 of 86,393 tick
            #                      moves are exactly 0.1 and
            #                      `p(up) = 0.499734 +- 0.000220` over 5.18M
            #                      flips; `deriving.md` concludes "Step Index is
            #                      therefore closed. Not 'no edge found' -
            #                      *there is no edge*". So the desk should lose
            #                      the spread here and nothing else. **A profit
            #                      on this feed is a bug in the measurement
            #                      chain, not an edge**, which makes it the live
            #                      equivalent of the shuffled arm and the best
            #                      single diagnostic this desk can carry.
            #   `range break 100`  **withdrawn 2026-11-22**, see the note
            #   `range break 200`  below the `step index` entry. It was the
            #                      level positive control - a range by
            #                      construction - and that construction is
            #                      exactly why this rule cannot hold it.
            #
            # **The contamination objection is weaker than it looks, for these.**
            # A synthetic's price comes from a generator, so this desk's orders
            # cannot move it - the control's statistics are untouched by trading
            # it. What is lost is only the claim "never traded", and the live
            # arm is worth more than that.
            #
            # Both are fixed-spread (`spread_float = false`), so their cost is
            # the reliable kind: the per-bar column, `info.spread` and the raw
            # tick stream agree exactly, verified against an hour of ticks.
            # `step index` is **the cheapest round trip of all 97 synthetics
            # screened** at 1.14% of target with 100% of bars inside the 10%
            # gate; `range break` reads 2.78% and 3.71% at 100% and 99.8%.
            #
            # **`drift switch` is deliberately absent and it is the one the
            # regime work wants.** Its spread is floating, and the two broker
            # routes disagree about it by up to 29x: Drift Switch 10 reads
            # **19.08% of target with 0.2% of bars inside the gate** on the wide
            # route and **1.63% with 99.5% inside** on the narrow one. At the
            # wide end every trade loses about 0.38R to cost, which does not
            # just lose money - it swamps the regime signal the control exists
            # to test, so the experiment would be uninformative rather than
            # expensive. Admit it once one real fill settles which route an
            # order fills at.
            "step index",
            # **`range break 100 index` and `range break 200 index` were here
            # for one day and are withdrawn, 2026-11-22, on the operator's
            # call: *"it enters after the impulse move"*.** That is not a
            # threshold to tune, it is what this rule does on this generator.
            #
            # Range Break ranges and then breaks, once per range. This rule
            # fires on a bar whose move exceeds the band's floor in sigma, and
            # on that generator **the only bar that qualifies is the break
            # itself** - so the entry is always after the impulse, never before
            # it. Raising `TRADING_SURPRISE_MIN` makes it fire less often and
            # *later*, which is the wrong direction; the ceiling
            # (`TRADING_SURPRISE_MAX`, the `too-surprising` gate) is the only
            # knob that refuses an already-extended bar, and it is global - one
            # band for all 35 feeds - so it cannot be aimed at one of them.
            #
            # The live arm said the same thing in a day. On 2026-11-22 the
            # entire open book was six Range Break positions and three BTCUSD,
            # and Range Break outnumbered every other feed in the log by three
            # to one. The control did its job - it told us where the rule's
            # entry sits relative to the move - and the answer retires the arm
            # rather than the question. `research/docs/surprise-band.md` holds
            # the trace.
            #
            # If it is ever re-admitted: **"Index" is part of the broker's name
            # for these two** and the first version of this entry omitted it.
            # The gate compares `sizes.feed_of`, which lowercases the broker
            # symbol, so `"range break 100"` matches nothing and registers no
            # desk - a silent no-op. The terminal answers 404 on the short form.
            # 2026-11-21, on the operator's call. **The indices were in this
            # rule's original measurement and were never admitted**, which is
            # the gap here: the baseline above reads "1.80% of real-market 15m
            # bars" on *"the FX and index feeds"*, so they were measured as a
            # pool and then left out of the allowlist for eight months.
            #
            # **They are also the cheapest feeds the desk can trade.** Each
            # against its own quoted spread over 2,000 15m bars, as a share of
            # a 2R target on a 2-vol stop, with the bar's own unsmoothed range
            # as the denominator:
            #
            #   us tech 100      0.6% of target, 100% inside the 10% gate
            #   germany 40       1.0% of target,  92% inside
            #   wall street 30   1.1% of target, 100% inside
            #   japan 225        1.6% of target, 100% inside
            #   us sp 500        1.7% of target, 100% inside
            #   uk 100           3.5% of target,  72% inside
            #
            # `us tech 100` at 0.6% is cheaper than **every** feed admitted
            # above, gold included at 1.1%. Four of the six sit at 100% inside,
            # against an admitted band of 90% (ethusd) to 100%.
            #
            # **`uk 100` is in at 72% deliberately, as a test arm, and it is
            # the only one below the band.** The operator's call: *"for the uk
            # 100, you can note is as 72% but for testing"*. It is the same
            # shape as `xagusd` at 71%, which is held *out* - so the pair is a
            # natural comparison, and if the cost gate is doing its job
            # `uk 100` should show the refusal rate that 72% predicts. Judge it
            # on that rather than on P&L.
            #
            # **The per-feed trigger rate was then measured and all six clear
            # the band**, which is the half the `bnbusd` note above says cost
            # alone cannot answer. M15 bars through `statespace.facade.Desk` -
            # the production fold, not a reimplementation - at the same noise
            # the recorded band was measured at, with the admitted majors
            # carried as a reference arm in the same run:
            #
            #                    bars   trigger   q99    gap hit / base
            #   germany 40      6,000     1.55%  3.22     0.0% / 1.1%
            #   us tech 100    40,000     1.39%  3.23     1.4% / 1.1%
            #   us sp 500      40,000     1.38%  3.22     1.1% / 1.1%
            #   wall street 30 40,000     1.37%  3.22     0.5% / 1.1%
            #   japan 225      40,000     1.29%  3.17     1.2% / 1.1%
            #   uk 100          6,000     1.28%  3.17     1.3% / 1.1%
            #
            # **The reference arm reproduced the recorded band exactly** - the
            # admitted seven read 1.08% to 1.32% against the 1.08% to 1.32% on
            # record - so these rows are comparable to it rather than to a
            # second measurement of a different thing.
            #
            # Every index fires **at or above** the majors, where the
            # volatility indices were admitted at two thirds the rate. So the
            # trigger is not the constraint here, and together with the cost
            # column these are the only feeds admitted today that clear both
            # gates on their own measurements.
            #
            # **The gap column is the one that had to be checked.** A cash
            # index stops quoting overnight and the fold charges elapsed
            # *time*, not bars: a 15-hour step accumulates `Q` for fifteen
            # hours and then scores the opening gap against it. If the triggers
            # were the opening bar, the desk would fire once a day at a price
            # that has already gone. `gap hit` is the share of
            # trigger-clearing readouts that are the first bar after a break
            # over an hour, against `gap base`, the share of all readouts that
            # are. **They match on all six**, one at 1.4% against 1.1% and the
            # rest at or below base - so the triggers are not the open.
            #
            # `germany 40` and `uk 100` carry **6,000 bars against the others'
            # 40,000**: three months rather than twenty. That is the operator's
            # medium window and not the maximum, so their rates are the weakest
            # two readings here even though both sit inside the band.
            "us tech 100",
            "wall street 30",
            "japan 225",
            "us sp 500",
            "germany 40",
            "uk 100",
        }
    )


class Surprise:
    """Trade a statespace reading that is surprising enough to pay for itself.

    A mixin: it has no base and expects to be composed with an entry from
    `entries.py`, which supplies the Nautilus `Strategy` and the `place`.
    """

    #: The numbers. A class attribute rather than built per instance, because
    #: a profile is configuration and two instances of one strategy on two
    #: instruments share it.
    profile: ClassVar[SurpriseProfile] = SurpriseProfile.__new__(SurpriseProfile)

    def wants(self, payload: dict[str, Any]) -> bool:
        """The shape **and** the feed.

        Checked before `decide` so a proposal on an unlisted feed costs nothing
        and is not counted as a refusal - it was never this strategy's to
        decline.
        """
        if str(payload.get("shape") or "") != self.profile.shape:
            return False
        return str(payload.get("feed") or "").lower() in self._allowed()

    def _band(self) -> tuple[float, float]:
        """`(floor, ceiling)` for the surprise this rule will trade.

        `TRADING_SURPRISE_MIN` and `TRADING_SURPRISE_MAX`, read per call like
        `_allowed` and for the same reason: a sweep can move the band without a
        restart, and a reader can see what the desk is actually using.

        **The floor is clamped to what the producer emits.** `proposing`
        publishes nothing below its own trigger, so a floor beneath that buys
        no proposals - it only makes the gate look open. A floor *above* it is
        the defect the `least_surprise` comment records: a band of work done
        and thrown away, with a refusal counter reading as a quiet market. So
        asking for 1.3 here requires `STATESPACE_TRIGGER=1.3` as well, and
        without it this returns the producer's number and says so once.

        An inverted or empty band is refused back to the defaults rather than
        silently trading nothing: a desk that refuses everything and a desk
        with no setups write the same report line, which is the failure
        `venue-faults-hide-below-the-strategy` is named for.
        """
        import os

        from ..statespace.proposing import trigger_now

        def number(raw: str, fallback: float) -> float:
            try:
                return float(raw.strip()) if raw.strip() else fallback
            except ValueError:
                return fallback

        emitted = trigger_now()
        # **`os.environ.get` with the literal, not a helper taking the name.**
        # `test_the_example_names_nothing_the_node_ignores` walks the AST for
        # exactly this shape, so a setting read through an indirection is
        # invisible to it - and the first version of this hid both names behind
        # a `read(name, fallback)` and was reported as undocumented.
        low = number(os.environ.get("TRADING_SURPRISE_MIN", ""), self.profile.least_surprise)
        high = number(os.environ.get("TRADING_SURPRISE_MAX", ""), self.profile.most_surprise)
        if low < emitted:
            if not getattr(self, "_said_floor", False):
                self.log.warning(
                    f"{self._cfg.rule}: asked for surprise from {low:.2f} but "
                    f"statespace publishes nothing below {emitted:.2f}, so the "
                    f"floor is {emitted:.2f}. Set STATESPACE_TRIGGER to widen it."
                )
                self._said_floor = True
            low = emitted
        if not (high > low):
            if not getattr(self, "_said_band", False):
                self.log.warning(
                    f"{self._cfg.rule}: surprise band [{low:.2f}, {high:.2f}] is "
                    f"empty, so nothing could ever trade. Using the defaults."
                )
                self._said_band = True
            return self.profile.least_surprise, self.profile.most_surprise
        return low, high

    def _allowed(self) -> frozenset[str]:
        """`SURPRISE_FEEDS` if set, else the profile's measured default.

        Read per call rather than cached, so a sweep can change scope without
        a restart and a reader can see what the desk is actually using.
        """
        import os

        raw = os.environ.get("SURPRISE_FEEDS") or ""
        named = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
        return named or self.profile.feeds

    def inert_reason(self) -> str:
        """The allowlist, asked before the desk is registered. See `Desk`."""
        feed = self._feed_name()
        if feed in self._allowed():
            return ""
        return f"statespace-surprise is not allowed on {feed}; allowed: {sorted(self._allowed())}"

    def on_start(self) -> None:
        """Say once if this desk can never trade.

        **A rule that is not allowed on its feed and a feed that is quiet read
        identically in a log.** On 2026-11-07 twenty-six of thirty-two desks
        were inert by construction and nothing said so, and establishing that
        took an afternoon.

        Kept although `desks.build` now declines to register such a desk: a
        backtest or a sweep constructs these directly, and the one source of
        truth for *why* is `inert_reason`.
        """
        super().on_start()
        reason = self.inert_reason()
        if reason:
            self.log.warning(f"{reason}; this desk can never trade")

    #: The last round trip this rule priced, as `(cost, risk, reward)`.
    #:
    #: **Kept so the tally can say which denominator bound a refusal.** On
    #: 2026-11-07 the live desk refused two of two proposals on `cost` and
    #: nothing at INFO carried the numbers, so which side of
    #: `spread <= cost_share * reward` the refusal sat on had to be inferred
    #: from tally ordering and a 5.7-year volatility estimate off a different
    #: data source. The two gates divide by different things - the target and
    #: the risk - so one ratio cannot say which bound.
    #:
    #: `None` rather than zeros, because a desk that has priced nothing must
    #: not report a round trip of 0%.
    _priced: tuple[float, float, float] | None = None

    def _tally_extra(self) -> str:
        """The cost arithmetic, for the tally line that is already at INFO.

        Here rather than in a log call at the refusal: refusals are hundreds a
        day by design - which is why `Desk.consider` records them at debug -
        and a line per refusal is how this desk produced a 38,748-line deploy.
        """
        if self._priced is None:
            return ""
        cost, risk, reward = self._priced
        if reward <= 0.0 or risk <= 0.0:
            return ""
        return (
            f" cost: {cost / reward:.0%} of target (limit "
            f"{self.profile.cost_share:.0%}), {cost / risk:.0%} of risk "
            f"(limit {self._spread_limit():.0%})"
        )

    def _spread_limit(self) -> float:
        """The share of the risk a round trip may cost, as configured.

        Read off `Settings` rather than carried as a `ClassVar`, so the number
        has one home and `TRADING_MAX_SPREAD_RISK_FRACTION` still moves it.
        Falls back to the measured default where there is no settings object -
        a `Profile` built with `__new__`, which is how the class attribute on
        this mixin is constructed.
        """
        settings = getattr(self.profile, "settings", None)
        found = getattr(settings, "max_spread_risk_fraction", None)
        return float(found) if isinstance(found, int | float) else costs.MAX_SPREAD_RISK_FRACTION

    def decide(  # noqa: PLR0911 - one gate per return, in the order they are
        # applied: the order is the design, and each return is a distinct way a
        # proposal stops being a trade, counted under its own gate.
        self,
        payload: dict[str, Any],
    ) -> Intent | Refusal | None:
        """A trade, or the reason there is not one. Never raises on a payload."""
        feed = str(payload.get("feed") or "")
        tick = self._tick()
        if tick is None:
            return Refusal(gate="no-quote", detail=f"no quote for {feed}", feed=feed)

        features = payload.get("features") or {}
        if not isinstance(features, dict):
            return Refusal(gate="features", detail="no features on the proposal", feed=feed)

        surprise = abs(_number(features.get("surprise")))
        low, high = self._band()
        if surprise < low:
            return Refusal(
                gate="surprise",
                detail=f"{surprise:.2f} below {low:.2f}",
                feed=feed,
            )
        if surprise > high:
            # **A separate gate name, because it is a different refusal.** One
            # says the market was too quiet to pay for a round trip; the other
            # says the move was too large to be the reversion this rule trades.
            # Pooling them under `surprise` would make the tally unreadable at
            # exactly the moment a band is being swept.
            return Refusal(
                gate="too-surprising",
                detail=f"{surprise:.2f} above {high:.2f}",
                feed=feed,
            )

        side_raw = int(_number(payload.get("direction")))
        if side_raw == 0:
            # A doji expressed no direction. The producer drops these, so this
            # is a second line rather than the only one.
            return Refusal(gate="direction", detail="the bar took no side", feed=feed)
        side = Side.BUY if side_raw > 0 else Side.SELL

        # One volatility unit as a price distance. `vol_bps` is the folded log
        # variance - `exp(value / 2)` in basis points - and nothing here reads
        # the spread *column*, whose conversion is a measured 476% error.
        vol_bps = _number(features.get("vol_bps"))
        entry = tick.ask if side is Side.BUY else tick.bid
        if vol_bps <= 0.0 or entry <= 0.0:
            return Refusal(gate="volatility", detail=f"vol_bps {vol_bps:.4f}", feed=feed)
        unit = vol_bps / 1e4 * entry

        stop_vol = _number(features.get("stop_vol")) or self.profile.stop_vol
        target_r = _number(features.get("target_r")) or self.profile.target_r
        risk = stop_vol * unit
        if risk <= 0.0:
            return Refusal(gate="volatility", detail="a zero stop distance", feed=feed)

        # **The gate that decides this strategy**, checked before the geometry
        # and before sizing: a trade that cannot pay for its own round trip is
        # not a trade, whatever the rest of the arithmetic says.
        cost = tick.ask - tick.bid
        reward = target_r * risk
        if reward <= 0.0:
            return Refusal(gate="reward", detail="a zero target", feed=feed)
        # Recorded whether or not a gate fires, so the tally shows the state of
        # a desk that is passing as well as one that is refusing.
        self._priced = (cost, risk, reward)
        if cost > reward * self.profile.cost_share:
            return Refusal(
                gate="cost",
                detail=f"the round trip is {cost / reward:.0%} of the target, "
                f"limit is {self.profile.cost_share:.0%}",
                feed=feed,
            )
        # **And against the risk, which is the denominator the damage was
        # measured in.** The check above scales the permitted spread with the
        # target, so a distant target buys the right to pay more; this one does
        # not, because a spread that is half the stop distance is half the stop
        # distance wherever the target sits. 49 trades passed the reward test
        # while expensive against risk, at -0.471R and 53% stopped, for
        # -502.70 - see `domain/costs.py`, which holds the limit and the
        # comparison so this rule and `statespace/deciding.py` cannot disagree
        # about either.
        if dear := costs.too_expensive(cost, risk, self._spread_limit()):
            return Refusal(gate="spread_risk", detail=dear, feed=feed)

        sign = side.sign
        stop = entry - sign * risk
        target = entry + sign * reward
        spec = self._spec()
        if spec is not None:
            # Pushed out until it pays `reward_floor` times the real risk,
            # where the geometry is finished rather than where it is proposed.
            target = self.profile.floored_target(spec, side, entry, stop, target)

        return Intent(
            feed=feed,
            symbol=spec.symbol if spec is not None else feed,
            side=side,
            # Sized by `risk`, not here: two places computing a size is how
            # they come to disagree. Zero means "the sizer has not run", and
            # `place` refuses a zero rather than rounding it up.
            volume=_number(features.get("volume")),
            entry=entry,
            stop=stop,
            target=target,
            reason=f"surprise {surprise:.2f} on {feed}",
            interval=str(payload.get("interval") or ""),
            features={k: _number(v) for k, v in features.items()},
            stop_vol=stop_vol,
        )


class SurpriseEdge(Surprise, ManagedExit, EdgeEntry):
    """Surprise, taken at market. The pairing with the fewest moving parts."""


class SurpriseResting(Surprise, ManagedExit, RestingEntry):
    """Surprise, left as a limit at the entry it named."""


class SurpriseArrival(Surprise, ManagedExit, ArrivalEntry):
    """Surprise, parked until price comes to it and a bar confirms."""
