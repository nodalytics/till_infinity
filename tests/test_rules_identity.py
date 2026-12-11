"""The identity port's arithmetic, which is the part that can be silently wrong.

A sign error or a stale-leg hole here does not raise - it trades the wrong way
or trades on a quote that has not moved, and both read as a working rule. So
the residual is tested against a triangle built to be exactly consistent, and
against the two ways production says it must refuse.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.strategies.rules.identity import Identity


def residual(cross, partners, *, seen=10, stale=2, symbol="EURGBP"):
    """The pure function under test, with this file's defaults filled in."""
    return Identity.residual(symbol, cross, partners, seen, stale)


def test_a_consistent_triangle_has_no_residual():
    """EURGBP priced exactly at EURUSD / GBPUSD must read zero, not nearly zero
    by luck: this is the number every z is measured against."""
    partners = {"EURUSD": (1.2000, 10), "GBPUSD": (1.5000, 10)}
    implied = 1.2000 / 1.5000
    assert residual(implied, partners) == pytest.approx(0.0, abs=1e-12)


def test_a_rich_cross_reads_positive():
    """Positive residual means the cross trades above what the legs imply, and
    the strategy turns that into `-sign(z)` - a rich cross closes by falling."""
    partners = {"EURUSD": (1.2000, 10), "GBPUSD": (1.5000, 10)}
    implied = 1.2000 / 1.5000
    assert residual(implied * 1.01, partners) > 0
    assert residual(implied * 0.99, partners) < 0


def test_the_residual_is_log_ratio_not_difference():
    """Pinned because a price difference would scale with the quote and a log
    ratio does not - the z window spans 480 bars of a moving level."""
    partners = {"EURUSD": (1.2000, 10), "GBPUSD": (1.5000, 10)}
    implied = 1.2000 / 1.5000
    assert residual(implied * 1.05, partners) == pytest.approx(math.log(1.05), abs=1e-12)


def test_a_stale_partner_refuses_rather_than_scores():
    """**The failure this guard exists for**: a partner quote that has not moved
    makes the triangle look deviated when nothing deviated. Production refuses
    outright past `stale_bars`, and so must this."""
    partners = {"EURUSD": (1.2000, 10), "GBPUSD": (1.5000, 7)}  # 3 bars old
    assert residual(0.8, partners) is None
    partners["GBPUSD"] = (1.5000, 8)  # 2 bars old, exactly at the limit
    assert residual(0.8, partners) is not None


def test_a_missing_partner_refuses():
    partners = {"EURUSD": (1.2000, 10)}
    assert residual(0.8, partners) is None


def test_a_non_triangle_symbol_refuses():
    """A USD leg belongs to two triangles with no way to choose, so it declines."""
    partners = {"EURUSD": (1.2, 10), "GBPUSD": (1.5, 10)}
    assert residual(1.2, partners, symbol="EURUSD") is None


@pytest.mark.parametrize(
    ("name", "want", "price", "expected"),
    [
        ("EURUSD", ("EUR", "USD"), 1.25, 1.25),
        ("EURUSD", ("USD", "EUR"), 1.25, 0.8),
        ("USDJPY", ("USD", "JPY"), 150.0, 150.0),
        ("USDJPY", ("JPY", "USD"), 125.0, 0.008),
    ],
)
def test_orientation_inverts_only_when_the_pair_is_reversed(name, want, price, expected):
    """The bug this pins cost production half its triangles silently: returning
    the legs in the table's order rather than the traded symbol's made
    `_oriented` return None on every triangle whose entry ran the other way."""
    assert Identity.oriented(name, want, price) == pytest.approx(expected)


def test_orientation_declines_an_unrelated_pair():
    assert Identity.oriented("AUDCAD", ("EUR", "USD"), 0.9) is None
