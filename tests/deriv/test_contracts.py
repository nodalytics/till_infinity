"""A contract spec becomes the instrument a strategy orders, and its fills price the stake."""

from __future__ import annotations

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.identifiers import InstrumentId, Venue
from nautilus_trader.model.instruments import BinaryOption, Cfd

from till_infinity.venues.deriv.contracts import (
    ContractSpec,
    close_price,
    contract_instrument,
    spec_of,
    units_and_price,
)

VENUE = Venue("DERIV")
SPECS = [
    "R_75:CALL:5m",
    "R_75:ONETOUCH:5m:+1.5",
    "R_75:EXPIRYRANGE:1h:+2:-2",
    "R_75:MULTUP:x100",
    "1HZ75V:DIGITOVER:5t:3",
]


@pytest.mark.parametrize("text", SPECS)
def test_a_spec_survives_the_round_trip_through_its_instrument(text):
    """Settlement and reconciliation recover the spec from the cached instrument;
    a lossy round trip would price a fill against a different contract."""
    spec = ContractSpec.parse(text)
    instrument = contract_instrument(spec, VENUE, USD, 0)
    assert str(spec) == text
    assert spec_of(instrument) == spec
    assert InstrumentId.from_str(str(instrument.id)) == instrument.id


def test_contracts_that_differ_only_in_barrier_are_different_instruments():
    """Two barriers on one underlying and term must not share a position; the
    same spec twice is the control and does."""
    ids = {
        ContractSpec.parse(t).instrument_id(VENUE)
        for t in ["R_75:ONETOUCH:5m:+1.5", "R_75:ONETOUCH:5m:-1.5", "R_75:ONETOUCH:5m:+15"]
    }
    assert len(ids) == 3
    assert ContractSpec.parse("R_75:CALL:5m").instrument_id(VENUE) == ContractSpec.parse(
        "R_75:call:5m"
    ).instrument_id(VENUE)


def test_a_fixed_payout_is_a_binary_option_and_a_multiplier_is_not():
    assert isinstance(
        contract_instrument(ContractSpec.parse("R_75:CALL:5m"), VENUE, USD, 0), BinaryOption
    )
    assert isinstance(
        contract_instrument(ContractSpec.parse("R_75:MULTUP:x100"), VENUE, USD, 0), Cfd
    )


def test_the_proposal_names_the_underlying_as_the_options_api_does():
    """The options API renamed `symbol` to `underlying_symbol` and accepts only a stake basis."""
    body = ContractSpec.parse("R_75:EXPIRYRANGE:1h:+2:-2").proposal(stake=10.004, currency="USD")
    assert body == {
        "proposal": 1,
        "amount": 10.0,
        "basis": "stake",
        "contract_type": "EXPIRYRANGE",
        "currency": "USD",
        "underlying_symbol": "R_75",
        "duration": 1,
        "duration_unit": "h",
        "barrier": "+2",
        "barrier2": "-2",
    }


def test_a_withdrawn_contract_type_is_refused_when_the_spec_is_read():
    """Lookbacks were removed from the options API; failing at configuration
    beats a proposal error on the first order. CALL is the control."""
    with pytest.raises(ValueError, match="LBFLOATCALL"):
        ContractSpec.parse("R_75:LBFLOATCALL:5m")
    with pytest.raises(ValueError, match="needs a duration"):
        ContractSpec.parse("R_75:CALL:x100")
    assert ContractSpec.parse("R_75:CALL:5m").seconds == 300


@pytest.mark.parametrize(("text", "payout"), [("R_75:CALL:5m", 19.5), ("R_75:MULTUP:x100", None)])
def test_quantity_times_price_is_what_was_paid_and_what_was_received(text, payout):
    """P&L is `qty * (close - open)`, which is `sold - bought` only if both legs hold this."""
    spec = ContractSpec.parse(text)
    units, price = units_and_price(spec, 10.0, payout)
    assert units * price == pytest.approx(10.0)
    assert units * close_price(19.5, units) == pytest.approx(19.5)


def test_a_fixed_payout_fill_without_a_payout_is_refused():
    """With no payout the units are unknowable; a silent 0 would book the whole stake as lost."""
    with pytest.raises(ValueError, match="no payout"):
        units_and_price(ContractSpec.parse("R_75:CALL:5m"), 10.0, None)
