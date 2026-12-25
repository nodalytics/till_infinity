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
`/positions/modify` - so `venues/mt5/execution.py` translates a bracket into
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
fixed while the code said it trailed - and had it passed the type, the venue
would have rejected the whole bracket. Both roads were closed, which is why
the trailing lives here instead.

`risk-vol-is-not-the-stop-distance` is why these take an explicit distance
rather than a risk number.
"""

from dataclasses import dataclass

from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import PositionId

from ..risk.overlap import cooling, holder, improvements
from ..risk.statescore import size_factor
from ..risk.universe.roster import leaving
from ..risk.volstate import declined
from ._spot import emulation, short_refused, spot


def trailed(
    *,
    side: int,
    close: float,
    stop: float,
    offset: float,
    entry: float | None = None,
    initial: float | None = None,
    arm: float = 0.0,
) -> float | None:
    """Where the stop should move to, or `None` when it should not move.

    **A stop only ever tightens.** A price is accepted only when it is better
    for the holder than the one already there. A trail that could loosen would
    give back banked risk, and on a venue holding the stop it would widen the
    floor the broker enforces.

    **`arm` keeps the declared stop real.** Without it an `offset` smaller than
    the initial stop distance tightens on the first bar whatever price did, so
    the stop a rule declared survives one bar - measured on the shipped
    configuration, 1.5 ATR declared and 1.0 ATR in force from bar two. Given
    `entry`, `initial` and `arm`, the trail may not come inside `initial` until
    the move has gone `arm` in the holder's favour. Omit them for the old
    behaviour.

    `offset` and `arm` are distances in price, not multiples.
    """
    if side not in (1, -1):
        raise ValueError(f"side={side!r}: trailing needs +1 or -1")
    if offset <= 0.0:
        raise ValueError(f"offset={offset!r}: a trail distance must be positive")
    if arm < 0.0:
        raise ValueError(f"arm={arm!r}: an arming distance cannot be negative")
    want = close - side * offset
    if side > 0 and want <= stop:
        return None
    if side < 0 and want >= stop:
        return None
    if arm > 0.0 and entry is not None and initial is not None:
        inside = side * (want - initial) > 0.0
        earned = side * (close - entry) >= arm
        if inside and not earned:
            # Tighter than the stop the rule declared, and the move has not
            # paid for it yet: hold what was declared.
            return None
    return want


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
    #: Fill price and the stop the rule declared, so `arm` can tell whether a
    #: tightening has been earned. Zero leaves the arming check off.
    entry: float = 0.0
    initial: float = 0.0
    #: Favourable move, in price, required before the trail may come inside
    #: `initial`. Zero is the old behaviour: tighten on the first bar.
    arm: float = 0.0

    @property
    def live(self) -> bool:
        return self.side != 0 and self.order_id is not None

    def hold(
        self,
        *,
        order_id: object,
        at: float,
        offset: float,
        side: int,
        entry: float = 0.0,
        arm: float = 0.0,
    ) -> None:
        if side not in (1, -1):
            raise ValueError(f"side={side!r}: trailing needs +1 or -1")
        self.order_id, self.at, self.offset, self.side = order_id, at, offset, side
        # `at` is the declared stop at this point, which is what `arm` protects.
        self.entry, self.initial, self.arm = entry, at, arm

    def forget(self) -> None:
        self.order_id, self.at, self.offset, self.side = None, 0.0, 0.0, 0
        self.entry, self.initial, self.arm = 0.0, 0.0, 0.0

    def next_stop(self, close: float) -> float | None:
        """The price to modify to, or `None` to leave it alone."""
        if not self.live:
            return None
        return trailed(
            side=self.side,
            close=close,
            stop=self.at,
            offset=self.offset,
            entry=self.entry or None,
            initial=self.initial or None,
            arm=self.arm,
        )


def held_side(strategy, instrument_id, side: int) -> int:
    """`side` while this rule still holds a position on `instrument_id`, else 0.

    A venue stop closes the position without the rule's say, so a remembered side
    outlives it and suppresses the next same-side entry.
    """
    if side and not strategy.cache.positions_open(
        instrument_id=instrument_id, strategy_id=strategy.id
    ):
        return 0
    return side


def stand_down(strategy, instrument_id) -> int:
    """On stop, cancel the entries still waiting and leave every position and its
    protection with the venue. A deploy is a stop: flattening there sold the book on
    every merge. Returns how many entries were cancelled."""
    waiting = [
        o for o in strategy.cache.orders_open(instrument_id=instrument_id, strategy_id=strategy.id)
        if not o.is_reduce_only
    ]  # fmt: skip
    for order in waiting:
        strategy.cancel_order(order)
    return len(waiting)


def protective_legs(strategy, *, entry, side: int, qty, stop: float, target: float | None = None):
    """`entry` and the orders that protect it, as one list for one submission.

    **Why a list and not two submissions.** `venues/mt5/execution.py` turns a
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
    local = emulation(strategy, entry.instrument_id)
    protect = strategy.order_factory.stop_market(
        instrument_id=entry.instrument_id,
        order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
        quantity=qty,
        trigger_price=strategy.instrument.make_price(stop),
        time_in_force=TimeInForce.GTC,
        reduce_only=True,
        **local,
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
                **local,
            )
        )
    return strategy.order_factory.create_list(legs), protect


def improve(strategy, instrument_id, side: int, *, stop: float, target: float | None) -> int:
    """Move the held position's stop or target to a declined proposal's, where safer."""
    moved = 0
    for order, field, price in improvements(
        strategy.cache, instrument_id, side, stop=stop, target=target
    ):
        strategy.modify_order(order, **{field: strategy.instrument.make_price(price)})
        strategy.log.info(
            f"{order.strategy_id} {field} {instrument_id} -> {price} from a declined proposal"
        )
        moved += 1
    return moved


def rule_of(strategy) -> str:
    """The rule a desk runs, read from its tag `SYMBOL_TAG[_clock][_venue]`; "" if none."""
    from ._leaves import LEAVES

    by_tag = {leaf.tag: leaf.rule for leaf in LEAVES}
    # From the right: a symbol may hold underscores (`R_75`), a clock or venue never a tag.
    parts = strategy.id.get_tag().split("_")
    return next((by_tag[part] for part in reversed(parts) if part in by_tag), "")


def out_of_universe(strategy, rule: str, side: int = 0) -> bool:
    """Whether this desk's coin left the scanned universe; recorded as a refusal when so."""
    if not leaving(strategy.cache, strategy.id):
        return False
    from ._record import refusal

    refusal(strategy, rule=rule, why="out_of_universe", side=side)
    return True


def submit_protected(strategy, *, entry, side: int, qty, stop: float, target: float | None = None):
    """Submit `entry` and its protection as one list, against **one position**.

    Returns the protective stop, for the caller to hold in its `Trailing`, or None
    when another desk already holds this side of the instrument (`risk.overlap`).

    **The position is named at submission, and it has to be.** `protective_legs`
    builds a reduce-only stop, and a reduce-only order must say *which*
    position it reduces. Under `OmsType.HEDGING` - what the live MT5 account is
    and what `node/backtest.py` simulates - every entry opens its own position,
    so the matching engine has nothing to derive and rejects a leg carrying
    `position_id=None` with `REDUCE_ONLY STOP_MARKET SELL order would have
    increased position`. Under netting it derives
    `PositionId(f"{instrument_id}-{strategy_id}")` and the same leg is fine,
    which is why this is invisible until the venue books per entry.

    `submit_order_list(..., position_id=...)` settles it: "if a position does
    not yet exist, then any position opened will have this identifier
    assigned". The entry opens that position and the stop reduces it, both
    named before either exists.

    **Why not `bracket()`.** It solves the same problem by setting
    `parent_order_id` and an OUO contingency on the children - which is why
    `zones`, the one rule that uses it, never had the fault. But it requires a
    `tp_price`, and these rules name a stop and no target; `OrderFactory`
    exposes the contingency fields nowhere else.

    **Live this sends nothing new.** `venues/mt5/execution.py` folds the list
    into a single request with `sl` on the entry, picks the entry by
    `parent_order_id is None`, and never reads the command's `position_id` -
    MT5 identifies a position by ticket.
    """
    rule = rule_of(strategy)
    if out_of_universe(strategy, rule, side):
        return None
    if short_refused(strategy, entry.instrument_id, side, rule):
        return None
    now = strategy.clock.timestamp_ns()
    if why := declined(strategy.cache, entry.instrument_id, side, rule, at_ns=now, stop=stop):
        strategy.log.info(f"declined {side:+d} {entry.instrument_id} for {rule}: {why}")
        return None
    if wait := cooling(strategy.cache, entry.instrument_id, side, now, strategy.id):
        strategy.log.info(f"declined {side:+d} {entry.instrument_id}: {wait}")
        return None
    taken = holder(strategy.cache, entry.instrument_id, side)
    if taken is not None:
        strategy.log.info(f"declined {side:+d} {entry.instrument_id}: {taken} holds the same bet")
        improve(strategy, entry.instrument_id, side, stop=stop, target=target)
        return None
    entry, qty = resized(strategy, entry, side, qty, rule, at_ns=now, stop=stop)
    legs, protect = protective_legs(
        strategy, entry=entry, side=side, qty=qty, stop=stop, target=target
    )
    # Derived from the entry's own id, so it is unique per entry and the
    # position can be traced back to the order that opened it. Both spot clients
    # are NETTING, which refuses any id but its own.
    if spot(strategy, entry.instrument_id):
        named = PositionId(f"{entry.instrument_id}-{strategy.id}")
        # Nothing is held, so a stop still in the emulator would reduce the new
        # position under the same netting id: a second sell of one holding.
        for left in strategy.cache.orders_emulated(
            instrument_id=entry.instrument_id, strategy_id=strategy.id
        ):
            strategy.cancel_order(left)
    else:
        named = PositionId(f"P-{entry.client_order_id.value}")
    strategy.submit_order_list(legs, position_id=named)
    return protect


def resized(strategy, entry, side: int, qty, rule: str, *, at_ns=None, stop=None):
    """`(entry, qty)` scaled by the rule's state score, unchanged at 1x.

    The entry is rebuilt under its own client order id, since an order's quantity is
    fixed at creation; a type other than market or limit, or a size that rounds to
    nothing, keeps the rule's quantity and says so.
    """
    factor = size_factor(strategy.cache, entry.instrument_id, side, rule, at_ns=at_ns, stop=stop)
    if factor == 1.0:
        return entry, qty
    scaled = strategy.instrument.make_qty(float(qty) * factor)
    if scaled.as_double() <= 0 or entry.order_type not in (OrderType.MARKET, OrderType.LIMIT):
        strategy.log.info(f"{rule} {entry.instrument_id} kept {qty}: cannot size it {factor:.2f}x")
        return entry, qty
    shared = {
        "instrument_id": entry.instrument_id,
        "order_side": entry.side,
        "quantity": scaled,
        "time_in_force": entry.time_in_force,
        "reduce_only": entry.is_reduce_only,
        "exec_algorithm_id": entry.exec_algorithm_id,
        "exec_algorithm_params": entry.exec_algorithm_params,
        "tags": entry.tags,
        "client_order_id": entry.client_order_id,
    }
    if entry.order_type == OrderType.MARKET:
        rebuilt = strategy.order_factory.market(**shared)
    else:
        rebuilt = strategy.order_factory.limit(
            **shared,
            price=entry.price,
            expire_time=entry.expire_time,
            post_only=entry.is_post_only,
            display_qty=entry.display_qty,
        )
    strategy.log.info(f"{rule} {entry.instrument_id} sized {factor:.2f}x: {qty} -> {scaled}")
    return rebuilt, scaled


def _confirmed(order: object, held: Trailing) -> None:
    """Set `held.at` to the stop the venue is actually holding.

    **A modify is a request, not a move.** `modify_order` returns before the
    venue answers, so assigning the asked-for price makes the trail believe it
    has protection it may not have - and because `next_stop` measures from
    `held.at`, it would never ask again. The cached order carries the trigger as
    confirmed, so reading it back is what makes a refused modify re-ask on the
    next bar, which is what this module claimed it already did.
    """
    at = getattr(order, "trigger_price", None)
    if at is not None:
        held.at = float(at)


def working(order) -> bool:
    """Open at the venue, or held by this node's emulator, which `is_open` reports False."""
    return order.is_open or getattr(order, "is_emulated", False)


def _stale(strategy, order) -> bool:
    """Cancel an emulated stop whose position has closed, or whose entry closed unfilled;
    the venue held none to cancel. The legs carry no contingency, so nothing else does."""
    if not getattr(order, "is_emulated", False):
        return False
    position = strategy.cache.position(strategy.cache.position_id(order.client_order_id))
    if position is None and not _unfilled(strategy, order):
        return False
    if position is not None and not position.is_closed:
        return False
    strategy.cancel_order(order)
    return True


def _unfilled(strategy, order) -> bool:
    """The entry leading `order`'s list was rejected or denied without a fill.

    `create_list` sets no `order_list_id` on its orders, so the list is found by member."""
    for listed in strategy.cache.order_lists(
        instrument_id=order.instrument_id, strategy_id=order.strategy_id
    ):
        ids = [o.client_order_id for o in listed.orders]
        if order.client_order_id in ids[1:]:
            entry = strategy.cache.order(ids[0])
            return entry is not None and entry.is_closed and entry.filled_qty.as_double() == 0
    return False


def abandon(strategy, event) -> None:
    """On an entry's rejection or denial, cancel the emulated legs it would have protected."""
    for order in strategy.cache.orders_emulated(
        instrument_id=event.instrument_id, strategy_id=strategy.id
    ):
        _stale(strategy, order)


def advance_to(strategy, held: Trailing, want: float, close: float | None = None) -> float | None:
    """Move the held stop to an explicit price, if that tightens it.

    For a trail that follows **structure** rather than a distance: the caller
    names the level. A level behind the stop is refused here, not at the venue,
    and with `held.arm` set a level inside the declared stop waits until the
    move has earned it - a structure trail tightens on the bar after entry
    otherwise, turning a declared risk into a fraction of itself.
    """
    if not held.live:
        return None
    # **The order comes first, because every test below measures from
    # `held.at`.** A cache lookup is local and cheap; judging a level against a
    # stop the venue never accepted is not.
    order = strategy.cache.order(held.order_id)
    if order is None or not working(order) or _stale(strategy, order):
        held.forget()
        return None
    _confirmed(order, held)
    if held.side > 0 and want <= held.at:
        return None
    if held.side < 0 and want >= held.at:
        return None
    if held.arm > 0.0 and close is not None and held.entry and held.initial:
        inside = held.side * (want - held.initial) > 0.0
        earned = held.side * (close - held.entry) >= held.arm
        if inside and not earned:
            return None
    strategy.modify_order(order, trigger_price=strategy.instrument.make_price(want))
    # Read back again rather than assume: a venue that applied it synchronously
    # is reflected at once, and one that has not answered yet still shows the old
    # stop, so the next bar re-asks instead of trusting a request.
    _confirmed(order, held)
    return want


def reattach(strategy, held: Trailing) -> bool:
    """Pick up the stop of a position this rule holds but has no trail for. The trail
    lives in memory, so a restart drops it while the position and its stop stay at the
    venue - on tis positions sat hours in profit behind their opening stop. The trail
    distance is the entry-to-stop distance the position was opened with."""
    cache = strategy.cache
    instrument_id = strategy.config.instrument_id
    for position in cache.positions_open(instrument_id=instrument_id, strategy_id=strategy.id):
        for order in cache.orders_open(instrument_id=instrument_id, strategy_id=strategy.id):
            if order.order_type.name != "STOP_MARKET" or not order.is_reduce_only:
                continue
            if order.position_id is not None and order.position_id != position.id:
                continue
            at = float(order.trigger_price)
            first = (order.init_event.options or {}).get("trigger_price")
            offset = abs(float(position.avg_px_open) - float(first if first is not None else at))
            if offset <= 0:
                continue
            held.hold(
                order_id=order.client_order_id,
                at=at,
                offset=offset,
                side=1 if position.is_long else -1,
            )
            strategy.log.info(f"trail re-attached to {position.id}: stop {at}, distance {offset}")
            return True
    return False


def advance(strategy, held: Trailing, close: float) -> float | None:
    """Move the held stop if this close has earned it. Returns the new price.

    **The cache is asked for the order every time.** A stop this process
    submitted may have been filled, cancelled or rejected since, and modifying
    one that is gone is how a desk reports a protection it does not have. When
    the order is no longer open the trail is forgotten rather than retried.

    **`held.at` is read back from the order, never assumed.** This said the
    opposite for a long time - that a refused modify left the trail where it had
    last succeeded and the next bar re-asked - while the line below it assigned
    the price just *requested*. Both halves were false: the trail believed it
    held protection the venue had refused, and `next_stop` measuring from that
    value meant it never asked again.
    """
    # Called on every bar, holding or not; the cache raises TypeError for a None id.
    if not held.live and not reattach(strategy, held):
        return None
    order = strategy.cache.order(held.order_id)
    if order is None or not working(order) or _stale(strategy, order):
        held.forget()
        return None
    _confirmed(order, held)
    want = held.next_stop(close)
    if want is None:
        return None
    price = strategy.instrument.make_price(want)
    # A move smaller than a tick rounds back onto the held trigger, which the
    # engine refuses as a no-op modify and logs at ERROR.
    if price == order.trigger_price:
        return None
    strategy.modify_order(order, trigger_price=price)
    # Read back again rather than assume: a venue that applied it synchronously
    # is reflected at once, and one that has not answered yet still shows the old
    # stop, so the next bar re-asks instead of trusting a request.
    _confirmed(order, held)
    return want
