"""The one spelling of a feed name on this venue."""

from __future__ import annotations

#: Exchange symbol to the feed name the rules key on. **`XAUT` is not gold**: it is
#: Tether Gold, an ERC-20 token with its own basis and its own dated contracts, and
#: folding it onto `xauusd` would put a crypto feed under a metals rule.
ALIASES: dict[str, str] = {
    "XAUTUSDT": "xaut",
    "XAUTPERP": "xaut",
}


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a Bybit symbol, lower-cased and USDT-quoted.

    FX here is doubly quoted - `EURUSDUSDT` is EURUSD settled in USDT - so the
    trailing quote comes off and what is left is already the feed name.
    """
    want = symbol.upper().strip()
    if want in ALIASES:
        return ALIASES[want]
    base = want[:-4] if want.endswith("USDT") else want
    return base.lower() if base.endswith(("USD", "JPY", "EUR", "GBP")) else f"{base.lower()}usd"
