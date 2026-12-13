"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
from nautilus_trader.adapters.binance.config import BinanceDataClientConfig, BinanceExecClientConfig
from nautilus_trader.model.identifiers import Venue

from .._settings import env_for, network

WHERE = {
    "live": BinanceEnvironment.LIVE,
    "demo": BinanceEnvironment.DEMO,
    "testnet": BinanceEnvironment.TESTNET,
}


KIND = "binance"


def _where(venue: str) -> BinanceEnvironment:
    return network(venue, KIND, WHERE, BinanceEnvironment.LIVE)


def data_config(venue: str) -> BinanceDataClientConfig:
    return BinanceDataClientConfig(
        venue=Venue(venue),
        # USDⓈ-M, because the non-crypto perps are listed there and nowhere else.
        account_type=BinanceAccountType.USDT_FUTURES,
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def exec_config(venue: str) -> BinanceExecClientConfig:
    # **The venue on both halves, or two accounts collapse into one.** Nautilus
    # allows one execution client per `Venue` and refuses the second, so the way
    # to hold two Binance accounts is for them to be two venues - which only
    # works if the order half carries the name as well as the data half.
    return BinanceExecClientConfig(
        venue=Venue(venue),
        account_type=BinanceAccountType.USDT_FUTURES,
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def client_configs(venue: str) -> tuple[BinanceDataClientConfig, BinanceExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
