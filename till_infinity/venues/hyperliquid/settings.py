"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.hyperliquid.config import (
    HyperliquidDataClientConfig,
    HyperliquidExecClientConfig,
)
from nautilus_trader.adapters.hyperliquid.enums import HyperliquidProductType
from nautilus_trader.core.nautilus_pyo3 import HyperliquidEnvironment

from .._settings import env_for, network

WHERE = {
    "live": HyperliquidEnvironment.MAINNET,
    "demo": HyperliquidEnvironment.TESTNET,
    "testnet": HyperliquidEnvironment.TESTNET,
}

#: Both perpetual kinds and no spot: `PERP_HIP3` is the builder-deployed half, which
#: is the only place a non-crypto market appears here, and omitting it would make this
#: venue a coins-only duplicate of the others.
PRODUCTS: tuple[HyperliquidProductType, ...] = (
    HyperliquidProductType.PERP,
    HyperliquidProductType.PERP_HIP3,
)


KIND = "hyperliquid"


def _where(venue: str) -> HyperliquidEnvironment:
    return network(venue, KIND, WHERE, HyperliquidEnvironment.MAINNET)


def data_config(venue: str) -> HyperliquidDataClientConfig:
    # No key: market data here is public, and the data half must come up without one.
    return HyperliquidDataClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
    )


def exec_config(venue: str) -> HyperliquidExecClientConfig:
    # **A private key, not an API key.** Orders are signed, so this is a wallet
    # secret and belongs in `.secrets/`, never in a compose file or an image.
    return HyperliquidExecClientConfig(
        product_types=list(PRODUCTS),
        environment=_where(venue),
        private_key=env_for(venue, KIND, "PRIVATE_KEY"),
        account_address=env_for(venue, KIND, "ACCOUNT"),
        vault_address=env_for(venue, KIND, "VAULT"),
    )


def client_configs(venue: str) -> tuple[HyperliquidDataClientConfig, HyperliquidExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
