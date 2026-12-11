"""Which edges a deployment runs together, as data rather than as a package.

**A book is a name and a set of leaves, not a directory.** The obvious shape
was `books/<name>/` owning its own rules, and it does not work here: books
*combine* edges, so sharing a rule between two of them is the normal case, and
a per-book copy of a rule either collides on class name - Nautilus refuses the
second registration of one - or forks `strategy_id`, which silently breaks
`risk/sizes.rule_of` and everything joined to it. A book that is data costs no
class and no id.

**It lives in `domain` because `risk` has to be able to read it.** `domain` is
in `INFRASTRUCTURE`, so every layer may import it; a `books/` package sitting
above `strategies/` would be invisible to `risk/` for good, which is the import
that sent an earlier `guard.py` back upstairs. Per-book exposure is the whole
point of books, and it is computed in `risk`.

**The leaves are strings, not classes.** `domain` must not import
`strategies/`, so the names here are unvalidated by construction. The join
against `strategies.leaves.LEAVES` is a test rather than an import, for the
same reason `.env.example` is joined against `RULES` by a test: a name that
rots in a shipped configuration is on record costing 27 container restarts.

`default` deliberately names **every** leaf. A book is a narrowing, so a
`default` that named a subset would mean `TRADING_BOOKS=default` quietly
stopped running whatever a deploy had asked for - which is the failure this
desk already has three times over, from deploys that were built, tagged,
health-checked and ran none of the code they claimed.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

#: The fields a book may set in `Book.limits`, and what reads each one.
#:
#: **The list is short because every entry needs a reader in the same
#: change.** A book that sets `min_probability` and is sized, gated and
#: reported without anybody consulting it is the anti-goal
#: `docs/specs/books-architecture.md` opens with and the live tree's most
#: expensive recurring bug: `TRADING_RISK_PLAN` was read, printed at start-up
#: and applied by nothing for a fortnight, and the desk traded the dataclass
#: defaults the whole time. So a fifth field arrives with the code that reads
#: it, and `tests/test_booked.py` is the join that fails if it does not.
#:
#: Here rather than in `risk/booked.py` for the reason the leaves are strings:
#: `domain` may not import a layer above it, so the **names** live down here
#: where a `Book` can refuse a typo at import, and the **readers** live up in
#: `risk/`, with a test joining the two.
BOOKABLE: Mapping[str, str] = {
    "risk_fraction": "the share of equity one of this book's trades risks",
    "max_risk_money": "the cash ceiling on one of this book's trades",
    "max_positions": "how many positions this book may hold at once; 0 is off",
    "max_leg_positions": (
        "the most positions this book may hold one way on a single currency, "
        "net of anything offsetting it; 0 is off"
    ),
}


@dataclass(frozen=True)
class Book:
    """One book: a name, the `(rule, entry)` leaves it runs, and its limits.

    Pairs rather than two independent lists, because that is what a book
    actually is - `smc-bos-causal` exists on `edge` alone, so a book naming it
    beside `resting` is naming a leaf that does not exist. The rule and entry
    lists are derived from the pairs so the two can never disagree.

    **The limits are a plan name and a few numbers, not an `Envelope`.** This
    package may not import `risk/`, so a book cites a `risk.plans` plan by
    name and overrides individual fields by name, and `risk/booked.py` turns
    both into numbers. The same arrangement as the leaves, for the same
    reason, and it keeps the one object a deployment reads out of a layer that
    would otherwise have to import two.
    """

    name: str
    leaves: tuple[tuple[str, str], ...]
    #: A `risk.plans` plan name, or "" for the deployment's own numbers.
    #:
    #: **A book's plan beats the environment, which is the opposite of the
    #: deployment-wide rule**, and the inversion is deliberate.
    #: `risk/plans.py` says a plan is a floor and any `TRADING_*` that is
    #: actually set wins over it - correct there, because the environment is
    #: the operator being *more* specific than a named bundle. A book is more
    #: specific still: it is a subset of the deployment, named so that it can
    #: differ from it. Were the environment to win here, a deployment that set
    #: `TRADING_RISK_FRACTION` at all would make every book's plan inert while
    #: still printing it at start-up, which is this repository's signature
    #: failure rather than a conservative default.
    plan: str = ""
    #: Field -> value overrides, applied over the plan. Pairs rather than a
    #: mapping because the dataclass is frozen and a dict is not hashable.
    limits: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        """Refuse an unknown limit at import, which is the earliest there is.

        A book is module-level data, so a typo here is a `ValueError` the
        moment `till_infinity.domain.books` is imported - before a node is
        configured, before a desk is built, and in the test suite rather than
        on a deploy. The alternative is a field that is set, printed and read
        by nothing, which looks from the outside exactly like a field that
        works.
        """
        unknown = [field for field, _ in self.limits if field not in BOOKABLE]
        if unknown:
            raise ValueError(
                f"book {self.name} sets {', '.join(unknown)}, which no code reads. "
                f"Bookable: {', '.join(sorted(BOOKABLE))}."
            )

    @property
    def rules(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(rule for rule, _ in self.leaves))

    @property
    def entries(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(entry for _, entry in self.leaves))

    def limit(self, field: str, default: float = 0.0) -> float:
        """One override by name, or `default`. `BOOKABLE` bounds the names."""
        for name, value in self.limits:
            if name == field:
                return float(value)
        return default


DEFAULT = Book(
    name="default",
    leaves=(
        ("smc-bos-causal", "edge"),
        ("bands", "edge"),
        ("bands", "resting"),
        ("bands", "arrival"),
        ("identity-arb", "edge"),
        ("zones", "edge"),
        ("zones", "resting"),
        ("zones", "arrival"),
        ("displacement-zones", "edge"),
        ("displacement-zones", "resting"),
        ("displacement-zones", "arrival"),
        ("smc-zones", "edge"),
        ("smc-zones", "resting"),
        ("smc-zones", "arrival"),
        ("vol-impulse", "edge"),
    ),
)

#: Every book a deployment may name in `TRADING_BOOKS`.
BOOKS: dict[str, Book] = {DEFAULT.name: DEFAULT}


def named() -> tuple[str, ...]:
    """The books this deployment runs. `TRADING_BOOKS`, empty for no narrowing.

    **Resolved here rather than in each caller**, because two of them read it -
    `node/desks.py` to decide which desks to build, and `strategies/config.py`
    to tell `Diagnostics` which rules to expect slots and a producer for. Two
    derivations of one list is how the thing that reports and the thing that
    trades come to disagree, and this repository has that failure on record in
    its worst form: `TRADING_SYMBOLS` was split two ways and the two
    disagreed on exactly the names containing a space.

    Split on commas or spaces, so it reads the same way every other list in a
    deployment's environment does.

    Unknown names raise. A typo that silently runs nothing is a node that
    reports up and trades nothing, which is on record from three deploys that
    were built, tagged, health-checked and ran none of the code they claimed.
    """
    raw = os.environ.get("TRADING_BOOKS") or ""
    asked = tuple(
        dict.fromkeys(part.strip() for part in raw.replace(",", " ").split() if part.strip())
    )
    unknown = [name for name in asked if name not in BOOKS]
    if unknown:
        raise ValueError(
            f"TRADING_BOOKS names {', '.join(unknown)}, which is not a book. "
            f"Known: {', '.join(sorted(BOOKS))}."
        )
    _partitions(asked)
    return asked


def _partitions(asked: tuple[str, ...]) -> dict[tuple[str, str], str]:
    """Leaf -> owning book, or raise because two of them claim one leaf.

    **The refusal is here, at start-up, and not at the position it would
    mis-attribute.** Per-book exposure is arithmetic over the set of positions
    belonging to a book, so a leaf two books both claim makes that set
    undefined and the cap wrong - and `docs/specs/books-architecture.md` names
    "a book that cannot be attributed" as a failure even if everything else
    works. Raising when the leaf is met instead would raise inside
    `Actor.on_bar`, which is the shape of the 2026-11-05 outage: an exception
    per bar, every handler alive, and not one proposal sized.

    Books may still share a *rule*. What they may not share is a full leaf,
    because `(rule, entry)` is what a `strategy_id` recovers. Once books
    select symbols as well, the key widens to
    `(rule, entry, symbol, interval)` and two books may share a leaf on
    different instruments - the condition the spec states, and the reason this
    returns a map rather than asserting a disjointness nothing can read.
    """
    owner: dict[tuple[str, str], str] = {}
    clashes: list[str] = []
    for name in asked:
        for leaf in BOOKS[name].leaves:
            held = owner.setdefault(leaf, name)
            if held != name:
                clashes.append(f"{leaf[0]}/{leaf[1]} in both {held} and {name}")
    if clashes:
        raise ValueError(
            f"TRADING_BOOKS={' '.join(asked)} cannot be attributed: {'; '.join(clashes)}. "
            f"A position carries one strategy_id, so one leaf belongs to one book."
        )
    return owner


def partition() -> dict[tuple[str, str], str]:
    """Which book each running leaf belongs to. Empty when no book is named.

    Empty rather than every leaf mapped to `default`, for the same reason
    `running` returns `None`: an unbooked deployment has no per-book risk at
    all, and inventing a book for it would turn a node-wide limit into a
    per-book one on every desk at once.
    """
    return _partitions(named())


def book_of_leaf(rule: str, entry: str) -> str:
    """The running book that holds this leaf, or "".

    The inverse of the manifest, and the one function per-book attribution
    needs: `strategy_id` gives a class name, `strategies.leaves.LEAVES` gives
    the leaf, and this gives the book. No tag change, no `strategy_id` change,
    nothing orphaned.
    """
    return partition().get((rule, entry), "")


def running(field: str) -> tuple[str, ...] | None:
    """The rules, or entries, the named books run - or `None` for unrestricted.

    `None` rather than every known name, so a caller can tell "no book was
    named" from "the books happen to name everything" without consulting the
    registry. Only the caller knows what it was about to narrow.
    """
    books = named()
    if not books:
        return None
    return tuple(dict.fromkeys(name for book in books for name in getattr(BOOKS[book], field)))
