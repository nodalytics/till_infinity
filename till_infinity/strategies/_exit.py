"""Moving a stop that the venue already holds.

**The venue holds the floor; this process tightens it.** A rule submits its
entry and a reduce-only `STOP_MARKET` together, so the broker has a stop from
the moment it has an order - that is the part which survives a crash, a
restart or a lost connection. Trailing is then a sequence of
`modify_order` calls on that same stop, which is the part that needs this
process alive.

**Why not a trailing stop order.** `TRAILING_STOP_MARKET` is the obvious
answer and it does not work on this desk. MT5 has no separate stop order at
all - a stop is a field on the position, set by `sl` and changed through
`/positions/modify` - so `adapters/mt5/execution.py` translates a bracket into
one request and accepts exactly two leg shapes, `STOP_MARKET` for the stop and
`LIMIT` for the target. A `TRAILING_STOP_MARKET` leg is refused by name, and a
standalone one is refused by `_unsendable` as an unsupported type. Measured
2026-12-11: `bands` and `origins` submitted standalone trailing stops and
would have had every one rejected, leaving the position naked - the same shape
`_attach_stop` was written to close, where a BTCUSD short sat at `sl 0.0
tp 0.0` and ticket 5828118661 was open 90 minutes unprotected.

**And `sl_trailing_offset` alone does nothing.** `order_factory.bracket()`
ignores it unless `sl_order_type=OrderType.TRAILING_STOP_MARKET` is passed
too; without that the leg is a plain `STOP_MARKET` with no `trailing_offset`
attribute. `zones.py` passed the offset and not the type, so its stop was
fixed while the code said it trailed - and had it passed the type, the adapter
would have rejected the whole bracket. Both roads were closed, which is why
the trailing lives here instead.

`risk-vol-is-not-the-stop-distance` is why these take an explicit distance
rather than a risk number.
"""

from dataclasses import dataclass

from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import PositionId


def trailed(*, side: int, close: float, stop: float, offset: float) -> float | None:
    """Where the stop should move to, or `None` when it should not move.

    **A stop only ever tightens.** The new price is accepted only when it is
    better for the holder than the one already there - higher for a long,
    lower for a short. A trail that could loosen is not a trail: it would give
    back risk the position had already banked, and on a venue that holds the
    stop it would widen the floor the broker is enforcing.

    `offset` is a distance in price, not a multiple and not a risk fraction.
    """
    if side not in (1, -1):
        raise ValueError(f"side={side!r}: trailing needs +1 or -1")
    if offset <= 0.0:
        raise ValueError(f"offset={offset!r}: a trail distance must be positive")
    want = close - side * offset
    if side > 0 and want > stop:
        return want
    if side < 0 and want < stop:
        return want
    return None


@dataclass(slots=True)
class Trailing:
    """The stop this rule is trailing, and where it last put it.

    **The id is the handle, not the order object.** An order held across bars
    goes stale - it is a snapshot, and the one that matters is whatever the
    cache has now - so this keeps the `client_order_id` and looks it up each
    time. On MT5 that id is `<ticket>-SL`, which `_modify_order` resolves back
    to the position the stop belongs to.
    """

    #: `ClientOrderId` of the stop leg, or `None` when nothing is held.
    order_id: object | None = None
    #: Where this process last asked the stop to go. Not what the venue has:
    #: a modify can be refused, and `at` is only used to avoid re-sending the
    #: same price.
    at: float = 0.0
    #: Trail distance in price, carried from the rule that opened the trade so
    #: a later bar does not re-derive it from a volatility unit that has moved.
    offset: float = 0.0
    #: +1 long, -1 short, 0 when nothing is held.
    side: int = 0

    @property
    def live(self) -> bool:
        return self.side != 0 and self.order_id is not None

    def hold(self, *, order_id: object, at: float, offset: float, side: int) -> None:
        if side not in (1, -1):
            raise ValueError(f"side={side!r}: trailing needs +1 or -1")
        self.order_id, self.at, self.offset, self.side = order_id, at, offset, side

    def forget(self) -> None:
        self.order_id, self.at, self.offset, self.side = None, 0.0, 0.0, 0

    def next_stop(self, close: float) -> float | None:
        """The price to modify to, or `None` to leave it alone."""
        if not self.live:
            return None
        return trailed(side=self.side, close=close, stop=self.at, offset=self.offset)


def protective_legs(strategy, *, entry, side: int, qty, stop: float, target: float | None = None):
    """`entry` and the orders that protect it, as one list for one submission.

    **Why a list and not two submissions.** `adapters/mt5/execution.py` turns a
    list into a *single* MT5 request with `sl` (and `tp`) set on the entry,
    because MT5 has no separate stop order - a stop is a field on the
    position. One request means the broker never holds an unprotected
    position: the stop exists from the moment the order does, and it survives
    this process dying. Two submissions have a window between them, and
    `orphans-need-a-manual-flatten` is what lands in it.

    **The entry must come first in the list.** `_place_bracket` picks the entry
    as the first order with no `parent_order_id`, and `OrderFactory.create_list`
    does not set that field on any of them - only `bracket()` does, and
    `bracket()` requires a `tp_price` these rules do not have. So the entry is
    identified by position, which is fragile enough to be worth a test:
    `test_the_entry_leads_the_protective_list` fails if this order is swapped,
    because a reduce-only stop read as the entry would be sent as an order to
    open with.
    """
    protect = strategy.order_factory.stop_market(
        instrument_id=entry.instrument_id,
        order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
        quantity=qty,
        trigger_price=strategy.instrument.make_price(stop),
        time_in_force=TimeInForce.GTC,
        reduce_only=True,
    )
    legs = [entry, protect]
    if target is not None:
        legs.append(
            strategy.order_factory.limit(
                instrument_id=entry.instrument_id,
                order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
                quantity=qty,
                price=strategy.instrument.make_price(target),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
        )
    return strategy.order_factory.create_list(legs), protect


def submit_protected(strategy, *, entry, side: int, qty, stop: float, target: float | None = None):
    """Submit `entry` and its protection as one list, against **one position**.

    Returns the protective stop, for the caller to hold in its `Trailing`.

    **Why the position is named at submission.** `protective_legs` builds a
    reduce-only stop, and a reduce-only order has to say *which* position it
    reduces. Under `OmsType.HEDGING` - which is what the live MT5 account is,
    and what `node/backtest.py` simulates - every entry opens a position of its
    own, so a reduce-only leg carrying `position_id=None` names nothing the
    matching engine can resolve. It answers

        REDUCE_ONLY STOP_MARKET SELL order would have increased position

    and rejects the stop. Measured on one rule over one 86-day feed: **26
    rejections against 26 entries** under HEDGING and **zero** under NETTING,
    the two runs otherwise identical. Across the whole runnable book it was 726
    of 726 - Bands 404, Origins 246, StructureBreak 76 - every protective stop
    the backtest ever submitted.

    Worse than the rejection is what follows it: `advance` asks the cache for
    the order, finds it is not open, and drops the trail. So the rules did not
    merely lose the stop they specify, they ran with no exit at all except a
    signal reversal - and the P&L that produced looked ordinary. The same rule
    reads -2,473.28 unstopped and -620.36 stopped on the same bars.

    `submit_order_list(..., position_id=...)` fixes it at the source: "if a
    position does not yet exist, then any position opened will have this
    identifier assigned". So the entry opens *that* position and the stop
    reduces *that* position, named before either exists.

    **Why not `bracket()`.** It solves the same problem by setting
    `parent_order_id` and an OUO contingency on the children, which is why
    `zones` is the one rule whose stop was never rejected. But it requires a
    `tp_price`, and these rules name a stop and no target; `OrderFactory`
    exposes the contingency fields nowhere else. Naming the position does the
    same work without inventing a target.

    **Live this changes nothing.** `adapters/mt5/execution.py` folds the list
    into a single request with `sl` on the entry, picks the entry by
    `parent_order_id is None`, and never reads the command's `position_id` -
    MT5 identifies a position by ticket. So this is the backtest learning to
    represent what the venue already does, not a change to what is sent.
    """
    legs, protect = protective_legs(
        strategy, entry=entry, side=side, qty=qty, stop=stop, target=target
    )
    # Derived from the entry's own id, so it is unique per entry and the
    # position can be traced back to the order that opened it.
    strategy.submit_order_list(legs, position_id=PositionId(f"P-{entry.client_order_id.value}"))
    return protect


def advance(strategy, held: Trailing, close: float) -> float | None:
    """Move the held stop if this close has earned it. Returns the new price.

    **The cache is asked for the order every time.** A stop this process
    submitted may have been filled, cancelled or rejected since, and modifying
    one that is gone is how a desk reports a protection it does not have. When
    the order is no longer open the trail is forgotten rather than retried.

    `held.at` is updated only after `modify_order` is called, so a refused
    modify leaves the trail believing the stop is where it last successfully
    put it - which is the conservative direction: the next bar re-asks.
    """
    want = held.next_stop(close)
    if want is None:
        return None
    order = strategy.cache.order(held.order_id)
    if order is None or not order.is_open:
        held.forget()
        return None
    strategy.modify_order(order, trigger_price=strategy.instrument.make_price(want))
    held.at = want
    return want
