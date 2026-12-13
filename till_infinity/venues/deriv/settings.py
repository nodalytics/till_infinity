"""The environment into the two client configs a node registers.

**This venue's client is ours**, unlike the six exchanges: Nautilus 1.231.0 ships
no Deriv adapter, so the package beside this file is a full adapter rather than a
config shim. What belongs *here* is only what every venue answers - which network,
and whose credentials.
"""

from __future__ import annotations

from nautilus_trader.model.identifiers import Venue

from .._settings import env_for, network
from .common.constants import DERIV_REST_BASE, DERIV_WS_NEW_PUBLIC
from .config import DerivDataClientConfig, DerivExecClientConfig

KIND = "deriv"

#: **Deriv has a demo account and no testnet**, so the two words that mean "not
#: real money" both land on the same place. Said explicitly rather than left to a
#: `.get` default, so a deployment asking for `testnet` gets demo and not live.
WHERE: dict[str, bool] = {"live": False, "demo": True, "testnet": True}


def _demo(venue: str) -> bool:
    return bool(network(venue, KIND, WHERE, False))


def _auth(venue: str) -> dict[str, str | None]:
    # **Passed explicitly, never left to the adapter's own `os.getenv`.**
    # `common/credentials.py` reads DERIV_APP_ID directly, which would ignore the
    # venue-suffixed name and give two accounts on one broker the same key.
    return {
        "app_id": env_for(venue, KIND, "APP_ID"),
        "api_token": env_for(venue, KIND, "API_TOKEN"),
        "oauth_token": env_for(venue, KIND, "OAUTH_TOKEN"),
    }


def data_config(venue: str) -> DerivDataClientConfig:
    return DerivDataClientConfig(
        venue=Venue(venue),
        base_url_ws=env_for(venue, KIND, "WS_URL", DERIV_WS_NEW_PUBLIC),
        base_url_http=env_for(venue, KIND, "HTTP_URL", DERIV_REST_BASE),
        demo=_demo(venue),
        **_auth(venue),
    )


def exec_config(venue: str) -> DerivExecClientConfig:
    return DerivExecClientConfig(
        venue=Venue(venue),
        base_url_ws=env_for(venue, KIND, "WS_URL", DERIV_WS_NEW_PUBLIC),
        base_url_http=env_for(venue, KIND, "HTTP_URL", DERIV_REST_BASE),
        demo=_demo(venue),
        **_auth(venue),
    )


def client_configs(venue: str) -> tuple[DerivDataClientConfig, DerivExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
