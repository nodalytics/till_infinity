"""Which edges a deployment runs together, as data rather than as a package.

**A book is a name and a set of leaves, not a directory.** The obvious shape
was `books/<name>/` owning its own rules, and it does not work here: books
*combine* edges, so sharing a rule between two of them is the normal case, and
a per-book copy of a rule either collides on class name - Nautilus refuses the
second registration of one - or forks `strategy_id`, which silently breaks
`risk/sizes.rule_of` and everything joined to it. A book that is data costs no
class and no id.

**It lives in `facts` because `risk` has to be able to read it.** `facts` is
in `INFRASTRUCTURE`, so every layer may import it; a `books/` package sitting
above `strategies/` would be invisible to `risk/` for good, which is the import
that sent an earlier `guard.py` back upstairs. Per-book exposure is the whole
point of books, and it is computed in `risk`.

**The leaves are strings, not classes.** `facts` must not import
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
from functools import cache

from till_infinity.utils.logging import get_logger

_LOG = get_logger(__name__)

#: The fields a book may set in `Book.limits`, and what reads each one.
#:
#: **Every entry needs a reader in the same change**, or it is the fortnight
#: `TRADING_RISK_PLAN` was read, printed at start-up and applied by nothing.
#: `tests/test_booked.py` is the join that fails if one arrives without a
#: reader. Names live here because `facts` may not import `risk/`.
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
    """One book: a name, the rules it runs, and its limits.

    **A leaf is a rule name.** `strategies/_leaves.py` has one axis - each rule
    is one class naming its own entry and exit - so a book names rules and
    there is no second list to keep in step with the first.

    **The limits are a plan name and a few numbers, not an `Envelope`.** This
    package may not import `risk/`, so a book cites a `risk.plans` plan by
    name and overrides individual fields by name, and `risk/booked.py` turns
    both into numbers. The same arrangement as the leaves, for the same
    reason, and it keeps the one object a deployment reads out of a layer that
    would otherwise have to import two.
    """

    name: str
    leaves: tuple[str, ...]
    #: A `risk.plans` plan name, or "" for the deployment's own numbers.
    #:
    #: **A book's plan beats the environment**, inverting the deployment-wide
    #: rule on purpose: a book is a subset named so it can differ. Were the
    #: environment to win, setting `TRADING_RISK_FRACTION` at all would make
    #: every book's plan inert while still printing it at start-up.
    plan: str = ""
    #: Field -> value overrides, applied over the plan. Pairs rather than a
    #: mapping because the dataclass is frozen and a dict is not hashable.
    limits: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        """Refuse an unknown limit at import, which is the earliest there is.

        A book is module-level data, so a typo here is a `ValueError` the
        moment `till_infinity.facts.books` is imported - before a node is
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
        return tuple(dict.fromkeys(self.leaves))

    def limit(self, field: str, default: float = 0.0) -> float:
        """One override by name, or `default`. `BOOKABLE` bounds the names."""
        for name, value in self.limits:
            if name == field:
                return float(value)
        return default


DEFAULT = Book(
    name="default",
    # **Every rule, because `default` must not name a subset** - one that
    # narrowed would quietly stop running what a deploy asked for. Spelled out
    # because this layer may not import `strategies/`; `tests/test_booked.py`
    # joins the two and fails if a rule is in one and not the other.
    leaves=(
        "inventory_skew",
        "avellaneda_stoikov",
        "glft",
        "microprice",
        "flow_guard",
        "lifted_shift",
        "spot_perp",
        "grid_mm",
        "hurst_vpin",
        "orderbook_imbalance",
        "level_aware",
        "stacked",
        "carry",
        "nfi_v2",
        "nfi_v3",
        "nfi_v6",
        "room",
        "head_shoulders",
        "m15",
        "coinsig",
        "graph_arb",
        "upbit_listing",
    ),
)

#: Every book a deployment may name in `TRADING_BOOKS`.
BOOKS: dict[str, Book] = {DEFAULT.name: DEFAULT}

#: What a node runs when `TRADING_STRATEGIES` is unset.
DEFAULT_RULES: tuple[str, ...] = ("room",)

#: Rules moved to the research repository, `quant-research`. A deployment
#: still naming one runs the rest and logs a warning, rather than refusing to
#: start every live rule over one that no longer exists here.
MOVED: frozenset[str] = frozenset(
    {
        "acceleration",
        "bands",
        "bb_reversion",
        "breakout",
        "calendar",
        "conformal_binary",
        "conformal_reversion",
        "crt",
        "delta_neutral",
        "deriv_binary",
        "gamma_scalp",
        "identity",
        "impulse",
        "impulse_pullback",
        "iron_condor",
        "knn_vote",
        "macd_pullback",
        "origins",
        "retest",
        "rsi",
        "sma_cross",
        "structure_break",
        "tsmom",
        "wheel",
        "zma",
        "zones",
    }
)


def without_moved(asked: tuple[str, ...], key: str = "TRADING_STRATEGIES") -> tuple[str, ...]:
    """`asked` less any moved rule, warning once; raises when nothing is left to run."""
    moved = tuple(name for name in asked if name in MOVED)
    if not moved:
        return asked
    kept = tuple(name for name in asked if name not in MOVED)
    if not kept:
        raise ValueError(
            f"{key} names only {', '.join(moved)}, which moved to the research "
            f"repository, so this node would build no desks."
        )
    _warn_moved(key, moved)
    return kept


@cache
def _warn_moved(key: str, moved: tuple[str, ...]) -> None:
    _LOG.warning(
        "%s names %s, moved to the research repository and not run here; remove them.",
        key,
        ", ".join(moved),
    )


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


def _partitions(asked: tuple[str, ...]) -> dict[str, str]:
    """Rule -> owning book, or raise because two of them claim one rule.

    **The refusal is here, at start-up, and not at the position it would
    mis-attribute.** Per-book exposure is arithmetic over the set of positions
    belonging to a book, so a rule two books both claim makes that set
    undefined and the cap wrong. "A book that cannot be attributed" is a
    failure even when everything else works - see
    `quant-research/research/prod/specs/books-architecture.md`. Raising when
    the rule is met instead would raise inside `Actor.on_bar`: an exception
    per bar, every handler alive, and not one proposal sized.

    Two books may not share a rule, because the rule is what a `strategy_id`
    recovers. Once books select symbols as well the key widens to
    `(rule, symbol, interval)` and two books may share a rule on different
    instruments, which is why this returns a map rather than asserting a
    disjointness nothing can read.
    """
    owner: dict[str, str] = {}
    clashes: list[str] = []
    for name in asked:
        for leaf in BOOKS[name].leaves:
            held = owner.setdefault(leaf, name)
            if held != name:
                clashes.append(f"{leaf} in both {held} and {name}")
    if clashes:
        raise ValueError(
            f"TRADING_BOOKS={' '.join(asked)} cannot be attributed: {'; '.join(clashes)}. "
            f"A position carries one strategy_id, so one rule belongs to one book."
        )
    return owner


def partition() -> dict[str, str]:
    """Which book each running rule belongs to. Empty when no book is named.

    Empty rather than every rule mapped to `default`, for the same reason
    `running` returns `None`: an unbooked deployment has no per-book risk at
    all, and inventing a book for it would turn a node-wide limit into a
    per-book one on every desk at once.
    """
    return _partitions(named())


def book_of_rule(rule: str) -> str:
    """The running book that holds this rule, or "".

    The inverse of the manifest, and the one function per-book attribution
    needs: `strategy_id` gives a class name, `strategies/_leaves.py` gives the
    rule, and this gives the book.
    """
    return partition().get(rule, "")


def running(field: str = "rules") -> tuple[str, ...] | None:
    """The rules the named books run - or `None` for unrestricted.

    `None` rather than every known name, so a caller can tell "no book was
    named" from "the books happen to name everything" without consulting the
    registry. Only the caller knows what it was about to narrow.
    """
    books = named()
    if not books:
        return None
    return tuple(dict.fromkeys(name for book in books for name in getattr(BOOKS[book], field)))
