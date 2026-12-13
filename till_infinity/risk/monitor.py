"""The whole book as one position: closes no single rule can ask for.

Every other close-or-hold decision on this desk belongs to the rule that
opened the position - a trailing stop, a target, a time stop - and each of them
sees exactly one position. Under `OmsType.HEDGING` (`docs/oms-type.md`) every
entry **is** its own position with its own id, so "the position in EURUSD" does
not exist: there are several, opened by different rules, possibly on opposite
sides, and no rule can see the others. This is the view that can. It reads the
open book, names the positions to close regardless of what opened them, and
says in words what it left alone.

**Two aggregates, and each is here because a per-position exit cannot reach
it.**

* **Offsetting volume on one instrument.** A long and a short held together
  have a settled outcome - whatever one leg gains the other loses at the same
  price - and the account goes on paying financing on both legs, because swap
  does not cancel in a long/short basket (`facts/swap.py`). Each leg's own stop
  sees a live position with a live stop and cannot know the pair is dead
  weight.
* **How one-way the book is on a currency leg.** `exposure.py` decomposes a
  book into the currencies behind it and `guard.allows` refuses a *new* trade
  that would crowd one. Nothing reduces a book already over: several rules
  firing on one bar open the breach with no trade left to refuse, and a restart
  loses the per-ticket money-at-risk register the pre-trade check reads, so
  that gate admits freely at exactly the moment a node has come back.
  `booked.py` records why the register cannot be made restart-proof, and this
  module takes its conclusion - **count positions, not money** - for the same
  reason: it is the unit the cache alone can answer.

**What is deliberately not here.** The book's floating total - a basket stop, a
give-back, a take - is `guard.Guard.basket`, acted on by `risk/basket.py`.
Repeating it would be two homes for one threshold and two components closing
the same book. And two positions on *different* instruments that merely share a
currency leg are not offsetting: long EURUSD against short GBPUSD is a cross
position, which `exposure.py` names as the only kind of position that consumes
a different budget. Netting those away would close a trade the book
deliberately holds.

**Close or hold, never add.** Every scaler in `sizing.py` clamps at one, and a
monitor able to enlarge a position would be the first thing here that could.
"Reduce" needs no third verb either: on a hedging account a book is reduced by
closing named positions, because an opposite order opens a second position
rather than netting the first.

## Plain rows rather than a protocol

`sizing.Sizable`, `exposure.Held` and `swap.Financed` name what they read off
an object the layer above already holds, and that is the right shape when the
members mean the same thing everywhere. Here they do not. A Nautilus
`Position` carries `instrument_id` and `ts_opened` in **nanoseconds**; the MT5
`Position` carries a broker `symbol` and `opened` in **seconds**; the two side
enumerations are different types and only one of them has a sign. A structural
protocol would catch a rename and not a changed unit, which is the limit
`guard.Conditions` already documents - so the conversion is one function in the
layer that knows both, and the contract here is the `Open` row below.

That layer is `node/`, which also has the instrument-to-feed mapping the leg
rule needs: `exposure.LEGS` is keyed on feed names and the derivation lives in
`adapters/mt5/symbols.feed_of`, which this package may not import. The whole
book's floating total needs no such mapping, which is why `risk/basket.py`
could keep its own cache read and this cannot.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass

from till_infinity.utils import effects

from . import exposure

#: Which rule asked for a close. Constants because a gate string is a join key
#: and not a message - the note this produces is grouped by it, exactly as
#: `booked.POSITIONS_GATE` is grouped on by the journal and the readouts.
OFFSET_GATE = "monitor-offset"
LEG_GATE = "monitor-leg"

#: Relative tolerance on "the two sides match". A volume is a sum of lot steps,
#: so three 0.01 lots do not add to exactly 0.03 and an equality test would
#: read a matched pair as a partial one.
MATCHED = 1e-9

#: Both rules off, re-declared from the limits in `Watch.__post_init__`. A gate
#: that is switched on and closes nothing looks exactly like a gate that does
#: not work, which is what `utils/effects.py` exists to tell apart. The names
#: are written as literals at both the declaration and the firing because
#: `test_effects` pairs the two by parsing the literal argument.
effects.declare("trading.monitor_offset", enabled=False)
effects.declare("trading.monitor_leg", enabled=False)


@dataclass(frozen=True, slots=True)
class Open:
    """One open position, as a cumulative review reads it. Six members."""

    #: What a close has to name. Opaque here: a key and a label, never parsed.
    handle: str
    #: The rule that opened it, so the close can be routed back to its owner.
    #: An exit submitted by anything else stops the position's own id naming
    #: what opened *and* closed it, which is the carve-up `basket.py` keeps.
    owner: str
    #: The instrument, keyed the way `exposure.LEGS` keys it.
    feed: str
    #: +1 long, -1 short. An int and not a side enum: the two position objects
    #: this desk has carry two different enumerations, and the sign is the only
    #: part of either that this reads.
    sign: int
    #: Volume held, in the venue's own units. Only ever compared against
    #: another volume on the same instrument, so the unit never has to be known.
    size: float
    #: Epoch seconds at which it opened. Zero means the venue did not say, and
    #: is read as **old** rather than as new: a monitor that goes quiet when it
    #: cannot date a position would report success while holding the book it
    #: was meant to reduce.
    opened: float = 0.0


@dataclass(frozen=True, slots=True)
class Watch:
    """The monitor's two numbers, each off at zero.

    **No defaults, for `Envelope`'s reason.** A default here would put the
    number in two places with nothing to notice when they diverged; there is
    one way to obtain a `Watch`, and a field added here is a `TypeError` at the
    projection until the projection names it.

    Frozen for the same reason the envelope is: a limit that could be re-tuned
    mid-session is a limit whose closes cannot be read back, because the record
    would hold a reason computed against a number nobody can recover.
    """

    #: How long an offsetting pair must have stood before its legs are closed,
    #: in seconds. Zero is off. A positive value is patience and not a
    #: threshold on anything measured: two rules that disagree within the same
    #: bar often resolve it themselves, and closing instantly would have the
    #: monitor fighting the rules on every look.
    offset_age_s: float
    #: The most positions the open book may hold one way on a single currency
    #: leg. Zero is off. Counted in positions, not money - see the module
    #: docstring and `booked.py`.
    max_leg_positions: int

    def __post_init__(self) -> None:
        """Say what the limits switched on, where the limits arrive.

        `Guard.__post_init__` does this for the same reason: construction is
        the earliest point the configured value is known, and declaring at the
        line that reads the flag would report nothing until the first look.
        """
        effects.declare("trading.monitor_offset", enabled=self.offset_age_s > 0)
        effects.declare("trading.monitor_leg", enabled=self.max_leg_positions > 0)

    @property
    def watching(self) -> bool:
        """True when either rule is on, so a caller can skip wiring the rest."""
        return self.offset_age_s > 0 or self.max_leg_positions > 0


@dataclass(frozen=True, slots=True)
class Close:
    """One position the book as a whole wants closed."""

    handle: str
    owner: str
    feed: str
    #: Which rule asked. One of the two module constants.
    gate: str
    #: The aggregate quantity that asked for it, in words. The only place the
    #: cumulative reason exists: the position's own rule has no record of it.
    detail: str


@dataclass(frozen=True, slots=True)
class Review:
    """What the book, taken as one, says about each of its positions."""

    #: The positions to close, in the order they were decided.
    closes: tuple[Close, ...]
    #: How many positions were left open. A hold is a decision and nothing
    #: else on this desk records one.
    held: int
    #: Aggregates a rule saw and did not act on - an offset it is still being
    #: patient with, or one whole tickets cannot unwind. The reason this is a
    #: monitor and not only an exit: the state is worth recording before any
    #: threshold is set.
    spared: tuple[str, ...]
    #: The book as it was judged, in one line.
    book: str

    @property
    def quiet(self) -> bool:
        """True when there is nothing to close and nothing to report."""
        return not self.closes and not self.spared


def _age(row: Open, now: float) -> float:
    """Seconds this position has been open. Unknown reads as infinitely old."""
    return now - row.opened if row.opened > 0 else math.inf


def _feeds(rows: Sequence[Open]) -> list[str]:
    """The instruments in the book, first-seen order, so a review is stable."""
    return list(dict.fromkeys(row.feed for row in rows))


def _loads(row: Open, currency: str, leg: float) -> bool:
    """Whether closing this position would reduce a leg standing at `leg`.

    Asked through `exposure.leg_vector` on the single position rather than
    re-deriving the base/quote convention here, so there is one place that
    knows a long of the base is short the quote.
    """
    share = exposure.leg_vector(((row.feed, row.sign),)).get(currency, 0.0)
    return share * leg > 0


def _offsets(rows: Sequence[Open], limits: Watch, now: float) -> tuple[list[Close], list[str]]:
    """Closes for instruments the book holds both ways, and what was spared.

    **Only an exact offset is closed**, and that is the substantive choice. A
    partial one - long 1.0 against short 0.3 - cannot be unwound with whole
    tickets without moving the net exposure *up*: closing the short alone takes
    the book from 0.7 long to 1.0 long, which is the one thing a reduction-only
    monitor must not do. So an unequal pair is reported and held, which is the
    state an operator needs to see; closing by ticket to a target volume is a
    manual flatten and stays one.
    """
    closes: list[Close] = []
    spared: list[str] = []
    for feed in _feeds(rows):
        legs = [row for row in rows if row.feed == feed]
        longs = [row.size for row in legs if row.sign > 0]
        shorts = [row.size for row in legs if row.sign < 0]
        if not longs or not shorts:
            continue
        held_long, held_short = sum(longs), sum(shorts)
        if not math.isclose(held_long, held_short, rel_tol=MATCHED, abs_tol=0.0):
            spared.append(
                f"{feed} holds {held_long:g} long against {held_short:g} short, which whole "
                f"tickets cannot unwind without adding exposure"
            )
            continue
        youngest = min(_age(row, now) for row in legs)
        if limits.offset_age_s <= 0:
            spared.append(
                f"{feed} is flat on {held_long:g} either way and paying both swaps - "
                f"the offset rule is off"
            )
            continue
        if youngest < limits.offset_age_s:
            spared.append(
                f"{feed} is flat on {held_long:g} either way, {youngest:.0f}s old - "
                f"waiting {limits.offset_age_s:.0f}s for the rules to resolve it"
            )
            continue
        detail = (
            f"{len(legs)} position(s) on {feed} offset to flat at {held_long:g} either way: "
            f"the outcome is settled and both legs pay financing"
        )
        effects.fired("trading.monitor_offset")
        closes.extend(
            Close(handle=row.handle, owner=row.owner, feed=feed, gate=OFFSET_GATE, detail=detail)
            for row in legs
        )
    return closes, spared


def _crowding(rows: Sequence[Open], limit: int, now: float) -> list[Close]:
    """Closes that bring the worst currency leg back inside `limit`.

    One position at a time, re-measuring the whole book after each, because
    closing a position changes every leg it touched: taking a short GBPUSD off
    a book that was long EURUSD leaves the dollar leg *more* one-way than it
    was. Re-deriving the worst leg each round is what keeps the answer the one
    the limit is written about.

    **Oldest first among the positions that would reduce the leg**, which is a
    tie-break and not an edge claim. Every position counts one against a leg,
    so nothing distinguishes them on the quantity being limited; choosing by
    floating P&L instead would be a direction model deciding a risk question.
    """
    closes: list[Close] = []
    standing = list(rows)
    while limit > 0:
        vector = exposure.leg_vector(tuple((row.feed, row.sign) for row in standing))
        if not vector:
            return closes
        currency = max(vector, key=lambda name: abs(vector[name]))
        leg = vector[currency]
        if abs(leg) <= limit:
            return closes
        candidates = [row for row in standing if _loads(row, currency, leg)]
        if not candidates:
            # Unreachable while the leg is non-zero, and returned rather than
            # asserted: a monitor that raised inside a look would take the
            # whole actor down over a book it could merely not improve.
            return closes
        oldest = max(candidates, key=lambda row: _age(row, now))
        standing.remove(oldest)
        effects.fired("trading.monitor_leg")
        closes.append(
            Close(
                handle=oldest.handle,
                owner=oldest.owner,
                feed=oldest.feed,
                gate=LEG_GATE,
                detail=(
                    f"the book is {abs(leg):.0f} position(s) one way on {currency}, "
                    f"over the {limit} it allows"
                ),
            )
        )
    return closes


def _one_line(rows: Sequence[Open], limits: Watch) -> str:
    """The book as judged, for the record a hold would otherwise not leave."""
    if not rows:
        return "no open positions"
    vector = exposure.leg_vector(tuple((row.feed, row.sign) for row in rows))
    worst = ""
    if vector:
        currency = max(vector, key=lambda name: abs(vector[name]))
        worst = f", worst leg {currency} {vector[currency]:+.0f} of {limits.max_leg_positions}"
    return f"{len(rows)} open on {len(_feeds(rows))} instrument(s){worst}"


def review(book: Sequence[Open], limits: Watch, *, now: float | None = None) -> Review:
    """Which of these positions the book as a whole wants closed, and why.

    Pure, and takes the book rather than reading one: the same constraint that
    made `basket.judge` a method over a list. A position with no instrument or
    no direction is dropped first - a flat position is not a short one, and
    inventing a side for it would put a close on the wrong half of a book.

    The offset rule runs first and the crowding rule judges what survives it,
    so a leg already being reduced by an offset close is not reduced twice. No
    position is named twice, which is the property a caller submitting one
    close per name depends on.
    """
    at = time.time() if now is None else now
    rows = [row for row in book if row.feed and row.sign]
    closes, spared = _offsets(rows, limits, at)
    taken = {close.handle for close in closes}
    closes.extend(
        _crowding([row for row in rows if row.handle not in taken], limits.max_leg_positions, at)
    )
    return Review(
        closes=tuple(closes),
        held=len(rows) - len({close.handle for close in closes}),
        spared=tuple(spared),
        book=_one_line(rows, limits),
    )


__all__ = [
    "LEG_GATE",
    "MATCHED",
    "OFFSET_GATE",
    "Close",
    "Open",
    "Review",
    "Watch",
    "review",
]
