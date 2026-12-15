"""An order on an underlying as a multiplier: the arithmetic, on the numbers Deriv gave.

Each figure here was measured on Deriv on 2026-12-14 (`venues/deriv/README.md`): commission as a
fixed share of the position, limits that include the commission, and stop-outs that
come at the whole stake on R_75 but at part of it on Jump.
"""

from __future__ import annotations

import pytest

from till_infinity.venues.deriv.multiplier import (
    Plan,
    Quote,
    choose,
    exit_price,
    fit,
    holdable,
    stake_for,
    usd_size,
)

R75_RATE = 0.00045  # commission, as a share of the position: measured on R_75
ENTRY = 44_000.0
SIZE = 1_000.0  # USD


def _r75(m: int, stop_out_share: float = 1.0) -> Quote:
    """R_75 at multiplier m for a $1,000 position: stake 1000/m, commission $0.45 at any m,
    the stop-out at `stop_out_share` of the stake (1 on R_75)."""
    stake = stake_for(SIZE, m)
    return Quote(m, stake, R75_RATE * SIZE, stop_out_share * stake, 0.10, 500.0, 1.0, 1000.0)


def test_a_position_is_sized_in_usd_whatever_it_is_quoted_in():
    """Payouts are in USD on every pair (measured on USDJPY); a cross needs its base's
    USD price, and without one it is refused rather than guessed."""
    assert usd_size(1_000, 1.07559, "EUR", "USD") == pytest.approx(1_075.59)
    assert usd_size(1_000, 161.977, "USD", "JPY") == 1_000
    assert usd_size(1_000, 1.6558, "EUR", "AUD", usd_per_base=1.07559) == pytest.approx(1_075.59)
    with pytest.raises(ValueError, match="EURUSD's price"):
        usd_size(1_000, 1.6558, "EUR", "AUD")


def test_the_limits_carry_the_commission_as_deriv_prices_them():
    """Measured: a $3 stop loss on R_75 x100 sits where the move is worth $2.55, $3 less
    the $0.45 commission. So a stop whose move is worth $3 is sent as $3.45, and a
    target worth $5 as $4.55."""
    plan = fit(
        _r75(100), size=SIZE, entry=ENTRY, stop=ENTRY * 0.997, target=ENTRY * 1.005, buffer=0.02
    )
    assert plan == Plan(100, 10.0, 0.45, 3.45, 4.55)


def test_the_largest_multiplier_whose_stop_out_lies_beyond_the_stop_is_chosen():
    """A 0.4% stop on $1,000 is a $4.45 stop loss. x500 ($2 stake) and x300 ($3.33) stop
    out first; x200 ($5) holds it with 2% room, so it is chosen: the smallest stake. With
    25% room (the control) x200 no longer fits and x100 ($10) is chosen."""
    quotes = [_r75(m) for m in (50, 100, 200, 300, 500)]
    wanted = {"size": SIZE, "entry": ENTRY, "stop": ENTRY * 0.996, "target": None}
    assert choose(quotes, buffer=0.02, **wanted) == Plan(200, 5.0, 0.45, 4.45, None)
    assert choose(quotes, buffer=0.25, **wanted).multiplier == 100


def test_a_jump_index_stopping_out_early_needs_a_smaller_multiplier():
    """JD75 stops out at 70% of the stake at x50 (measured). The same $4.45 stop that x200
    holds at a whole-stake stop-out does not fit at 70% of $5."""
    jd = [_r75(m, stop_out_share=0.7) for m in (100, 200)]
    plan = choose(jd, size=SIZE, entry=ENTRY, stop=ENTRY * 0.996, target=None, buffer=0.02)
    assert plan.multiplier == 100


def test_a_stop_too_wide_for_every_multiplier_is_refused_with_each_reason():
    """A 5% stop is a $50.45 loss; even x50's $20 stake stops out first."""
    why = choose(
        [_r75(m) for m in (50, 100)],
        size=SIZE,
        entry=ENTRY,
        stop=ENTRY * 0.95,
        target=None,
        buffer=0.02,
    )
    assert isinstance(why, str)
    assert "x100 stops out at a 10.0 loss" in why
    assert "x50 stops out at a 20.0 loss" in why


def test_a_target_worth_less_than_the_commission_is_refused():
    plan = fit(_r75(100), size=SIZE, entry=ENTRY, stop=None, target=ENTRY * 1.0004, buffer=0.02)
    assert plan == "the target is worth -0.05 after a 0.45 commission"


@pytest.mark.parametrize(
    ("stop", "held"),
    [
        (ENTRY * 0.996, 4.45),  # a loss Deriv can hold
        (ENTRY, None),  # break-even: the loss would be the commission alone
        (ENTRY * 1.001, None),  # past the entry, in profit
        (ENTRY * 0.99999, None),  # a $0.46 loss under a $0.50 floor
    ],
)
def test_a_stop_deriv_cannot_hold_falls_to_the_client(stop, held):
    """Measured: a stop loss of 0, -0.5 and 0.02 were each refused. A long's stop at or
    above its entry, or under the floor, is the client's to hold."""
    assert holdable(size=SIZE, entry=ENTRY, stop=stop, side=1, commission=0.45, floor=0.50) == held


def test_a_shorts_stop_above_entry_is_a_loss_and_below_it_is_the_clients():
    assert (
        holdable(size=SIZE, entry=ENTRY, stop=ENTRY * 1.004, side=-1, commission=0.45, floor=0.1)
        == 4.45
    )
    assert (
        holdable(size=SIZE, entry=ENTRY, stop=ENTRY * 0.999, side=-1, commission=0.45, floor=0.1)
        is None
    )


def test_the_close_price_makes_the_positions_pnl_derivs_to_the_cent():
    """Demo: R_75 x100, $1 stake, entry 44119.5572, sold for $0.99, commission $0.05.
    The position is $100 of R_75; at the close price its P&L less the commission is
    Deriv's $0.99 - $1.00, exactly. A short reverses the move (the control)."""
    entry, size, stake, sold, c = 44_119.5572, 100.0, 1.0, 0.99, 0.05
    units = size / entry
    for side in (1, -1):
        px = exit_price(side=side, entry=entry, size=size, stake=stake, sold_for=sold, commission=c)
        assert side * units * (px - entry) - c == pytest.approx(sold - stake)
    assert (
        exit_price(side=1, entry=entry, size=size, stake=stake, sold_for=sold, commission=c) > entry
    )
    assert (
        exit_price(side=-1, entry=entry, size=size, stake=stake, sold_for=sold, commission=c)
        < entry
    )


def test_a_quote_reads_derivs_limits_from_the_proposal():
    """The shape measured on R_75 x100 at $10."""
    proposal = {
        "commission": 0.45,
        "validation_params": {
            "stake": {"min": "1.00", "max": "1000.00"},
            "stop_loss": {"min": "0.46", "max": "10.00"},
            "take_profit": {"min": "0.10", "max": "500.00"},
        },
    }
    assert Quote.from_proposal(100, 10.0, proposal) == Quote(
        100, 10.0, 0.45, 10.0, 0.46, 500.0, 1.0, 1000.0
    )


def test_a_stop_past_every_stop_out_is_moved_inside_the_smallest_when_asked():
    """The operator, 2026-12-15: fit the stop to the multiplier. x50's stake is $20, so
    its stop-out is a $20 loss; 2% inside is $19.60, of which $0.45 is commission, so
    the stop sits $19.15 of a $1,000 position below entry. Without `tighten`, the same
    order is refused (the control)."""
    wanted = {"size": SIZE, "entry": ENTRY, "stop": ENTRY * 0.95, "target": None, "buffer": 0.02}
    assert isinstance(fit(_r75(50), **wanted), str)
    plan = fit(_r75(50), **wanted, tighten=True)
    assert isinstance(plan, Plan)
    assert plan.stop_loss == pytest.approx(19.60)
    assert plan.stop_price == pytest.approx(ENTRY * (1 - 19.15 / SIZE))
    short = fit(_r75(50), **{**wanted, "stop": ENTRY * 1.05}, tighten=True)
    assert short.stop_price == pytest.approx(ENTRY * (1 + 19.15 / SIZE))


def test_a_stop_that_fits_is_left_where_the_rule_put_it():
    plan = fit(_r75(50), size=SIZE, entry=ENTRY, stop=ENTRY * 0.99, target=None, buffer=0.02,
               tighten=True)  # fmt: skip
    assert isinstance(plan, Plan)
    assert plan.stop_price is None
