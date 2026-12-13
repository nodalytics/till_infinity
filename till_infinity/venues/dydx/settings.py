"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.dydx import DydxNetwork
from nautilus_trader.adapters.dydx.config import DydxDataClientConfig, DydxExecClientConfig

from .._settings import env_for, network

WHERE = {
    "live": DydxNetwork.MAINNET,
    "demo": DydxNetwork.TESTNET,
    "testnet": DydxNetwork.TESTNET,
}


KIND = "dydx"


def _where(venue: str) -> DydxNetwork:
    return network(venue, KIND, WHERE, DydxNetwork.MAINNET)


def data_config(venue: str) -> DydxDataClientConfig:
    # The address is read even for data: dYdX's data client uses it for the
    # account channel, and it is public information rather than a secret.
    return DydxDataClientConfig(
        environment=_where(venue),
        wallet_address=env_for(venue, KIND, "WALLET"),
    )


def exec_config(venue: str) -> DydxExecClientConfig:
    # **A mnemonic-derived key, not an API key**, so it is a wallet secret.
    return DydxExecClientConfig(
        environment=_where(venue),
        wallet_address=env_for(venue, KIND, "WALLET"),
        private_key=env_for(venue, KIND, "PRIVATE_KEY"),
        subaccount=int(env_for(venue, KIND, "SUBACCOUNT", "0") or 0),
    )


def client_configs(venue: str) -> tuple[DydxDataClientConfig, DydxExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
