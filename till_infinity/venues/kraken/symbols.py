"""The one spelling of a feed name on this venue."""

from __future__ import annotations

#: **Kraken calls bitcoin XBT.** Its own legacy ISO-style spelling, so a feed keyed
#: `xbtusd` would never match the `btcusd` every other venue and the research
#: corpus use, and the same rule would read as two instruments.
RENAMED: dict[str, str] = {"XBT": "BTC", "XDG": "DOGE"}

#: Futures product prefixes: `PI_` perpetual inverse, `PF_` perpetual flexible,
#: `FI_`/`FF_` dated. Stripped because the feed is the market, not the product.
PREFIXES: tuple[str, ...] = ("PI_", "PF_", "FI_", "FF_")


def feed_of_symbol(symbol: str) -> str:
    """The feed name for a Kraken pair or futures symbol."""
    want = symbol.upper().strip()
    for prefix in PREFIXES:
        if want.startswith(prefix):
            want = want[len(prefix) :]
    base, _, quote = want.replace("/", "-").partition("-")
    if not quote:
        base, quote = want[:-3] or want, want[-3:]
    base = RENAMED.get(base, base)
    return f"{base}{'USD' if quote in ('USDT', 'USDC', 'ZUSD') else quote or 'USD'}".lower()
