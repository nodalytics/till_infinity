"""The displacement-zones port's pure parts: the mode, the crossing, the sign.

Every failure this file is for still prints a side. A sign read off
`Origin.side` the wrong way trades every one of these backwards; a mode that
falls through runs as `break` while reporting a cell under another name; a
crossing read as a state re-proposes on every bar price spends in the zone and
reads as a gate count rather than as the design error it is.
"""

from __future__ import annotations

import pytest

from till_infinity.indicators.levels import Origin, OriginZone
from till_infinity.strategies.origins import MODES, Origins

#: A demand zone's band, so every fixture below crosses the same prices.
LOW, HIGH = 100.0, 110.0


def origin_of(side: int, *, low: float = LOW, high: float = HIGH, when: float = 2.0) -> Origin:
    """One origin. `side` is the direction of the **leg** that left it."""
    return Origin(
        side=side,
        low=low,
        high=high,
        line=(low + high) / 2.0,
        when=when,
        rank=1,
        move=side * 25.0,
        bars=3,
    )


def crossing(origins, inside, mode, close, atr=1.0):
    """The pure function under test, with this file's defaults filled in."""
    return Origins.crossing(origins, inside, mode, close, atr)


# ------------------------------------------------------------------- the mode


@pytest.mark.parametrize("mode", ["retest", "flip"])
def test_a_mode_needing_a_break_history_is_refused_and_not_approximated(mode):
    """**`Origin` does not track having been broken.**

    `OriginZone.flipped` is always False, so `retest` would return zero on
    every bar and `flip` on every bar after the first - a rule that validates,
    runs, and reports a cell nothing computed. Inventing a second derivation of
    "broken" here would make a `retest` cell from this rule incomparable with
    the one `zones` reports under the same name, so it raises instead.
    """
    with pytest.raises(ValueError, match="remembers having been broken"):
        Origins.checked(mode)


def test_both_signs_are_offered_so_the_rule_is_not_asserting_one():
    """The control for the test above: refusing two modes is not refusing all.

    `reject` is the reversal and `break` the continuation, and they are exact
    opposites - a rule shipping one would be asserting the sign of the family.
    """
    assert set(MODES) == {"reject", "break"}
    for mode in MODES:
        assert Origins.checked(mode) == mode


def test_an_unknown_mode_raises_rather_than_falling_back():
    """`side_of`'s first version let anything that was not `reject` fall
    through to the `break` arm, so an unhandled name ran as a different rule
    while printing its own."""
    with pytest.raises(ValueError, match="is not a mode"):
        Origins.checked("sideways")


def test_a_mode_is_normalised_before_it_is_judged():
    """Production read this out of the environment, where a trailing space and
    a capital are what a human types."""
    assert Origins.checked("  REJECT ") == "reject"


def test_the_strategy_refuses_a_bad_mode_when_it_is_built(config):
    """**Where the refusal has to happen.** A mode checked inside `on_bar`
    fails on a live feed, hours after the deploy that chose it; checked in
    `__init__` it fails when the node assembles the strategy."""
    with pytest.raises(ValueError, match="remembers having been broken"):
        Origins(config(mode="flip"))
    assert Origins(config()).mode == "reject", "the control: a good mode builds"


# -------------------------------------------------------------------- the sign


@pytest.mark.parametrize(
    ("leg", "mode", "close", "expected"),
    [
        # An up leg leaves **demand** below price: it held, so leaving it
        # upward is a buy and closing through it downward is a sell.
        (+1, "reject", HIGH + 1.0, +1),
        (+1, "break", LOW - 1.0, -1),
        # A down leg leaves **supply** above price, and both readings invert.
        (-1, "reject", LOW - 1.0, -1),
        (-1, "break", HIGH + 1.0, +1),
    ],
)
def test_the_leg_that_left_the_origin_sets_the_sign(leg, mode, close, expected):
    """**The inversion that would trade every one of these backwards.**

    `Origin.side` is the direction of the *leg*, so an up leg leaves a candle
    below price that price may return to and bounce from - demand, which is
    support. Reading `side > 0` as resistance would invert both the reject and
    the break reading, and the sign would still print.

    Taken through `Origins.crossing` rather than through `side_of`, so the
    adapter and the scorer are tested as the rule composes them.
    """
    origins = [origin_of(leg)]
    # Inside on the previous bar for `reject`, outside for `break`.
    was = {2: mode == "reject"}
    side, zone, _ = crossing(origins, was, mode, close)
    assert side == expected
    assert zone is not None
    assert zone.resistance is (leg < 0)


# ---------------------------------------------------------------- the crossing


def test_a_zone_fires_nothing_on_the_bar_it_is_first_seen():
    """**The guard that stops a rule trading its own nomination.**

    A chain closing through where price now sits nominates an origin *and*
    satisfies `break` against it on the same bar, so a first sighting whose
    `was` defaulted to False would fire immediately on a zone that has no
    history at all. Production skips; `zones.py` defaults to False, which is
    the difference this pins.
    """
    origins = [origin_of(+1)]
    side, zone, state = crossing(origins, {}, "break", LOW - 1.0)
    assert (side, zone) == (0, None)
    assert state == {2: False}, "the state is still recorded, so the next bar can read it"
    # The control: the same bar, once the zone has been seen before.
    side, _, _ = crossing(origins, state, "break", LOW - 1.0)
    assert side == -1


def test_a_crossing_is_an_edge_and_not_a_state():
    """Price *leaving* a zone fires once, not on every bar it stays out.

    Firing on the state re-proposes on every bar and the desk refuses each one
    as already held - which reads as a gate count rather than as the design
    error it is.
    """
    origins = [origin_of(+1)]
    inside = {2: False}
    # Bar one: price moves into the zone. Nothing left it, so nothing fires.
    side, _, inside = crossing(origins, inside, "reject", 105.0)
    assert (side, inside) == (0, {2: True})
    # Bar two: price leaves upward. The zone held.
    side, _, inside = crossing(origins, inside, "reject", HIGH + 1.0)
    assert side == +1
    # Bar three: still outside and still above. The edge has gone.
    side, _, _ = crossing(origins, inside, "reject", HIGH + 2.0)
    assert side == 0


def test_every_live_zone_is_scored_even_after_one_has_fired():
    """**The deliberate difference from production**, and the reason for it.

    Production returns out of its loop, so a zone later in the list keeps last
    bar's `inside` and its `was` is a bar stale - which makes one zone's state
    depend on whether a *different* zone fired. Here the map is rebuilt for
    every live zone before any side is taken, so the nearer zone still wins the
    bar and the further one still records where price went.
    """
    near, far = origin_of(+1, when=2.0), origin_of(+1, low=90.0, high=95.0, when=1.0)
    close = 92.0  # below `near`'s band, inside `far`'s
    side, zone, state = crossing([near, far], {2: False, 1: False}, "break", close)
    assert (side, zone.at) == (-1, 2), "the most recent displacement wins the bar"
    assert state == {2: False, 1: True}, "the zone that did not fire still moved"


def test_a_zone_the_detector_has_let_go_leaves_the_map():
    """`Displacement` keeps `ORIGIN_KEEP` origins per leg over a bounded
    window, so a map that only ever gained keys would be a slow leak on a long
    run rather than a visible one."""
    _, _, state = crossing([origin_of(+1)], {2: False, 999: True}, "break", 105.0)
    assert state == {2: True}


def test_no_zones_is_a_quiet_bar_and_not_an_error():
    """`Displacement.origins` is empty until a chain forms, which on a 40-bar
    window and a cold start is most of the first ten hours at 15m."""
    assert crossing([], {}, "reject", 105.0) == (0, None, {})


# ------------------------------------------------------------------ the reason


@pytest.mark.parametrize(
    ("leg", "side", "expected"),
    [
        (+1, +1, "reject of a demand origin up"),
        (+1, -1, "reject of a demand origin down"),
        (-1, +1, "reject of a supply origin up"),
        (-1, -1, "reject of a supply origin down"),
    ],
)
def test_the_reason_names_the_zone_the_leg_left(leg, side, expected):
    """The log line is this rule's whole account of itself, so it has to carry
    the inversion too: an up leg leaves **demand**. A reason that called it
    supply would read correctly and describe the opposite trade."""
    assert Origins.reason("reject", OriginZone.of(origin_of(leg), 1.0), side) == expected


# ------------------------------------------------------------- the shared copy


def test_the_old_rule_and_the_new_one_adapt_an_origin_with_one_class():
    """Both read `levels.OriginZone`, which is where it moved from inside the
    old rule file. A second copy would be a second place to get `Origin.side`
    backwards, and the two rules' zones would stop being comparable while both
    still printed a side."""
    from till_infinity.strategies_old import origins as old

    assert old.Zone is OriginZone


@pytest.fixture
def config():
    """An `OriginsConfig` factory, needing no venue and no instrument."""
    from decimal import Decimal

    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.strategies.origins import OriginsConfig

    def build(**over):
        return OriginsConfig(
            instrument_id=InstrumentId.from_str("EUR/USD.SIM"),
            bar_type=BarType.from_str("EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL"),
            trade_size=Decimal("1000"),
            **over,
        )

    return build


# ---------------------------------------------------------------- `smc-zones`


def test_the_confirming_arm_is_the_same_rule_with_one_condition(config):
    """**`smc-zones` is `displacement-zones` plus a structure gate.**

    Not a second file. The zone, the nominator and the crossing are
    identical, and two files would have been two rules whose zones are the
    same object - which is `smc-primitives-overlap-and-are-closed`, where a
    range engulf satisfied Candle Range Theory on 0.706 of engulfing bars by
    construction. The config differs in exactly one field that changes
    behaviour, so a comparison between the arms is a comparison of that
    condition.
    """
    plain = config(confirms=False)
    gated = config(confirms=True)
    differ = {
        name
        for name in type(plain).__struct_fields__
        if getattr(plain, name) != getattr(gated, name)
    }
    assert differ == {"confirms"}, f"the arms also differ in {differ - {'confirms'}}"


def test_the_plain_arm_builds_no_fold_at_all(config):
    """A detector built and never consulted is a fold per bar for nothing,
    and - worse - would make the two arms' warm-up identical when only one of
    them has a warm-up to do."""
    assert Origins(config(confirms=False)).fold is None
    assert Origins(config(confirms=True)).fold is not None


def test_the_plain_arm_confirms_everything(config):
    """With no fold there is no reading, so the gate must pass rather than
    refuse - or `displacement-zones` would trade nothing."""
    rule = Origins(config(confirms=False))
    assert rule.confirmed(1) is True
    assert rule.confirmed(-1) is True


def test_an_unestablished_trend_refuses_rather_than_passes(config):
    """**The reading this rule rests on.** `Fold.trend == 0` means neither
    direction is established, and the claim the confirming arm makes is that
    the higher-level bias is what makes the conjunction worth taking - so an
    absent bias is an absent reason.

    It is also what makes the arm a real filter. Were 0 a pass, the two arms
    would agree on every bar before the fold warms, and the comparison would
    be diluted by exactly the bars the filter says least about.
    """
    rule = Origins(config(confirms=True))
    assert rule.fold.trend == 0, "a fresh fold has established nothing"
    assert rule.confirmed(1) is False
    assert rule.confirmed(-1) is False


def test_the_gate_agrees_only_with_its_own_side(config):
    rule = Origins(config(confirms=True))
    rule.fold.trend = 1
    assert rule.confirmed(1) is True
    assert rule.confirmed(-1) is False
    rule.fold.trend = -1
    assert rule.confirmed(-1) is True
    assert rule.confirmed(1) is False


def test_the_confirming_arm_reads_the_same_object_the_structure_rule_trades(config):
    """Not an equal one. `facts/structure.Fold` was *moved* out of
    `strategies_old` rather than retyped, because a second copy of a detector
    whose whole claim is that nothing reads an unclosed bar drifts - and the
    drift arrives as a better number rather than as a failure."""
    from till_infinity.facts import structure as facts_structure
    from till_infinity.strategies import structure_break as the_structure_rule

    assert the_structure_rule.Fold is facts_structure.Fold
    assert type(Origins(config(confirms=True)).fold) is facts_structure.Fold
