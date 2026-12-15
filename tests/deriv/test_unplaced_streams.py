"""A stream the venue would not place is named, not dropped.

Both placement paths ended with `if handle:` and no else, so a refused stream left
no trace: the desk then ran on a feed that never arrived, which reads exactly like a
market with nothing to say. On 2026-12-15 that cost seven hours - the node reported
healthy, armed and 57 desks the whole time.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.venues.deriv.data import DerivDataClient


def _stub(said: list[str]) -> SimpleNamespace:
    """The three attributes the placement paths touch, as `test_screening.py` stubs an actor."""
    return SimpleNamespace(
        _tick_handles={},
        _bar_handles={},
        _bar_types={},
        _ws_client=SimpleNamespace(subscribe=_refusing),
        _log=SimpleNamespace(error=said.append, warning=said.append),
    )


async def _refusing(request, **kwargs):
    """The pool with no room left: `subscribe` answers None rather than raising.

    A docstring and no `return`, which is None: ruff refuses the explicit one.
    """


@pytest.mark.asyncio
async def test_a_tick_stream_the_venue_will_not_place_is_named() -> None:
    said: list[str] = []
    stub = _stub(said)
    await DerivDataClient._ensure_tick_stream(stub, InstrumentId.from_str("R_75.DERIV"))
    assert said, "a dropped tick stream said nothing"
    assert "R_75" in said[0]
    assert stub._tick_handles == {}, "a stream that was not placed was recorded as placed"


@pytest.mark.asyncio
async def test_candles_the_venue_will_not_place_are_named() -> None:
    said: list[str] = []
    stub = _stub(said)
    bar_type = BarType.from_str("R_75.DERIV-3-MINUTE-LAST-EXTERNAL")
    stub._bar_types = {(bar_type.instrument_id, 180): {bar_type}}
    await DerivDataClient._subscribe_bars(stub, SimpleNamespace(bar_type=bar_type))
    assert said, "dropped candles said nothing"
    assert "R_75" in said[0]
    assert stub._bar_handles == {}
