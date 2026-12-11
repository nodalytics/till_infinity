"""The bands port's two pure parts: which way the pair reads, and what size.

Both are the kind of thing that fails quietly. A side that returns 0 where it
should return -1 trades half as often and looks like a quiet market; a size
that rounds to zero refuses every entry and looks like a gate working.
"""

from __future__ import annotations

import pytest

from till_infinity.strategies.rules.bands import Bands


@pytest.mark.parametrize(
    ("mode", "close", "fast", "slow", "expected"),
    [
        ("cross", 10.0, 11.0, 10.0, 1),
        ("cross", 10.0, 9.0, 10.0, -1),
        ("cross", 10.0, 10.0, 10.0, 0),
        ("break", 11.0, 9.0, 10.0, 1),
        ("break", 9.0, 11.0, 10.0, -1),
        ("break", 10.0, 9.0, 10.0, 0),
    ],
)
def test_each_mode_reads_its_own_pair(mode, close, fast, slow, expected):
    """`cross` reads the bands against each other and `break` reads the close
    against the slow one, so they disagree exactly where price sits between
    them - rows three and four are that disagreement."""
    assert Bands.side(mode, close, fast, slow) == expected


@pytest.mark.parametrize("mode", ["cross", "break"])
def test_an_unwarmed_band_takes_no_side(mode):
    """A zero band is an uninitialised one. Taking a side off it would trade
    the warm-up."""
    assert Bands.side(mode, 10.0, 0.0, 0.0) == 0
    assert Bands.side(mode, 10.0, 11.0, 0.0) == 0


def test_the_break_mode_ignores_the_fast_band():
    """Pinned because the signature carries `fast` in both modes and a reader
    could reasonably assume it is used."""
    assert Bands.side("break", 11.0, 1.0, 10.0) == Bands.side("break", 11.0, 99.0, 10.0)
