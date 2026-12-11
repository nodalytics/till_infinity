"""Is the bar in the middle of this window an extreme? One answer, two callers.

`facts/structure.Fold` and `indicators/turns.TurningPoints` both confirm a
swing by requiring bars either side of it, and both wrote the test out. They
find the same pivots - 617 distinct highs each over 6,000 bars, agreeing on
99.8% - so the folding was duplicated work per feed, while their *trend*
readings are different definitions that must stay apart
(`tests/test_two_swing_detectors.py` pins that).

**It lives in `utils` because that is the only place both can reach.** `facts`
may import `facts` and `utils`; `indicators` may import `utils` and nothing
else, so that the desk's measurement layer stays extractable in one move. A
primitive shared across that line has to sit below it.

**A function and not a class, deliberately.** `utils/codec.py` keys persisted
state on module basename plus class name, and two modules called `focus`
holding two classes called `Focus` once resolved to one key with one silently
shadowing the other. A pure function has no persistence key to collide.

**Extracting it found a real difference the callers' 99.8% agreement hid.**
`Fold` tests strictly greater on both sides by default; `TurningPoints` tested
`all(h <= candidate)`, which is the non-strict version. Ties are measure-zero
on a random walk, so no synthetic series could show it - the same blind spot
as `a-synthetic-at-price-one-hides-scale-bugs`. Real prices repeat a high
often, and an equal high is exactly the double top a structure rule cares
about, so `strict` is a parameter here and each caller keeps the value it was
measured with.
"""

from __future__ import annotations

from collections.abc import Sequence


def extreme(
    values: Sequence[float],
    left: int,
    right: int,
    *,
    high: bool = True,
    strict: bool = True,
) -> float | None:
    """The candidate `right` bars back from the end, if its shoulders confirm it.

    Reads the **last** `left + right + 1` values, so a caller may pass a longer
    window and does not have to trim. `None` means either not enough bars yet
    or not an extreme, and the caller distinguishes those by its own length if
    it needs to - no caller here does.

    Parameters
    ----------
    values :
        Highs when `high`, lows otherwise. Mixing the two silently gives a
        number from the wrong series, so the caller passes one or the other.
    left, right :
        Bars before and after the candidate. **`right` is the publication
        lag**: the candidate is this many bars old when it is confirmed, which
        is the whole value of asking - a tracker that marks an extreme as it
        happens un-marks it when a further bar exceeds it, so a rule gets a
        different answer for the same bar depending when it asked, and gets
        the flattering one in a backtest.
    strict :
        True requires strictly beyond the shoulders, False allows equal. The
        difference is invisible on continuous synthetic data and matters on
        real prices, where an equal high is a double top rather than noise.

        **How much it matters is set by the feed's quote grid, not by the
        market.** Measured across five feeds and three intervals, the extra
        pivots the loose arm admits track how many ticks fit in a median bar
        range, almost monotonically:

            ticks/range      6     15     45    105    717   1487  35200
            extra pivots  54.1%  30.0%  14.9%   5.6%  12.3%   0.4%   0.8%

        A gbpusd 15m bar spans about six ticks, so 92% of its highs repeat one
        exactly and the loose arm confirms more than twice as many pivots as
        the strict one. A gold 15m bar spans about 1,500 ticks and the two arms
        agree to within half a percent.

        **A coarse feed is not an argument for the strict arm**, which was
        the first conclusion drawn here and is wrong. Quantising one random
        walk onto grids from 1e-8 up to 0.5, where the fine grid is the truth
        because the arms agree on it: 378 pivots either way at 1e-8, against
        3,821 loose and **8** strict at 0.5. The tie that makes the loose arm
        confirm is the same tie that stops the strict one, so they fail in
        opposite directions and neither count is usable. A coarse feed is a
        reason to distrust any pivot count on it.

        The consequence for a caller is comparability: the pivot *rate* is
        partly a property of the feed's resolution either way, so a threshold
        fitted on a fine feed does not carry to a coarse one. `TurningPoints`
        passes False deliberately, for the double-top reading above;
        `structure.Fold` defaults to True. They therefore disagree about the
        majority of gbpusd 15m pivots and about under 2% of daily ones.

    Returns
    -------
    The candidate's value, or `None`.
    """
    if left < 1 or right < 1:
        # A pivot with no shoulder on one side is the newest or oldest bar of
        # the window, which is the un-confirmed reading this exists to refuse.
        raise ValueError(f"left={left} right={right}: a pivot needs a bar each side")
    span = len(values)
    width = left + right + 1
    if span < width:
        return None
    window = values[span - width :]
    candidate = window[left]
    before, after = window[:left], window[left + 1 :]
    if high:
        shoulders = max(before), max(after)
        beyond = (
            candidate > shoulders[0] and candidate > shoulders[1]
            if strict
            else candidate >= shoulders[0] and candidate >= shoulders[1]
        )
    else:
        shoulders = min(before), min(after)
        beyond = (
            candidate < shoulders[0] and candidate < shoulders[1]
            if strict
            else candidate <= shoulders[0] and candidate <= shoulders[1]
        )
    return candidate if beyond else None
