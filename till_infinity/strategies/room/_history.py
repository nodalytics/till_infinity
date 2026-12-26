"""The scanned coins' hourly bars as one blob, so a restart fetches only the hours since.

Raw machine bytes behind a JSON header of lengths: 200 coins of 2,000 bars are 16 MB and
pack in about 20 ms; zlib at level 1 took 0.6 s of the loop to save a third of the size.
"""

from __future__ import annotations

import json
from typing import Any

FIELDS = ("ts", "high", "low", "close", "qv")


def pack(coins: dict[str, Any]) -> bytes:
    header = {key: len(coin.ts) for key, coin in coins.items() if coin.ts}
    body = b"".join(getattr(coins[key], f).tobytes() for key in header for f in FIELDS)
    return json.dumps(header).encode() + b"\n" + body


def unpack(raw: bytes | None, make: Any) -> dict[str, Any]:
    """`pack`'s coins, each built by `make()`; empty for none or for a blob that will not read."""
    if not raw:
        return {}
    try:
        cut = raw.index(b"\n")
        header = json.loads(raw[:cut])
        at, out = cut + 1, {}
        for key, n in header.items():
            coin = make()
            for f in FIELDS:
                series = getattr(coin, f)
                size = n * series.itemsize
                series.frombytes(raw[at : at + size])
                at += size
            out[key] = coin
    except (ValueError, TypeError, AttributeError):
        return {}
    return out if at == len(raw) else {}
