"""The one spelling of a feed name on this venue."""

from __future__ import annotations


def feed_of_symbol(symbol: str) -> str:
    """The feed name for an OKX instrument id.

    OKX hyphenates and names the product: `BTC-USDT-SWAP` is the perpetual and
    `BTC-USDT` the spot, and both are the feed `btcusd` because a rule names a
    market, not a settlement. `USDT` and `USDC` are read as USD.
    """
    parts = [p for p in symbol.upper().strip().split("-") if p not in ("SWAP", "FUTURES")]
    if not parts:
        return symbol.lower()
    base = parts[0]
    quote = parts[1] if len(parts) > 1 else "USD"
    return f"{base}{'USD' if quote in ('USDT', 'USDC') else quote}".lower()
