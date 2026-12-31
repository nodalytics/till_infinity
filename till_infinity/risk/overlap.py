"""One bet per instrument and direction across the whole book.

Two desks taking the same side of the same instrument are one bet at double the
risk: `bands` on 3m and on 5m both bought silver on the 10:30 bar they share.
The first entry stands and a later one is declined, whichever rule or clock asks.
The opposite side is a different bet and is not refused here. One base in two quotes
is one instrument here: a long ETHUSDT and a long ETHBTC are both long ETH.
"""

from __future__ import annotations

import json

from nautilus_trader.model.enums import OrderSide, PositionSide
from nautilus_trader.model.identifiers import InstrumentId

from ..utils.dust import live
from ..utils.pairs import base, siblings

#: Bets a basket close took off: `{"<instrument>|<side>": {floor, until, watch, reset}}`.
#: In the node's cache, so a restart between the close and the next bar keeps them.
COOLDOWN_KEY = "book.cooldown"
#: A record older than this is dropped, so a signal that never turns cannot lock a bet forever.
COOLDOWN_MAX_NS = 24 * 3600 * 10**9


def _bet(instrument_id, side: int) -> str:
    return f"{instrument_id}|{1 if side > 0 else -1}"


def _book(cache, now_ns: int) -> dict:
    raw = cache.get(COOLDOWN_KEY)
    return {k: v for k, v in (json.loads(raw) if raw else {}).items() if v["until"] > now_ns}


def cooling(cache, instrument_id, side: int, now_ns: int, me=None) -> str | None:
    """Why a re-entry on this bet must wait, or None. It waits out the floor, then, for a
    rule that reports its signal through `signalled`, until that signal has turned."""
    held = _book(cache, now_ns).get(_bet(instrument_id, side))
    if held is None:
        return None
    if now_ns < held["floor"]:
        return "the basket took this bet off minutes ago"
    if str(me) in held["watch"] and str(me) not in held["reset"]:
        return "the basket took this bet off and the signal has not turned since"
    return None


def cool(cache, bets, floor_ns: int, now_ns: int) -> None:
    """Hold each `(instrument_id, side)` off until its signal turns, and at least to `floor_ns`."""
    book = _book(cache, now_ns)
    for instrument_id, side in bets:
        book[_bet(instrument_id, side)] = {
            "floor": floor_ns,
            "until": now_ns + COOLDOWN_MAX_NS,
            "watch": [],
            "reset": [],
        }
    cache.add(COOLDOWN_KEY, json.dumps(book).encode())


def signalled(cache, instrument_id, signal: int, me, now_ns: int) -> None:
    """A rule's raw signal this bar, whether or not it trades it: a held-off bet on the
    other side of `signal` (or any side, at 0) is reset for this rule."""
    book = _book(cache, now_ns)
    changed = False
    for side in (1, -1):
        held = book.get(_bet(instrument_id, side))
        if held is None:
            continue
        if str(me) not in held["watch"]:
            held["watch"].append(str(me))
            changed = True
        if signal != side and str(me) not in held["reset"]:
            held["reset"].append(str(me))
            changed = True
    if changed:
        cache.add(COOLDOWN_KEY, json.dumps(book).encode())


def holder(cache, instrument_id, side: int) -> str | None:
    """The strategy already holding or entering `side` on `instrument_id`, else None.

    An entry counts from submission to its last event, the asking strategy's own
    included: a rule sees no position until the fill, so it re-enters on every bar
    until then. Reduce-only orders are stops and targets, never a bet.
    """
    want = PositionSide.LONG if side > 0 else PositionSide.SHORT
    order_side = OrderSide.BUY if side > 0 else OrderSide.SELL
    for one in bets(instrument_id):
        for position in live(cache, cache.positions_open(instrument_id=one)):
            if position.side == want:
                return str(position.strategy_id)
        for order in cache.orders(instrument_id=one):
            if order.is_closed or order.is_reduce_only or order.side != order_side:
                continue
            return str(order.strategy_id)
    return None


def coin_held(cache, instrument_id, side: int, me) -> str | None:
    """Another strategy holding or entering `side` on this coin on any market and venue -
    spot or perp, Bybit or Binance - named with where, else None. Each venue's desk checks
    only its own markets, so without this two desks can take one coin twice."""
    coin = base(instrument_id.symbol.value)
    want = PositionSide.LONG if side > 0 else PositionSide.SHORT
    order_side = OrderSide.BUY if side > 0 else OrderSide.SELL
    mine = lambda one: one.strategy_id == me or base(one.instrument_id.symbol.value) != coin  # noqa: E731
    for position in live(cache, cache.positions_open()):
        if position.side == want and not mine(position):
            return f"{position.strategy_id} on {position.instrument_id}"
    for order in cache.orders():
        if order.is_closed or order.is_reduce_only or order.side != order_side or mine(order):
            continue
        return f"{order.strategy_id} on {order.instrument_id}"
    return None


def bets(instrument_id) -> list:
    """`instrument_id` and its base in every other quote, one bet: `ETHUSDT` and `ETHBTC`."""
    venue = instrument_id.venue.value
    return [instrument_id] + [
        InstrumentId.from_str(f"{symbol}.{venue}")
        for symbol in siblings(instrument_id.symbol.value)
    ]


def improvements(
    cache, instrument_id, side: int, *, stop: float, target: float | None, share: float = 0.25
):
    """What a declined proposal may change on the held position: `(order, field, price)`.

    Only safer or richer, never riskier: the stop only tightens, the target only
    moves out. A move counts when it is at least `share` of the position's opening
    risk (entry to its first stop), so two desks that nearly agree do not modify every bar.
    """
    want = PositionSide.LONG if side > 0 else PositionSide.SHORT
    out = []
    for position in cache.positions_open(instrument_id=instrument_id):
        if position.side != want:
            continue
        legs = [
            o
            for o in cache.orders_open(instrument_id=instrument_id)
            if o.is_reduce_only and cache.position_id(o.client_order_id) == position.id
        ]
        stops = [o for o in legs if o.order_type.name == "STOP_MARKET"]
        if not stops:
            continue
        first = (stops[0].init_event.options or {}).get("trigger_price")
        opening = abs(float(position.avg_px_open) - float(first or stops[0].trigger_price))
        if opening <= 0:
            continue
        at = float(stops[0].trigger_price)
        if side * (stop - at) >= share * opening:
            out.append((stops[0], "trigger_price", stop))
        if target is not None:
            out.extend(
                (limit, "price", target)
                for limit in legs
                if limit.order_type.name == "LIMIT"
                and side * (target - float(limit.price)) >= share * opening
            )
    return out
