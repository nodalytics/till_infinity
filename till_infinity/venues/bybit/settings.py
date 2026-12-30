"""The environment into the two client configs a node registers."""

from __future__ import annotations

import logging

from nautilus_trader.adapters.bybit import BybitProductType
from nautilus_trader.adapters.bybit.config import BybitDataClientConfig, BybitExecClientConfig
from nautilus_trader.core.nautilus_pyo3 import BybitEnvironment, BybitMarginMode

from .._settings import env_for, network

_LOG = logging.getLogger(__name__)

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

#: `TRADING_<VENUE>_MARGIN_MODE`. Account-wide on a unified account, so it moves every
#: product's margin on that account, spot included: unset leaves the account as it is.
MARGIN_MODES: dict[str, BybitMarginMode] = {
    "isolated": BybitMarginMode.ISOLATED_MARGIN,
    "regular": BybitMarginMode.REGULAR_MARGIN,
    "portfolio": BybitMarginMode.PORTFOLIO_MARGIN,
}


def leverage(venue: str) -> int:
    """`TRADING_<VENUE>_LEVERAGE`, a whole number of at least 1; 1 when unset or unreadable.
    Set on each perpetual before its first order from this node."""
    try:
        return max(1, int(env_for(venue, KIND, "LEVERAGE", "1") or "1"))
    except ValueError:
        return 1


def margin_word(venue: str) -> str | None:
    """`TRADING_<VENUE>_MARGIN_MODE` as one of `MARGIN_MODES`' words; None unset or unknown."""
    said = (env_for(venue, KIND, "MARGIN_MODE", "") or "").strip().lower()
    return said if said in MARGIN_MODES else None


def margin_mode(venue: str) -> BybitMarginMode | None:
    word = margin_word(venue)
    return MARGIN_MODES[word] if word else None


def _where(venue: str) -> BybitEnvironment:
    return network(venue, KIND, WHERE, BybitEnvironment.MAINNET)


def products(venue: str) -> tuple[BybitProductType, ...]:
    """This venue's products. An unknown word raises, so a typo fails the start."""
    said = (env_for(venue, KIND, "PRODUCT", "linear") or "linear").strip().lower()
    words = {w.strip() for w in said.split(",") if w.strip()}
    if words <= {"spot", "linear"}:
        said = ",".join(w for w in ("spot", "linear") if w in words)
    if said not in BY_WORD:
        raise ValueError(
            f"TRADING_{venue.upper()}_PRODUCT={said!r} is not a Bybit product: one of "
            f"{', '.join(BY_WORD)}"
        )
    return BY_WORD[said]


def data_products(venue: str) -> tuple[BybitProductType, ...]:
    """`TRADING_<VENUE>_DATA_PRODUCTS` (`spot,linear`), else `products`. Data only: the
    execution client keeps `products`, so a spot account stays CASH while it reads the perp."""
    said = env_for(venue, KIND, "DATA_PRODUCTS", "") or ""
    words = [w.strip().lower() for w in said.split(",") if w.strip()]
    chosen = tuple(dict.fromkeys(p for w in words for p in BY_WORD.get(w, ())))
    return chosen or products(venue)


def data_config(venue: str) -> BybitDataClientConfig:
    return BybitDataClientConfig(
        product_types=list(data_products(venue)),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
    )


def exec_config(venue: str) -> BybitExecClientConfig:
    if margin_mode(venue) is not None and BybitProductType.SPOT in products(venue):
        _LOG.warning(
            f"TRADING_{venue.upper()}_MARGIN_MODE on a venue serving spot: the client sets it "
            "once at connect when the account reads otherwise; an entry tagged with a mode is "
            "denied unless the account reads as that mode"
        )
    return BybitExecClientConfig(
        product_types=list(products(venue)),
        environment=_where(venue),
        api_key=env_for(venue, KIND, "API_KEY"),
        api_secret=env_for(venue, KIND, "API_SECRET"),
        margin_mode=margin_mode(venue) if BybitProductType.SPOT not in products(venue) else None,
    )


def client_configs(venue: str) -> tuple[BybitDataClientConfig, BybitExecClientConfig]:
    """Both halves for one venue, which is what `_registry.Venue` asks for."""
    return data_config(venue), exec_config(venue)
