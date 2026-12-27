"""Base and quote of a crypto exchange symbol, for the quotes a book may trade."""

from __future__ import annotations

#: The quotes a scan may take. `USDT` is matched first, so `ETHBTCUSDT` is ETHBTC in USDT.
QUOTES: tuple[str, ...] = ("USDT", "USDC", "BTC")
#: Quotes read as dollars, as every venue's feed derivation reads USDT.
DOLLARS: frozenset[str] = frozenset({"USDT", "USDC"})
#: The quote every other quote is priced in, and the one sizing reads equity in.
HOME = "USDT"
#: Nautilus's product suffixes; none is part of the pair.
SUFFIXES: tuple[str, ...] = ("-SPOT", "-LINEAR", "-INVERSE", "-OPTION", "-PERP")
#: Bybit names a USDC perpetual `BTCPERP`, with no quote in the symbol.
BYBIT_USDC_PERP = "PERP"


def product(symbol: str) -> tuple[str, str]:
    """`ETHBTC-SPOT.BYBIT` -> (`ETHBTC`, `-SPOT`): the exchange symbol and Nautilus's suffix."""
    raw = str(symbol).split(".", 1)[0].upper().strip()
    for suffix in SUFFIXES:
        if raw.endswith(suffix):
            return raw.removesuffix(suffix), suffix
    return raw, ""


def split(symbol: str) -> tuple[str, str]:
    """(base, quote) for a quote in `QUOTES`, else (symbol, ""): `ETHBTC-SPOT` -> (ETH, BTC)."""
    raw, _ = product(symbol)
    for quote in QUOTES:
        if raw.endswith(quote) and len(raw) > len(quote):
            return raw.removesuffix(quote), quote
    if raw.endswith(BYBIT_USDC_PERP) and len(raw) > len(BYBIT_USDC_PERP):
        return raw.removesuffix(BYBIT_USDC_PERP), "USDC"
    return raw, ""


def base(symbol: str) -> str:
    """The coin a symbol trades, whatever it is quoted in: `ETHUSDT` and `ETHBTC` are `ETH`."""
    return split(symbol)[0]


def siblings(symbol: str) -> list[str]:
    """The same base and product in each other quote: `ETHUSDT-SPOT` -> `ETHUSDC-SPOT`, ...
    A Bybit linear USDC sibling is its perpetual, `ETHPERP-LINEAR`."""
    coin, quote = split(symbol)
    if not quote:
        return []
    _, suffix = product(symbol)
    out = []
    for q in QUOTES:
        if q in (quote, coin):
            continue
        usdc_perp = q == "USDC" and suffix == "-LINEAR"
        out.append(f"{coin}{BYBIT_USDC_PERP if usdc_perp else q}{suffix}")
    return out


def parse(raw: str | None, default: tuple[str, ...] = (HOME,)) -> tuple[str, ...]:
    """`USDT, usdc,BTC` -> (USDT, USDC, BTC); empty is `default`. Raises on a quote not in
    `QUOTES`, which the symbol split and the dollar conversion would not know."""
    said = tuple(dict.fromkeys(w.strip().upper() for w in (raw or "").split(",") if w.strip()))
    unknown = [q for q in said if q not in QUOTES]
    if unknown:
        raise ValueError(f"quotes {', '.join(unknown)} are not tradable; one of {QUOTES}")
    return said or default
