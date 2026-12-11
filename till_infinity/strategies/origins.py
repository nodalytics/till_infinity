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
reason, so the protection is a trailing stop and nothing else - which is also
why this rule cannot use `order_factory.bracket()` and uses
`trailing_stop_market()` directly.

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
from nautilus_trader.model.enums import OrderSide, TimeInForce, TrailingOffsetType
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

from ._sizing import quantity_for

#: The readings this nominator can offer, out of `crossing.MODES`. `reject` is
#: the reversal and `break` the continuation.
MODES: tuple[str, ...] = ("reject", "break")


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
    #: What nominates a zone: the `Displacement` window and its chain.
    #: **`smc-zones` is this rule with `confirms=True`.** Not a second file:
    #: the zone, the nominator and the crossing are identical, and the only
    #: difference is that the leg which left the zone must also have broken
    #: structure in that direction. Two files would have been two rules whose
    #: zones are the same object - which is
    #: `smc-primitives-overlap-and-are-closed`, where a range engulf satisfied
    #: Candle Range Theory on 0.706 of engulfing bars *by construction*. One
    #: flag keeps the comparison honest, because the two arms differ in
    #: exactly one condition and nothing else.
    confirms: bool = False
    #: Swing reach for the confirming fold. Unused when `confirms` is False.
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
        self.fold = Fold(reach=config.reach) if config.confirms else None
        self.instrument = None
        #: Whether price was inside each live zone on the previous bar, keyed
        #: by the origin's close time.
        self.inside: dict[int, bool] = {}
        #: The side last proposed, so an opposing signal closes what the
        #: previous one opened. Without it the only exit is the stop and the
        #: win rate is 0.00 by construction - what the first run of the Bjorgum
        #: rule measured on all 15 of its `break` positions.
        self.standing = 0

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
        if self.fold is not None:
            # Folded on every bar, including the ones that produce no
            # crossing: a structure reading that only advanced on signal bars
            # would answer about a different series than the one it names.
            self.fold.update(float(bar.high), float(bar.low), float(bar.close))
        if not self.displacement.initialized:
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

        if not self.confirmed(side):
            # **Refused before the standing side moves.** A crossing this arm
            # will not trade must not change what the next one thinks it
            # reverses, or the two arms would exit on different bars while
            # claiming to differ only in their entries.
            self.log.info(f"{self.reason(self.mode, zone, side)}, declined: unconfirmed")
            return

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
        self._enter(side, zone, float(bar.close))

    def confirmed(self, side: int) -> bool:
        """Whether structure agrees with the side this crossing proposes.

        **A trend of 0 refuses rather than passes.** It means "neither
        direction is established yet", and the claim the confirming arm rests
        on is that the higher-level bias is what makes the conjunction worth
        taking - so an absent bias is an absent reason, not a free pass. This
        is also what makes the arm a real filter: were 0 a pass, the two arms
        would agree on every bar before the fold warms, and the comparison
        would be diluted by exactly the bars the filter says least about.
        """
        if self.fold is None:
            return True
        return self.fold.trend == side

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

    def _enter(self, side: int, zone: OriginZone, price: float) -> None:
        """A market entry and a trailing stop. No target, as production has none.

        The stop is anchored on the bar's close; production anchors it on the
        cached quote's ask for a buy and bid for a sell, and refuses when there
        is no cached quote. The difference is the half-spread, and a bar-fed
        venue fills at this close anyway.
        """
        reach = self.config.stop_vol * zone.atr
        qty = quantity_for(self, reach)
        if qty is None:
            return
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
        )
        self.submit_order(entry)
        # **The stop trails at the venue.** The broker moves it whether or not
        # this process is running, whether or not a tick arrived and whether or
        # not a `modify_order` was accepted - and that gap is where
        # `statespace-surprise` lost $2,552.
        protect = self.order_factory.trailing_stop_market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
            quantity=qty,
            trailing_offset=Decimal(str(self.config.trail_vol * zone.atr)),
            trailing_offset_type=TrailingOffsetType.PRICE,
            trigger_price=self.instrument.make_price(price - side * reach),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
        )
        self.submit_order(protect)
        self.log.info(
            f"{self.reason(self.mode, zone, side)} at {price}, stop {reach:.5f}, "
            f"zone {zone.bottom:.5f}-{zone.top:.5f} rank {zone.rank}"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
