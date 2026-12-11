"""The three ways an accepted signal reaches the venue.

`strategies_old/entries.py` carved these out of one object into three Nautilus
strategies - `EdgeEntry`, `RestingEntry`, `ArrivalEntry` - each a `Desk`
subclass with its own `place`. **The ported rules collapsed that back to one**:
every rule here decides in `on_bar` and places in `_enter`, and `_enter` goes
straight to `order_factory.bracket()`, which is `edge` and nothing else. So the
new path can run seven desks where `leaves.py` runs fifteen, and four rules -
`bands`, `zones`, `smc-zones`, `displacement-zones` - lost two styles each.

This module is the placement half, in the shape `_sizing.py` established:
functions the rule calls, taking what they need and returning a number or a
decision, so the arithmetic is testable without a node, a venue or a clock.

**`edge` needs nothing from here.** It is a market order, which is what every
rule already does, and the reason `TRADING_ENTRIES` defaults to it: the other
two depend on a venue minimum and on bars respectively, and a default that
quietly needs more than the simplest case fails on the simplest venue.

## Why `arrival` is smaller here than it was

The old `ArrivalEntry` parked a **payload** and re-asked the rule when price
arrived, because `Desk.decide` was driven by proposals: without re-asking, a
setup that had stopped being worth taking would be filled on arrival anyway.
A rule here re-decides on every bar already, so "re-asked, not resurrected"
is the default rather than a mechanism. What is left to carry is the part that
is genuinely extra: the trigger, the deadline, and the witness.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: How long a parked signal lives, in hours. **A resting order with no
#: deadline is a trade taken on information that has gone stale**, and the
#: same is true of a trigger nobody ever cancels.
WINDOW_HOURS = 4.0

#: How close to the level a wick must come to count as a rejection, in
#: volatility units. From `ArrivalEntryConfig.candle_tolerance_vol`.
CANDLE_TOLERANCE_VOL = 0.1


def venue_room(instrument: object) -> float:
    """How far a pending order must sit from the market, in price.

    Nautilus does not model a venue's stops level, so this reads the
    instrument's own `info` where the adapter put it. **Zero means no
    constraint, which is the right default**: inventing a distance would push
    every rest out on venues that do not ask for one.

    Measured on the live desk, this is not a rounding detail. Volatility 100
    Index reports **138 points at a point of 0.01**, so the venue wants 1.38
    while a 0.50v edge asked for 0.23 - and four of six rests in an hour came
    back `Invalid price`, with the desk waiting in process for a price it had
    no order to catch.
    """
    info = getattr(instrument, "info", None) or {}
    points = float(info.get("stops_level") or 0.0)
    return points * float(getattr(instrument, "price_increment", 0.0) or 0.0)


def resting_price(
    instrument: object,
    *,
    side: int,
    entry: float,
    stop: float,
    reference: float | None,
    give_up_when_crowded: bool = True,
) -> float | None:
    """Where to leave the limit, or `None` to keep the wait in process.

    `side` is +1 for a buy and -1 for a sell, the convention the rules here
    use. Returns `entry` untouched when the venue asks for nothing or the
    price already clears it.

    **Pushing out costs nothing if it fills** and makes filling less likely,
    which is the trade the edge was already making. What it must not do is
    walk the entry through its own stop: the stop does not move with it, so a
    limit on the far side of its stop opens a trade that is already beaten.
    Where there is no room, the venue-side order is given up rather than sent
    to be refused - `give_up_when_crowded=False` keeps the unpushed price
    instead, which is the in-process fallback and was the whole mechanism
    before resting existed.
    """
    if side not in (1, -1):
        raise ValueError(f"side={side!r}: a resting price needs +1 or -1")
    room = venue_room(instrument)
    if room <= 0.0:
        return entry
    if reference is None or abs(entry - reference) >= room:
        return entry
    pushed = entry - side * room
    if (pushed - stop) * side <= 0:
        return None if give_up_when_crowded else entry
    return pushed


@dataclass(slots=True)
class Arrival:
    """A level the rule is waiting for price to come back to.

    Three states, and the middle one is the point: nothing armed, armed and
    waiting, or reached. `reached` does not decide anything - the rule's own
    `on_bar` does that on the bar it returns True, which is what keeps the
    decision fresh.

    **The deadline is not optional.** A trigger with no expiry turns a signal
    into a standing order on information that has gone stale, and the old
    mechanism carried `window_hours` for exactly this.
    """

    #: Price the signal is waiting for, 0.0 when nothing is armed.
    trigger: float = 0.0
    #: +1 for a buy, -1 for a sell. 0 when nothing is armed.
    side: int = 0
    #: Unix seconds the wait expires at.
    until: float = 0.0
    #: Why the last wait ended, for the rule to count. Read and cleared.
    dropped: str = ""
    #: Volatility at arming, so a witness can be measured in the same units
    #: the trigger was chosen in.
    vol: float = field(default=0.0)

    @property
    def armed(self) -> bool:
        return self.side != 0

    def arm(self, *, trigger: float, side: int, now: float, vol: float = 0.0) -> None:
        """Wait for `trigger`. Re-arming replaces the previous wait."""
        if side not in (1, -1):
            raise ValueError(f"side={side!r}: arming needs +1 or -1")
        self.trigger, self.side, self.vol = trigger, side, vol
        self.until = now + WINDOW_HOURS * 3600.0

    def forget(self, why: str) -> None:
        """Drop the wait, recording why for the rule to count."""
        self.trigger = 0.0
        self.side = 0
        self.until = 0.0
        self.vol = 0.0
        self.dropped = why

    def reached(self, price: float, *, now: float) -> bool:
        """Has price come to the level, with the wait still alive?

        Expiry is checked first and drops the wait, so a stale trigger cannot
        fire on the bar it expires.
        """
        if not self.armed:
            return False
        if now >= self.until:
            self.forget("the window expired")
            return False
        return (price - self.trigger) * self.side <= 0


@dataclass(slots=True)
class Pending:
    """A protective stop waiting for the entry that justifies it to fill.

    **A resting limit cannot carry its stop beside it.** The stop is
    `reduce_only`, there is no position until the limit fills, and a venue
    rejects a reduce-only order against a flat book - so a rule that protects
    with a separate `trailing_stop_market` rather than a bracket has to hold
    the stop back until `on_order_filled`.

    `entries.py` recorded this as the fallback for a venue that cannot bracket,
    with `EdgeEntryConfig.bracket=False` selecting it. Here it is not a choice
    but a consequence of the style: `edge` fills immediately so its stop can go
    in the same breath, and `resting` cannot.

    This is the window `Trader._protect` used to leave open, and it is narrower
    here only because the fill arrives as an event rather than as a poll. It is
    still a window: a fill and a crash between it and the stop leaves a naked
    position, which is what `orphans-need-a-manual-flatten` is about.
    """

    #: Where the stop goes once there is something to protect.
    trigger: float = 0.0
    #: Trailing distance in price.
    offset: float = 0.0
    #: +1 if the entry was a buy, so the stop is a sell. 0 when nothing waits.
    side: int = 0

    @property
    def armed(self) -> bool:
        return self.side != 0

    def hold(self, *, trigger: float, offset: float, side: int) -> None:
        if side not in (1, -1):
            raise ValueError(f"side={side!r}: holding a stop needs +1 or -1")
        self.trigger, self.offset, self.side = trigger, offset, side

    def take(self) -> tuple[float, float, int] | None:
        """Read the held stop once and forget it.

        Read-and-clear rather than read-then-clear-later, because a second
        fill - a partial, or a re-quote that filled twice - would otherwise
        submit a second stop for a position that has one.
        """
        if not self.armed:
            return None
        out = (self.trigger, self.offset, self.side)
        self.trigger = self.offset = 0.0
        self.side = 0
        return out


def rejected_at(
    level: float,
    *,
    side: int,
    high: float,
    low: float,
    close: float,
    tolerance: float,
) -> bool:
    """Did this bar come to the level and close away from it?

    The candle witness from `ArrivalEntry._candle_at`. A buy wants a bar whose
    low reached down to the level and whose close came back up above it; a sell
    the mirror. `tolerance` is how close the wick must come, in price, and
    `CANDLE_TOLERANCE_VOL` is the multiple of volatility the old mechanism
    used for it.

    **A level merely touched is not one that rejected it**, which is why the
    close is tested and not only the wick.
    """
    if side == 1:
        return low <= level + tolerance and close > level
    if side == -1:
        return high >= level - tolerance and close < level
    raise ValueError(f"side={side!r}: a rejection needs +1 or -1")


def confirmed(
    *,
    turn: float,
    wants_turn: float,
    candle: bool,
    wants_candle: bool,
    needs_both: bool,
) -> str:
    """ "" when the arrival is confirmed, else why it is not.

    `turn` is oriented pressure in volatility units, already signed for the
    side. Either witness will do unless `needs_both`: **the disjunction is
    right for a scalp and the conjunction for a swing.** A scalp cannot wait
    four hours for a bar to close and would otherwise refuse a clean fast
    turn for having no candle yet; a swing has the time, and an origin price
    merely touched is not one that rejected it.

    Asking for neither witness confirms, which is what makes `arrival` usable
    as a pure trigger.
    """
    asks_turn = wants_turn > 0.0
    if not (asks_turn or wants_candle):
        return ""
    held: list[str] = []
    if asks_turn:
        if turn >= wants_turn:
            if not needs_both:
                return ""
        else:
            held.append(f"turned {turn:.2f}v, wanted {wants_turn:.2f}v")
    if wants_candle:
        if candle:
            if not needs_both:
                return ""
        else:
            held.append("no candle rejected the level")
    return "; ".join(held) if held else ""
