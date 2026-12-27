"""The `coinsig` book's kill switch: each trip, its action, its reset, and a control for each."""

from __future__ import annotations

from till_infinity.risk.coinsig.halt import DAY_MS, BookHalt, Limits

DAY = 20_000 * DAY_MS


def fresh(**over) -> BookHalt:
    return BookHalt(Limits(capital=1000.0, **over))


def test_a_drawdown_from_the_peak_flattens_and_a_smaller_one_does_not():
    h = fresh(drawdown=0.15, day_loss=0)
    assert h.on_equity(1200.0, DAY) == []
    assert h.on_equity(1030.0, DAY) == []
    assert not h.must_flatten
    assert h.on_equity(1019.0, DAY) == ["drawdown"]
    assert h.must_flatten


def test_the_day_loss_stops_entries_and_lifts_at_the_turn_but_a_drawdown_does_not():
    """A day defines the day cap, so the day's turn may lift it. A drawdown is not a day's;
    lifting it on a timer is how a halted book resumes unattended."""
    h = fresh(day_loss=0.03, drawdown=0.15)
    h.on_equity(1000.0, DAY)
    assert h.on_equity(975.0, DAY + 1) == []
    assert not h.blocks_entry()
    assert h.on_equity(969.0, DAY + 2) == ["day_loss"]
    assert h.blocks_entry().startswith("day_loss")
    assert not h.must_flatten
    h.on_equity(969.0, DAY + DAY_MS)
    assert not h.blocks_entry()
    h.on_equity(820.0, DAY + DAY_MS + 1)
    h.on_equity(820.0, DAY + 5 * DAY_MS)
    assert "drawdown" in h.tripped


def test_a_run_of_losers_stops_entries_and_a_winner_resets_the_run():
    h = fresh(losers=3)
    assert h.on_close(-1) == []
    assert h.on_close(-1) == []
    assert h.on_close(+1) == []
    assert h.on_close(-1) == []
    assert h.on_close(-1) == []
    assert h.on_close(-1) == ["losers"]


def test_rejects_and_exposure_each_trip_at_their_threshold_and_not_below():
    h = fresh(rejects=2, exposure=1.0)
    assert h.on_reject("x") == []
    assert h.on_reject("y") == ["rejects"]
    e = fresh(exposure=1.0)
    assert e.on_equity(1000.0, DAY, open_notional=1000.0) == []
    assert e.on_equity(1000.0, DAY, open_notional=1001.0) == ["exposure"]


def test_a_halt_survives_a_restart_and_only_resume_lifts_it():
    """The state is what the node's cache keeps; a fresh instance restored from it must still
    refuse, or a deploy lifts the halt."""
    h = fresh(drawdown=0.10, day_loss=0)
    h.on_equity(h.equity(0.0), DAY)
    h.on_close(-110.0)
    h.on_equity(h.equity(0.0), DAY)
    again = fresh(drawdown=0.10, day_loss=0)
    again.restore(h.state())
    assert again.must_flatten
    assert again.blocks_entry().startswith("drawdown")
    assert again.resume() == ["drawdown"]
    assert not again.blocks_entry()
    assert again.peak == 890.0


def test_stale_data_waits_without_latching():
    h = fresh(stale_s=3600)
    assert h.stale(0, 3_600_001)
    assert not h.stale(0, 3_600_000)
    assert not h.blocks_entry()


def test_closed_losses_are_the_halts_own_record_and_survive_a_restart():
    """Realised P&L is summed as positions close, not read back from the cache, where a netting
    venue reopening the instrument replaces the closed loser. Control: no closes, no loss."""
    h = fresh()
    h.on_close(-40.0)
    h.on_close(+15.0)
    again = fresh()
    again.restore(h.state())
    assert again.realised == -25.0
    assert again.equity(-5.0) == 970.0
    assert fresh().equity(0.0) == 1000.0
