"""FOCuS moved from quant-research, pinned to the research implementation's output.

`zma`'s `regime="focus"` reads this statistic, so a drift in the port would
change what the rule trades with nothing raising. The numbers below came from
the retired `Focus` fed the same log returns, each scaled by the trailing
50-return sd with ddof 1, as `zma.md`'s harness did.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.indicators.focus import Focus


def _closes() -> list[float]:
    """80 bars of a deterministic wiggle at gold's price, then a +0.6 sd shift in the mean."""
    out = [2000.0]
    for i in range(1, 121):
        z = math.sin(i * 1.7) + 0.5 * math.cos(i * 0.31)
        out.append(out[-1] * math.exp(0.004 * z + (0.0024 if i > 80 else 0.0)))
    return out


#: Statistic after return `i`, from the research implementation on `_closes()`.
RESEARCH = {
    10: 1.3352817675,
    40: 0.8626194012,
    80: 1.0217284344,
    90: 3.7878762282,
    100: 7.0500395391,
    119: 11.1042755837,
}


def test_the_port_reproduces_the_research_statistic_return_by_return() -> None:
    """Any change to the hull, the scaling or the return breaks one of these.
    The control is the shift itself: the statistic must climb after bar 80,
    or a pin on a flat sequence could pass a detector that never moves."""
    focus, got = Focus(), []
    for close in _closes():
        focus.update_raw(close)
        got.append(focus.statistic)
    got = got[1:]
    for i, want in RESEARCH.items():
        assert got[i] == pytest.approx(want, abs=1e-9), i
    assert got[119] > 10 * got[40]


def test_it_reads_nothing_until_the_sd_has_six_returns_and_then_is_active_on_evidence() -> None:
    """`active` is the statistic over `zma.md`'s gate of 1.0. Before six returns
    there is no sd to scale by, so the indicator must stay cold; the shifted
    tail is the control that `active` can be reached at all."""
    focus = Focus()
    closes = _closes()
    for close in closes[:6]:
        focus.update_raw(close)
    assert not focus.initialized
    assert focus.statistic == 0.0
    for close in closes[6:]:
        focus.update_raw(close)
    assert focus.initialized
    assert focus.active


def test_the_statistic_is_the_same_for_a_rise_and_the_mirrored_fall() -> None:
    """Two one-sided detectors, the larger read: negating every log return
    must leave it unchanged, which a single-sided port would fail."""
    up, down = Focus(), Focus()
    for close in _closes():
        up.update_raw(close)
        down.update_raw(2000.0**2 / close)
    assert down.statistic == pytest.approx(up.statistic, rel=1e-9)
