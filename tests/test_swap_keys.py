"""The financing tables are keyed by feed, and the two spellings must meet.

## The bug these tests pin

`DERIV_FALLBACK` and `CONTINUOUS` are written `boom_1000_index`. The feed they
are looked up by comes from `venues/mt5/symbols.feed_of`, which **keeps the
spaces** in a broker's name - `boom 1000 index` - and whose docstring says of
the underscored form that it "would be the tidier answer and is the wrong one".

So the lookup asked for `boom 1000 index`, the table held `boom_1000_index`,
and **every synthetic fell through to unrated**. Two consequences, both silent:

* `_terms` returned `None`, so `expected` charged **zero** financing on the
  instruments carrying the highest rate - Boom 1000 is about 10 bps a night -
  and `Swaps.unknown` counted them as having no published rate rather than as
  a lookup that missed.
* `rolls_weekend` splits on `_` to find the family, so a space-spelled name is
  a single token, no family matched, and a 24/7 synthetic that declares a
  triple day was charged **seven nights a week where nine are due** - exactly
  the 29% under-charge that function was added to remove.

This is the same mismatch, in a second table, that
`tests/test_overshoot_keys.py` records in the stop-overshoot book, where it
made "the whole boom and crash mitigation dead config for as long as it
existed". Nothing caught it here either, because the tests near these
functions pass bare strings they write themselves, so both halves of the
comparison use one spelling and the mismatch cannot appear.

## What is asserted here

The production shapes end to end: a feed name from `feed_of`, the real tables,
and the published symbol names an operator actually configures.
"""

from __future__ import annotations

import pytest
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.facts.swap import (
    CONTINUOUS,
    DERIV_FALLBACK,
    NO_TRIPLE,
    canon,
    rolls_weekend,
)
from till_infinity.venues.mt5.symbols import feed_of

#: The broker's own names, as `.env.example` and `node/config.py` carry them.
RATED = [
    "Boom 1000 Index",
    "Crash 1000 Index",
    "Volatility 75 Index",
    "Volatility 10 Index",
    "Jump 50 Index",
    "Step Index",
    "Range Break 100 Index",
]


def feed(symbol: str) -> str:
    """The feed name production keys on, not one written by hand."""
    return feed_of(InstrumentId.from_str(f"{symbol}.DERIV"))


class TestTheTablesAreReachable:
    @pytest.mark.parametrize("symbol", RATED)
    def test_every_rated_synthetic_is_found_by_its_production_feed_name(self, symbol) -> None:
        # The whole bug in one assertion: this was 0 of 7.
        assert DERIV_FALLBACK.get(canon(feed(symbol))) is not None, (
            f"{symbol!r} is rated in the table and unreachable as {feed(symbol)!r}"
        )

    def test_the_table_is_keyed_the_way_canon_spells_it(self) -> None:
        # A key the lookup can never produce is a dead row, whatever it holds.
        for key in DERIV_FALLBACK:
            assert canon(key) == key, f"{key!r} is unreachable by any feed name"
        for key in CONTINUOUS:
            assert canon(key) == key, f"{key!r} is unreachable by any feed name"


class TestTheWeekendRuleSeesTheFamily:
    @pytest.mark.parametrize("symbol", RATED)
    def test_a_synthetic_charges_the_weekend_even_when_it_names_a_triple_day(self, symbol) -> None:
        # Nine nights a week, not seven. A triple day is the broker's label and
        # says nothing about whether the market closes.
        assert rolls_weekend(feed(symbol), 3) is True, feed(symbol)

    def test_a_real_market_keeping_exchange_hours_still_does_not(self) -> None:
        for symbol in ("EURUSD", "XAUUSD", "GBPUSD"):
            assert rolls_weekend(feed(symbol), 3) is False, symbol

    def test_no_triple_day_still_means_continuous(self) -> None:
        assert rolls_weekend("anything at all", NO_TRIPLE) is True


class TestCanon:
    def test_the_two_spellings_fold_together(self) -> None:
        assert canon("Boom 1000 Index") == canon("boom_1000_index") == "boom_1000_index"

    def test_it_is_idempotent(self) -> None:
        # Or a caller that canonicalises twice would get a different key.
        for key in [*DERIV_FALLBACK, "Volatility 75 Index", " Step Index "]:
            assert canon(canon(key)) == canon(key)
