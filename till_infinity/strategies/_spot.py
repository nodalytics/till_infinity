"""Spot: long only, the stop held by this node, the size inside the free quote balance."""

from __future__ import annotations

from typing import Any

from nautilus_trader.model.enums import AccountType, PriceType, TriggerType
from nautilus_trader.model.instruments import CurrencyPair

#: A sell stop triggers on the bid. Needs quotes: a bars-only backtest never fires it.
TRIGGER = TriggerType.BID_ASK


def spot(strategy: Any, instrument_id: Any) -> bool:
    """A currency pair on a cash account.

    Not the pair alone: MT5 and Deriv list FX as `CurrencyPair` on margin accounts,
    where a short is an ordinary trade.
    """
    try:
        if not isinstance(strategy.cache.instrument(instrument_id), CurrencyPair):
            return False
        account = strategy.portfolio.account(instrument_id.venue)
    except AttributeError:
        return False
    return account is not None and account.type == AccountType.CASH


def emulation(strategy: Any, instrument_id: Any) -> dict[str, Any]:
    """Order kwargs that keep a stop in this node on spot, and nothing elsewhere.

    Binance spot refuses `STOP_MARKET` and a resting sell locks the coin, so the node
    holds the stop and sends a market sell when the bid crosses it.
    """
    return {"emulation_trigger": TRIGGER} if spot(strategy, instrument_id) else {}


def short_refused(strategy: Any, instrument_id: Any, side: int, rule: str) -> bool:
    """True, logged and recorded, when `side` would sell a spot pair short."""
    if side >= 0 or not spot(strategy, instrument_id):
        return False
    # Imported here: `_record` imports `_sizing`, which imports this module.
    from ._record import refusal

    strategy.log.info(f"declined {side:+d} {instrument_id} for {rule}: spot is long only")
    refusal(strategy, rule=rule, why="spot_long_only", side=side)
    return True


def price_of(strategy: Any, instrument_id: Any) -> float | None:
    """The ask, else the last trade; `None` when the cache has neither."""
    for kind in (PriceType.ASK, PriceType.LAST):
        price = strategy.cache.price(instrument_id, kind)
        if price is not None:
            return float(price)
    return None


def affordable(strategy: Any, qty: Any, price: float | None) -> Any:
    """`qty`, or less if the free quote balance cannot buy it at `price` plus the taker fee.

    `None` when nothing the venue accepts is affordable. Logs whenever it cuts.
    """
    instrument = strategy.instrument
    price = price if price and price > 0 else price_of(strategy, instrument.id)
    account = strategy.portfolio.account(instrument.id.venue)
    free = account.balance_free(instrument.quote_currency) if account is not None else None
    if price is None or free is None:
        strategy.log.info(f"no spot size for {instrument.id}: price {price}, free {free}")
        return None
    most = free.as_double() / (price * (1.0 + float(instrument.taker_fee)))
    if qty.as_double() <= most:
        return qty
    from ._sizing import Venue

    capped = instrument.make_qty(Venue.of(instrument).round_volume(most))
    floor = instrument.min_quantity
    if capped.as_double() <= 0 or (floor is not None and capped < floor):
        strategy.log.info(f"no spot size for {instrument.id}: {free} free buys {most:.8f}")
        return None
    strategy.log.info(f"spot cap {instrument.id}: {qty} -> {capped}, {free} free at {price}")
    return capped
