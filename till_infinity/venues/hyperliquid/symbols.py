"""The one spelling of a feed name on this venue."""

from __future__ import annotations


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a Hyperliquid symbol.

    Perps are named by the bare coin - `BTC`, not `BTCUSD` - because everything
    is quoted against USDC, so the quote is implied and added here. A spot pair
    arrives hyphenated or slashed and keeps its own quote.
    """
    want = symbol.upper().strip().replace("/", "-")
    base, _, quote = want.partition("-")
    if not quote:
        return f"{base.lower()}usd"
    return f"{base}{'USD' if quote in ('USDC', 'USDT') else quote}".lower()
