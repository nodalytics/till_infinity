"""What the venue holds, as the numbers `risk/` sizes from.

**Nothing set `Intent.volume`.** `risk/sizing.lots` has been right since the
desk was a service, `Profile.multipliers` returns nine named reductions, and
`scaling.crowding` prices a shared currency leg - and on the Nautilus path none
of the three had a caller. A 5,136-bar replay accepted 25 intents and refused
all 25 at `(desk):zero-volume`, which is what a desk looks like when every gate
works and nobody does the arithmetic.

Three wires were missing, for three different reasons.

**The volume.** `Surprise.decide` reads it off the proposal's features, with a
comment saying the sizer put it there. No sizer ran, and none could: statespace
publishes a reading, not a size, and sizing needs the account's equity - a fact
about the venue that a producer reading bars never sees. So the step belongs
after the decision and before the order, which is `Desk.consider`, and it
belongs there once rather than in each of the three entry mechanisms.

**The spec.** `Desk._spec` built a `SymbolSpec` from the Nautilus instrument
and left `tick_value` on its dataclass default of 1.0. That is the worst
available failure, because 1.0 is *correct* for a standard lot of nearly every
dollar-quoted instrument this desk trades - 100,000 units at a 0.00001 tick, or
100 ounces of gold at 0.01 - and wrong for a yen pair, wrong for a synthetic,
and wrong for anything priced in a currency the account is not held in. A
sizing bug that is right on the majors is a sizing bug that ships. `stops_level`
and `tradable` were left on their defaults for the same reason, so two of the
three gates in `Desk._undealable` could not fire either.

**The book.** `scaling.crowding` wants `(feed, sign)` per open position, and
`Profile.multipliers` dug those out of whatever it was handed with
`getattr(p, "feed", "")`. A Nautilus `Position` carries an `instrument_id` and
a signed quantity and has no `feed` at all, so that expression discarded every
position and the crowding multiplier read 1.0 against a full book. It now takes
the pairs, and this module builds them: the one place that knows both how
Nautilus names an instrument and how this desk names a feed.

## Why this is its own module and not four methods on `Desk`

Because all four are worth testing without a running kernel. A `Strategy`
cannot be instantiated without a `TradingNode` or a `BacktestEngine` around it,
which is how `_spec`'s missing tick value survived: the only assertions anybody
could cheaply write were about the strategy's gates, and the arithmetic
underneath them was reachable only through a node nobody stood up in a test.
These are plain functions over a Nautilus instrument, a sequence of positions
and an intent, so the arithmetic is assertable on its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from nautilus_trader.model.position import Position

from ..adapters.mt5.symbols import SymbolSpec, feed_of, feed_of_symbol, spec_of  # noqa: F401
from ..facts.models import Intent, Refusal
from ..risk import booked as booking
from ..risk import scaling, sizing

#: MT5 `trade_mode` values that mean an order cannot be opened:
#: `SYMBOL_TRADE_MODE_DISABLED` and `SYMBOL_TRADE_MODE_CLOSEONLY`.
#:
#: `LONGONLY` and `SHORTONLY` are **not** here, and that is a known gap rather
#: than a decision: they are tradable, so refusing them outright would drop an
#: instrument the desk can trade one way - but nothing below carries the
#: restriction, so a short on a long-only instrument reaches the venue and is
#: rejected there. `SymbolSpec` has no field for a one-sided instrument; adding
#: one belongs with the entry and exit asymmetry rather than here.


def book_of(positions: Iterable[Position]) -> tuple[tuple[str, int], ...]:
    """Open positions as the `(feed, sign)` pairs `scaling.crowding` reads.

    `signed_qty` rather than `side`, because it answers the question directly:
    Nautilus's `PositionSide` is an enum with no sign on it, and mapping it
    would be a third place that has to agree about which way `LONG` is.

    A flat position is dropped. The cache can hold one briefly after a close,
    and counting it would crowd a leg nobody is on.
    """
    found = []
    for position in positions:
        quantity = float(getattr(position, "signed_qty", 0.0) or 0.0)
        if quantity == 0.0:
            continue
        found.append((feed_of(position.instrument_id), 1 if quantity > 0 else -1))
    return tuple(found)


def leaf_of(strategy_id: Any) -> tuple[str, str]:
    """The `(rule, entry)` a position's `strategy_id` belongs to, or `("", "")`.

    Nautilus derives `strategy_id` as `ClassName-tag`, and `node/desks._tag`
    guarantees no hyphen inside the tag - so the class name is everything
    before the first one. That class is a leaf, and `leaves.LEAVES` is keyed by
    the pair.

    **The class name and not the tag's checksum.** The tag carries
    `crc32(rule) % 997`, which would also identify the rule, but inverting a
    checksum to recover a name is a lookup that fails silently on a collision
    and the class name is already unambiguous.

    **The pair and not just the rule**, because a book is a set of leaves
    rather than a set of rules: two books may share `zones` while only one of
    them runs `zones/arrival`, so attributing a position by rule alone would
    put it in both. `rule_of` is this with the entry dropped, which is all
    `by_agreement` ever needed.

    Imported inside the function because `leaves` imports the rule modules and
    several of those import this one.
    """
    from .leaves import LEAVES

    name = str(strategy_id).split("-", 1)[0]
    for leaf_key, leaf in LEAVES.items():
        if leaf.__name__ == name:
            return leaf_key
    return ("", "")


def rule_of(strategy_id: Any) -> str:
    """Which decision rule a position's `strategy_id` belongs to, or "".

    One line over `leaf_of` rather than a second scan of `LEAVES`: the two
    answers have to come from one lookup, or a class the table stops holding
    would name a rule here and no leaf there.
    """
    return leaf_of(strategy_id)[0]


def books_by_rule(positions: Iterable[Position]) -> dict[str, tuple[tuple[str, int], ...]]:
    """Open positions as one `(feed, sign)` book per decision rule.

    What `scaling.by_agreement` reads. Separate from `book_of` rather than
    replacing it, because the two answer different questions: `crowding` wants
    every position on a leg regardless of who opened it, and agreement wants
    them grouped by who did.

    A position whose rule cannot be named is dropped rather than pooled into a
    blank key. Pooling would make every unrecognised position one synthetic
    rule that agrees with everything, which is the failure direction that
    silently shrinks a size.
    """
    found: dict[str, list[tuple[str, int]]] = {}
    for position in positions:
        quantity = float(getattr(position, "signed_qty", 0.0) or 0.0)
        if quantity == 0.0:
            continue
        rule = rule_of(getattr(position, "strategy_id", ""))
        if not rule:
            continue
        found.setdefault(rule, []).append(
            (feed_of(position.instrument_id), 1 if quantity > 0 else -1)
        )
    return {rule: tuple(rows) for rule, rows in found.items()}


def by_book(positions: Iterable[Position]) -> dict[str, tuple[tuple[str, int], ...]]:
    """Open positions as one `(feed, sign)` book per **book**, node-wide.

    The attribution per-book risk needs, and the reason `facts/books.py` holds
    the manifest: `strategy_id` gives a class, `LEAVES` gives the leaf, and
    `books.book_of_leaf` gives the book. No tag carries a book name and none
    needs to.

    **Built here and not in `risk/booked.py`**, which is where it is read.
    `risk` may not import `strategies`, and `LEAVES` is the registry that maps
    a class to a leaf - so the layer that owns the classes does the
    attribution and hands down the pairs, exactly as it already does for
    `scaling.by_agreement`.

    Empty when no book is named, because `book_of_leaf` answers `""` for every
    leaf then: an unbooked deployment has no per-book caps to measure against.
    A position whose book cannot be named is dropped rather than pooled under
    a blank key, for `books_by_rule`'s reason - one synthetic book holding
    every unrecognised position would be a cap computed on the wrong set, in
    the direction that refuses trades nobody asked it to.
    """
    from ..facts.books import book_of_leaf

    found: dict[str, list[tuple[str, int]]] = {}
    for position in positions:
        quantity = float(getattr(position, "signed_qty", 0.0) or 0.0)
        if quantity == 0.0:
            continue
        rule, entry = leaf_of(getattr(position, "strategy_id", ""))
        book = book_of_leaf(rule, entry) if rule else ""
        if not book:
            continue
        found.setdefault(book, []).append(
            (feed_of(position.instrument_id), 1 if quantity > 0 else -1)
        )
    return {book: tuple(rows) for book, rows in found.items()}


def size(
    intent: Intent,
    *,
    spec: SymbolSpec,
    settings: Any,
    equity: float,
    profile: Any = None,
    peak: float = 0.0,
    book: Sequence[tuple[str, int]] = (),
    rule: str = "",
    by_rule: Mapping[str, Sequence[tuple[str, int]]] | None = None,
    booked: booking.Limits | None = None,
    in_book: Sequence[tuple[str, int]] = (),
) -> Intent | Refusal:
    """An accepted intent with a volume on it, or the reason it cannot have one.

    One sizing step for every entry mechanism, because the alternative is three
    and `Trader` is the record of what three costs: the figure that has to be
    right to the cent was computed in three places and `share_of_risk` was
    folded into two of them.

    The reductions multiply the **risk fraction**, not the lots, and that is
    not a free choice. `lots` rounds down to the broker's volume step and then
    refuses a result below the minimum lot; scaling after it would hand the
    venue a size off the grid, and scaling before it means one rounding, in the
    one direction that cannot breach the budget it was sized for.

    Nothing here applies `lots(slippage=...)`, deliberately. `scaling
    .by_slippage` already prices the measured stop overshoot and the two are
    arithmetically the same reduction - inflating the stop distance by `1 + s`
    divides the volume by exactly what `1 / overshoot` multiplies it by - so
    applying both would charge for the overshoot twice. The multiplier is the
    one that can be switched on per instrument and per side, which is where
    that measurement lives, so it is the one that keeps the job.

    **`book` and `booked` are different words for the fourth and fifth
    meanings of one noun, and the collision is the repo's, not this
    function's.** `book` is the open position set, as `(feed, sign)` pairs, and
    it has been that since `crowding` needed it. `booked` is a *named group of
    edges with its own limits* - `facts/books.py` - and `in_book` is that
    group's own open positions. `docs/specs/books-architecture.md` lists four
    existing meanings of "book" here and asks the operator for a fifth word;
    until one is chosen the two are spelled differently in the one signature
    that holds both, rather than one of them being renamed in live code to win
    an argument about vocabulary.

    **The book's caps are checked before `lots` and not after.** A refusal that
    says "this book already holds three" is a different fact from one that says
    the size came out below the minimum lot, and sizing first would report the
    second for a trade the first had already declined - `desk.consider` makes
    the same point about ordering its gates. It also means the book's cap costs
    nothing when it is off, which is every deployment that names no book.

    **A volume already on the intent is replaced, not honoured**, and the
    reason is a foot-gun rather than a principle. Both decision rules read
    their volume as `features.get("volume")`, and the bar payload statespace
    publishes carries `volume` as the bar's own traded volume at the top level.
    Those two are one careless move apart: a `features` dict that one day
    includes the bar's volume would put four digits where a lot size goes, and
    `make_qty` would take it. There is one authority for a size and it is this
    function.
    """
    gate, detail = booking.breach(booked, tuple(in_book), feed=intent.feed, sign=intent.side.sign)
    if gate:
        return Refusal(gate=gate, detail=detail, feed=intent.feed)

    terms: dict[str, float] = {}
    scale = 1.0
    if profile is not None:
        terms = profile.multipliers(
            intent.features,
            intent.feed,
            book=book,
            equity=equity,
            peak=peak,
            interval=intent.interval,
            side=intent.side,
            rule=rule,
            by_rule=by_rule,
            # The profile cannot read these off itself: production builds
            # every one with `__new__`, so `Profile.__init__` never runs.
            settings=settings,
        )
        scale = scaling.combined(
            *terms.values(),
            ceiling=float(getattr(settings, "size_ceiling", 1.0) or 1.0),
        )

    # The book's numbers where it has them, the deployment's where it does not.
    # `booked` is `None` for an unbooked desk rather than a `Limits` carrying
    # the deployment's own values, so this is one branch a reader can follow
    # and not an arithmetic that happens to agree - which is what makes "the
    # default book sizes identically, to the cent" a property rather than a
    # coincidence.
    fraction = settings.risk_fraction if booked is None else booked.risk_fraction
    ceiling_money = settings.max_risk_money if booked is None else booked.max_risk_money

    found = sizing.lots(
        spec,
        equity=equity,
        risk_fraction=fraction * scale,
        stop_distance=intent.risk,
        max_risk_money=ceiling_money,
        # **Not scaled by `scale`.** The ceiling is a hard limit on what one
        # minimum lot may risk, so letting the reductions move it would make
        # the bound depend on the very multipliers that pushed the budget
        # under the minimum in the first place.
        floor_to_min=float(getattr(settings, "min_lot_ceiling", 0.0) or 0.0),
    )
    if not found.ok:
        return Refusal(
            gate="unsized",
            detail=found.reason or f"{spec.symbol} sized to nothing",
            feed=intent.feed,
        )

    # The reductions that actually reduced, recorded on the intent so the
    # journal can say *which reading* made a trade smaller rather than only
    # that something did. `multipliers` returns nine keys on every call for
    # exactly this - a product discards it - and the ones at 1.0 are dropped
    # because nine columns of 1.0 on every decision is noise, not a record.
    marks = {f"size_{name}": value for name, value in terms.items() if value != 1.0}
    if marks:
        marks["size_scale"] = scale
    if booked is not None and booked.risk_fraction != settings.risk_fraction:
        # **Only when it differs**, so a book that overrides nothing leaves the
        # features dict byte-identical to an unbooked desk's. The identity gate
        # in `tests/test_desks.py` is about tags and ids; this is the same
        # property one layer down, where the journal reads it.
        marks["book_risk_fraction"] = booked.risk_fraction
    if intent.volume > 0.0:
        # What was replaced, kept so the replacement is visible in the record
        # rather than being a number that quietly stopped mattering.
        marks["size_given"] = intent.volume
    return replace(
        intent,
        volume=found.volume,
        risk_money=found.risk_money,
        features={**intent.features, **marks},
    )
