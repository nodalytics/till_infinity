"""The one spelling of a feed name on this venue."""

from __future__ import annotations

from ...utils.pairs import DOLLARS, split

#: Exchange symbol to the feed name the rules key on. **`XAUT` is not gold**: it is
#: Tether Gold, an ERC-20 token with its own basis and its own dated contracts, and
#: folding it onto `xauusd` would put a crypto feed under a metals rule.
ALIASES: dict[str, str] = {
    "XAUTUSDT": "xaut",
    "XAUTPERP": "xaut",
}

#: Nautilus appends the product to a Bybit symbol - `BTCUSDT-SPOT`, `BTCUSDT-LINEAR` -
#: because one pair trades in several books; the feed is the pair.
PRODUCT_SUFFIXES: tuple[str, ...] = ("-SPOT", "-LINEAR", "-INVERSE", "-OPTION")


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a Bybit symbol, lower-cased.

    FX here is doubly quoted - `EURUSDUSDT` is EURUSD settled in USDT - so the
    trailing quote comes off and what is left is already the feed name. USDC, and the
    USDC perpetual `BTCPERP`, read as USD; a BTC pair keeps its quote, `ethbtc`.
    """
    want = symbol.upper().strip()
    for suffix in PRODUCT_SUFFIXES:
        want = want.removesuffix(suffix)
    if want in ALIASES:
        return ALIASES[want]
    base, quote = split(want)
    if quote == "BTC":
        return f"{base.lower()}btc"
    base = base if quote in DOLLARS else want
    return base.lower() if base.endswith(("USD", "JPY", "EUR", "GBP")) else f"{base.lower()}usd"
