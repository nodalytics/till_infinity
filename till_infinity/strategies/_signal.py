"""The pieces of a trade signal every rule writes the same way, and its publish."""

from __future__ import annotations

from typing import Any

from ..utils import topics

MINUS = "\u2212"
DASH = "\u2013"
TIMES = "\u00d7"


def spot(instrument: Any) -> bool:
    """Signals are posted for spot pairs only."""
    return type(instrument).__name__ == "CurrencyPair"


def pair(instrument: Any) -> str:
    return f"{instrument.base_currency.code}/{instrument.quote_currency.code}"


def market_label(instrument: Any) -> str:
    """`Spot`, `Perp USDT`, `Perp USDC` or `Future <settle>`, from the instrument traded:
    the one place an alert says which market a trade is on."""
    if spot(instrument):
        return "Spot"
    settles = getattr(instrument, "settlement_currency", None) or instrument.quote_currency
    kind = "Future" if type(instrument).__name__ == "CryptoFuture" else "Perp"
    return f"{kind} {settles.code}"


def side_label(instrument: Any, side: int) -> str:
    """`Long` or `Short`. A short on spot cannot exist, so asking for one raises."""
    if side < 0 and spot(instrument):
        raise ValueError(f"{instrument.id}: a spot pair cannot be short")
    return "Long" if side > 0 else "Short"


#: Venue labels that name an account rather than the exchange an alert should show.
EXCHANGES = {"BINANCEFUT": "Binance"}


def where(instrument: Any) -> str:
    venue = instrument.id.venue.value
    return f"{EXCHANGES.get(venue, venue.title())} {market_label(instrument)}"


def price(instrument: Any, value: float) -> str:
    """At the instrument's tick precision, as an order would carry it."""
    return str(instrument.make_price(value))


def pct(fraction: float, places: int = 0) -> str:
    """`+10%`, or a loss with a real minus sign rather than a hyphen."""
    text = f"{fraction * 100:+.{places}f}%"
    return text.replace("-", MINUS)


def head(mark: str, verb: str, instrument: Any) -> str:
    return f"{mark} {verb} · {pair(instrument)}  ({where(instrument)})"


def usd(value: float) -> str:
    if value >= 1e6:
        return f"${value / 1e6:.1f}M"
    return f"${value / 1e3:.1f}k" if value >= 1e3 else f"${value:.0f}"


def book_rows(book: dict | None) -> list[tuple[str, str]]:
    """`book_view`'s readings as the message shows them; an absent reading drops its part."""
    book = book or {}
    rows = []
    shares = [f"{book[f'imb{n}']:.0%} within {n}%" for n in (1, 2) if f"imb{n}" in book]
    if shares:
        rows.append(("Book", "bids " + " · ".join(shares)))
    if "bid_usd2" in book and "ask_usd2" in book:
        bids, asks = usd(book["bid_usd2"]), usd(book["ask_usd2"])
        rows.append(("Depth", f"{bids} bids / {asks} asks within 2%"))
    if "spread_bps" in book:
        parts = [f"{book['spread_bps']:.0f} bp"]
        if book.get("wall_usd") and "wall_pct" in book:
            parts.append(f"biggest ask {usd(book['wall_usd'])} at {book['wall_pct']:+.1f}%")
        rows.append(("Spread", " · ".join(parts)))
    return rows


def publish(strategy: Any, payload: dict[str, Any]) -> None:
    """Put the signal on the bus; a message must never cost the trade, so nothing raises."""
    try:
        topics.publish(strategy, topics.ALERTS, payload)
    except Exception as exc:
        strategy.log.warning(f"signal not published: {exc}")
