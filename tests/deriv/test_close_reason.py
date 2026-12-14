"""Why the venue closed a contract, read from its proceeds, on the closes the demo account made.

Deriv's open-contract `status` is null once a contract is sold, and neither it nor the
transaction says why, so the reason has to be recovered from what the contract sold for.
"""

from __future__ import annotations

from till_infinity.venues.deriv.contracts import ContractSpec
from till_infinity.venues.deriv.execution import close_reason

MULT = ContractSpec.parse("R_75:MULTUP:x100")


def test_a_stop_loss_that_slipped_past_its_level_is_still_the_stop_loss():
    """Demo: a $0.10 stop on $1 closed for $0.89, a cent beyond the stop."""
    assert close_reason(MULT, 1.0, 0.89, {"stop_loss": -0.1, "take_profit": 0.1}) == "stop_loss"


def test_the_whole_stake_lost_is_a_stop_out_whether_or_not_a_stop_was_set():
    """Demo: an x500 multiplier with no limits closed for $0.00."""
    assert close_reason(ContractSpec.parse("R_75:MULTUP:x500"), 1.0, 0.0, {}) == "stop_out"
    assert close_reason(MULT, 1.0, 0.0, {"stop_loss": -1.0}) == "stop_out"


def test_a_gain_reaching_the_target_is_the_take_profit():
    """Demo: a $0.10 target on $1 closed for $1.13, past its level as a target fills."""
    assert close_reason(MULT, 1.0, 1.13, {"stop_loss": -1.0, "take_profit": 0.1}) == "take_profit"


def test_a_multiplier_closed_short_of_both_legs_was_sold_outside_this_node():
    """The control for the three above. A multiplier does not expire (Deriv dates it
    2126), so $0.95 back inside a $0.10 stop and target is a sale from elsewhere."""
    assert (
        close_reason(MULT, 1.0, 0.95, {"stop_loss": -0.1, "take_profit": 0.1}) == "sold_elsewhere"
    )


def test_a_fixed_payout_contract_settles_by_expiring_whether_it_won_or_lost():
    call = ContractSpec.parse("R_75:CALL:5m")
    assert close_reason(call, 5.0, 0.0, {}) == "expired"
    assert close_reason(call, 5.0, 9.5, {}) == "expired"


def test_an_accumulator_losing_its_stake_was_knocked_out():
    accu = ContractSpec.parse("R_75:ACCU:g0.01")
    assert close_reason(accu, 1.0, 0.0, {}) == "knocked_out"
