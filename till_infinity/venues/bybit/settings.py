"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.bybit import BybitProductType
from nautilus_trader.adapters.bybit.config import BybitDataClientConfig, BybitExecClientConfig
from nautilus_trader.core.nautilus_pyo3 import BybitEnvironment

from .._settings import env_for, network

#: Linear only. The FX and metals perps are linear USDT contracts; adding SPOT or
#: INVERSE here would make the client load thousands of instruments no rule names.
PRODUCTS: tuple[BybitProductType, ...] = (BybitProductType.LINEAR,)

#: `mainnet` is this venue's word for live, so the variable takes the same three
#: words as Binance's and is translated here rather than at every call site.
WHERE: dict[str, BybitEnvironment] = {
    "live": BybitEnvironment.MAINNET,
    "mainnet": BybitEnvironment.MAINNET,
    "demo": BybitEnvironment.DEMO,
    "testnet": BybitEnvironment.TESTNET,
}


KIND = "bybit"


def _where(venue: str) -> BybitEnvironment:
    return network(venue, KIND, WHERE, BybitEnvironment.MAINNET)


def data_config(venue: str) -> BybitDataClientConfig:
    return BybitDataClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def exec_config(venue: str) -> BybitExecClientConfig:
    return BybitExecClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def client_configs(venue: str) -> tuple[BybitDataClientConfig, BybitExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
