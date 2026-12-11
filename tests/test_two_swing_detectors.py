"""`Fold` and `TurningPoints` share their pivots and not their readings.

**This file exists to stop a plausible-looking deduplication.** The two
detectors confirm swings the same way and find the same pivots - 617 distinct
highs each over 6,000 bars, agreeing on 99.8% - so they read like one class
written twice, and the obvious tidy-up is to delete one. The tidy-up is wrong:
their *trend* readings agree on 54% of bars and say opposite directions on
roughly 800 of 8,000.

They are two definitions, both defensible:

`Fold.trend` is a **latching state machine**. It goes +1 when both swings
step higher, -1 when both step lower, and **keeps its previous value on
anything else** - the docstring says so explicitly - then flips on a change
of character. It answers "which way has structure been going".

`TurningPoints.reading` is a **stateless reading of the latest pair**. It says
`up` only while a higher high and a higher low both hold, and `""` the moment
the ordering is mixed. It answers "what do the last two pairs say right now".

`smc-bos-causal` and the `smc-zones` gate were measured on the first. Swapping
in the second would make that gate refuse on about 37% more bars and take the
opposite side on about 9%, which is a different rule and not a consolidation.

What *is* duplicated is the folding: a desk running both computes the same
pivots twice per feed. Sharing that layer is worth doing and is not what this
file forbids.
"""

from __future__ import annotations

import math
import random

from till_infinity.facts.structure import Fold
from till_infinity.indicators.turns import TurningPoints

SIGN = {"up": 1, "down": -1}
REACH = 3


def walk(seed: int, n: int = 8000, vol: float = 0.4) -> list[tuple[float, float, float]]:
    rng = random.Random(seed)
    price, out = 100.0, []
    for _ in range(n):
        price += rng.gauss(0, vol)
        out.append(
            (
                price + abs(rng.gauss(0, 0.25)),
                price - abs(rng.gauss(0, 0.25)),
                price,
            )
        )
    return out


def both(seed: int) -> tuple[Fold, TurningPoints, list[tuple[int, int]]]:
    fold = Fold(reach=REACH)
    turns = TurningPoints(left=REACH, right=REACH)
    pairs = []
    for high, low, close in walk(seed):
        fold.update(high, low, close)
        turns.update_raw(high, low, close)
        pairs.append((fold.trend, SIGN.get(turns.reading, 0)))
    return fold, turns, pairs


def test_they_find_the_same_pivots():
    """The half that *is* duplicated, measured. A desk running both folds the
    same series twice, which is the case for sharing the pivot layer."""
    fold = Fold(reach=REACH)
    turns = TurningPoints(left=REACH, right=REACH)
    seen_fold, seen_turns, agreed, bars = set(), set(), 0, walk(21)
    for high, low, close in bars:
        fold.update(high, low, close)
        turns.update_raw(high, low, close)
        seen_fold.add(fold.last_high)
        seen_turns.add(turns.swings.last_high)
        a, b = fold.last_high, turns.swings.last_high
        # Both unset counts as agreement. `Fold` and `TurningPoints` both
        # start at NaN, and `NaN == NaN` is false, so a plain `a == b` would
        # score every pre-warmup bar as a disagreement.
        agreed += (math.isnan(a) and math.isnan(b)) or a == b

    assert len(seen_fold) == len(seen_turns), (
        f"Fold found {len(seen_fold)} distinct highs, TurningPoints {len(seen_turns)}; "
        "they are supposed to be the same detector underneath"
    )
    assert agreed / len(bars) > 0.99, f"pivots agreed on only {agreed / len(bars):.3f}"


def test_the_only_pivot_disagreements_are_before_either_has_warmed():
    """`Fold` spells "nothing confirmed yet" as `0.0` and `TurningPoints` as
    `nan`. That is the whole of the 0.2%, and it is a representation
    difference rather than a behavioural one - `broke_up` is two-sided, so
    `0.0` fails it rather than reading as a break."""
    fold = Fold(reach=REACH)
    turns = TurningPoints(left=REACH, right=REACH)
    disagreements = []
    for i, (high, low, close) in enumerate(walk(21)):
        fold.update(high, low, close)
        turns.update_raw(high, low, close)
        a, b = fold.last_high, turns.swings.last_high
        if not ((math.isnan(a) and math.isnan(b)) or a == b):
            disagreements.append(i)
    assert disagreements, "if they never disagree this test is not measuring anything"
    assert max(disagreements) < 2 * REACH + 4, (
        f"a pivot disagreement at bar {max(disagreements)} is past warm-up and is "
        "a real difference, not the nan/0.0 spelling"
    )


def test_the_trend_readings_are_not_interchangeable():
    """**The deduplication this file forbids.** A latching state machine and a
    stateless reading of the latest pair are different answers to different
    questions, and the measurement is unambiguous."""
    for seed in (1, 7, 21):
        _, _, pairs = both(seed)
        same = sum(1 for t, r in pairs if t == r)
        share = same / len(pairs)
        assert share < 0.75, (
            f"seed {seed}: the readings agreed on {share:.3f} of bars. If this has "
            "risen, one of the two definitions changed - find out which before "
            "concluding they are now interchangeable"
        )


def test_they_sometimes_say_opposite_directions():
    """Not merely "one is quieter". There are bars where `Fold` holds a trend
    from earlier and the live ordering is already the other way, because no
    change of character has fired yet. A gate swapped between them would take
    the opposite side on those."""
    _, _, pairs = both(21)
    opposite = sum(1 for t, r in pairs if t and r and t != r)
    assert opposite > 100, (
        f"only {opposite} opposite-sign bars; the two definitions have converged "
        "and the claim in this module's docstring needs re-measuring"
    )


def test_fold_latches_and_turning_points_does_not():
    """The mechanism behind the numbers above, stated directly rather than
    inferred from them: `Fold` keeps its value where `reading` gives up."""
    _fold, _turns, pairs = both(21)
    held = sum(1 for t, r in pairs if t and r == 0)
    assert held > 1000, (
        f"only {held} bars where Fold held a trend and reading said nothing; "
        "that gap is the latching, and without it the two are closer than "
        "this module claims"
    )
