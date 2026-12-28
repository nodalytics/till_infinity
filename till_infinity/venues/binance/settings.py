"""The environment into the two client configs a node registers."""

from __future__ import annotations

import os

from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
from nautilus_trader.adapters.binance.config import BinanceDataClientConfig, BinanceExecClientConfig
from nautilus_trader.model.identifiers import Venue

from .._settings import env_for, network

WHERE = {
    "live": BinanceEnvironment.LIVE,
    "demo": BinanceEnvironment.DEMO,
    "testnet": BinanceEnvironment.TESTNET,
}

#: `TRADING_<VENUE>_PRODUCT`. USDⓈ-M by default, because the non-crypto perps are
#: listed there and nowhere else; `spot` is a separate account with its own symbols.
PRODUCTS: dict[str, BinanceAccountType] = {
    "futures": BinanceAccountType.USDT_FUTURES,
    "spot": BinanceAccountType.SPOT,
}


KIND = "binance"

#: The USDⓈ-M account beside a `spot` BINANCE venue: its keys and network fall back to
#: `TRADING_BINANCE_*`, its product does not, so it is futures whatever BINANCE trades.
FUTURES = "BINANCEFUT"

#: Nautilus's suffix for a USDⓈ-M perpetual: `BTCUSDT-PERP`.
PERP = "-PERP"


def _where(venue: str) -> BinanceEnvironment:
    return network(venue, KIND, WHERE, BinanceEnvironment.LIVE)


def product(venue: str) -> BinanceAccountType:
    """This venue's account. An unknown word raises, so a typo fails the start."""
    if venue.upper() == FUTURES:
        said = os.environ.get(f"TRADING_{FUTURES}_PRODUCT") or "futures"
    else:
        said = env_for(venue, KIND, "PRODUCT", "futures") or "futures"
    said = said.strip().lower()
    if said not in PRODUCTS:
        raise ValueError(
            f"TRADING_{venue.upper()}_PRODUCT={said!r} is not a Binance account: one of "
            f"{', '.join(PRODUCTS)}. One venue holds one account; list {FUTURES} beside a "
            f"spot venue for its perps."
        )
    return PRODUCTS[said]


def _binance(venue: str) -> bool:
    from .._resolve import kind

    return kind(venue) == KIND


def perps_beside(venue: str, listed: tuple[str, ...]) -> tuple[str, str] | None:
    """The one futures venue in `listed` holding a spot venue's perps, with their suffix."""
    if not _binance(venue) or not product(venue).is_spot:
        return None
    found = [v for v in listed if v != venue and _binance(v) and product(v).is_futures]
    if len(found) > 1:
        raise ValueError(f"{venue}'s perps are ambiguous: {', '.join(found)} are all futures")
    return (found[0], PERP) if found else None


def data_config(venue: str) -> BinanceDataClientConfig:
    return BinanceDataClientConfig(
        venue=Venue(venue),
        account_type=product(venue),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def exec_config(venue: str) -> BinanceExecClientConfig:
    # **The venue on both halves, or two accounts collapse into one.** Nautilus
    # allows one execution client per `Venue` and refuses the second, so the way
    # to hold two Binance accounts is for them to be two venues - which only
    # works if the order half carries the name as well as the data half.
    account = product(venue)
    return BinanceExecClientConfig(
        venue=Venue(venue),
        account_type=account,
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
        # Spot has no reduce-only flag. The order keeps it, so the risk engine still
        # refuses a stop that would open a short; only the request leaves it out.
        use_reduce_only=not account.is_spot,
    )


def client_configs(venue: str) -> tuple[BinanceDataClientConfig, BinanceExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)


def refusal(venue: str) -> str:
    """Why this venue's order client cannot log in, or "". Never quotes the key.

    Spot logs in over the WebSocket API, which accepts only an Ed25519 key; futures
    falls back to a REST listen key for HMAC. Read with the adapter's own detector.
    """
    from nautilus_trader.adapters.binance.common.credentials import (
        get_api_secret,
        is_ed25519_private_key,
    )

    account = product(venue)
    if account.is_futures:
        return ""
    secret = env_for(venue, KIND, "API_SECRET")
    if secret is None:
        try:
            secret = get_api_secret(account, _where(venue))
        except Exception:
            return ""
    if not secret or is_ed25519_private_key(secret):
        return ""
    return (
        f"Binance {account.value.lower()} logs in over the WebSocket API, which accepts only "
        f"an Ed25519 key, and the secret configured for {venue} is not one (an HMAC secret). "
        f"Create an Ed25519 API key and set its private key as "
        f"TRADING_{venue.upper()}_API_SECRET or TRADING_{KIND.upper()}_API_SECRET."
    )
