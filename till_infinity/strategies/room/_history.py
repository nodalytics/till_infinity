"""The scanned coins' hourly bars as one blob, so a restart fetches only the hours since.

Raw machine bytes behind a JSON header of lengths: 620 coins of 2,000 bars are 50 MB and
pack in 0.2 to 0.5 s; zlib at level 1 saved 11% of a random-walk blob in 20 s, so none.
"""

from __future__ import annotations

import json
from typing import Any

FIELDS = ("ts", "high", "low", "close", "qv")


def pack(coins: dict[str, Any], keep: int) -> bytes:
    """Each coin's last `keep` bars."""
    header = {key: min(len(coin.ts), keep) for key, coin in coins.items() if coin.ts}
    body = b"".join(
        getattr(coins[key], f)[-n:].tobytes() for key, n in header.items() for f in FIELDS
    )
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
