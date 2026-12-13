"""One book's limits, resolved, and the two caps that are its own.

`facts/books.py` holds a book as data: a name, its `(rule, entry)` leaves, a
`plans` plan name and a few named overrides. None of that is a number yet - the
manifest sits in `facts` because `risk` has to be able to read it, and
`facts` may not import `risk` back, so the plan is cited by name down there
and turned into numbers up here.

## Where a book's numbers come from, in order

    the book's own `limits`  ->  its `plan`  ->  the deployment

and the order is the opposite of `plans.py`'s. That file says a plan is a floor
and any `TRADING_*` that is actually set wins over it, which is right for a
*deployment*: there the environment is the operator being more specific than a
named bundle. A book is more specific still - it is a subset of the deployment,
named precisely so it can differ from it. If the environment won here, a
deployment that set `TRADING_RISK_FRACTION` at all would make every book's plan
inert while start-up went on printing it, which is this repository's signature
failure rather than a cautious default.

Two of the four fields fall through to the deployment and two do not, and the
split is not arbitrary. `risk_fraction` and `max_risk_money` are *inputs to an
arithmetic* - `sizing.lots` cannot run without them - so a book that is silent
about them has to be given the deployment's. `max_positions` and
`max_leg_positions` are *caps*, and a cap that defaults to the node-wide value
is a cap that can never be the binding one: `Guard` already refuses on
`max_positions` across everything, so a book inheriting that number would be a
second gate that by construction never fires first. Silent means off, and off
is visible as a zero.

## What this does not measure, and why not

**Not money at risk**, which `risk/exposure.py:18` is explicit is the right
unit - *"Every position here contributes the money it has at risk"* - and
`exposure.measure` is built for. It takes `risk_of[ticket]`, and the only
authority for that number is the `Intent` the opening desk sized the trade
against. `ExitMechanism._held` keeps it, **per strategy**: one desk cannot
supply it for a position another desk opened, and the whole point of a book is
that it spans desks.

The tempting repair is a process-wide register of `position_id -> risk_money`,
written where `exits._decided` already writes the journal row. It is the wrong
one, and specifically: it would read **empty after a restart** while the
Redis-backed cache still held every position, so the book's exposure would
measure zero and the cap would admit freely at exactly the moment a node had
just come back. A guard that goes quiet when its subject moves is worse than no
guard, because it reports success - and `restore-drops-deque-maxlen` is the
note that this desk's restart path really does lose in-memory bounds.

So the two caps here are in the units the **cache alone** can answer, which are
therefore restart-proof: how many positions a book holds, and how one-way they
are across currencies. That is `exposure.leg_vector` - counted in positions and
not in money, deliberately, for the reason its own docstring gives. A
money-weighted per-book cap waits on a register of money at risk that survives
a restart, which is a decision on its own evidence and not a line in this file.
"""

from __future__ import annotations

from dataclasses import dataclass, fields

from ..facts.books import BOOKS
from . import exposure, plans

#: Which `Refusal.gate` each cap declines under.
#:
#: Named constants because a gate string is a join key, not a message: the
#: journal, `report.py` and `diagnostics.py` all group refusals by it, so a cap
#: whose gate was spelled inline would be a column that appeared the day it
#: first fired and could not be found before that.
POSITIONS_GATE = "book-positions"
LEG_GATE = "book-leg"


@dataclass(frozen=True, slots=True)
class Limits:
    """One book's numbers, after the plan and the overrides are resolved.

    Frozen for `Envelope`'s reason: a cap that could be re-tuned mid-session is
    a cap whose refusals cannot be read back, because the journal would hold a
    reason computed against a number nobody can recover.

    **No defaults, like `Envelope` and for the same argument.** A default here
    would put a book's limit in two places - this file and the manifest - with
    nothing to notice when they diverged. There is exactly one way to obtain
    one, which is `limits_of`, and a field added here is a `TypeError` there
    until it is named.
    """

    #: Which book. On the object rather than only in the registry because
    #: every refusal detail names it, and a cap that declines without saying
    #: whose cap it was is a journal row nobody can act on.
    book: str
    risk_fraction: float
    max_risk_money: float
    #: Zero is off, explicitly - see the module docstring on why a cap does not
    #: inherit the deployment's number.
    max_positions: int
    max_leg_positions: int


def limits_of(
    book: str,
    *,
    risk_fraction: float,
    max_risk_money: float,
) -> Limits | None:
    """What `book` sizes and caps at, or `None` for no book.

    `None` and not a `Limits` carrying the deployment's own numbers, because
    the two are different states and only the caller knows what it was about to
    do with the difference: an unbooked desk must take exactly the path it took
    before books existed, to the cent, and a `Limits` that merely *happened* to
    agree would make that an arithmetic coincidence rather than a branch
    anybody can read.

    **The deployment's two numbers are arguments, not a `Settings` read**, both
    because `risk` may not import the layer that owns a `Settings` and because
    it makes this a pure function of what it is handed.

    **Deliberately not cached.** It runs once per sizing decision, and what it
    does is a dict lookup, at most one `plans.get` and four scans of a tuple of
    at most four pairs - cheaper than the cache key would be to hash. A cache
    here would also be keyed on a *mutable* registry: `BOOKS` is a plain dict
    and the suite registers books into it with `monkeypatch.setitem`, so the
    first cached answer would outlive the book it was computed from and a limit
    would read as whatever a previous test had set.
    """
    if not book:
        return None
    found = BOOKS.get(book)
    if found is None:
        raise ValueError(
            f"no book named {book}, so its limits cannot be resolved. "
            f"Known: {', '.join(sorted(BOOKS))}."
        )
    plan = plans.get(found.plan) if found.plan else None
    return Limits(
        book=book,
        risk_fraction=found.limit("risk_fraction", plan.risk_fraction if plan else risk_fraction),
        max_risk_money=found.limit(
            "max_risk_money", plan.max_risk_money if plan else max_risk_money
        ),
        # A cap, so silence is off rather than the deployment's number. See the
        # module docstring: inheriting `Guard`'s own `max_positions` would be a
        # second gate that could never be the one that fires.
        max_positions=int(found.limit("max_positions", plan.max_positions if plan else 0)),
        # No plan carries this one - a currency concentration is a property of
        # a *set* of edges, and a plan predates books. Only an override sets it.
        max_leg_positions=int(found.limit("max_leg_positions", 0)),
    )


def breach(
    limits: Limits | None,
    held: tuple[tuple[str, int], ...],
    *,
    feed: str,
    sign: int,
) -> tuple[str, str]:
    """`(gate, detail)` if this book may not take the trade, else `("", "")`.

    `held` is the book's **own** open positions as the `(feed, sign)` pairs
    `exposure.leg_vector` reads, and the trade under consideration is not among
    them: `desk._already_held` has already refused an instrument anybody holds,
    so a new position is always a new instrument. Both caps are therefore
    checked against `held` plus one.

    A pair rather than a `Refusal`, because `Refusal` lives in `facts.models`
    and carries a feed this function has no business filling in - and because
    the caller is the one place that knows whether a refusal here should be
    journalled as a decline or raised. The gate names are module constants for
    the same reason a magic number is: they are join keys.

    Checked in the order a reader would ask them - how many, then how one-way -
    and the first breach returns, so a refusal names one number and not a list.
    """
    if limits is None:
        return ("", "")
    if limits.max_positions > 0 and len(held) >= limits.max_positions:
        return (
            POSITIONS_GATE,
            f"book {limits.book} holds {len(held)} of {limits.max_positions}",
        )
    if limits.max_leg_positions > 0:
        vector = exposure.leg_vector((*held, (feed, 1 if sign >= 0 else -1)))
        if vector:
            currency = max(vector, key=lambda name: abs(vector[name]))
            worst = abs(vector[currency])
            if worst > limits.max_leg_positions:
                return (
                    LEG_GATE,
                    f"book {limits.book} would be {worst:.0f} one way on {currency}, "
                    f"over {limits.max_leg_positions}",
                )
    return ("", "")


def bookable() -> tuple[str, ...]:
    """The `BOOKABLE` fields `limits_of` actually resolves into a number.

    Read off `Limits` rather than off `BOOKABLE`, which is the whole point:
    returning `sorted(BOOKABLE)` would make `tests/test_booked.py`'s join
    compare a list against itself and pass whatever either side said. `book` is
    dropped because it is the name, not a limit.

    A name in `BOOKABLE` missing from here is a limit a book can set and
    nothing applies, which is the one failure
    `quant-research/research/prod/specs/books-architecture.md` says makes this
    work pointless even if everything else is right. A name here missing from
    `BOOKABLE` is the mirror: a number resolved from an override no book is
    allowed to write.
    """
    return tuple(sorted(field.name for field in fields(Limits) if field.name != "book"))
