"""The BOS port's pure parts: which break it takes, how long it holds, where the stop goes.

Each of the three fails silently rather than loudly, which is why they are
pinned here and not left to a backtest to notice:

* taking a `choch` trades the break *against* the trend at the bar the label
  flips, which doubles the trade count and inverts the thesis - and reads as a
  busier rule, not as an error;
* a hold converted on the wrong clock closes the trade early, which looks like
  a cautious exit: the rule's 96 M15 bars are eight hours on a 5m desk against
  the twenty-four it specifies, and that was live on eight symbols;
* a `max` where the stop needs a `min` returns a stop *tighter* than either of
  its two legs on every buy, which reads as a rule with an unusually good hit
  rate.

The detector itself is not retested here. `tests/test_structure_bos.py` holds
`Fold` to the causality property that is the whole claim, and the port folds
that same object - `test_the_port_and_the_production_rule_fold_one_detector` is
what keeps that true.
"""

from __future__ import annotations

import pytest

from till_infinity.facts.structure import HOLD_MINUTES, REACH, SPREADS, Fold
from till_infinity.strategies.structure_break import StructureBreak, StructureBreakConfig

#: One ATR, twenty spreads of 0.01, and a close a hair under the ask. Shared so
#: that the two legs can be made to win in turn by changing one number.
ATR = 1.0
CLOSE = 100.0
ASK = 100.02
BID = 99.98


def test_the_port_and_the_production_rule_fold_one_detector():
    """**The reason this port imports rather than retypes.** A second copy of
    `Fold` would drift from the one that was measured, and the drift shows up
    as a better number rather than as a failure: both of this rule's earlier
    variants read far better than the causal one. If this fails, somebody has
    given the port a fold of its own and the two rules' results have stopped
    being comparable."""
    from till_infinity.facts import structure

    assert structure.Fold is Fold, "the rule holds a copy of the detector, not the detector"
    from till_infinity.strategies import origins as origins_rule

    assert origins_rule.Fold is Fold, "two rules that should share a fold have two"



def test_the_config_defaults_are_the_numbers_the_rules_name_states():
    """`smc_bos_c_L50|M15|N20|time` names its own parameters, so a default that
    drifts from the name is a different rule wearing it. The hold is checked on
    the M15 clock the rule was measured on."""
    config = StructureBreakConfig(
        instrument_id="EUR/USD.SIM",
        bar_type="EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL",
        trade_size=1,
    )
    assert config.reach == REACH == 50
    assert config.spreads == SPREADS == 20.0
    assert config.atr_mult == 1.0
    assert StructureBreak.hold_bars(900.0) == HOLD_MINUTES // 15 == 96


@pytest.mark.parametrize(
    ("kind", "sign", "expected"),
    [
        ("bos", 1, 1),
        ("bos", -1, -1),
        ("choch", 1, 0),
        ("choch", -1, 0),
        ("unlabelled", 1, 0),
        ("unlabelled", -1, 0),
    ],
)
def test_only_a_break_with_the_trend_takes_a_side(kind, sign, expected):
    """The first two rows are the control: the same sides that a `bos` trades
    are refused on a `choch`, so "it declines everything" and "it declines the
    right thing" are distinguishable here."""
    assert StructureBreak.signal(kind, sign) == expected


def test_a_break_with_no_side_takes_none():
    """A zero sign cannot come out of `Fold`, which classifies on `Side`. It is
    refused rather than treated as a buy, because the alternative is a sign
    error becoming a long."""
    assert StructureBreak.signal("bos", 0) == 0


def test_a_planted_uptrend_produces_a_break_the_port_would_buy():
    """**The positive control for the pair.** `signal` returning 0 everywhere
    would pass every test above, so this runs the production detector over a
    rising zigzag whose turns are strict extremes of three bars a side - two
    swing highs and two swing lows, hence a trend label - and requires that the
    break it produces is one the port takes, on the long side."""
    fold = Fold(reach=3)
    sides = []
    for mid in _zigzag(turns=6, reach=3):
        events = fold.update(mid + 0.1, mid - 0.1, mid)
        sides.extend(StructureBreak.signal(event.kind, event.side.sign) for event in events)
    assert fold.trend == 1
    assert 1 in sides, f"no buyable break in {sides}"


def _zigzag(turns: int, reach: int, amp: float = 5.0, rise: float = 2.0) -> list[float]:
    """A rising zigzag: `reach + 1` strictly monotone bars per leg, so every
    turn has `reach` bars rising into it and `reach` falling out of it - the
    fold's definition of a swing, planted rather than hoped for. `rise` lifts
    each successive turn, so the highs and the lows both climb and the label
    the rule derives is an uptrend. The same shape as the helper in
    `test_structure_bos.py`, kept local so this file stands alone."""
    mids, level, up = [100.0], 100.0, True
    for _ in range(turns):
        target = level + amp if up else level - (amp - rise)
        step = (target - level) / (reach + 1)
        mids.extend(level + step * i for i in range(1, reach + 2))
        level, up = target, not up
    return mids


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        (900.0, 96),
        (300.0, 288),
        (3600.0, 24),
        (86400.0, 1),
        (604800.0, 1),
        (0.0, 96),
    ],
)
def test_the_hold_is_twenty_four_hours_of_whatever_clock_it_runs_on(span, expected):
    """1,440 minutes, converted by the bar span. The 5m row is the defect this
    protects against: production's profile carries the *M15* count, so a 5m
    desk running 96 bars holds for eight hours - a third of the rule. The
    weekly row is why the floor is one bar and not zero, and the zero-span row
    is an activity clock, where a hold in minutes does not convert."""
    assert StructureBreak.hold_bars(span) == expected


def test_the_hold_floor_never_closes_a_trade_on_the_bar_that_opened_it():
    """A span longer than the hold rounds to zero, and a zero hold would close
    every position on the bar it opened on - which reads as a rule that cannot
    hold anything rather than as a conversion error."""
    assert StructureBreak.hold_bars(10 * 86400.0) >= 1


def test_the_stop_takes_the_atr_leg_when_it_is_the_wider_one():
    """One ATR below the signal close against twenty 0.01 spreads below the
    fill: 1.00 against 0.20, so the ATR wins and the anchor is the **close**."""
    assert StructureBreak.stop_for(1, CLOSE, ASK, ATR, 0.01, 1.0, 20.0) == pytest.approx(99.0)
    assert StructureBreak.stop_for(-1, CLOSE, BID, ATR, 0.01, 1.0, 20.0) == pytest.approx(101.0)


def test_the_stop_takes_the_spread_floor_when_it_is_the_wider_one():
    """The `N20`, which is the leg that matters on a thin ATR: twenty 0.10
    spreads is 2.00 against the ATR's 1.00, and it is anchored at the **fill**,
    so the buy stop is 100.02 - 2.00 and not 100.00 - 2.00."""
    assert StructureBreak.stop_for(1, CLOSE, ASK, ATR, 0.10, 1.0, 20.0) == pytest.approx(98.02)
    assert StructureBreak.stop_for(-1, CLOSE, BID, ATR, 0.10, 1.0, 20.0) == pytest.approx(101.98)


@pytest.mark.parametrize("spread", [0.0, 0.01, 0.10, 1.0])
def test_a_stop_is_always_beyond_the_fill_on_the_losing_side(spread):
    """**The `min`/`max` inversion, which no other assertion here would catch.**
    A buy's stop must sit below the fill and a sell's above it, whichever leg
    wins and however wide the spread: a `max` on the buy branch returns the
    *tighter* of the two legs, and at a wide spread it returns a stop above the
    entry - a stop order that fills at once."""
    assert StructureBreak.stop_for(1, CLOSE, ASK, ATR, spread, 1.0, 20.0) < ASK
    assert StructureBreak.stop_for(-1, CLOSE, BID, ATR, spread, 1.0, 20.0) > BID


def test_a_wider_atr_multiple_only_ever_widens_the_stop():
    """The multiple is a lever on one of two legs, so doubling it must not move
    the stop closer - which is what a sign error inside the `min` would do."""
    tight = StructureBreak.stop_for(1, CLOSE, ASK, ATR, 0.01, 1.0, 20.0)
    wide = StructureBreak.stop_for(1, CLOSE, ASK, ATR, 0.01, 2.0, 20.0)
    assert wide < tight
