"""The environment into the two client configs a node registers.

**This venue's client is ours**, unlike the six exchanges: Nautilus 1.231.0 ships
no Deriv adapter, so the package beside this file is a full adapter rather than a
config shim. What belongs *here* is only what every venue answers - which network,
and whose credentials.
"""

from __future__ import annotations

from nautilus_trader.model.identifiers import Venue

from .._settings import env_for
from .common.constants import DERIV_REST_BASE, DERIV_WS_PUBLIC
from .config import DerivDataClientConfig, DerivExecClientConfig
from .contracts import ContractSpec

KIND = "deriv"

#: **Deriv has a demo account and no testnet**, so the two words that mean "not
#: real money" both land on the same place. Said explicitly rather than left to a
#: `.get` default, so a deployment asking for `testnet` gets demo and not live.
WHERE: dict[str, bool] = {"live": False, "demo": True, "testnet": True}


def _demo(venue: str) -> bool:
    """Refuses a word it does not know: unlike other venues, the fallback here is real money."""
    said = (env_for(venue, KIND, "ENV", "live") or "live").strip().lower()
    if said not in WHERE:
        raise ValueError(
            f"TRADING_{venue.upper()}_ENV={said!r} is not one of {sorted(WHERE)}; "
            "refusing to guess between the demo and the real account"
        )
    return WHERE[said]


def data_config(venue: str) -> DerivDataClientConfig:
    """Market data needs no credentials. `CONTRACTS` is comma-separated specs (`R_75:CALL:5m`)."""
    specs = env_for(venue, KIND, "CONTRACTS", "") or ""
    listed = [ContractSpec.parse(text) for text in specs.split(",") if text.strip()]
    # Each fixed-payout contract brings its complement, so its short side is quoted too.
    shorts = [c for spec in listed if spec.fixed_payout and (c := spec.complement())]
    contracts = tuple(dict.fromkeys(str(spec) for spec in [*listed, *shorts]))
    return DerivDataClientConfig(
        venue=Venue(venue),
        base_url_ws=env_for(venue, KIND, "WS_URL", DERIV_WS_PUBLIC),
        contracts=contracts,
    )


def exec_config(venue: str) -> DerivExecClientConfig:
    # Every credential comes through `env_for`, which reads the venue's own name
    # first, so two Deriv accounts on one node carry two keys.
    return DerivExecClientConfig(
        venue=Venue(venue),
        base_url_http=env_for(venue, KIND, "HTTP_URL", DERIV_REST_BASE),
        demo=_demo(venue),
        app_id=env_for(venue, KIND, "APP_ID"),
        api_token=env_for(venue, KIND, "API_TOKEN"),
        oauth_token=env_for(venue, KIND, "OAUTH_TOKEN"),
        account_id=env_for(venue, KIND, "ACCOUNT_ID"),
    )


def client_configs(venue: str) -> tuple[DerivDataClientConfig, DerivExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
