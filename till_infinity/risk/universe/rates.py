"""USD per unit of each quote, as the last universe scan read it, kept in the node's cache.

The scan reads every ticker anyway, so a desk on `ETHBTC` needs no `BTCUSDT` feed of its own.
"""

from __future__ import annotations

import json

KEY = "universe.usd.{venue}"
#: Older than this and a rate is not used: two missed hourly scans.
MAX_AGE_S = 3 * 3600.0


def write(cache, venue: str, rates: dict[str, float], at_s: float) -> None:
    cache.add(KEY.format(venue=venue), json.dumps({"at": at_s, "usd": rates}).encode())


def read(cache, venue: str, now_s: float, max_age_s: float = MAX_AGE_S) -> dict[str, float]:
    """The last scan's rates on `venue`; empty when there are none or they are stale."""
    try:
        raw = cache.get(KEY.format(venue=venue))
        saved = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not saved or now_s - float(saved.get("at") or 0) > max_age_s:
        return {}
    return {str(k): float(v) for k, v in (saved.get("usd") or {}).items() if float(v) > 0}
