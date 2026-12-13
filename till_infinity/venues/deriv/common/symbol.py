from __future__ import annotations

from nautilus_trader.model.identifiers import InstrumentId, Symbol

from till_infinity.venues.deriv.common.constants import DERIV_VENUE


def deriv_instrument_id(deriv_symbol: str) -> InstrumentId:
    """
    Build a Nautilus ``InstrumentId`` from a Deriv symbol code.

    Deriv symbol codes are already unique (e.g. ``R_50``, ``frxEURUSD``,
    ``1HZ100V``) so no side suffix is appended — unlike Kalshi which splits
    each market into YES/NO legs.
    """
    return InstrumentId(Symbol(deriv_symbol), DERIV_VENUE)


def deriv_symbol(instrument_id: InstrumentId) -> str:
    return instrument_id.symbol.value


#: The field a request body names the instrument in. **The retired
#: `/websockets/v3` host called it `symbol`; the options host that replaced it
#: calls it `underlying_symbol` and rejects the old spelling outright.** One
#: constant so a body is never built with the wrong one in two places, and
#: `legacy=True` is kept because the switch is unvalidated against a live
#: account - the adapter's own battery last ran in April 2026 against the host
#: that now answers 520.
INSTRUMENT_FIELD: str = "underlying_symbol"
INSTRUMENT_FIELD_LEGACY: str = "symbol"


def names(instrument: str, *, legacy: bool = False) -> dict[str, str]:
    """The instrument as a request body's own field, under the right name."""
    return {INSTRUMENT_FIELD_LEGACY if legacy else INSTRUMENT_FIELD: instrument}
