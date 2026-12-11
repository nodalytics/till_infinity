"""The displacement-zones rule as one Nautilus strategy: a crossing, no target.

Production is `class OriginsEdge(Origins, ManagedExit, EdgeEntry)` over
`WarmFromHistory` and the 1,557-line `Desk`, reaching a decision through a
`Tuning` that re-reads the environment per call, a payload dict and a
`decide()` that parses the dict back out.

**The nomination and the scoring are both imported.** `Displacement` nominates
the origin - the candle an impulsive chain left from - and
`facts.crossing.side_of` scores the crossing, so a reading taken here is
comparable with one `zones.py` takes on Bjorgum levels: the two rules differ by
the nominator and not by the scorer, which is why `crossing.py` exists.

**No target, and that is a measurement.** The trade that aimed at this zone is
dead: `fade-to-value` had **0 of 105 cells** with a positive lower bound across
four entry rules, five stop pads and four body thresholds, and as a filter on
origins it read **-0.007R over 2,786 trades at 1h** - shrinking as the sample
grew and reversing on the largest. Production passes `target=0.0` for that
reason, so the protection is a stop and nothing else - which is also why this
rule cannot use `order_factory.bracket()`: it requires a `tp_price`. The stop
goes in **with the entry** as one order list, and this process tightens it.
See `_exit.py`.

Two deliberate differences from production, both named where they happen:
`inside` is rebuilt for every live zone on every bar rather than only up to the
one that fired, and the stop is anchored on the bar's close rather than on the
cached quote's ask or bid.

What is missing against production: sizing, session awareness, the warm pass,
journalling, refusal accounting, the duty-cycle control, the resting and
arrival entries, and the structure-confirmed sibling `smc-zones` - whose gate
is `structure.Fold`, the detector `smc-bos-causal` reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.crossing import NEEDS_HISTORY, side_of
from till_infinity.facts.structure import REACH, Fold
from till_infinity.indicators.levels import (
    CHAIN_GAP,
    PUSH_BODY,
    PUSH_MIN,
    SPAN,
    Displacement,
    Origin,
    OriginZone,
)

from ._entry import CANDLE_TOLERANCE_VOL, Arrival, confirmed, rejected_at, resting_price
from ._exit import Trailing, advance, submit_protected
from ._record import decision, refusal
from ._sizing import quantity_for

#: The readings this nominator can offer, out of `crossing.MODES`. `reject` is
#: the reversal and `break` the continuation.
MODES: tuple[str, ...] = ("reject", "break")

#: What to do with a crossing that both families nominate.
#:
#: **There used to be a `confirms` flag here**, and it chose between two rules:
#: off was `displacement-zones` and on was `smc-zones`, which took only the
#: crossings whose leg had also broken structure in that direction. That made
#: the second arm a strict *subset* of the first - every structure-confirmed
#: crossing is a displacement crossing, because the zone, the nominator and
#: the crossing are the same object and only the extra condition differs.
#:
#: So the flag was never choosing between two populations. It was choosing
#: whether to discard the ones structure did not vouch for. This rule now
#: takes every crossing that comes, and the overlap - the subset structure
#: does vouch for - is **recorded rather than selected on**, because a subset
#: that is also the whole signal is how
#: `smc-primitives-overlap-and-are-closed` got a range engulf satisfying
#: Candle Range Theory on 0.706 of engulfing bars *by construction*.
#:
#: `take` trades the overlap like any other crossing and only counts it.
#: `stop` gives it its own stop and trail, so structure changes the *geometry*
#: and not the size. That is the deliberate choice between the two: a size
#: lever needs the base refit beside it, because a multiplier whose mean is
#: not 1 moves the average trade rather than re-weighting within it
#: (`q-multipliers-need-mean-one`), while a geometry lever leaves risk per
#: trade where sizing put it. The cost is that the two populations then differ
#: in more than one condition, so a comparison between them is no longer a
#: comparison of the structural condition alone - which is why `take` is the
#: default and `stop` is opt-in.
OVERLAPS: tuple[str, ...] = ("take", "stop")


class OriginsConfig(StrategyConfig, frozen=True):
    """Production's `Tuning`, as typed fields: a sweep cell is an instance."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    mode: str = "reject"
    #: Stop distance and trail in `Displacement.scale` units, matching
    #: `zones.py` so a result from one rule and one from the other differ by
    #: the nomination and not by the stop. `risk-vol-is-not-the-stop-distance`
    #: is why the name is `stop_vol` rather than `risk_vol`.
    stop_vol: float = 3.0
    trail_vol: float = 3.0
    #: What to do when a crossing is **both** families at once. See `OVERLAPS`
    #: and `on_overlap` for why this is the only knob here and not a switch
    #: between two rules.
    overlap: str = "take"
    #: Used only when `overlap` is `stop`: the stop and trail for a crossing
    #: structure agrees with. Defaulted to the base values, so turning the
    #: policy on without setting these changes nothing - a policy whose
    #: default silently alters the geometry would make two runs that differ in
    #: one config line differ in their stops too.
    agree_stop_vol: float = 3.0
    agree_trail_vol: float = 3.0
    #: Swing reach for the structural fold, which now always runs.
    reach: int = REACH
    span: int = SPAN
    push_min: int = PUSH_MIN
    push_body: float = PUSH_BODY
    chain_gap: int = CHAIN_GAP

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
    #: Which entry mechanism. `edge` places at market now, `resting` leaves a
    #: limit at the signal price, `arrival` waits for price to come back to it
    #: and for a witness to confirm. `leaves.py` ran these as three classes
    #: per rule; `strategies/_entry.py` says why one rule with a style is
    #: enough here.
    entry: str = "edge"
    #: Resting only. Give up the venue-side order rather than send one that
    #: will be refused, when the price cannot be pushed clear of its own stop.
    give_up_when_crowded: bool = True
    #: Arrival only. Volatility units of turn required to confirm. Zero asks
    #: for no turn, and with `require_candle` false that makes arrival a pure
    #: trigger.
    require_turn_vol: float = 0.0
    #: Arrival only. Require a bar that reached the level and closed away.
    require_candle: bool = True
    #: Arrival only. Insist on both witnesses rather than either.
    needs_both_witnesses: bool = False


class Origins(Strategy):
    """Trade a crossing of the candle an impulsive chain left from."""

    def __init__(self, config: OriginsConfig) -> None:
        super().__init__(config)
        # Checked here rather than in `on_start`, so a bad mode fails when the
        # strategy is built instead of inside a handler on a live feed.
        self.mode = self.checked(config.mode)
        self.displacement = Displacement(
            span=config.span,
            push_min=config.push_min,
            push_body=config.push_body,
            chain_gap=config.chain_gap,
        )
        #: The structure reading, and **the same object `smc-bos-causal`
        #: trades** - `facts/structure.Fold`, not a slope or a moving average.
        #: A second derivation of "the trend is up" would make this arm's
        #: results incomparable with that rule's, which is the whole reason
        #: the detector was moved to `facts/` rather than retyped.
        # **Always folded.** Structure is no longer a gate, so it is no longer
        # optional: the overlap cannot be counted on the bars where the fold
        # was never built.
        self.fold = Fold(reach=config.reach)
        self.on_overlap = self.checked_overlap(config.overlap)
        #: Crossings taken while structure agreed - the overlap.
        self.agreed = 0
        #: Crossings taken while it did not, 0 included.
        self.alone = 0
        self.instrument = None
        #: Whether price was inside each live zone on the previous bar, keyed
        #: by the origin's close time.
        self.inside: dict[int, bool] = {}
        #: The side last proposed, so an opposing signal closes what the
        #: previous one opened. Without it the only exit is the stop and the
        #: win rate is 0.00 by construction - what the first run of the Bjorgum
        #: rule measured on all 15 of its `break` positions.
        self.standing = 0
        #: The level `arrival` waits for; unused by the other two styles.
        self._waiting = Arrival()
        #: The stop the venue holds, and where this process last put it.
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        # Nautilus feeds the indicator; nothing here calls `handle_bar` by hand.
        self.register_indicator_for_bars(self.config.bar_type, self.displacement)
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        """One closed bar, and any origin crossing it produced.

        Nautilus updates every registered indicator before this runs, so
        `self.displacement` is as of this bar's close.
        """
        # A parked wait is served before a fresh scan, so one bar does not both
        # fire an arrival and open a second crossing behind it. The fold still
        # advances first: it must see every bar, served or not.
        if self.fold is not None:
            # Folded on every bar, including the ones that produce no
            # crossing: a structure reading that only advanced on signal bars
            # would answer about a different series than the one it names.
            self.fold.update(float(bar.high), float(bar.low), float(bar.close))
        if not self.displacement.initialized:
            return
        # The stop is tightened before the bar is used for anything else, so a
        # signal that closes the position cannot cancel the stop this bar
        # had already earned.
        advance(self, self._trailing, float(bar.close))
        # Served after the fold, which must see every bar, and before the scan.
        if self._serve_arrival(bar, lambda sd, pr, vl, lim: self._enter(sd, pr, vl, lim, None)):
            return
        # One scale, read once and carried on the zone: a second volatility
        # unit beside this indicator is how the leg sizes and the stop come to
        # measure different things with both printing.
        side, zone, self.inside = self.crossing(
            self.displacement.origins,
            self.inside,
            self.mode,
            float(bar.close),
            self.displacement.scale,
        )
        if side == 0 or zone is None:
            return

        # **Counted, not gated.** Every crossing is taken; whether structure
        # agreed is a property of the trade, recorded so the two populations
        # stay separable afterwards without being two rules.
        overlaps = self.agrees(side)
        if overlaps:
            self.agreed += 1
        else:
            self.alone += 1

        if self.standing != 0 and side == -self.standing:
            # The only signal-driven exit: this crossing disagrees with the one
            # that opened what is held.
            self.close_all_positions(self.config.instrument_id)
        self.standing = side

        if self.cache.positions_open(instrument_id=self.config.instrument_id):
            self.log.info(f"{self.reason(self.mode, zone, side)}, declined: already in")
            return
        if zone.atr <= 0.0:
            # `Displacement.scale` is 0.0 before there is a volatility unit at
            # all, which would put the stop at the entry price.
            self.log.info(f"{self.reason(self.mode, zone, side)}, declined: no scale yet")
            return
        self.log.info(
            f"{self.reason(self.mode, zone, side)}, "
            f"{'structure agrees' if overlaps else 'structure alone'}"
        )
        self._dispatch(
            side,
            float(bar.close),
            zone.atr,
            lambda s, p, v, lim: self._enter(s, p, v, lim, zone),
        )

    def geometry(self, vol: float, *, agreeing: bool) -> tuple[float, float]:
        """`(stop_distance, trail_distance)` in price for this crossing.

        Under `take` both come from the base fields and structure changes
        nothing. Under `stop` a crossing structure agrees with uses
        `agree_stop_vol`/`agree_trail_vol` instead, which default to the base
        values so enabling the policy alone is a no-op.
        """
        if self.on_overlap == "stop" and agreeing:
            return self.config.agree_stop_vol * vol, self.config.agree_trail_vol * vol
        return self.config.stop_vol * vol, self.config.trail_vol * vol

    def agrees(self, side: int) -> bool:
        """Whether structure agrees with the side this crossing proposes.

        **This reports; it does not refuse.** It used to be `confirmed` and it
        gated the trade, which made the structure-confirmed arm a separate
        rule. Now every crossing is taken and this says whether the crossing
        is also the thing the other family would have nominated - the overlap.

        **A trend of 0 is not agreement.** It means "neither direction is
        established yet", so it is counted with the crossings structure did
        not vouch for rather than with the ones it did. Were 0 to read as
        agreement, every bar before the fold warms would be counted as an
        overlap, and the count would be highest exactly where structure says
        least.
        """
        return self.fold.trend == side

    @staticmethod
    def checked_overlap(policy: str) -> str:
        """`policy` if it is one this rule implements, or a `ValueError`.

        Same reason as `checked`: an unhandled name that falls through to the
        default would report numbers under a policy that never ran.
        """
        want = (policy or "").strip().lower()
        if want not in OVERLAPS:
            raise ValueError(
                f"{want!r} is not an overlap policy: {', '.join(OVERLAPS)}. A conviction "
                f"lever that sizes the overlap differently is not implemented - it needs "
                f"the base refit beside it, because a multiplier whose mean is not 1 moves "
                f"the average trade instead of re-weighting within it."
            )
        return want

    @staticmethod
    def checked(mode: str) -> str:
        """`mode` if this nominator can offer it, or a `ValueError` saying why.

        **Every mode is named and an unhandled one raises.** `side_of`'s first
        version let anything that was not `reject` fall through to the `break`
        arm, so `retest` and `flip` were accepted, validated, and ran as
        `break` while reporting cells under their own names - numbers for a
        rule that never ran. Those two need a zone that remembers having been
        broken, `Origin` does not carry that, and a second derivation of
        "broken" would make a `retest` cell here incomparable with the one
        `zones` reports under the same name.
        """
        want = (mode or "").strip().lower()
        if want in NEEDS_HISTORY:
            raise ValueError(
                f"{want!r} needs a zone that remembers having been broken, and a "
                f"displacement origin does not carry that. This rule offers "
                f"{', '.join(MODES)}; `zones` offers all four on Bjorgum levels, "
                f"whose zones track their own breaks."
            )
        if want not in MODES:
            raise ValueError(f"{want!r} is not a mode: {', '.join(MODES)}.")
        return want

    @staticmethod
    def crossing(
        origins: Sequence[Origin],
        inside: dict[int, bool],
        mode: str,
        close: float,
        atr: float,
    ) -> tuple[int, OriginZone | None, dict[int, bool]]:
        """The first zone to read a side, and where price sits in all of them.

        **Pure, with no `self` state**, because every way this goes wrong still
        prints a side; `Actor.config` is not writable from Python either, so a
        version reading `self.config` could not be tested at all.

        A zone's **first** sighting records state and fires nothing: `was` is
        unknown, and reading it as False would let a chain that has just closed
        through where price now sits read `break` on the bar its own origin
        appeared. `zones.py` defaults it to False; this follows production and
        skips.

        **The returned map covers every live zone, not only those scanned
        before the one that fired**, because production returns out of its loop
        and leaves the rest a bar stale - making one zone's state depend on
        whether a different zone fired. Rebuilding also drops zones the
        detector has let go, which it keeps `ORIGIN_KEEP` of per leg over a
        bounded window; an unbounded dict is a slow leak rather than a visible
        one. Nearest leg first, as `Displacement.origins` orders.
        """
        zones = [OriginZone.of(origin, atr) for origin in origins]
        state = {zone.at: zone.bottom <= close <= zone.top for zone in zones}
        for zone in zones:
            was = inside.get(zone.at)
            if was is None:
                continue
            side = side_of(zone, mode, was=was, now=state[zone.at], close=close, seen=False)
            if side:
                return side, zone, state
        return 0, None, state

    @staticmethod
    def reason(mode: str, zone: OriginZone, side: int) -> str:
        """Why this rule acted, in its own words.

        `OriginZone.of` turns an **up** leg into *demand*, so a zone named here
        as supply was left by a down leg. A line that called it the other way
        would read correctly and describe the opposite trade.
        """
        return (
            f"{mode} of a {'supply' if zone.resistance else 'demand'} origin "
            f"{'up' if side > 0 else 'down'}"
        )

    def _dispatch(self, side: int, price: float, vol: float, place) -> None:
        """Route an accepted signal by `config.entry`. See `_entry.py`.

        `place(side, price, vol, limit)` is the rule's own order placement;
        this decides whether it runs now, runs against a limit price, or waits
        for price to come back. An unknown style raises rather than falling
        back to market: a typo that quietly places a different kind of order
        than the operator asked for is worse than a desk that will not start.
        """
        style = self.config.entry
        if style == "edge":
            place(side, price, vol, None)
        elif style == "resting":
            self._rest(side, price, vol, place)
        elif style == "arrival":
            self._waiting.arm(trigger=price, side=side, now=self.clock.timestamp(), vol=vol)
            self.log.info(f"parked {side:+d} at {price:.5f}, waiting for arrival")
        else:
            raise ValueError(f"entry={style!r} is not a mechanism. Known: edge, resting, arrival.")

    def _rest(self, side: int, price: float, vol: float, place) -> None:
        """Leave a limit at the signal price, pushed clear where it must be."""
        stop = price - side * self.config.stop_vol * vol
        tick = self.cache.quote_tick(self.config.instrument_id)
        at = resting_price(
            self.instrument,
            side=side,
            entry=price,
            stop=stop,
            reference=(float(tick.bid_price) + float(tick.ask_price)) / 2.0 if tick else None,
            give_up_when_crowded=bool(self.config.give_up_when_crowded),
        )
        if at is None:
            self.log.info(f"not resting {side:+d}: no room between the venue minimum and the stop")
            refusal(self, rule="origins", why="no_room_to_rest", side=side)
            return
        place(side, at, vol, at)

    def _serve_arrival(self, bar, place) -> bool:
        """Serve a parked wait. True when it was handled and no fresh scan runs.

        Expiry, then arrival, then the witnesses - in that order, so a stale
        trigger cannot fire on the bar it expires.
        """
        wait = self._waiting
        if not wait.armed:
            return False
        side, trigger, vol = wait.side, wait.trigger, wait.vol
        close = float(bar.close)
        if not wait.reached(close, now=self.clock.timestamp()):
            if wait.dropped:
                self.log.info(f"dropped the wait: {wait.dropped}")
                wait.dropped = ""
            return True
        held = confirmed(
            turn=side * (close - trigger) / vol if vol > 0 else 0.0,
            wants_turn=float(self.config.require_turn_vol),
            candle=rejected_at(
                trigger,
                side=side,
                high=float(bar.high),
                low=float(bar.low),
                close=close,
                tolerance=CANDLE_TOLERANCE_VOL * vol,
            ),
            wants_candle=bool(self.config.require_candle),
            needs_both=bool(self.config.needs_both_witnesses),
        )
        if held:
            self.log.info(f"arrived unconfirmed at {trigger:.5f}: {held}")
            return True
        wait.forget("confirmed")
        wait.dropped = ""
        place(side, close, vol, None)
        return True

    def _enter(
        self,
        side: int,
        price: float,
        vol: float,
        limit: float | None = None,
        zone: OriginZone | None = None,
    ) -> None:
        """A market or resting entry and a trailing stop. No target, as production has none.

        The stop is anchored on the bar's close; production anchors it on the
        cached quote's ask for a buy and bid for a sell, and refuses when there
        is no cached quote. The difference is the half-spread, and a bar-fed
        venue fills at this close anyway.

        **The volatility unit arrives as a number, not as the zone.** An
        `arrival` entry fires bars after the crossing that parked it, and the
        `OriginZone` it came from is a reading off a live indicator that has
        moved on by then. `zone` stays for the log line, and is `None` when an
        arrival places.
        """
        reach, trail = self.geometry(vol, agreeing=self.agrees(side))
        qty = quantity_for(self, reach)
        if qty is None:
            refusal(self, rule="origins", why="unsized", side=side, stop=reach)
            return
        where = self.reason(self.mode, zone, side) if zone is not None else f"arrival {side:+d}"
        tags = decision(
            self,
            rule="displacement-zones",
            side=side,
            stop_distance=reach,
            stop_vol=float(self.config.stop_vol),
            mode=self.mode,
            why="structure-agrees" if self.agrees(side) else "structure-alone",
            level=zone.bottom if zone is not None else None,
        )
        if limit is None:
            entry = self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                tags=tags,
            )
        else:
            entry = self.order_factory.limit(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                price=self.instrument.make_price(limit),
                time_in_force=TimeInForce.GTC,
                post_only=True,
                tags=tags,
            )
        stop = price - side * reach
        # **One submission, entry and stop together.** The adapter turns this
        # into a single MT5 request with `sl` on the entry, so the broker holds
        # a stop from the moment it holds an order - a resting limit included.
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        self._trailing.hold(order_id=protect.client_order_id, at=stop, offset=trail, side=side)
        # **The venue holds the floor; this process tightens it.** The old
        # comment here claimed the broker moved the stop whether or not this
        # process was running, citing the $2,552 `statespace-surprise` gap as
        # the reason for it. That was not true on this venue: MT5 has no
        # server-side trailing stop, `adapters/mt5/` has no trailing support at
        # all, and the order shape that claim rested on was being rejected
        # outright. What is true is the floor - the stop is a field on the
        # position, set in the same request as the entry - so the gap is now
        # between the floor and the trail rather than between the fill and any
        # protection whatsoever.
        if zone is None:
            self.log.info(f"{where} at {price}, stop {reach:.5f}")
        else:
            self.log.info(
                f"{where} at {price}, stop {reach:.5f}, "
                f"zone {zone.bottom:.5f}-{zone.top:.5f} rank {zone.rank}"
            )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
