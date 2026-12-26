"""`risk/arb/limits`: the arbitrage family's admission checks and its kill switch.

Every refusal is paired with the same call changed in one input that is admitted, so a
check that refused everything would fail its control.
"""

from __future__ import annotations

from till_infinity.risk.arb.limits import DAY_MS, Limits, Risk, parse_bands

NOW = 10 * DAY_MS + 1_000


def ask(risk: Risk, **over) -> str:
    call = {
        "now_ms": NOW,
        "notional": 20.0,
        "edge": 0.002,
        "book_ages_ms": {"A": 50, "B": 80},
        "legs": 3,
        "open_legs": 0,
        "holdings": {"USDT@X": 100.0, "BTC@X": 0.01},
        "spend": {"USDT@X": 20.0},
        "change": {"USDT@X": 0.02},
        "latency_ms": 40.0,
        "unwindable": True,
    }
    call.update(over)
    return risk.admit(**call)


def test_the_baseline_call_is_admitted():
    """The control every refusal below differs from in one input."""
    assert ask(Risk(Limits())) == ""


def test_a_book_older_than_the_limit_refuses():
    assert "old" in ask(Risk(Limits(stale_ms=500)), book_ages_ms={"A": 50, "B": 501})
    assert ask(Risk(Limits(stale_ms=500)), book_ages_ms={"A": 50, "B": 499}) == ""


def test_the_cycle_cap_and_the_open_leg_cap_refuse():
    risk = Risk(Limits(max_cycle_notional=50.0, max_open_legs=6))
    assert "cap" in ask(risk, notional=50.01)
    assert ask(risk, notional=50.0) == ""
    assert "legs" in ask(risk, open_legs=4)
    assert ask(risk, open_legs=3) == ""


def test_a_slow_round_trip_or_none_measured_refuses_under_a_budget():
    risk = Risk(Limits(latency_budget_ms=100))
    assert "round trip" in ask(risk, latency_ms=150.0)
    assert "no order round trip" in ask(risk, latency_ms=None)
    assert ask(risk, latency_ms=99.0) == ""
    assert ask(Risk(Limits(latency_budget_ms=0)), latency_ms=None) == ""


def test_inventory_bands_and_holdings_bound_what_a_cycle_may_move():
    """A leg may spend only what its node holds, and a node may not leave its band."""
    bands = parse_bands("USDT@X=50:150, BTC@X=0:0.02")
    risk = Risk(Limits(bands=bands))
    assert "holds" in ask(risk, spend={"USDT@X": 120.0})
    assert "outside" in ask(risk, change={"USDT@X": -60.0})
    assert ask(risk, change={"USDT@X": -40.0}) == ""


def test_a_cycle_with_no_way_home_refuses():
    assert "no market back" in ask(Risk(Limits()), unwindable=False)


def test_consecutive_losses_halt_and_a_win_between_them_does_not():
    """Three losses in a row halt; loss, win, loss, win does not. A halt refuses the next
    cycle until resumed."""
    risk = Risk(Limits(max_consecutive_losses=3, daily_loss=0, max_slippage=0))
    for pnl in (-0.01, 0.02, -0.01, 0.02, -0.01):
        assert risk.settle(now_ms=NOW, pnl=pnl, expected_edge=0.001, realised_edge=0.001) == ""
    risk = Risk(Limits(max_consecutive_losses=3, daily_loss=0, max_slippage=0))
    halts = [
        risk.settle(now_ms=NOW, pnl=-0.01, expected_edge=0.001, realised_edge=-0.001)
        for _ in range(3)
    ]
    assert halts[:2] == ["", ""]
    assert "in a row" in halts[2]
    assert "halted" in ask(risk)
    risk.resume()
    assert ask(risk) == ""


def test_slippage_past_the_limit_halts_on_one_cycle():
    risk = Risk(Limits(max_slippage=0.003, max_consecutive_losses=0, daily_loss=0))
    assert risk.settle(now_ms=NOW, pnl=-0.05, expected_edge=0.001, realised_edge=-0.0019) == ""
    assert "slippage" in risk.settle(
        now_ms=NOW, pnl=-0.05, expected_edge=0.001, realised_edge=-0.0021
    )


def test_the_day_loss_halts_until_the_next_utc_day():
    risk = Risk(Limits(daily_loss=1.0, max_consecutive_losses=0, max_slippage=0))
    assert risk.settle(now_ms=NOW, pnl=-0.9, expected_edge=0.0, realised_edge=0.0) == ""
    assert "day loss" in risk.settle(now_ms=NOW, pnl=-0.2, expected_edge=0.0, realised_edge=0.0)
    assert "halted" in ask(risk)
    assert ask(risk, now_ms=NOW + DAY_MS) == ""


def test_a_halt_survives_a_restart():
    risk = Risk(Limits(max_consecutive_losses=1))
    risk.settle(now_ms=NOW, pnl=-1.0, expected_edge=0.0, realised_edge=0.0)
    again = Risk(Limits(max_consecutive_losses=1))
    again.restore(risk.state())
    assert "halted" in ask(again)


def test_an_edge_too_large_to_be_a_price_refuses():
    """Across venues an 18% gap is two tokens on one ticker, or a coin that cannot move."""
    assert "not a price" in ask(Risk(Limits(max_edge=0.02)), edge=0.18)
    assert ask(Risk(Limits(max_edge=0.02)), edge=0.019) == ""


def test_a_standing_halt_outlives_the_day_and_the_day_cap_alone_does_not():
    """A day-loss halt lifts at the next UTC day (control); a halt set beside it, here a
    stray fill, holds past the day and is named in what is in force."""
    lone = Risk(Limits(daily_loss=1.0, max_consecutive_losses=0, max_slippage=0))
    lone.settle(now_ms=NOW, pnl=-2.0, expected_edge=0.0, realised_edge=0.0)
    assert "day loss" in lone.reason
    assert ask(lone, now_ms=NOW + DAY_MS) == ""

    both = Risk(Limits(daily_loss=1.0, max_consecutive_losses=0, max_slippage=0))
    both.settle(now_ms=NOW, pnl=-2.0, expected_edge=0.0, realised_edge=0.0)
    both.halt("a fill after its cycle settled")
    assert "day loss" in both.reason
    assert "after its cycle settled" in both.reason
    assert "after its cycle settled" in ask(both, now_ms=NOW + DAY_MS)
