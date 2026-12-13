"""The rolling HAR: its causality, and the horizons it must share.

The fit is the thing to get wrong. `facts/har.py` objects to refitting on the
grounds that "a model refitted on the period it trades is look-ahead", and
that objection is answered only if every pair used to fit was built from bars
the forecast could have seen.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.facts.har import HAR_LAGS
from till_infinity.indicators.har import LAGS, RollingHar


def walk(indicator: RollingHar, closes: list[float]) -> None:
    for close in closes:
        indicator.update_raw(close)


def series(n: int, seed: int = 7) -> list[float]:
    """A random walk with a real return on every bar."""
    import random

    rng = random.Random(seed)
    price, out = 100.0, []
    for _ in range(n):
        price *= math.exp(rng.gauss(0.0, 0.004))
        out.append(price)
    return out


def test_the_horizons_match_productions():
    """**The duplication is forced and this is what makes it safe.**
    `indicators` may import `utils` and nothing else of the desk's, so the
    tuple cannot be imported from `facts/har.py`. A test may read both."""
    assert LAGS == HAR_LAGS


def test_nothing_is_forecast_before_the_window_is_full():
    """A forecast from a half-filled window is a forecast from a different
    model, and zero means *no forecast* rather than *no movement* - the
    convention `facts.har.Har.forecast` already uses."""
    har = RollingHar(window=50, lags=(2, 4, 8))
    walk(har, series(30))
    assert not har.initialized
    assert har.forecast() == 0.0


def test_a_filled_window_forecasts_a_positive_number():
    har = RollingHar(window=120, lags=(2, 4, 8))
    walk(har, series(400))
    assert har.initialized
    assert har.forecast() > 0.0


def test_the_fit_never_sees_the_bar_it_predicts():
    """**The planted off-by-one.** A model whose features include the bar they
    predict fits what it forecasts and reads as far better than it is - the
    shape of `a-centred-smoother-is-worth-a-third-of-an-atr`, which read
    t=56.6 with the future and t=0.0 without.

    The check: the features of the most recent fitted pair are built from bars
    strictly before its target, so appending the target's own return must not
    change them.
    """
    har = RollingHar(window=120, lags=(2, 4, 8))
    closes = series(400)
    walk(har, closes)
    features_before = har._rows[-1]

    # The pair just added used the bars before its own target. Re-deriving the
    # features now - after that target was folded in - must differ, because
    # the window has moved on. If they matched, the pair had been built from
    # a window that already contained its target.
    reconstructed = har._parts()
    assert reconstructed is not None
    recomputed = (1.0, *(math.log(p) for p in reconstructed))
    assert recomputed != pytest.approx(features_before), (
        "the fitted pair's features match the window including its target, "
        "so the fit has seen the bar it predicts"
    )


def test_a_repeated_close_is_skipped_rather_than_logged():
    """`log(0)` is not a number a fit can use, and this venue produces runs of
    identical closes on a quiet synthetic."""
    har = RollingHar(window=20, lags=(2, 4, 8))
    walk(har, [100.0] * 50)
    assert not har.initialized
    assert har.forecast() == 0.0


def test_a_window_too_small_to_estimate_is_refused():
    with pytest.raises(ValueError, match="cannot estimate"):
        RollingHar(window=3, lags=(2, 4, 8))


def test_a_reset_forgets_the_fit():
    har = RollingHar(window=120, lags=(2, 4, 8))
    walk(har, series(400))
    assert har.initialized
    har.reset()
    assert har.forecast() == 0.0
    assert har.weights == ()


# --------------------------------------------------- the key a feed is found by


def test_a_feed_is_found_whatever_the_venue_spells_it():
    """**`HAR.get(symbol.lower()[:6])` matched nothing the desk trades.**

    That is what `strategies/impulse.py` did. An instrument id of
    `EUR/USD.DERIV` has a symbol of `EUR/USD`, whose first six lowercased
    characters are `eur/us`; and the catalogue calls spot gold `GOLD` where the
    table is keyed `xauusd`. So the rule logged `no frozen HAR` and stopped
    itself on **every feed**, including the two sitting in the table.

    Two faults, punctuation and a venue's own name, and `for_symbol` is where
    both are normalised so a rule asks once.
    """
    from till_infinity.facts.har import for_symbol

    assert for_symbol("EUR/USD") is not None, "punctuation inside a symbol"
    assert for_symbol("GBP/USD") is not None
    assert for_symbol("GOLD") is not None, "a venue's own name for an instrument"
    assert for_symbol("XAUUSD") is not None, "and the table's own spelling still works"
    assert for_symbol("eurusd") is not None


def test_a_feed_with_no_entry_is_absent_and_not_zero():
    """**A rule that cannot be fed must refuse.** `HAR` says absent is not
    zero, so an unknown feed answers `None` rather than a forecast of nothing."""
    from till_infinity.facts.har import for_symbol

    for unknown in ("BTC", "SPX500", "US100", "nonsense"):
        assert for_symbol(unknown) is None, f"{unknown} has no fitted coefficients"
