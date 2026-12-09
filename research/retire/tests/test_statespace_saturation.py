"""Which end a pinned lever is pinned at, and what drove it there.

The service warned that `N` feed-intervals had "a member on its lever's stop"
and stopped there. `pooling.Pooled.saturated` counts **both** ends on purpose -
its own docstring says "the constant-sigma family pins at `LEAST` instead ...
the same failure wearing the opposite sign" - so a count cannot choose a
remedy. A member at the ceiling wanted more process noise than it was allowed;
one at the floor wanted less. Those are different defects.

Production reported eight such feed-intervals on 2026-12-08, against a service
whose own comment says the shipped `R = 0.670` "does not reach the clamp, so
this is expected to stay absent". Deciding what to do about them needs the end
and the error signal, which is what these tests pin.
"""

from __future__ import annotations

from till_infinity.statespace.composition.pooling import AT_CEILING, AT_FLOOR, Pooled


def _pin(pool: Pooled, where: str, excess: float) -> list[str]:
    """Drive every member of `pool` onto one stop. Returns the names pinned."""
    pinned: list[str] = []
    for name, one in zip(pool.names, pool._pool, strict=False):
        if getattr(one, "factor", None) is None:
            continue
        one.factor = float(one.most) if where == AT_CEILING else float(one.least)
        one.excess = excess
        pinned.append(name)
    return pinned


class TestWhichEnd:
    def test_a_pool_with_no_pinned_member_reports_nothing(self):
        pool = Pooled()
        assert pool.saturation == ()
        assert pool.saturated == ()

    def test_the_ceiling_is_named_and_the_excess_carried(self):
        """A member that wanted more process noise than `most` allows.

        `adapting-strata.md` measured this case with the loop's own excess at
        **2.413 against a sample reading of 2.227** - the lever knew the filter
        was overconfident and was not allowed to answer.
        """
        pool = Pooled()
        pinned = _pin(pool, AT_CEILING, 2.413)
        assert pinned, "the default pool must carry at least one adapting member"
        got = pool.saturation
        assert [row[0] for row in got] == pinned
        assert {row[1] for row in got} == {AT_CEILING}
        assert all(row[3] == 2.413 for row in got)

    def test_the_floor_is_named_too_and_is_the_opposite_defect(self):
        """The constant-sigma end. An excess below 1.0 is an over-wide spread."""
        pool = Pooled()
        pinned = _pin(pool, AT_FLOOR, 0.31)
        got = pool.saturation
        assert [row[0] for row in got] == pinned
        assert {row[1] for row in got} == {AT_FLOOR}
        assert all(row[3] == 0.31 for row in got)

    def test_the_two_reports_cannot_disagree(self):
        """`saturation` names exactly what `saturated` names.

        Two readings of one condition that can drift apart is how a service
        ends up arguing with itself about its own state.
        """
        pool = Pooled()
        _pin(pool, AT_CEILING, 2.0)
        assert tuple(row[0] for row in pool.saturation) == pool.saturated

    def test_an_end_is_a_word_not_a_sign(self):
        """Named, because a sign on a variance service reads as a price claim.

        The same reason `side` became `variance_side` in `proposing.py`.
        """
        assert AT_CEILING == "ceiling"
        assert AT_FLOOR == "floor"


class TestWhatTheWarningSays:
    """The periodic line, which was a bare count until 2026-12-08."""

    def test_nothing_to_add_reads_as_it_always_did(self):
        from till_infinity.statespace.actor import _saturation_detail

        assert _saturation_detail({}) == ""

    def test_the_end_and_the_excess_range_are_named(self):
        from till_infinity.statespace.actor import _saturation_detail

        got = _saturation_detail(
            {
                ("eurusd", "15m"): (("kalman", AT_CEILING, 1e3, 2.41),),
                ("xauusd", "1h"): (("constant", AT_FLOOR, 1e-3, 0.31),),
            }
        )
        assert "1 at the ceiling (excess 2.41-2.41)" in got
        assert "1 at the floor (excess 0.31-0.31)" in got
        assert "eurusd/15m kalman" in got
        assert "xauusd/1h constant" in got

    def test_a_long_list_is_capped_so_the_rest_of_the_line_survives(self):
        from till_infinity.statespace.actor import _saturation_detail

        report = {(f"feed{i}", "15m"): ((f"m{i}", AT_CEILING, 1e3, 2.0),) for i in range(9)}
        got = _saturation_detail(report)
        assert "+3 more" in got, got
        assert got.count("/15m") == 6

    def test_an_unknown_excess_is_said_rather_than_printed_as_a_number(self):
        """A member pinned before its error signal settled has no excess.

        `float('nan')` formatted with `.2f` prints "nan", which reads as a
        measurement. It is the absence of one.
        """
        from till_infinity.statespace.actor import _saturation_detail

        got = _saturation_detail({("eurusd", "15m"): (("kalman", AT_CEILING, 1e3, float("nan")),)})
        assert "excess unknown" in got
        assert "nan" not in got
