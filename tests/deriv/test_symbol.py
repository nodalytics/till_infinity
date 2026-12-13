from __future__ import annotations

import pytest

from till_infinity.venues.deriv.common.constants import DERIV_VENUE
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id, deriv_symbol


@pytest.mark.parametrize(
    "symbol",
    [
        "R_50",
        "R_100",
        "frxEURUSD",
        "frxGBPJPY",
        "1HZ100V",
        "cryBTCUSD",
        "BOOM1000",
        "CRASH500",
        "stpRNG",
        "WLDAUD",
    ],
)
def test_instrument_id_roundtrip(symbol: str) -> None:
    iid = deriv_instrument_id(symbol)
    assert iid.venue == DERIV_VENUE
    assert deriv_symbol(iid) == symbol


def test_instrument_id_format() -> None:
    iid = deriv_instrument_id("R_50")
    assert str(iid) == "R_50.DERIV"
