from __future__ import annotations

from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue

from till_infinity.venues.deriv.common.constants import DERIV_VENUE

#: The field a contract request names its instrument in. `ticks` and
#: `ticks_history` still take the symbol as their own value.
INSTRUMENT_FIELD: str = "underlying_symbol"


def deriv_instrument_id(deriv_symbol: str, venue: Venue = DERIV_VENUE) -> InstrumentId:
    """`R_75` on `venue`. Deriv symbols are unique, so the symbol is used as it is."""
    return InstrumentId(Symbol(deriv_symbol), venue)


def deriv_symbol(instrument_id: InstrumentId) -> str:
    return instrument_id.symbol.value


def frame_symbol(frame: dict) -> str:
    """The instrument a response or stream frame is about, under either spelling."""
    return frame.get("underlying_symbol") or frame.get("symbol") or ""
