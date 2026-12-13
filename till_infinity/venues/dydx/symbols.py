"""The one spelling of a feed name on this venue."""

from __future__ import annotations


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a dYdX market.

    Markets are `BTC-USD`, already the shape the rules want, so this lower-cases
    and joins. `-PERP` is stripped where a venue mirror adds it.
    """
    want = symbol.upper().strip().removesuffix("-PERP")
    base, _, quote = want.partition("-")
    return f"{base}{'USD' if quote in ('USDC', 'USDT', '') else quote}".lower()
