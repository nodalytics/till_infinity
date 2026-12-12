"""What each framework indicator emits, asserted rather than assumed.

**`RelativeStrengthIndex` emits a 0..1 fraction. Every other indicator this
desk reads is in price units.** Two rules compared it against a conventional
30/70 and so could never meet it: `bb_reversion` admitted every long with its
filter rejecting nothing and could not fire a short at all, and `rsi` fired
nothing whatever. Neither raised, and an engine probe reported the second as
quiet rather than broken.

A scale is a contract, and nothing carries it: every value here is a `float`,
so a fraction and a percentage are indistinguishable to the type checker, to
`ruff`, and to a reader who knows the convention and assumes the library shares
it.

This file drives each indicator and asserts its range, which is the only check
that survives a framework release changing one. A failure here does not mean
adjust the constant - it means the contract moved, and every rule reading that
indicator needs revisiting.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest
from nautilus_trader.indicators import (
    BollingerBands,
    DonchianChannel,
    ExponentialMovingAverage,
    MovingAverageConvergenceDivergence,
    RelativeStrengthIndex,
    SimpleMovingAverage,
)
from nautilus_trader.indicators.volatility import AverageTrueRange


def series(n: int = 600, seed: int = 11) -> list[float]:
    """A trending-then-reverting walk at FX scale.

    Not at 1.0: a synthetic at price one hides a scale bug, because a factor of
    one is the identity.
    """
    rng = random.Random(seed)
    price, out = 1.10, []
    for i in range(n):
        price += rng.gauss(0, 0.0008) + (0.0004 if i % 120 < 60 else -0.0004)
        out.append(price)
    return out


PRICES = series()


def _ma(indicator, prices: list[float]) -> list[float]:
    out = []
    for price in prices:
        indicator.update_raw(price)
        if indicator.initialized:
            out.append(float(indicator.value))
    return out


def _atr(prices: list[float]) -> list[float]:
    atr = AverageTrueRange(14)
    out = []
    for price in prices:
        atr.update_raw(price * 1.0005, price * 0.9995, price)
        if atr.initialized:
            out.append(float(atr.value))
    return out


def _sma(prices: list[float]) -> list[float]:
    return _ma(SimpleMovingAverage(20), prices)


def _ema(prices: list[float]) -> list[float]:
    return _ma(ExponentialMovingAverage(20), prices)


def _bands(prices: list[float]) -> list[float]:
    bands = BollingerBands(20, 2.0)
    out = []
    for price in prices:
        bands.update_raw(price, price, price)
        if bands.initialized:
            out.append(float(bands.middle))
    return out


def _donchian(prices: list[float]) -> list[float]:
    channel = DonchianChannel(20)
    out = []
    for price in prices:
        channel.update_raw(price, price)
        if channel.initialized:
            out.append(float(channel.upper))
    return out


# ------------------------------------------------------------------ the fraction


def test_the_relative_strength_index_emits_a_fraction_not_a_percentage() -> None:
    """The defect this file exists for.

    `strategies/_cross.percent` rescales it. If this fails because the reading
    exceeds 1, `percent` has become a bug and must be deleted - not retuned -
    and both rules calling it re-read.
    """
    rsi = RelativeStrengthIndex(14)
    seen = []
    for price in PRICES:
        rsi.update_raw(price)
        if rsi.initialized:
            seen.append(float(rsi.value))
    assert seen, "the indicator never initialised, so this asserts nothing"
    assert max(seen) <= 1.0, (
        f"RSI reached {max(seen):.4f}. It is documented here as a 0..1 fraction and "
        "`_cross.percent` multiplies by 100 on that basis - the contract has moved"
    )
    # And it spans the range, or the bound above would hold for a dead indicator.
    span = f"RSI only spanned {min(seen):.3f} to {max(seen):.3f}"
    assert min(seen) < 0.2, f"{span}, so an upper bound of 1.0 proves nothing"
    assert max(seen) > 0.8, f"{span}, so an upper bound of 1.0 proves nothing"


# -------------------------------------------------------------- the price units


@pytest.mark.parametrize(
    ("name", "reader"),
    [
        ("SimpleMovingAverage", _sma),
        ("ExponentialMovingAverage", _ema),
        ("BollingerBands.middle", _bands),
        ("DonchianChannel.upper", _donchian),
    ],
)
def test_the_level_indicators_stay_in_price_units(
    name: str, reader: Callable[[list[float]], list[float]]
) -> None:
    """Everything but RSI and MACD is comparable with a close.

    A rule comparing one of these against a close would be wrong by the
    instrument's scale rather than by a factor of 100, which is louder - but
    only if something asserts it, and nothing did.
    """
    values = reader(PRICES)
    assert values, f"{name} never initialised"
    low, high = min(PRICES), max(PRICES)
    bounds = (
        f"{name} spanned {min(values):.6f} to {max(values):.6f}, outside the "
        f"{low:.6f} to {high:.6f} prices that produced it"
    )
    assert min(values) >= low * 0.9, bounds
    assert max(values) <= high * 1.1, bounds


def test_the_average_true_range_is_a_range_not_a_level() -> None:
    """`risk_vol` and every stop distance read this, so its units matter."""
    values = _atr(PRICES)
    assert values, "ATR never initialised"
    move = max(PRICES) - min(PRICES)
    assert min(values) > 0.0, "a zero ATR would make every stop distance zero"
    assert max(values) < move, (
        f"ATR reached {max(values):.6f}, which is not a bar range within a "
        f"{move:.6f} move - it is being read as a level"
    )


# -------------------------------------------------------------- the difference


def test_the_macd_is_a_difference_and_carries_no_signal_line() -> None:
    """Both halves of the defect that cost an afternoon.

    The third constructor argument is a `MovingAverageType`, so a signal period
    passed there configures the inner average and the indicator never
    initialises - failing inside the framework's own dispatch, below the
    handler, where `@guarded` cannot contain it. `strategies/macd` therefore
    feeds a separate EMA from `on_bar`.
    """
    macd = MovingAverageConvergenceDivergence(12, 26)
    seen = []
    for price in PRICES:
        macd.update_raw(price)
        if macd.initialized:
            seen.append(float(macd.value))
    assert seen, "MACD never initialised"
    # A difference of two means straddles zero; a level never would.
    assert min(seen) < 0.0, "MACD never went negative, so it is not a difference"
    assert max(seen) > 0.0, "MACD never went positive, so it is not a difference"
    assert not hasattr(macd, "signal"), (
        "MACD now exposes a signal line, so `strategies/macd`'s hand-fed EMA is "
        "redundant and should be replaced by it"
    )
