"""The trailing arithmetic, and the one rule that makes it a trail.

The venue holds the stop; this process only ever tightens it. These tests are
about that asymmetry, because a trail that can loosen gives back risk the
position had already banked.
"""

import pytest

from till_infinity.strategies._exit import Trailing, trailed

# ------------------------------------------------------------------ direction


def test_a_long_stop_sits_one_offset_below_the_close():
    assert trailed(side=1, close=100.0, stop=98.0, offset=1.0) == pytest.approx(99.0)


def test_a_short_stop_sits_one_offset_above_the_close():
    assert trailed(side=-1, close=100.0, stop=102.0, offset=1.0) == pytest.approx(101.0)


# --------------------------------------------------------- it only ever tightens


def test_a_long_stop_does_not_move_down():
    """**The rule that makes it a trail.** Price falling back does not hand
    risk back to the market."""
    assert trailed(side=1, close=100.0, stop=99.5, offset=1.0) is None


def test_a_short_stop_does_not_move_up():
    assert trailed(side=-1, close=100.0, stop=100.5, offset=1.0) is None


def test_an_unmoved_close_asks_for_nothing():
    """Equal is not better, so the same price is not re-sent. A modify that
    changes nothing is a round trip to the venue for no reason, and on MT5 a
    no-op modify answers 400."""
    assert trailed(side=1, close=100.0, stop=99.0, offset=1.0) is None
    assert trailed(side=-1, close=100.0, stop=101.0, offset=1.0) is None


def test_a_long_stop_follows_a_rising_close_one_step_at_a_time():
    stop = 98.0
    for close, want in ((99.0, None), (100.0, 99.0), (100.5, 99.5), (100.2, None)):
        got = trailed(side=1, close=close, stop=stop, offset=1.0)
        if want is None:
            assert got is None, f"close {close} should not have moved a stop at {stop}"
        else:
            assert got == pytest.approx(want)
            stop = got
    assert stop == pytest.approx(99.5), "the stop kept the best level it reached"


# ------------------------------------------------------------------- refusals


def test_a_sideless_trail_raises():
    with pytest.raises(ValueError, match="trailing needs"):
        trailed(side=0, close=100.0, stop=99.0, offset=1.0)


def test_a_non_positive_offset_raises():
    """A zero offset would put the stop on the close, which is not a stop but
    an exit on the next tick in either direction."""
    with pytest.raises(ValueError, match="must be positive"):
        trailed(side=1, close=100.0, stop=99.0, offset=0.0)
    with pytest.raises(ValueError, match="must be positive"):
        trailed(side=1, close=100.0, stop=99.0, offset=-1.0)


# ------------------------------------------------------------------- the handle


def test_nothing_is_trailed_to_begin_with():
    held = Trailing()
    assert not held.live
    assert held.next_stop(100.0) is None


def test_a_held_trail_answers_and_forgets():
    held = Trailing()
    held.hold(order_id="EURUSD-SL", at=98.0, offset=1.0, side=1)
    assert held.live
    assert held.next_stop(100.0) == pytest.approx(99.0)
    held.forget()
    assert not held.live
    assert held.next_stop(100.0) is None


def test_holding_without_a_side_raises():
    with pytest.raises(ValueError, match="trailing needs"):
        Trailing().hold(order_id="x", at=1.0, offset=0.1, side=0)


def test_the_handle_is_an_id_and_not_an_order():
    """An order object held across bars is a snapshot; the one that matters is
    whatever the cache has now. So the field is the id."""
    held = Trailing()
    held.hold(order_id="EURUSD-SL", at=98.0, offset=1.0, side=1)
    assert held.order_id == "EURUSD-SL"


# ------------------------------------------------- the shape the venue reads


def _factory():
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.identifiers import StrategyId, TraderId
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    return inst, OrderFactory(
        trader_id=TraderId("T-1"), strategy_id=StrategyId("S-1"), clock=TestClock()
    )


class _Stub:
    """Only what `protective_legs` touches."""

    def __init__(self, inst, factory):
        self.instrument = inst
        self.order_factory = factory


def test_the_entry_leads_the_protective_list():
    """**The venue identifies the entry by position, so this pins it.**

    `venues/mt5/execution.py` `_place_bracket` takes the entry as the first
    order with no `parent_order_id`, and `create_list` sets that on none of
    them. If the stop were first it would be read as the entry and sent as an
    order to open with - a reduce-only sell where a buy was meant.
    """
    from nautilus_trader.model.enums import OrderSide, OrderType

    from till_infinity.strategies._exit import protective_legs

    inst, f = _factory()
    stub = _Stub(inst, f)
    entry = f.market(instrument_id=inst.id, order_side=OrderSide.BUY, quantity=inst.make_qty(1000))
    legs, protect = protective_legs(stub, entry=entry, side=1, qty=inst.make_qty(1000), stop=1.0850)
    assert legs.orders[0] is entry, "the entry must lead the list"
    assert not legs.orders[0].is_reduce_only, "an entry that reduces is not an entry"
    assert protect.order_type == OrderType.STOP_MARKET, "the venue accepts no other stop shape"
    assert protect.is_reduce_only
    assert protect.side == OrderSide.SELL, "a long is protected by a sell"


def test_a_target_becomes_a_limit_leg():
    """`_place_bracket` reads a `LIMIT` child as the target and anything that
    is neither LIMIT nor STOP_MARKET rejects the whole bracket."""
    from nautilus_trader.model.enums import OrderSide, OrderType

    from till_infinity.strategies._exit import protective_legs

    inst, f = _factory()
    stub = _Stub(inst, f)
    entry = f.market(instrument_id=inst.id, order_side=OrderSide.SELL, quantity=inst.make_qty(1000))
    legs, _ = protective_legs(
        stub, entry=entry, side=-1, qty=inst.make_qty(1000), stop=1.0950, target=1.0800
    )
    kinds = [o.order_type for o in legs.orders]
    assert kinds == [OrderType.MARKET, OrderType.STOP_MARKET, OrderType.LIMIT]
    assert all(o.side == OrderSide.BUY for o in legs.orders[1:]), "a short is closed by a buy"


def test_no_leg_is_a_trailing_stop():
    """**The shape that does not work.** A `TRAILING_STOP_MARKET` leg is
    refused by name in `_place_bracket`, and a standalone one is refused by
    `_unsendable` as an unsupported type. Nothing here may produce one."""
    from nautilus_trader.model.enums import OrderSide, OrderType

    from till_infinity.strategies._exit import protective_legs

    inst, f = _factory()
    stub = _Stub(inst, f)
    entry = f.market(instrument_id=inst.id, order_side=OrderSide.BUY, quantity=inst.make_qty(1000))
    legs, _ = protective_legs(
        stub, entry=entry, side=1, qty=inst.make_qty(1000), stop=1.0850, target=1.1000
    )
    assert OrderType.TRAILING_STOP_MARKET not in {o.order_type for o in legs.orders}
    assert OrderType.TRAILING_STOP_LIMIT not in {o.order_type for o in legs.orders}


# --------------------------------------------- the position a reduce-only names


class _Submitting(_Stub):
    """`_Stub` plus what `submit_protected` reads and calls. Submitting puts the
    orders in the shared cache, as Nautilus does before anything reaches a venue."""

    def __init__(self, inst, factory, cache=None):
        from types import SimpleNamespace

        from nautilus_trader.cache.cache import Cache

        super().__init__(inst, factory)
        self.sent: list[tuple] = []
        self.cache = cache if cache is not None else Cache()
        self.id = factory.strategy_id
        self.said: list[str] = []
        self.log = SimpleNamespace(info=self.said.append)
        self.clock = SimpleNamespace(timestamp_ns=lambda: 1_000)

    def submit_order_list(self, order_list, position_id=None, **kw):
        for order in order_list.orders:
            self.cache.add_order(order, position_id)
        self.sent.append((order_list, position_id))


def test_a_protected_submission_names_its_position():
    """**A reduce-only leg with no position is rejected by a hedging venue.**

    The live MT5 account is hedging and `node/backtest.py` simulates one, so
    every entry opens a position of its own and a reduce-only stop carrying
    `position_id=None` names nothing the matching engine can resolve. It
    answers `REDUCE_ONLY STOP_MARKET SELL order would have increased position`
    and rejects the stop - measured at 726 of 726 protective stops across the
    runnable book, and 26 of 26 against zero under netting on one feed.

    So the position is named at submission: "if a position does not yet exist,
    then any position opened will have this identifier assigned", which makes
    the entry open it and the stop reduce it.
    """
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    inst, f = _factory()
    stub = _Submitting(inst, f)
    entry = f.market(instrument_id=inst.id, order_side=OrderSide.BUY, quantity=inst.make_qty(1000))
    protect = submit_protected(stub, entry=entry, side=1, qty=inst.make_qty(1000), stop=1.0850)

    assert len(stub.sent) == 1, "one submission, so the broker never holds an unprotected position"
    legs, position_id = stub.sent[0]
    assert position_id is not None, "an unnamed position is the rejection this exists to prevent"
    assert entry.client_order_id.value in position_id.value, (
        "derived from the entry, so a position traces back to the order that opened it"
    )
    assert legs.orders[0] is entry
    assert protect.is_reduce_only, "the returned order is the one the trail tightens"


def test_two_protected_submissions_name_two_positions():
    """**Hedging books a position per entry, so the ids must differ.** One
    shared id would make the second entry's stop reduce the first's position."""
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    inst, f = _factory()
    stub = _Submitting(inst, f)
    for side, order_side in ((1, OrderSide.BUY), (-1, OrderSide.SELL)):
        entry = f.market(instrument_id=inst.id, order_side=order_side, quantity=inst.make_qty(1000))
        stop = 1.0850 if side > 0 else 1.1150
        submit_protected(stub, entry=entry, side=side, qty=inst.make_qty(1000), stop=stop)
    first, second = (sent[1] for sent in stub.sent)
    assert first != second


# -------------------------------------------------------------------- arming
def test_an_unarmed_trail_tightens_the_declared_stop_on_the_first_bar() -> None:
    """The defect the `arm` argument exists for, pinned so it cannot return.

    Seven of the eight shipped rules declare a 1.5 ATR stop and a 1.0 ATR
    trail. `trailed()` accepts any price better for the holder, so with no
    arming the 1.0 ATR trail is in force from bar two whatever price did: the
    declared stop never protects a single bar of adverse movement.
    """

    entry, atr = 100.0, 1.0
    initial = entry - 1.5 * atr
    unarmed = trailed(side=1, close=entry, stop=initial, offset=1.0 * atr)
    assert unarmed == 99.0, "no arming: the trail tightens to 1.0 ATR immediately"
    assert entry - unarmed < 1.5 * atr, "the declared 1.5 ATR stop is already gone"


def test_arming_holds_the_declared_stop_until_the_move_pays_for_it() -> None:
    """With `arm`, a tightening inside the declared stop must be earned."""

    entry, atr = 100.0, 1.0
    initial = entry - 1.5 * atr
    kw = {
        "side": 1,
        "stop": initial,
        "offset": 1.0 * atr,
        "entry": entry,
        "initial": initial,
        "arm": 0.5 * atr,
    }
    assert trailed(close=entry, **kw) is None, "unmoved: hold the declared stop"
    assert trailed(close=entry + 0.4, **kw) is None, "0.4 < arm 0.5: still held"
    earned = trailed(close=entry + 0.5, **kw)
    assert earned == entry + 0.5 - 1.0, "arm met: the trail may tighten"
    # Past the declared stop the trail needs no arming - it is not tightening
    # inside anything, it is banking profit.
    far = trailed(close=entry + 3.0, **kw)
    assert far == entry + 2.0 > initial


def test_arming_is_symmetric_for_a_short() -> None:
    """A short arms on a fall, and the signs are the mirror."""

    entry, atr = 100.0, 1.0
    initial = entry + 1.5 * atr
    kw = {
        "side": -1,
        "stop": initial,
        "offset": 1.0 * atr,
        "entry": entry,
        "initial": initial,
        "arm": 0.5 * atr,
    }
    assert trailed(close=entry, **kw) is None
    assert trailed(close=entry - 0.4, **kw) is None
    assert trailed(close=entry - 0.5, **kw) == entry - 0.5 + 1.0


def test_arming_never_loosens_a_stop() -> None:
    """Arming may only *withhold* a tightening, never widen what is there."""

    entry = 100.0
    # a stop already trailed up to 99.5; an unfavourable close must not move it
    assert (
        trailed(side=1, close=99.0, stop=99.5, offset=1.0, entry=entry, initial=98.5, arm=0.5)
        is None
    )


def test_a_negative_arm_is_refused() -> None:

    with pytest.raises(ValueError, match="cannot be negative"):
        trailed(side=1, close=100.0, stop=98.5, offset=1.0, arm=-0.1)


class _Strategy:
    """Only what `advance` reads: the cache, a real one, which is what raised, and the
    instrument and id it looks for a held position under."""

    def __init__(self) -> None:
        from types import SimpleNamespace

        from nautilus_trader.cache.cache import Cache
        from nautilus_trader.model.identifiers import InstrumentId, StrategyId

        self.cache = Cache()
        self.id = StrategyId("Zones-001")
        self.config = SimpleNamespace(instrument_id=InstrumentId.from_str("R_75.DERIV"))
        self.log = SimpleNamespace(info=lambda message: None)


def test_advance_on_a_bar_with_nothing_held_does_nothing():
    """`zones` calls `advance` first thing on every bar, holding or not. With nothing held
    it asked the cache for order `None`, which raises TypeError, so the rule's guard
    aborted `on_bar` and the rule decided nothing on any bar (15 a quarter-hour on the
    live node). A held trail (the control) is still looked up, and forgotten when its
    order is gone."""
    from nautilus_trader.model.identifiers import ClientOrderId

    from till_infinity.strategies._exit import advance

    strategy, idle = _Strategy(), Trailing()
    assert advance(strategy, idle, 100.0) is None

    held = Trailing()
    held.hold(order_id=ClientOrderId("O-1"), at=95.0, offset=5.0, side=1)
    assert held.live
    assert advance(strategy, held, 110.0) is None
    assert not held.live


# ------------------------------------------------------- one bet per side


def _desk(inst, name: str, cache):
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.identifiers import StrategyId, TraderId

    factory = OrderFactory(
        trader_id=TraderId("T-1"), strategy_id=StrategyId(name), clock=TestClock()
    )
    return _Submitting(inst, factory, cache)


def _enter(desk, side: int):
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    qty = desk.instrument.make_qty(1000)
    entry = desk.order_factory.market(
        instrument_id=desk.instrument.id,
        order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
        quantity=qty,
    )
    return submit_protected(desk, entry=entry, side=side, qty=qty, stop=1.08 if side > 0 else 1.10)


def test_a_second_desk_taking_the_same_side_of_the_same_instrument_is_declined():
    """Found on tis: `bands` on 3m and on 5m both bought silver, and both sold AUDUSD,
    on the 10:30 bar they share - one bet at double the risk. The first entry stands,
    the second is declined and says who holds the bet."""
    from nautilus_trader.cache.cache import Cache

    cache = Cache()
    inst, _ = _factory()
    first, second = (
        _desk(inst, "Bands-EURUSD_BND_3m", cache),
        _desk(inst, "Bands-EURUSD_BND_5m", cache),
    )
    assert _enter(first, +1) is not None
    assert _enter(second, +1) is None
    assert second.sent == []
    assert "Bands-EURUSD_BND_3m" in second.said[0]


def test_the_opposite_side_and_another_instrument_are_still_taken():
    """The controls: the filter refuses one bet, not every entry after the first."""
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    cache = Cache()
    inst, _ = _factory()
    _enter(_desk(inst, "Bands-EURUSD_BND_3m", cache), +1)
    assert _enter(_desk(inst, "Zones-EURUSD_ZON_3m", cache), -1) is not None
    other = TestInstrumentProvider.default_fx_ccy("GBP/USD")
    assert _enter(_desk(other, "EMACross-GBPUSD", cache), +1) is not None


def _finish(desk, instrument) -> None:
    """Every order the desk sent runs to a terminal state: the entry fills, its stop is
    cancelled. No position stays open in the cache, which is a filled and closed trade."""
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    for order_list, _ in desk.sent:
        for order in order_list.orders:
            order.apply(TestEventStubs.order_submitted(order))
            order.apply(TestEventStubs.order_accepted(order))
            if order.is_reduce_only:
                order.apply(TestEventStubs.order_canceled(order))
            else:
                order.apply(TestEventStubs.order_filled(order, instrument))
            desk.cache.update_order(order)


def test_a_second_entry_while_the_first_is_in_flight_is_declined():
    """Found on the Deriv desk: a burst of bars after a socket reconnect sent six
    BOOM1000 entries from one desk in one second, six contracts opened. A rule sees no
    position until its entry fills, so only the entry in flight can say the bet is taken."""
    from nautilus_trader.cache.cache import Cache

    inst, _ = _factory()
    desk = _desk(inst, "ConformalReversion-EURUSD_CNR_3m", Cache())
    assert _enter(desk, +1) is not None
    assert _enter(desk, +1) is None
    assert len(desk.sent) == 1
    assert "holds the same bet" in desk.said[-1]


def test_after_the_first_entry_fills_and_closes_a_new_signal_trades():
    """The controls: the in-flight guard lifts once the entry is done and its position
    gone, and it never blocks the other side of the same instrument meanwhile."""
    from nautilus_trader.cache.cache import Cache

    inst, _ = _factory()
    desk = _desk(inst, "ConformalReversion-EURUSD_CNR_3m", Cache())
    assert _enter(desk, +1) is not None
    assert _enter(desk, -1) is not None, "the other side is a different bet"
    _finish(desk, inst)
    assert desk.cache.positions_open() == []
    assert _enter(desk, +1) is not None


def test_a_bet_the_basket_took_off_is_not_re_entered_until_the_cooldown_ends():
    """The operator, 2026-12-15: after the first basket close on tis the desks re-bought
    10 of the 13 positions on the next 3m bar. The same instrument and side waits; the
    opposite side, another instrument, and the same bet once the cooldown ends are taken."""
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.risk.overlap import cool

    cache = Cache()
    inst, _ = _factory()
    cool(cache, [(inst.id, +1)], floor_ns=5_000, now_ns=1_000)
    desk = _desk(inst, "Bands-EURUSD_BND_3m", cache)
    assert _enter(desk, +1) is None
    assert "basket" in desk.said[0]
    assert _enter(_desk(inst, "Zones-EURUSD_ZON_3m", cache), -1) is not None
    other = TestInstrumentProvider.default_fx_ccy("GBP/USD")
    assert _enter(_desk(other, "EMACross-GBPUSD", cache), +1) is not None
    later = _desk(inst, "EMACross-EURUSD", cache)
    later.clock.timestamp_ns = lambda: 6_000
    assert _enter(later, +1) is not None


def test_after_the_floor_a_rule_waits_for_its_own_signal_to_turn():
    """The operator, 2026-12-15: a clock does not end a regime. Past the floor, a rule that
    reports its signal stays out while it still reads the closed side, and is let back in
    on the first bar it reads anything else. A rule that never reports gets the floor only."""
    from nautilus_trader.cache.cache import Cache

    from till_infinity.risk.overlap import cool, signalled

    cache = Cache()
    inst, _ = _factory()
    cool(cache, [(inst.id, +1)], floor_ns=500, now_ns=100)
    desk = _desk(inst, "Bands-EURUSD_BND_3m", cache)
    signalled(cache, inst.id, +1, desk.id, now_ns=900)
    assert _enter(desk, +1) is None, "past the floor, but the signal still reads long"
    assert "not turned" in desk.said[-1]
    signalled(cache, inst.id, 0, desk.id, now_ns=950)
    assert _enter(desk, +1) is not None, "the signal went flat once: a fresh long is allowed"
    silent = _desk(inst, "Zones-EURUSD_ZON_3m", cache)
    cool(cache, [(inst.id, -1)], floor_ns=500, now_ns=100)
    assert _enter(silent, -1) is not None, "the control: a rule that never reports gets the floor"
