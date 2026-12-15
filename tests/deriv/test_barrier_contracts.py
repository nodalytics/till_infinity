"""Deriv refuses any barrier on CALL/PUT ("Invalid barrier", on every market): a barrier
contract is HIGHER/LOWER. All 54 contracts deriv_binary was configured with on tis were
CALL with a barrier, and every proposal was refused."""

from __future__ import annotations

import pytest

from till_infinity.strategies.options._deriv_fair import step_fair
from till_infinity.venues.deriv.contracts import ContractSpec


@pytest.mark.parametrize(("written", "sent"), [("CALL", "HIGHER"), ("PUT", "LOWER")])
def test_a_rise_fall_with_a_barrier_is_asked_for_as_higher_lower(written, sent):
    spec = ContractSpec.parse(f"frxEURUSD:{written}:15m:+0.00048")
    body = spec.proposal(stake=10.0, currency="USD")
    assert body["contract_type"] == sent
    assert body["barrier"] == "+0.00048"


def test_a_rise_fall_without_a_barrier_stays_a_rise_fall():
    """The control: Deriv prices CALL/PUT at the entry spot, so nothing is renamed."""
    assert (
        ContractSpec.parse("frxEURUSD:CALL:15m").proposal(stake=10.0, currency="USD")[
            "contract_type"
        ]
        == "CALL"
    )


def test_the_short_of_a_barrier_contract_is_its_opposite():
    assert ContractSpec.parse("R_75:CALL:5m:+50").complement().contract_type == "LOWER"


@pytest.mark.parametrize("kind", ["CALLE", "PUTE"])
def test_an_or_equal_contract_with_a_barrier_is_refused_at_configuration(kind):
    """Deriv has no or-equal HIGHER/LOWER, so this would be refused at every proposal."""
    with pytest.raises(ValueError, match="HIGHER or LOWER"):
        ContractSpec.parse(f"R_75:{kind}:5m:+50")


def test_a_step_index_higher_lower_prices_as_its_rise_fall():
    for barrier in (7250.0, 7250.3, 7251.0):
        assert step_fair("HIGHER", 7250.0, barrier, 0.1, 60) == step_fair(
            "CALL", 7250.0, barrier, 0.1, 60
        )
        assert step_fair("LOWER", 7250.0, barrier, 0.1, 60) == step_fair(
            "PUT", 7250.0, barrier, 0.1, 60
        )
