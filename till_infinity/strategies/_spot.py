"""Spot: long only, the stop held by this node, the size inside the free quote balance."""

from __future__ import annotations

import os
from decimal import ROUND_DOWN, Decimal
from fractions import Fraction
from typing import Any

from nautilus_trader.model.enums import AccountType, OrderSide, PriceType, TriggerType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Currency

from ..risk.universe import rates
from ..utils.pairs import DOLLARS, HOME, product

#: A sell stop triggers on the bid. Needs quotes: a bars-only backtest never fires it.
TRIGGER = TriggerType.BID_ASK
#: Venue kinds whose emulated stops trigger on trades instead. Nautilus 1.231's Bybit feed
#: quotes the first level of every depth-50 book delta, which is any changed level, and the
#: emulator's BID_ASK trigger subscribes that book, so its bid can sit far under the market.
LAST_TRIGGERED = frozenset({"bybit"})
#: Most of the free quote balance one entry spends, fee included, whatever its stop asks;
#: `TRADING_SPOT_MAX_ENTRY_SHARE` overrides it. Assumed, not measured.
MAX_ENTRY_SHARE = 0.10


def spot(strategy: Any, instrument_id: Any) -> bool:
    """A currency pair on a cash account, or Bybit's `-SPOT` book on any account.

    Not the pair alone: MT5 and Deriv list FX as `CurrencyPair` on margin accounts,
    where a short is an ordinary trade. Bybit serving spot beside linear is MARGIN.
    """
    try:
        if not isinstance(strategy.cache.instrument(instrument_id), CurrencyPair):
            return False
        if instrument_id.symbol.value.endswith("-SPOT"):
            return True
        account = strategy.portfolio.account(instrument_id.venue)
    except AttributeError:
        return False
    return account is not None and account.type == AccountType.CASH


def kind(instrument_id: Any) -> str:
    """The client serving the instrument's venue: `BINANCEFUT` is `binance`."""
    from till_infinity import venues

    return venues.kind(instrument_id.venue.value)


def trigger(instrument_id: Any) -> TriggerType:
    """What an emulated stop on this venue's spot pairs reads: the bid, or trades on Bybit."""
    return TriggerType.LAST_PRICE if kind(instrument_id) in LAST_TRIGGERED else TRIGGER


def emulation(strategy: Any, instrument_id: Any) -> dict[str, Any]:
    """Order kwargs that keep a stop in this node on spot, and nothing elsewhere.

    Binance spot refuses `STOP_MARKET` and a resting sell locks the coin, so the node
    holds the stop and sends a market sell when the price crosses it.
    """
    return {"emulation_trigger": trigger(instrument_id)} if spot(strategy, instrument_id) else {}


def entry_share() -> float:
    """`TRADING_SPOT_MAX_ENTRY_SHARE` in (0, 1], else `MAX_ENTRY_SHARE`."""
    raw = (os.environ.get("TRADING_SPOT_MAX_ENTRY_SHARE") or "").strip()
    try:
        share = float(raw) if raw else MAX_ENTRY_SHARE
    except ValueError:
        return MAX_ENTRY_SHARE
    return share if 0.0 < share <= 1.0 else MAX_ENTRY_SHARE


def _free(strategy: Any, venue: Any, currency: Any) -> Any:
    account = strategy.portfolio.account(venue)
    return account.balance_free(currency) if account is not None else None


def free(strategy: Any, venue: Any, currency: Any) -> float | None:
    """The free balance of `currency` at `venue`; `None` when the account shows none."""
    money = _free(strategy, venue, currency)
    return money.as_double() if money is not None else None


def usd_per(strategy: Any, instrument: Any) -> float | None:
    """USD per unit of the instrument's quote: 1 for USDT, else the live `<quote>USDT` price on
    the same venue and product, else the last universe scan's. USDC is 1 when neither is read;
    any other quote is None."""
    code = instrument.quote_currency.code
    if code == HOME:
        return 1.0
    venue = instrument.id.venue.value
    _, suffix = product(instrument.id.symbol.value)
    rate_id = InstrumentId.from_str(f"{code}{HOME}{suffix}.{venue}")
    for kind in (PriceType.MID, PriceType.LAST):
        price = strategy.cache.price(rate_id, kind)
        if price is not None and float(price) > 0:
            return float(price)
    found = rates.read(strategy.cache, venue, strategy.clock.timestamp_ns() / 1e9).get(code)
    if found:
        return found
    return 1.0 if code in DOLLARS else None


def stand_aside(strategy: Any, instrument: Any, why: str, detail: str) -> None:
    """Decline an entry for `why`: logged, recorded, and counted in the rule's `counts`."""
    from ._booking import rule_of_id
    from ._record import refusal

    strategy.log.info(f"declined {instrument.id}: {why}, {detail}")
    rule = rule_of_id(getattr(strategy, "id", None)) or type(strategy).__name__
    refusal(strategy, rule=rule, why=why, side=1, detail=detail)
    counts = getattr(strategy, "counts", None)
    if isinstance(counts, dict):
        counts[why] = counts.get(why, 0) + 1


def in_quote(strategy: Any, instrument: Any, cash: float, cap: float) -> tuple | None:
    """`(equity, cap)` to size a pair not quoted in USDT, in its quote: the free USDT a USDT
    pair sizes from, else this quote's own balance, at `usd_per`, so both risk the same USD.
    None, and stood aside, with no rate or none of the quote to spend: never converted."""
    code = instrument.quote_currency.code
    rate = usd_per(strategy, instrument)
    if rate is None:
        stand_aside(strategy, instrument, "no_usd_rate", f"no {code}{HOME} price")
        return None
    if cash <= 0:
        stand_aside(strategy, instrument, "quote_unfunded", f"no free {code} to buy with")
        return None
    home = free(strategy, instrument.id.venue, Currency.from_str(HOME)) or 0.0
    usd = home if home > 0 else cash * rate
    return usd / rate, cap / rate


#: Per position id: fills folded so far, the last of them, and the total. A market maker's
#: position never closes, so refolding every fill each second grew without bound.
_HELD: dict[Any, tuple[int, Any, Decimal]] = {}
_HELD_MAX = 4096


def holding(position: Any) -> Decimal:
    """What a spot position's fills left in the wallet, exactly: bought less sold less any
    fee the venue took in the coin. `position.quantity` rounds it, and can round it up.

    Folds only the fills since the last call; any other change to the fills refolds them all.
    """
    base = position.base_currency
    events = position.events
    held = Decimal(0)
    start = 0
    memo = _HELD.get(position.id)
    if memo is not None and 0 < memo[0] <= len(events) and events[memo[0] - 1] is memo[1]:
        start, held = memo[0], memo[2]
    for fill in events[start:]:
        qty = fill.last_qty.as_decimal()
        held += qty if fill.order_side == OrderSide.BUY else -qty
        if fill.commission is not None and fill.commission.currency == base:
            held -= fill.commission.as_decimal()
    if events:
        if len(_HELD) >= _HELD_MAX:
            _HELD.clear()
        _HELD[position.id] = (len(events), events[-1], held)
    return held


def sellable(strategy: Any, position: Any) -> Any:
    """The most of a spot long one sell may ask for: its holding, no more than the free coin
    where the account shows one, floored to the lot. `None` below the venue's minimum.

    A sell for more than the wallet holds is refused whole (Bybit 170131), leaving the long.
    """
    instrument = strategy.cache.instrument(position.instrument_id)
    have = min(position.quantity.as_decimal(), holding(position))
    coin = _free(strategy, position.instrument_id.venue, instrument.base_currency)
    if coin is not None:
        have = min(have, coin.as_decimal())
    step = instrument.size_increment.as_decimal()
    lots = (have / step).to_integral_value(rounding=ROUND_DOWN) if step > 0 else have
    qty = instrument.make_qty(lots * step if step > 0 else have)
    floor = instrument.min_quantity
    if qty.as_double() <= 0 or (floor is not None and qty < floor):
        return None
    return qty


def exit_quantity(strategy: Any, position: Any) -> Any:
    """The quantity that closes `position`: all of it, or on spot what `sellable` allows."""
    if not spot(strategy, position.instrument_id):
        return position.quantity
    return sellable(strategy, position)


def close(strategy: Any, position: Any, tags: list[str] | None = None) -> bool:
    """`strategy.close_position`, sized by `exit_quantity`. False when nothing can be sold."""
    if not spot(strategy, position.instrument_id):
        strategy.close_position(position, tags=tags)
        return True
    qty = sellable(strategy, position)
    if qty is None:
        strategy.log.warning(f"cannot close {position.id}: nothing sellable above the minimum")
        return False
    order = strategy.order_factory.market(
        instrument_id=position.instrument_id,
        order_side=OrderSide.SELL,
        quantity=qty,
        reduce_only=True,
        tags=tags,
    )
    strategy.submit_order(order, position_id=position.id)
    return True


def fit_exits(strategy: Any, position: Any) -> int:
    """Set the working sells of a spot long to sell what it holds now. Returns how many moved.

    Call on every fill: the fee taken in the coin leaves less than was bought, and a partly
    filled entry holds more after each fill, so a leg follows the holding both ways.
    """
    if not spot(strategy, position.instrument_id):
        return 0
    qty = sellable(strategy, position)
    if qty is None:
        return 0
    instrument = strategy.cache.instrument(position.instrument_id)
    moved = 0
    for order in strategy.cache.orders(instrument_id=position.instrument_id):
        working = order.is_open or getattr(order, "is_emulated", False)
        if not (working and order.is_reduce_only and order.side == OrderSide.SELL):
            continue
        if strategy.cache.position_id(order.client_order_id) != position.id:
            continue
        want = instrument.make_qty(order.filled_qty.as_decimal() + qty.as_decimal())
        if want != order.quantity:
            strategy.modify_order(order, quantity=want)
            moved += 1
    return moved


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


def fee_lot(instrument: Any) -> Decimal:
    """The smallest buy whose taker fee is whole lots: the lot times the fee's denominator.

    A buy pays its fee in the coin, so any other size leaves a fraction of a lot in the
    wallet that no sell can take, and the position it opened never closes.
    """
    step = instrument.size_increment.as_decimal()
    return step * Fraction(Decimal(str(instrument.taker_fee))).denominator


def affordable(strategy: Any, qty: Any, price: float | None) -> Any:
    """`qty`, or less if `entry_share()` of the free quote balance cannot buy it at `price`
    plus the taker fee; floored to `fee_lot`, or to the step when the rule's config sets
    `buy_lot = "step"` and guards what the fee leaves sellable itself.

    `None` when nothing the venue accepts is affordable. Logs whenever it cuts.
    """
    instrument = strategy.instrument
    price = price if price and price > 0 else price_of(strategy, instrument.id)
    cash = free(strategy, instrument.id.venue, instrument.quote_currency)
    home = instrument.quote_currency.code == HOME
    if price is None or cash is None:
        strategy.log.info(f"no spot size for {instrument.id}: price {price}, free {cash}")
        if cash is None and not home:
            stand_aside(strategy, instrument, "quote_unfunded", "no balance in the quote")
        return None
    share = entry_share()
    most = share * cash / (price * (1.0 + float(instrument.taker_fee)))
    want = min(qty.as_decimal(), Decimal(str(most)))
    if getattr(strategy.config, "buy_lot", "fee") == "step":
        lot = instrument.size_increment.as_decimal()
    else:
        lot = fee_lot(instrument)
    capped = instrument.make_qty((want / lot).to_integral_value(rounding=ROUND_DOWN) * lot)
    floor = instrument.min_quantity
    if capped.as_double() <= 0 or (floor is not None and capped < floor):
        strategy.log.info(
            f"no spot size for {instrument.id}: {share:.0%} of {cash} buys {most:.8f}"
        )
        if not home:
            code = instrument.quote_currency.code
            stand_aside(strategy, instrument, "quote_unfunded", f"{cash} {code} buys no lot")
        return None
    if capped != qty:
        strategy.log.info(
            f"spot size {instrument.id}: {qty} -> {capped}, {share:.0%} of {cash} at {price}"
        )
    return capped
