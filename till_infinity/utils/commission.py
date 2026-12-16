"""A venue's commission as a share of the position, per instrument, in the shared cache.

Written by the venue client that prices it and read by `risk.volstate.decision`, which
may not import a venue. Deriv rounds a commission to the cent, so the reading from the
largest position priced is kept: a cent is a smaller error on a larger fee.
"""

from __future__ import annotations

import json
from typing import Any

KEY = "venue.commission."


def key(instrument_id: object) -> str:
    return f"{KEY}{instrument_id}"


def note(cache: Any, instrument_id: object, *, commission: float, size: float) -> None:
    """Record `commission` charged on a position of `size`, both in account currency."""
    # Zero is a fee that rounded below a cent at this size, not a free contract.
    if commission <= 0.0 or size <= 0.0:
        return
    raw = cache.get(key(instrument_id))
    if raw and json.loads(raw)["size"] > size:
        return
    cache.add(key(instrument_id), json.dumps({"rate": commission / size, "size": size}).encode())


def rate(cache: Any, instrument_id: object) -> float | None:
    """The round-trip commission as a share of the position, or None until one is priced."""
    raw = cache.get(key(instrument_id))
    return float(json.loads(raw)["rate"]) if raw else None


__all__ = ["KEY", "key", "note", "rate"]
