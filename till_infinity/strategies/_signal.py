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


def where(instrument: Any) -> str:
    return f"{instrument.id.venue.value.title()} spot"


def price(instrument: Any, value: float) -> str:
    """At the instrument's tick precision, as an order would carry it."""
    return str(instrument.make_price(value))


def pct(fraction: float, places: int = 0) -> str:
    """`+10%`, or a loss with a real minus sign rather than a hyphen."""
    text = f"{fraction * 100:+.{places}f}%"
    return text.replace("-", MINUS)


def head(mark: str, verb: str, instrument: Any) -> str:
    return f"{mark} {verb} · {pair(instrument)}  ({where(instrument)})"


def publish(strategy: Any, payload: dict[str, Any]) -> None:
    """Put the signal on the bus; a message must never cost the trade, so nothing raises."""
    try:
        topics.publish(strategy, topics.ALERTS, payload)
    except Exception as exc:
        strategy.log.warning(f"signal not published: {exc}")
