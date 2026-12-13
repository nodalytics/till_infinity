"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.okx.config import OKXDataClientConfig, OKXExecClientConfig
from nautilus_trader.core.nautilus_pyo3 import OKXEnvironment

from .._settings import env_for, network

WHERE = {"live": OKXEnvironment.LIVE, "demo": OKXEnvironment.DEMO, "testnet": OKXEnvironment.DEMO}


KIND = "okx"


def _where(venue: str) -> OKXEnvironment:
    return network(venue, KIND, WHERE, OKXEnvironment.LIVE)


def _auth(venue: str) -> dict[str, str | None]:
    # Three parts, not two: OKX signs with a passphrase as well as the secret.
    return {
        "api_key": env_for(venue, KIND, "API_KEY"),
        "api_secret": env_for(venue, KIND, "API_SECRET"),
        "api_passphrase": env_for(venue, KIND, "API_PASSPHRASE"),
    }


def data_config(venue: str) -> OKXDataClientConfig:
    return OKXDataClientConfig(environment=_where(venue), **_auth(venue))


def exec_config(venue: str) -> OKXExecClientConfig:
    return OKXExecClientConfig(environment=_where(venue), **_auth(venue))


def client_configs(venue: str) -> tuple[OKXDataClientConfig, OKXExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
