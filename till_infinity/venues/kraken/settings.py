"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.kraken import KrakenEnvironment, KrakenProductType
from nautilus_trader.adapters.kraken.config import KrakenDataClientConfig, KrakenExecClientConfig

from .._settings import env_for, network

WHERE = {
    "live": KrakenEnvironment.LIVE,
    "demo": KrakenEnvironment.DEMO,
    "testnet": KrakenEnvironment.DEMO,
}

#: Futures only. Spot would load Kraken's whole pair list, which no rule names,
#: and spot has no funding so the carry accounting would not apply to it.
PRODUCTS: tuple[KrakenProductType, ...] = (KrakenProductType.FUTURES,)


KIND = "kraken"


def _where(venue: str) -> KrakenEnvironment:
    return network(venue, KIND, WHERE, KrakenEnvironment.LIVE)


def data_config(venue: str) -> KrakenDataClientConfig:
    return KrakenDataClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def exec_config(venue: str) -> KrakenExecClientConfig:
    return KrakenExecClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def client_configs(venue: str) -> tuple[KrakenDataClientConfig, KrakenExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
