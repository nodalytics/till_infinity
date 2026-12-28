"""The one spelling of a feed name on this venue."""

from __future__ import annotations

from ...utils.pairs import DOLLARS, split

#: Exchange symbol to the feed name the rules key on. **Explicit, because the
#: generic derivation is wrong for several**: `USDJPYUSDT` would become
#: `usdjpyusd`, and `NATGASUSDT` would become `natgasusd` where the book and
#: `research/harness/deriv_specs.json` both say `ngas`.
ALIASES: dict[str, str] = {
    "NATGASUSDT": "ngas",
    "CLUSDT": "wti",
    "BZUSDT": "brent",
    "COPPERUSDT": "copper",
    "XPTUSDT": "xptusd",
    "XPDUSDT": "xpdusd",
}

#: Nautilus names a USDⓈ-M perpetual `BTCUSDT-PERP` and the spot pair `BTCUSDT`;
#: both are the same market to a rule.
PRODUCT_SUFFIX = "-PERP"


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a Binance symbol, lower-cased.

    USDT and USDC read as USD: `XAUUSDT` is the gold feed `xauusd`, the same name the
    MT5 venue gives it, so one rule measured on one venue is nameable on the other. A
    BTC pair keeps its quote, `ETHBTC` -> `ethbtc`: it is not the dollar market.
    """
    want = symbol.upper().strip().removesuffix(PRODUCT_SUFFIX)
    if want in ALIASES:
        return ALIASES[want]
    base, quote = split(want)
    if quote == "BTC":
        return f"{base.lower()}btc"
    base = base if quote in DOLLARS else want
    return base.lower() if base.endswith(("USD", "JPY", "EUR", "GBP")) else f"{base.lower()}usd"
