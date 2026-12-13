"""The two questions every venue's settings ask, asked once.

**The venue name sits inside the variable, not after it**: `TRADING_BINANCE_A_API_KEY`,
because one broker may hold two accounts and Nautilus allows one execution client per
`Venue`. The kind-level name is the fallback, so a single-account deployment writes
`TRADING_BINANCE_API_KEY` and nothing else.

Each adapter also spells the network differently - LIVE/DEMO on OKX and Kraken,
MAINNET/TESTNET on Hyperliquid and dYdX - so a deployment says one of **live, demo,
testnet** and each venue translates it through its own `WHERE` table.
"""

from __future__ import annotations

import os
from typing import Any

#: The words a deployment may use, whatever the venue calls them.
WORDS: tuple[str, ...] = ("live", "demo", "testnet")


def setting(name: str, venue: str, fallback: str | None = None) -> str | None:
    """A named variable, venue-suffixed first, then bare, then the fallback."""
    return os.environ.get(f"{name}_{venue.upper()}") or os.environ.get(name) or fallback


def env_for(venue: str, kind: str, what: str, fallback: str | None = None) -> str | None:
    """`TRADING_<VENUE>_<WHAT>`, then `TRADING_<KIND>_<WHAT>`, then the fallback.

    Two reads and not one so that two accounts on one broker carry two keys: the
    adapters otherwise read a single global key per broker and the second account
    would quietly trade the first's book.
    """
    return (
        os.environ.get(f"TRADING_{venue.upper()}_{what}")
        or os.environ.get(f"TRADING_{kind.upper()}_{what}")
        or fallback
    )


def network(venue: str, kind: str, table: dict[str, Any], default: Any) -> Any:
    """This venue's network enum, from one word in the environment.

    **Live unless told otherwise, and never inferred from a key's shape**: a testnet
    key against a live base URL places real orders. An unrecognised word returns
    `default` rather than raising, because a node must not fail to start over a typo.
    """
    said = (env_for(venue, kind, "ENV", "live") or "live").strip().lower()
    return table.get(said, default)
