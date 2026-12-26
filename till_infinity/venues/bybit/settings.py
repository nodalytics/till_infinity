"""The environment into the two client configs a node registers."""

from __future__ import annotations

from nautilus_trader.adapters.bybit import BybitProductType
from nautilus_trader.adapters.bybit.config import BybitDataClientConfig, BybitExecClientConfig
from nautilus_trader.core.nautilus_pyo3 import BybitEnvironment

from .._settings import env_for, network

#: Linear by default. The FX and metals perps are linear USDT contracts; loading SPOT
#: or INVERSE beside them would pull in thousands of instruments no rule names.
PRODUCTS: tuple[BybitProductType, ...] = (BybitProductType.LINEAR,)

#: `TRADING_<VENUE>_PRODUCT`. `spot,linear` serves both books to one client, which a
#: hedged rule needs: Nautilus allows one execution client per venue, and both are BYBIT.
#: The account is then MARGIN, so `strategies._spot.spot` reads a `-SPOT` symbol as spot.
BY_WORD: dict[str, tuple[BybitProductType, ...]] = {
    "linear": PRODUCTS,
    "spot": (BybitProductType.SPOT,),
    "spot,linear": (BybitProductType.SPOT, BybitProductType.LINEAR),
}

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


def products(venue: str) -> tuple[BybitProductType, ...]:
    """This venue's products. An unknown word is linear, as an unknown network is live."""
    said = (env_for(venue, KIND, "PRODUCT", "linear") or "linear").strip().lower()
    words = {w.strip() for w in said.split(",") if w.strip()}
    said = (
        ",".join(w for w in ("spot", "linear") if w in words)
        if words <= {"spot", "linear"}
        else said
    )
    return BY_WORD.get(said, PRODUCTS)


def data_config(venue: str) -> BybitDataClientConfig:
    return BybitDataClientConfig(
        product_types=list(products(venue)),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def leverages(venue: str) -> dict[str, int] | None:
    """`TRADING_<VENUE>_LEVERAGES="SOLUSDT-LINEAR=1,..."`, set on each perp at connect.

    None when unset, which leaves every symbol's leverage as the account has it.
    """
    said = env_for(venue, KIND, "LEVERAGES", "") or ""
    out = {}
    for pair in said.split(","):
        symbol, _, value = pair.partition("=")
        if symbol.strip() and value.strip().isdigit() and int(value) > 0:
            out[symbol.strip().upper()] = int(value)
    return out or None


def exec_config(venue: str) -> BybitExecClientConfig:
    return BybitExecClientConfig(
        product_types=list(products(venue)),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
        futures_leverages=leverages(venue),
    )


def client_configs(venue: str) -> tuple[BybitDataClientConfig, BybitExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
