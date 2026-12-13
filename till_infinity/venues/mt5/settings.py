"""This deployment's environment, as this venue's client configs.

**Here rather than in `node/live.py`, where it was.** `venues/_resolve.py`
needs these to build an MT5 client and may not import `node` - a venue that
knows what trades on it is the direction
`tests/test_service_boundaries.py` exists to refuse. The variables are this
venue's own, so this is also where a reader looks for them.

`config.py` declares the shapes Nautilus validates; this reads the environment
into them. Keeping the two apart leaves that file the plain field list a
Nautilus adapter crate carries.
"""

from __future__ import annotations

import os

from ...utils.magic import DEFAULT_MAGIC
from .config import MT5DataClientConfig, MT5ExecClientConfig


def _env(name: str, venue: str, fallback: str | None = None) -> str | None:
    """A setting for one venue, or the shared one.

    `TRADING_MT5_URL_DERIV` beats `TRADING_MT5_URL`, so a second venue is
    added by naming what differs rather than by re-stating everything. The
    venue is upper-cased into the variable name because that is how every
    other variable here is spelled and a mixed-case one would be missed
    silently - which, for a credential, means connecting to the wrong account.
    """
    return os.environ.get(f"{name}_{venue.upper()}") or os.environ.get(name) or fallback


def data_config(venue: str) -> MT5DataClientConfig:
    """The read side. **`quote_source` is wired here and was not.**

    `data.py` implements three sources and validates the name, and this
    function never passed one - so every deploy ran `poll` whatever it asked
    for, and `push` and `ticks` were unreachable from configuration. That is
    the third feature found this way: the news client had no consumer and
    `statespace.proposals` had no subscriber, both for weeks.

    It matters beyond tidiness. `poll` asks each symbol for its latest tick
    every `poll_seconds`, so **seven symbols at 0.25s is 28 requests a second**
    and sixty-four would be 256 - on an instance with two cores, through an SSH
    tunnel. `push` is one WebSocket for every symbol, and the bridge polls
    centrally for any symbol with no EA attached, so the request count stops
    scaling with the universe whether or not the EA is there.

    It stays `poll` by default: that is what every existing deploy has been
    running, and a default that changes the transport under a working desk is
    not a default.
    """
    return MT5DataClientConfig(
        base_url=_env("TRADING_MT5_URL", venue, "http://localhost:8000"),
        api_key=_env("TRADING_MT5_API_KEY", venue),
        quote_source=_env("TRADING_MT5_QUOTE_SOURCE", venue, "poll"),
        poll_seconds=float(_env("MT5_POLL_SECONDS", venue, "0.25")),
        transport=_env("TRADING_MT5_TRANSPORT", venue, "http"),
        rpyc_host=_env("TRADING_RPYC_HOST", venue),
        rpyc_port=int(_env("TRADING_RPYC_PORT", venue, "18812")),
    )


def exec_config(venue: str) -> MT5ExecClientConfig:
    """The order side. **`magic` is per venue, and that is the point of it.**

    The magic tells this desk's orders from a human's on the same account, so
    two venues that are two accounts may share one - but two *desks* on one
    account must not, and being off by one relabels every strategy as its
    neighbour.

    **The variable is `TRADING_MAGIC`, and this read `DEFAULT_MAGIC` until
    2026-11-01** - the *constant's* name passed where a variable name belongs,
    so the documented knob reached nothing and the live one was a spelling
    nobody had written down. Every sibling passes the full variable name; this
    one did not, and the default being identical is why no deploy noticed. The
    old spelling is not kept as a fallback: it was a bug rather than an
    interface, and two names for one number is how one of them goes stale.
    """
    return MT5ExecClientConfig(
        base_url=_env("TRADING_MT5_URL", venue, "http://localhost:8000"),
        api_key=_env("TRADING_MT5_API_KEY", venue),
        magic=int(_env("TRADING_MAGIC", venue, str(DEFAULT_MAGIC))),
        transport=_env("TRADING_MT5_TRANSPORT", venue, "http"),
        rpyc_host=_env("TRADING_RPYC_HOST", venue),
        rpyc_port=int(_env("TRADING_RPYC_PORT", venue, "18812")),
    )


def client_configs(venue: str) -> tuple[MT5DataClientConfig, MT5ExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
