"""The cumulative position monitor: `risk/monitor.py` and `node/holdings.py`.

Every other close-or-hold decision on this desk is made by the rule that
opened the position, and under `OmsType.HEDGING` each rule sees exactly one of
the several positions an instrument may hold. These tests are about the view
that sees all of them, so the one that matters most is
`test_judged_one_at_a_time_neither_rule_can_fire`: it fails the moment the
aggregate view is replaced by a per-position one, which is the only way to
prove the cumulative part is doing work.
"""

from __future__ import annotations

from dataclasses import fields, replace

import pytest

from till_infinity.risk import monitor

# A minute of patience and three positions a leg, so both rules are on and
# neither is at a boundary. Tests that want a boundary say so with `replace`.
WATCH = monitor.Watch(offset_age_s=60.0, max_leg_positions=3)

#: Epoch seconds the rows are dated against. A fixed number rather than
#: `time.time()`, because an age qualifier read against a moving clock is a
#: test whose result depends on how long the suite took to get here.
NOW = 1_800_000_000.0


def _open(
    handle: str, feed: str, sign: int, *, size: float = 0.1, age: float = 600.0
) -> monitor.Open:
    """One open position, dated `age` seconds before `NOW`."""
    return monitor.Open(
        handle=handle,
        owner=f"Rule-{handle}",
        feed=feed,
        sign=sign,
        size=size,
        opened=NOW - age,
    )


# ------------------------------------------------------- the offsetting pair


def test_a_basket_that_is_flat_still_pays_both_swaps():
    """The measured fact the offset rule is built on, and the rule itself.

    A long and a short held together have a settled outcome - whatever one leg
    gains the other loses at the same price - but the broker finances each leg
    independently, so the pair pays both sides and a flat net exposure is not
    carry-neutral. Neither leg's own stop can see the other, so no per-position
    exit can act on it.
    """
    from till_infinity.facts import swap
    from till_infinity.utils.side import Side

    feed = "boom_1000_index"
    hold = 86_400.0
    long_leg = swap.expected(None, feed, Side.BUY, 1_000.0, NOW, hold)
    short_leg = swap.expected(None, feed, Side.SELL, 1_000.0, NOW, hold)
    assert long_leg > 0, "the long leg is charged"
    assert short_leg > 0, "and so is the short, so the pair pays twice"
    assert long_leg + short_leg > max(long_leg, short_leg), "holding the pair costs more than a leg"

    verdict = monitor.review([_open("A", feed, +1), _open("B", feed, -1)], WATCH, now=NOW)
    assert {close.handle for close in verdict.closes} == {"A", "B"}
    assert {close.gate for close in verdict.closes} == {monitor.OFFSET_GATE}
    assert verdict.held == 0


def test_judged_one_at_a_time_neither_rule_can_fire():
    """**The test that fails if the aggregate view becomes a per-position one.**

    The same six positions, judged singly and judged together. Alone, every one
    of them is an ordinary open position: nothing offsets it and it is one
    position on its currency leg. Together they are an offsetting pair on one
    instrument and a book four deep on the dollar. A monitor that looked at
    positions rather than at the book would return nothing here, and that is
    exactly what the first assertion pins.
    """
    book = [
        _open("A", "eurusd", +1),
        _open("B", "eurusd", -1),
        _open("C", "gbpusd", +1),
        _open("D", "audusd", +1),
        _open("E", "nzdusd", +1),
        _open("F", "xauusd", +1),
    ]

    alone = [monitor.review([row], WATCH, now=NOW) for row in book]
    assert not [close for one in alone for close in one.closes], (
        "every position is unremarkable on its own - a per-position view has nothing to act on"
    )

    together = monitor.review(book, WATCH, now=NOW)
    assert {close.gate for close in together.closes} == {monitor.OFFSET_GATE, monitor.LEG_GATE}
    assert {close.handle for close in together.closes} >= {"A", "B"}, "the offsetting pair"
    assert together.held < len(book)


def test_an_unequal_offset_is_held_because_whole_tickets_cannot_unwind_it():
    """Closing the smaller side alone would take the book *further* one way.

    Long 1.0 against short 0.3 is 0.7 long. Closing the short leaves 1.0 long,
    which is a monitor adding exposure - the one thing a reduction-only
    component must not do. So it is reported and held, and taking the pair down
    to a target volume stays a manual flatten.
    """
    verdict = monitor.review(
        [_open("A", "eurusd", +1, size=1.0), _open("B", "eurusd", -1, size=0.3)],
        WATCH,
        now=NOW,
    )
    assert not verdict.closes
    assert verdict.held == 2
    assert any("cannot unwind" in line for line in verdict.spared)


def test_a_fresh_offset_is_given_time_to_resolve_itself():
    """Two rules that disagree inside one bar often resolve it themselves, and a
    monitor closing on the first look would be fighting them every look."""
    fresh = [_open("A", "eurusd", +1, age=5.0), _open("B", "eurusd", -1, age=5.0)]
    assert not monitor.review(fresh, WATCH, now=NOW).closes
    aged = [replace(row, opened=NOW - 600.0) for row in fresh]
    assert len(monitor.review(aged, WATCH, now=NOW).closes) == 2


def test_an_offset_rule_that_is_off_still_reports_the_flat_pair():
    """Zero is off, and a monitor is still a monitor when its rule is off: the
    pair paying both swaps is the state an operator reads before setting the
    number, and nothing else on the desk would record it."""
    off = replace(WATCH, offset_age_s=0.0)
    verdict = monitor.review([_open("A", "eurusd", +1), _open("B", "eurusd", -1)], off, now=NOW)
    assert not verdict.closes
    assert any("both swaps" in line for line in verdict.spared)
    assert not verdict.quiet, "a hold with something to say is not silence"


def test_two_instruments_that_share_a_currency_leg_are_not_an_offset():
    """Long EURUSD against short GBPUSD nets the dollar out and is a *cross*
    position - which `exposure.py` names as the only kind that consumes a
    different budget. Netting it away would close a trade the book holds on
    purpose, so the offset rule is per instrument and not per leg.
    """
    verdict = monitor.review([_open("A", "eurusd", +1), _open("B", "gbpusd", -1)], WATCH, now=NOW)
    assert not verdict.closes
    assert not verdict.spared, "there is no offset here to be patient about"


def test_an_unmapped_instrument_still_offsets_itself():
    """The two rules read different aggregates, and this is where they part.

    A feed with no entry in `exposure.LEGS` contributes nothing to a currency
    leg, so the crowding rule cannot see it. An offset is a fact about one
    instrument and needs no leg at all.
    """
    verdict = monitor.review(
        [_open("A", "nothing_mapped", +1), _open("B", "nothing_mapped", -1)], WATCH, now=NOW
    )
    assert {close.handle for close in verdict.closes} == {"A", "B"}
    assert {close.gate for close in verdict.closes} == {monitor.OFFSET_GATE}


# ------------------------------------------------------- the crowded currency


def test_a_crowded_currency_leg_is_reduced_to_the_cap_and_no_further():
    """Five long dollar-quoted pairs are one trade five times over, and the
    pre-trade gate can only refuse a sixth. Reduced to the cap exactly: a
    monitor that closed the book because the book was over would be a basket
    stop with the wrong name on it.
    """
    book = [
        _open("A", "eurusd", +1, age=5_000.0),
        _open("B", "gbpusd", +1, age=4_000.0),
        _open("C", "audusd", +1, age=3_000.0),
        _open("D", "nzdusd", +1, age=2_000.0),
        _open("E", "xauusd", +1, age=1_000.0),
    ]
    verdict = monitor.review(book, WATCH, now=NOW)
    assert len(verdict.closes) == 2, "five one way, three allowed"
    assert {close.gate for close in verdict.closes} == {monitor.LEG_GATE}
    assert verdict.held == 3

    left = [row for row in book if row.handle not in {c.handle for c in verdict.closes}]
    assert not monitor.review(left, WATCH, now=NOW).closes, "what is left is inside the cap"


def test_the_crowded_leg_closes_the_oldest_first():
    """A tie-break and not an edge claim: every position counts one against the
    leg being limited, so nothing distinguishes them on the quantity under
    limit. Choosing by floating profit instead would be a direction model
    deciding a risk question.
    """
    book = [
        _open("new", "eurusd", +1, age=10.0),
        _open("old", "gbpusd", +1, age=90_000.0),
        _open("mid", "audusd", +1, age=500.0),
    ]
    verdict = monitor.review(book, replace(WATCH, max_leg_positions=2), now=NOW)
    assert [close.handle for close in verdict.closes] == ["old"]


def test_an_undated_position_is_read_as_old_rather_than_as_new():
    """A venue that does not date a holding must not be able to switch the
    monitor off. Unknown reads as old, so the rule still fires - a guard that
    goes quiet when its subject moves reports success while holding the book it
    was meant to reduce.
    """
    book = [
        monitor.Open(handle="A", owner="R", feed="eurusd", sign=+1, size=0.1),
        monitor.Open(handle="B", owner="R", feed="eurusd", sign=-1, size=0.1),
    ]
    assert len(monitor.review(book, WATCH, now=NOW).closes) == 2


def test_a_position_with_no_direction_is_dropped_rather_than_called_short():
    """A flat position is not a short one, and inventing a side for it would
    put a close on the wrong half of a book."""
    book = [
        _open("A", "eurusd", +1),
        monitor.Open(handle="B", owner="R", feed="eurusd", sign=0, size=0.1, opened=NOW - 600),
        monitor.Open(handle="C", owner="R", feed="", sign=-1, size=0.1, opened=NOW - 600),
    ]
    verdict = monitor.review(book, WATCH, now=NOW)
    assert not verdict.closes, "one long on one instrument offsets nothing"
    assert verdict.held == 1, "the undirected and the unnamed are not in the book at all"


# ------------------------------------------------------------ the invariants


def test_the_monitor_only_ever_closes_what_the_book_already_holds():
    """Sizing here is reduction-only - every scaler in `risk/sizing.py` clamps
    at one - and a monitor able to enlarge a position would be the first thing
    in this package that could. So the answer is a subset of the book, named
    once each, and the two counts add up to what it was given.
    """
    book = [
        _open("A", "eurusd", +1),
        _open("B", "eurusd", -1),
        _open("C", "gbpusd", +1),
        _open("D", "audusd", +1),
        _open("E", "nzdusd", +1),
        _open("F", "xauusd", +1),
    ]
    verdict = monitor.review(book, WATCH, now=NOW)
    handles = [close.handle for close in verdict.closes]
    assert len(handles) == len(set(handles)), "a position asked for twice is submitted twice"
    assert set(handles) <= {row.handle for row in book}
    assert verdict.held + len(set(handles)) == len(book)


def test_the_monitor_reads_nothing_the_cache_would_lose_in_a_restart():
    """**The ratchet behind the leg rule being counted in positions.**

    The pre-trade currency gate weighs money at risk, and the only authority
    for that number is the `Intent` the opening desk sized against - which is
    per strategy and empty after a restart, so a money-weighted cap would read
    zero at exactly the moment a node came back. `risk/booked.py` records why
    that register cannot be made restart-proof. A money field added to `Open`
    here fails this test, and whoever adds it has to make the restart argument
    again rather than inherit it.
    """
    named = {field.name for field in fields(monitor.Open)}
    assert named == {"handle", "owner", "feed", "sign", "size", "opened"}
    for money in ("risk", "risk_money", "pnl", "unrealized", "profit", "equity"):
        assert money not in named


def test_the_limits_are_off_at_zero_so_an_unconfigured_desk_is_unchanged():
    """Both numbers default to nothing anywhere they are projected from, and
    `watching` is what a caller uses to decide whether to wire the actor at
    all. A gate that is on and fires nothing looks exactly like a gate that
    does not work, which is what `watching` keeps out of the report.
    """
    assert not monitor.Watch(offset_age_s=0.0, max_leg_positions=0).watching
    assert monitor.Watch(offset_age_s=1.0, max_leg_positions=0).watching
    assert monitor.Watch(offset_age_s=0.0, max_leg_positions=1).watching
    quiet = monitor.review(
        [_open("A", "eurusd", +1), _open("B", "gbpusd", +1)],
        monitor.Watch(offset_age_s=0.0, max_leg_positions=0),
        now=NOW,
    )
    assert not quiet.closes
    assert quiet.quiet, "nothing to close and nothing to report"


def test_the_monitor_does_not_repeat_the_basket_stop():
    """The book's floating total is `guard.Guard.basket`, and two components
    closing one book on two copies of one threshold is how a limit comes to be
    tuned in the place that is not applied. Nothing here reads money at all.
    """
    import inspect

    source = inspect.getsource(monitor)
    for owned in ("basket_stop_fraction", "basket_give_back", "unrealized_pnl", "equity"):
        assert owned not in source.replace("Guard.basket", ""), f"{owned} belongs to the basket"


# ----------------------------------------------------------- reading the book


def test_the_book_watch_is_an_actor_and_not_a_strategy():
    """It decides about *other* rules' positions, so it cannot be one of them -
    and an `Actor` has no order factory, so the close has to be a request to
    the owner rather than an order under this component's own identity.
    """
    from nautilus_trader.common.actor import Actor
    from nautilus_trader.trading.strategy import Strategy

    from till_infinity.node.holdings import BookConfig, BookWatch

    actor = BookWatch(BookConfig(venue="SIM", watch=WATCH))
    assert isinstance(actor, Actor)
    assert not isinstance(actor, Strategy)
    assert not hasattr(actor, "order_factory")


def test_a_cache_position_is_dated_in_seconds_and_not_nanoseconds():
    """**The unit that would switch the patience qualifier off.** Nautilus dates
    every event in integer nanoseconds and the monitor's patience is in
    seconds, so a raw `ts_opened` makes every position billions of seconds old
    and "waiting a minute for the rules to resolve it" never waits.
    """
    from nautilus_trader.model.enums import PositionSide
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.node import holdings

    class Position:
        id = "P-1"
        strategy_id = "Rule-000"
        instrument_id = InstrumentId.from_str("EURUSD.SIM")
        side = PositionSide.SHORT
        quantity = 0.2
        ts_opened = int(NOW * 1e9)

    row = holdings.row_of(Position())
    assert row is not None
    assert row.opened == pytest.approx(NOW), "seconds, as the monitor's patience is"
    assert row.feed == "eurusd", "the feed name the legs table is keyed on"
    assert row.sign == -1, "a short, by sign, because the two side enums differ"
    assert row.size == pytest.approx(0.2)
    assert row.handle == "P-1"
    assert row.owner == "Rule-000"


def test_a_flat_cache_position_is_not_read_as_a_short_one():
    from nautilus_trader.model.enums import PositionSide
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.node import holdings

    class Position:
        id = "P-1"
        strategy_id = "Rule-000"
        instrument_id = InstrumentId.from_str("EURUSD.SIM")
        side = PositionSide.FLAT
        quantity = 0.0
        ts_opened = int(NOW * 1e9)

    assert holdings.row_of(Position()) is None


# --------------------------------------------------------------- acting on it


def _spied(monkeypatch):
    # **Takes the fixture, never `pytest.MonkeyPatch()`.** Only the fixture and
    # `MonkeyPatch.context()` are undone. A hand-made one left this stub on
    # `topics.publish` for the rest of the session, so `tests/test_topics.py`
    # read its own publish as silent - two tests that passed alone, failed in
    # the suite, and blamed the wrong file.
    """A `BookWatch` whose publish and record are captured.

    Patched at the **module's** names rather than on the actor: `Actor.msgbus`
    is not writable, and assigning a stub to an actor attribute is what let
    three modules call a Nautilus method that does not exist - the assignment
    creates the name instead of checking one exists.
    """
    from till_infinity.node import holdings

    sent: list[tuple[str, dict]] = []
    notes: list[dict] = []
    monkeypatch.setattr(
        holdings.topics, "publish", lambda component, topic, payload: sent.append((topic, payload))
    )
    monkeypatch.setattr(holdings, "note", lambda actor, **row: notes.append(row))
    return holdings.BookWatch(holdings.BookConfig(venue="SIM", watch=WATCH)), sent, notes


def test_the_watch_publishes_a_close_rather_than_submitting_one(monkeypatch):
    """An `Actor` submitting would put the exit under its own identity, and the
    position's id would stop naming what opened *and* closed it. So the request
    names the owner and goes on the command topic, which is where a close is
    asked for rather than announced to a person.
    """
    from till_infinity.utils import topics

    actor, sent, _ = _spied(monkeypatch)
    actor.judge([_open("A", "eurusd", +1), _open("B", "eurusd", -1)], now=NOW)

    assert topics.COMMANDS in topics.DECLARED, "the helper refuses an undeclared topic"
    assert [topic for topic, _ in sent] == [topics.COMMANDS, topics.COMMANDS]
    first = sent[0][1]
    assert first["shape"] == "basket.close", "the action, not the rule that asked"
    assert first["position_id"] == "A"
    assert first["strategy_id"] == "Rule-A", "the owner is named, so the owner can act"
    assert first["gate"] == monitor.OFFSET_GATE
    assert "financing" in first["why"]
    assert actor.asked == 2


def test_a_hold_is_recorded_because_nothing_else_would(monkeypatch):
    """The rule that opened each position keeps its own trail and no rule has
    the book in view, so a cumulative hold is a decision with no other record.
    Here the pair is too young to close and the note is the whole output.
    """
    actor, sent, notes = _spied(monkeypatch)
    verdict = actor.judge(
        [_open("A", "eurusd", +1, age=5.0), _open("B", "eurusd", -1, age=5.0)], now=NOW
    )
    assert not verdict.closes
    assert not sent, "nothing is asked for"
    assert len(notes) == 1
    assert notes[0]["kind"] == "book"
    assert "held" in notes[0]["title"]
    assert "waiting" in notes[0]["rationale"]
    assert notes[0]["context"]["venue"] == "SIM"


def test_the_same_decision_is_not_written_down_twice(monkeypatch):
    """A look every half minute that noted every time would write thousands of
    identical rows a day, and the row worth keeping is the one where the answer
    changed. The *request* is repeated, because nothing here can confirm a
    close and a request dropped for want of a subscriber must not be the reason
    a book stays crowded.
    """
    actor, sent, notes = _spied(monkeypatch)
    book = [_open("A", "eurusd", +1), _open("B", "eurusd", -1)]
    for _ in range(3):
        actor.judge(book, now=NOW)
    assert len(notes) == 1, "one row per distinct answer"
    assert len(sent) == 6, "the ask is repeated while the position is still open"
    assert actor.looks == 3

    actor.judge([*book, _open("C", "gbpusd", +1), _open("D", "audusd", +1)], now=NOW)
    assert len(notes) == 1, "the same two closes, so the same answer"
    actor.judge([_open("A", "eurusd", +1, size=1.0), _open("B", "eurusd", -1, size=0.3)], now=NOW)
    assert len(notes) == 2, "a different answer is a new row"


def test_an_empty_book_says_nothing_at_all(monkeypatch):
    """A desk with nothing open must not write a row every half minute."""
    actor, sent, notes = _spied(monkeypatch)
    verdict = actor.judge([], now=NOW)
    assert verdict.quiet
    assert not sent
    assert not notes


# ------------------------------------------------------------- the wiring


def test_the_monitor_is_wired_only_where_a_limit_is_set(monkeypatch):
    """Off at zero means not registered at all: an actor scanning the book
    every half minute to decide nothing is the cost of a feature nobody asked
    for. Both the live and the backtest path read the same switch, because a
    monitor that can close a position in one and not the other makes the thing
    that measures and the thing that trades two different books.
    """
    from till_infinity.node import desks

    for name in ("TRADING_OFFSET_AGE_S", "TRADING_MAX_LEG_POSITIONS"):
        monkeypatch.delenv(name, raising=False)
    assert "BookWatch" not in [type(actor).__name__ for actor in desks.actors("MT5")]
    assert not [
        config
        for config in desks.importable_actors("MT5")
        if config.actor_path.endswith("BookWatch")
    ]

    monkeypatch.setenv("TRADING_MAX_LEG_POSITIONS", "4")
    assert "BookWatch" in [type(actor).__name__ for actor in desks.actors("MT5")]
    built = [
        config
        for config in desks.importable_actors("MT5")
        if config.actor_path.endswith("BookWatch")
    ]
    assert len(built) == 1
    assert built[0].config["watch"] == monitor.Watch(offset_age_s=0.0, max_leg_positions=4)


def test_the_monitor_names_its_own_component_per_venue():
    """Nautilus requires actor ids to be unique in a trader, so two venues both
    adding a bare `BookWatch` would raise on the second - which is how the
    basket's own id came to carry its venue.
    """
    from till_infinity.node.holdings import BookConfig, BookWatch

    ids = {
        str(BookWatch(BookConfig(venue=venue, watch=WATCH, component_id=f"BookWatch-{venue}")).id)
        for venue in ("MT5", "DERIV")
    }
    assert ids == {"BookWatch-MT5", "BookWatch-DERIV"}
