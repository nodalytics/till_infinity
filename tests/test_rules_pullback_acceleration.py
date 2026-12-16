"""The entry conditions of `macd_pullback` and `acceleration`, the two trend rules built
to enter at different moments from `bands`: the dip, and the trend speeding up again."""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace

import pytest

from till_infinity.strategies.acceleration import Acceleration
from till_infinity.strategies.macd_pullback import MACDPullback

#: (fast MACD, slow MACD, %K, %D) on the previous bar, then %K and %D now.
UPTREND_DIP = (-0.5, 2.0, 12.0, 15.0)
TURNS_UP = (-0.4, 2.0, 18.0, 16.0)


def test_a_dip_in_an_uptrend_turning_up_from_oversold_is_a_long():
    assert MACDPullback.side(UPTREND_DIP, TURNS_UP, 20.0) == 1


def test_the_short_is_the_exact_mirror():
    """Negate the MACDs and reflect the stochastic about 50: the same setup upside down."""
    mirror = tuple(-v for v in UPTREND_DIP[:2]) + tuple(100 - v for v in UPTREND_DIP[2:])
    now = tuple(-v for v in TURNS_UP[:2]) + tuple(100 - v for v in TURNS_UP[2:])
    assert MACDPullback.side(mirror, now, 20.0) == -1


@pytest.mark.parametrize(
    ("why", "prev"),
    [
        ("no trend: the slow MACD is below zero", (-0.5, -2.0, 12.0, 15.0)),
        ("no dip: the fast MACD is above zero", (0.5, 2.0, 12.0, 15.0)),
        ("not oversold: %K was above 20", (-0.5, 2.0, 35.0, 38.0)),
        ("no turn: %K was already above %D", (-0.5, 2.0, 16.0, 15.0)),
    ],
)
def test_each_missing_piece_refuses_the_long(why, prev):
    """The long above is the control: each row removes one of its four conditions."""
    assert MACDPullback.side(prev, TURNS_UP, 20.0) == 0, why


def _held(trend):
    return Acceleration.held(SimpleNamespace(trend=deque(trend, maxlen=10)))


def test_a_trend_held_for_every_one_of_the_last_ten_bars_is_read():
    assert _held([1] * 10) == 1
    assert _held([-1] * 10) == -1


def test_one_broken_bar_or_too_short_a_history_is_no_trend():
    """The rule buys a trend that has held; nine bars of it, or one bar against, is not one."""
    assert _held([1] * 9) == 0
    assert _held([1] * 9 + [0]) == 0
    assert _held([1] * 5 + [-1] + [1] * 4) == 0
