"""A profitable close that is neither the target nor ours means the stop was moved.

Measured on the live account over the 21 days to 2026-12-03, for
`statespace-surprise`: 97 of 99 round trips closed on MT5 reason "SL hit" and
55 of the 57 profitable ones closed on a stop, with `advance` configured to
move nothing. The bridge's twenty-second trailing handler was moving the stop
server-side, which `Exits.conflicts` cannot see because it reads Nautilus order
types and the handler never produces one. These tests pin the symptom check.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from tests.test_exit_mechanisms import quotes, run
from till_infinity.domain.models import Side
from till_infinity.strategies.surprise import SurpriseEdge

COUNT = "(exit):stop_moved"


def long_trade(**tune):
    """A strategy holding one long, with a known bracket: entry 1.1000, stop
    1.0950, target 1.1100."""

    def _tune(settings):
        for name, value in tune.items():
            setattr(settings, name, value)

    strategy, _ = run(SurpriseEdge, feed=quotes(count=20), tune=_tune)
    position = strategy.cache.positions_open(strategy_id=strategy.id)[0]
    held = strategy.exits._held[position.id]
    held.intent = replace(
        held.intent,
        side=Side.BUY,
        entry=1.1000,
        stop=1.0950,
        target=1.1100,
        break_even_at=0.0,
        trail_vol=0.0,
    )
    return strategy, held


def closed(price: float, pnl: float) -> SimpleNamespace:
    return SimpleNamespace(
        position_id="P-1", avg_px_close=price, realized_pnl=f"{pnl:.2f} USD", duration_ns=0
    )


def test_a_profitable_close_at_the_target_is_silent():
    strategy, held = long_trade()
    assert strategy._say_stop_moved(closed(1.1100, 20.0), held) == ""
    assert COUNT not in strategy.passed_over


def test_a_profitable_close_away_from_the_target_fires_and_names_the_suspect():
    strategy, held = long_trade()
    said = strategy._say_stop_moved(closed(1.1030, 6.0), held)
    assert said, "a profit taken on a stop nothing here moved must be reported"
    assert "trailing" in said.lower()
    assert "switched off" in said
    assert strategy.passed_over[COUNT] == 1


def test_the_running_count_is_in_the_line():
    strategy, held = long_trade()
    strategy._say_stop_moved(closed(1.1030, 6.0), held)
    said = strategy._say_stop_moved(closed(1.1020, 4.0), held)
    assert strategy.passed_over[COUNT] == 2
    assert "2" in said


def test_a_short_is_judged_on_its_own_side():
    strategy, held = long_trade()
    held.intent = replace(held.intent, side=Side.SELL, stop=1.1050, target=1.0900)
    assert strategy._say_stop_moved(closed(1.0900, 20.0), held) == ""
    assert strategy._say_stop_moved(closed(1.0970, 6.0), held)


def test_a_losing_close_at_the_stop_is_silent():
    strategy, held = long_trade()
    assert strategy._say_stop_moved(closed(1.0950, -50.0), held) == ""
    assert COUNT not in strategy.passed_over


def test_a_profitable_close_is_silent_when_a_trail_is_configured():
    for tune in ({"trail_vol": 1.0}, {"break_even_at": 1.0}):
        strategy, held = long_trade(**tune)
        assert strategy._say_stop_moved(closed(1.1030, 6.0), held) == "", tune
    strategy, held = long_trade()
    held.intent = replace(held.intent, trail_vol=1.0)
    assert strategy._say_stop_moved(closed(1.1030, 6.0), held) == ""
    assert COUNT not in strategy.passed_over


def test_a_close_the_desk_initiated_is_silent():
    strategy, held = long_trade()
    held.closing = "stale: held 600s"
    assert strategy._say_stop_moved(closed(1.1030, 6.0), held) == ""
    assert COUNT not in strategy.passed_over


def test_a_bracket_with_no_target_cannot_be_judged_and_is_silent():
    strategy, held = long_trade()
    held.intent = replace(held.intent, target=0.0)
    assert strategy._say_stop_moved(closed(1.1030, 6.0), held) == ""


def test_a_diagnostic_that_fails_does_not_take_the_close_with_it():
    strategy, held = long_trade()
    assert strategy._say_stop_moved(SimpleNamespace(), held) == ""
    assert strategy._say_stop_moved(closed(1.1030, 6.0), None) == ""


def test_on_position_closed_runs_the_check_and_still_forgets_the_position():
    strategy, _held = long_trade()
    position_id = next(iter(strategy.exits._held))
    event = closed(1.1030, 6.0)
    event.position_id = position_id
    event.instrument_id = strategy.cache.position(position_id).instrument_id
    strategy.on_position_closed(event)
    assert strategy.passed_over[COUNT] == 1
    assert position_id not in strategy.exits._held
