"""Every rule the desk can run must be nameable from the number it stamps.

**A magic with no inverse is a trade nobody can score.** `magic_for` falls back
to a hash for a rule with no slot, and `strategy_for` inverts the fixed table
only, so such a rule's positions read as ours-but-unattributed on close. For a
year that fallback was the normal case rather than the exception: the roster in
`facts/books.py` moved to underscored rule names while `MAGIC_ORDER` kept the
older hyphenated strategy names, leaving 31 of 33 rules unscoreable and two of
them - `structure_break` and `inventory_skew` - stamping the same 777957, so the
broker labelled each one's trades as the other's.

These tests are the guard that was missing. `test_a_rule_without_a_magic_slot_fires_by_name`
in `test_desk_diagnostics.py` asserts the fallback still *works*; nothing asserted
that no rule should need it.
"""

from __future__ import annotations

import pytest

from till_infinity.facts.books import BOOKS, DEFAULT
from till_infinity.venues.mt5.magic import (
    DEFAULT_MAGIC,
    MAGIC_BAND,
    MAGIC_ORDER,
    magic_for,
    strategy_for,
)

ROSTER: tuple[str, ...] = tuple(DEFAULT.leaves)


@pytest.mark.parametrize("rule", ROSTER)
def test_every_rule_has_a_magic_slot(rule: str) -> None:
    """Named rather than hashed, or its trades cannot be attributed to it."""
    assert rule in MAGIC_ORDER, (
        f"{rule!r} is in the roster but not in MAGIC_ORDER, so it stamps a hashed "
        f"magic with no inverse and every position it opens reads as unattributed "
        f"on close. Append it to MAGIC_ORDER - never insert."
    )


def test_no_two_rules_stamp_the_same_magic() -> None:
    """**The broker carries the number, not the name.** Two rules on one magic
    means each one's trades are indistinguishable from the other's."""
    seen: dict[int, list[str]] = {}
    for rule in ROSTER:
        seen.setdefault(magic_for(DEFAULT_MAGIC, rule), []).append(rule)
    clashes = {magic: names for magic, names in seen.items() if len(names) > 1}
    assert not clashes, f"these magics name more than one rule: {clashes}"


@pytest.mark.parametrize("rule", ROSTER)
def test_a_rules_magic_names_that_rule_back(rule: str) -> None:
    """The round trip the dashboard and reconciliation both depend on."""
    assert strategy_for(DEFAULT_MAGIC, magic_for(DEFAULT_MAGIC, rule)) == rule


def test_every_book_s_rules_are_nameable_too() -> None:
    """`default` is not the only book a deployment may name."""
    for name, book in BOOKS.items():
        for rule in book.rules:
            assert rule in MAGIC_ORDER, f"book {name!r} runs {rule!r}, which has no slot"


def test_the_roster_still_fits_the_band() -> None:
    """The band bounds the table; past it a slot would collide with a hash."""
    assert len(MAGIC_ORDER) < MAGIC_BAND - 1, (
        f"{len(MAGIC_ORDER)} slots against a band of {MAGIC_BAND}: widen MAGIC_BAND "
        f"before appending more, or the fixed slots and the hashed tail overlap."
    )


def test_the_table_is_append_only_where_a_live_order_depends_on_it() -> None:
    """**These two sit where they do on purpose.** They stamped these numbers
    before they had slots, so moving them would relabel any position still open
    under one as the other rule's."""
    assert magic_for(DEFAULT_MAGIC, "avellaneda_stoikov") == 777_749
    assert magic_for(DEFAULT_MAGIC, "lifted_shift") == 777_756


#: What production's rules, and the two about to join them, stamp. A slot is a position in `MAGIC_ORDER`, so a moved
#: rule's name stays in it: deleting one would renumber every rule after it.
LIVE = {
    "nfi_v2": 777_762,
    "nfi_v3": 777_763,
    "nfi_v6": 777_764,
    "room": 777_768,
    "grid_mm": 777_751,
    "inventory_skew": 777_735,
    "orderbook_imbalance": 777_769,
    "carry": 777_770,
}


@pytest.mark.parametrize(("rule", "magic"), LIVE.items())
def test_a_live_rule_keeps_its_magic_when_others_leave(rule: str, magic: int) -> None:
    """A renumbered rule would read a position it opened before the change as another's."""
    assert magic_for(DEFAULT_MAGIC, rule) == magic


def test_a_moved_rule_still_names_its_old_positions() -> None:
    """The control: `bands` left the roster, and a position it stamped still reads as its."""
    assert "bands" not in ROSTER
    assert strategy_for(DEFAULT_MAGIC, 777_728) == "bands"
