"""The placement arithmetic for `resting` and `arrival`.

`edge` is not tested here because it is not in `_entry.py`: a market order is
what every rule already places, and the module exists for the two styles the
port dropped. See `till_infinity/strategies/_entry.py`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from till_infinity.strategies._entry import (
    CANDLE_TOLERANCE_VOL,
    WINDOW_HOURS,
    Arrival,
    confirmed,
    rejected_at,
    resting_price,
    venue_room,
)


def instrument(stops_level: float = 0.0, increment: float = 0.00001):
    return SimpleNamespace(info={"stops_level": stops_level}, price_increment=increment)


# --------------------------------------------------------------- the venue minimum


def test_a_venue_that_asks_for_nothing_gets_no_push():
    """**Zero means no constraint**, and inventing a distance would push every
    rest out on venues that do not ask for one."""
    assert venue_room(instrument(stops_level=0.0)) == 0.0


def test_an_instrument_with_no_info_asks_for_nothing():
    """The adapter puts `stops_level` in `info`; a backtest instrument has
    none, and must not behave as though the venue were refusing prices."""
    assert venue_room(SimpleNamespace(price_increment=0.01)) == 0.0


def test_the_measured_volatility_100_case():
    """The case this whole mechanism was built for.

    Volatility 100 Index reports **138 points at a point of 0.01**, so the
    venue wants 1.38 while a 0.50v edge asked for 0.23. Four of six rests in
    an hour came back `Invalid price`, with the desk waiting in process for a
    price it had no order to catch.
    """
    assert venue_room(instrument(stops_level=138, increment=0.01)) == pytest.approx(1.38)


def test_a_price_already_clear_of_the_minimum_is_left_alone():
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=1,
        entry=100.0,
        stop=90.0,
        reference=105.0,  # 5.0 away, the venue wants 1.38
    )
    assert at == 100.0


def test_a_crowded_price_is_pushed_away_from_the_market():
    """A buy rests below the market, so pushing it out means lower."""
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=1,
        entry=100.0,
        stop=90.0,
        reference=100.5,  # 0.5 away, under the 1.38 the venue wants
    )
    assert at == pytest.approx(100.0 - 1.38)


def test_a_sell_is_pushed_the_other_way():
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=-1,
        entry=100.0,
        stop=110.0,
        reference=99.5,
    )
    assert at == pytest.approx(100.0 + 1.38)


def test_a_push_is_never_walked_through_its_own_stop():
    """**The stop does not move with the entry**, so a limit on the far side of
    it opens a trade that is already beaten. Giving up the venue-side order is
    the right answer, not sending one to be refused."""
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=1,
        entry=100.0,
        stop=99.5,  # only 0.5 of room, the push needs 1.38
        reference=100.2,
    )
    assert at is None


def test_giving_up_is_configurable_back_to_the_in_process_wait():
    """`give_up_when_crowded=False` keeps the unpushed price, which is the
    fallback and was the whole mechanism before resting existed."""
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=1,
        entry=100.0,
        stop=99.5,
        reference=100.2,
        give_up_when_crowded=False,
    )
    assert at == 100.0


def test_no_reference_price_means_no_push():
    """Without a market price there is nothing to measure the minimum from,
    and guessing one would push every rest out."""
    at = resting_price(
        instrument(stops_level=138, increment=0.01),
        side=1,
        entry=100.0,
        stop=90.0,
        reference=None,
    )
    assert at == 100.0


def test_a_side_that_is_neither_raises():
    with pytest.raises(ValueError, match="needs \\+1 or -1"):
        resting_price(instrument(), side=0, entry=1.0, stop=0.9, reference=1.0)


# ------------------------------------------------------------------ the trigger


def test_nothing_is_armed_to_begin_with():
    assert not Arrival().armed
    assert Arrival().reached(1.0, now=0.0) is False


def test_a_buy_fires_when_price_comes_down_to_the_level():
    a = Arrival()
    a.arm(trigger=100.0, side=1, now=0.0)
    assert a.reached(100.5, now=10.0) is False
    assert a.reached(100.0, now=10.0) is True
    assert a.reached(99.5, now=10.0) is True


def test_a_sell_fires_when_price_comes_up_to_the_level():
    a = Arrival()
    a.arm(trigger=100.0, side=-1, now=0.0)
    assert a.reached(99.5, now=10.0) is False
    assert a.reached(100.5, now=10.0) is True


def test_the_window_drops_the_wait_and_it_cannot_fire_on_that_bar():
    """**A trigger nobody cancels is a standing order on stale information.**
    Expiry is checked before arrival, so a trigger that expires on the same
    bar price reaches it does not fire."""
    a = Arrival()
    a.arm(trigger=100.0, side=1, now=0.0)
    assert a.reached(100.0, now=WINDOW_HOURS * 3600.0) is False
    assert not a.armed
    assert a.dropped == "the window expired"


def test_re_arming_replaces_the_previous_wait():
    a = Arrival()
    a.arm(trigger=100.0, side=1, now=0.0)
    a.arm(trigger=90.0, side=-1, now=5.0)
    assert (a.trigger, a.side) == (90.0, -1)


def test_arming_with_no_side_raises():
    with pytest.raises(ValueError, match="arming needs"):
        Arrival().arm(trigger=1.0, side=0, now=0.0)


# ------------------------------------------------------------------ the witnesses


def test_a_buy_candle_must_reach_down_and_close_back_up():
    assert rejected_at(100.0, side=1, high=101.0, low=99.9, close=100.5, tolerance=0.1)


def test_a_level_merely_touched_is_not_one_that_rejected_it():
    """The close is tested, not only the wick."""
    assert not rejected_at(100.0, side=1, high=100.2, low=99.9, close=99.95, tolerance=0.1)


def test_a_bar_that_never_came_near_is_not_a_rejection():
    assert not rejected_at(100.0, side=1, high=105.0, low=102.0, close=104.0, tolerance=0.1)


def test_the_sell_candle_is_the_mirror():
    assert rejected_at(100.0, side=-1, high=100.1, low=99.0, close=99.5, tolerance=0.1)
    assert not rejected_at(100.0, side=-1, high=100.1, low=99.0, close=100.05, tolerance=0.1)


def test_tolerance_is_what_lets_a_near_miss_count():
    near = {"side": 1, "high": 101.0, "low": 100.05, "close": 100.5}
    assert not rejected_at(100.0, tolerance=0.0, **near)
    assert rejected_at(100.0, tolerance=0.1, **near)


def test_asking_for_no_witness_confirms():
    """What makes `arrival` usable as a pure trigger."""
    assert (
        confirmed(turn=0.0, wants_turn=0.0, candle=False, wants_candle=False, needs_both=False)
        == ""
    )


def test_either_witness_will_do_by_default():
    """**The disjunction is right for a scalp**, which cannot wait four hours
    for a bar to close and would otherwise refuse a clean fast turn."""
    assert (
        confirmed(turn=1.0, wants_turn=0.5, candle=False, wants_candle=True, needs_both=False) == ""
    )
    assert (
        confirmed(turn=0.0, wants_turn=0.5, candle=True, wants_candle=True, needs_both=False) == ""
    )


def test_both_witnesses_can_be_insisted_on():
    """**The conjunction is right for a swing**, which has the time, and an
    origin price merely touched is not one that rejected it."""
    assert (
        confirmed(turn=1.0, wants_turn=0.5, candle=True, wants_candle=True, needs_both=True) == ""
    )
    held = confirmed(turn=1.0, wants_turn=0.5, candle=False, wants_candle=True, needs_both=True)
    assert "no candle" in held


def test_a_refusal_says_what_was_wanted():
    held = confirmed(turn=0.1, wants_turn=0.5, candle=False, wants_candle=False, needs_both=False)
    assert "turned 0.10v, wanted 0.50v" in held


def test_the_turn_is_already_oriented_for_the_side():
    """`turn` arrives signed, so a sell's pressure is positive when it helps.
    Passing a raw pressure would confirm every sell that went the wrong way."""
    assert (
        confirmed(turn=-1.0, wants_turn=0.5, candle=False, wants_candle=False, needs_both=False)
        != ""
    )


def test_the_candle_tolerance_default_is_in_volatility_units():
    """It is a multiple of volatility, not a price, so one constant works on
    gold and on EURUSD. `rejected_at` takes the product."""
    assert 0.0 < CANDLE_TOLERANCE_VOL < 1.0


# --------------------------------------------------------------- the held stop


def test_nothing_is_held_to_begin_with():
    from till_infinity.strategies._entry import Pending

    assert not Pending().armed
    assert Pending().take() is None


def test_a_held_stop_comes_back_once():
    """**Read-and-clear.** A second fill - a partial, or a re-quote that filled
    twice - would otherwise submit a second stop for a position that has one."""
    from till_infinity.strategies._entry import Pending

    held = Pending()
    held.hold(trigger=99.0, offset=0.5, side=1)
    assert held.take() == (99.0, 0.5, 1)
    assert held.take() is None
    assert not held.armed


def test_holding_without_a_side_raises():
    from till_infinity.strategies._entry import Pending

    with pytest.raises(ValueError, match="holding a stop needs"):
        Pending().hold(trigger=1.0, offset=0.1, side=0)
