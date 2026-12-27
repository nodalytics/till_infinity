"""The `m15` book's kill switch: each condition binds at its threshold, lets the book through
below it, and resets the way its comment says."""

from __future__ import annotations

import json

from till_infinity.risk.m15.halt import DAY_S, FLATTEN, STOP, VERSION, Halt, Limits, in_book

T = 1_767_225_600  # 2026-01-01T00:00Z
LIM = Limits(capital=1_000.0, day_loss=0.02, drawdown=0.06, losers=3, stale_s=1_800)
#: The drawdown alone: a day-loss limit wide enough never to bind first.
DD = Limits(capital=1_000.0, day_loss=1.0, drawdown=0.06, losers=0)


def test_a_drawdown_from_the_peak_flattens_and_a_smaller_one_does_not():
    h = Halt(DD)
    assert h.check(T, 100.0, 0.0) == ("", "")
    assert h.check(T + 60, 100.0, -65.0)[0] == "", "1,035 is 5.9% below 1,100"
    action, why = h.check(T + 120, 100.0, -66.0)
    assert action == FLATTEN
    assert why.startswith("drawdown")


def test_a_drawdown_halt_survives_the_day_boundary_and_lifts_only_by_hand():
    h = Halt(DD)
    h.check(T, 0.0, -60.0)
    assert h.check(T + DAY_S, -60.0, 0.0)[0] == FLATTEN
    h.resume(realised=-60.0)
    assert h.check(T + DAY_S + 60, -60.0, 0.0) == ("", "")


def test_the_day_loss_stops_entries_and_lifts_at_00_utc():
    h = Halt(Limits(capital=1_000.0, day_loss=0.02, drawdown=0.5, losers=0))
    h.check(T, 0.0, 0.0)
    assert h.check(T + 60, 0.0, -19.0) == ("", ""), "19 is under 2% of 1,000"
    assert h.check(T + 120, -20.0, 0.0)[0] == STOP
    assert h.check(T + DAY_S, -20.0, 0.0) == ("", "")


def test_the_day_loss_counts_from_the_days_first_equity_not_the_budget():
    """A loss carried over midnight is yesterday's: today starts from the equity it opened on."""
    h = Halt(Limits(capital=1_000.0, day_loss=0.02, drawdown=0.5, losers=0))
    h.check(T - 60, 0.0, -15.0)
    assert h.check(T, 0.0, -15.0) == ("", "")
    assert h.check(T + 60, 0.0, -34.0) == ("", ""), "19 lost since 00:00"
    assert h.check(T + 120, 0.0, -35.0)[0] == STOP


def test_a_losing_run_stops_entries_and_a_winner_breaks_it():
    h = Halt(LIM)
    for k, pnl in enumerate((-1.0, -1.0, 2.0, -1.0, -1.0)):
        h.closed(f"P{k}", pnl)
    assert h.check(T, 0.0, 0.0) == ("", ""), "two in a row after the winner"
    h.closed("P5", -1.0)
    assert h.check(T + 60, 0.0, 0.0)[0] == STOP


def test_a_close_is_counted_once():
    """Position events can arrive twice over a restart; a run must not double."""
    h = Halt(LIM)
    for _ in range(3):
        h.closed("P1@100", -1.0)
    assert h.run == 1
    assert h.realised == -1.0


def test_one_position_id_closing_in_two_cycles_counts_both_losses():
    """Under netting a pair reopens under the same id; keyed by id alone, the second loss was
    dropped and the book read 30 better than it was."""
    h = Halt(LIM)
    h.closed("EURUSD-M15@100", -30.0)
    h.closed("EURUSD-M15@200", -30.0)
    assert h.realised == -60.0
    assert h.run == 2


def test_the_realised_sum_survives_a_restart():
    h = Halt(LIM)
    h.closed("P1@100", -12.5)
    back = Halt(LIM)
    back.restore(h.state())
    assert back.realised == -12.5


def test_a_close_that_cannot_be_priced_stops_entries_and_a_priced_one_does_not():
    h = Halt(LIM)
    h.closed("P1@100", -1.0)
    assert h.check(T, h.realised, 0.0) == ("", "")
    h.unpriced("close of P2 in JPY")
    assert h.check(T + 60, h.realised, 0.0)[0] == STOP


def test_a_restart_keeps_the_halt():
    h = Halt(LIM)
    h.check(T, 0.0, -70.0)
    back = Halt(LIM)
    back.restore(h.state())
    assert back.check(T + 60, 0.0, 0.0)[0] == FLATTEN


def test_a_stale_feed_stops_entries_and_a_fresh_one_does_not():
    h = Halt(LIM)
    assert h.stale(T + 1_801, T).startswith("no closed bar")
    assert h.stale(T + 900, T) == ""


def test_only_the_familys_own_positions_are_in_the_book():
    assert in_book("M15-EURUSD_M15")
    assert not in_book("Room-BTCUSDT_ROM")


def test_an_unpriced_close_survives_the_day_loss_lifting_at_midnight():
    """Latched only when nothing else was, it hid under a day-loss stop and lifted with it."""
    h = Halt(Limits(capital=1_000.0, day_loss=0.02, drawdown=0.5, losers=0))
    h.check(T, 0.0, 0.0)
    assert h.check(T + 60, -25.0, 0.0)[0] == STOP
    h.unpriced("close of P2 in JPY")
    assert h.check(T + DAY_S, -25.0, 0.0)[0] == STOP, "the day lifted; the unpriced close did not"
    h.resume(realised=-25.0)
    assert h.check(T + DAY_S + 60, -25.0, 0.0) == ("", "")


def test_a_stop_escalates_to_flatten_on_a_drawdown_and_never_back():
    h = Halt(Limits(capital=1_000.0, day_loss=1.0, drawdown=0.06, losers=2))
    h.closed("P1@1", -1.0)
    h.closed("P2@2", -1.0)
    assert h.check(T, -2.0, 0.0)[0] == STOP
    assert h.check(T + 60, -2.0, -70.0)[0] == FLATTEN
    assert h.check(T + DAY_S, -2.0, 0.0)[0] == FLATTEN


def test_a_stored_record_without_realised_stops_entries_until_resumed():
    """Reading it as zero would forget every loss the book had closed."""
    old = json.dumps({"peak": 1_000.0, "run": 0, "halted": "", "action": ""}).encode()
    h = Halt(DD)
    h.restore(old)
    assert h.check(T, h.realised, 0.0)[0] == STOP
    h.resume(realised=-40.0)
    assert h.realised == -40.0
    assert h.check(T + 60, h.realised, 0.0) == ("", "")


def test_an_unknown_version_stops_entries_and_the_current_one_does_not():
    h = Halt(LIM)
    current = json.loads(h.state())
    other = Halt(LIM)
    other.restore(json.dumps({**current, "version": VERSION + 1}).encode())
    assert other.check(T, 0.0, 0.0)[0] == STOP
    same = Halt(LIM)
    same.restore(json.dumps(current).encode())
    assert same.check(T, 0.0, 0.0) == ("", "")
