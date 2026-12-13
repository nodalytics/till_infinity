"""
Offline tests for instrument_synth — covers the binary-vs-continuous
classifier, the InstrumentId factory, and the BinaryOption synth.
"""

from __future__ import annotations

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AssetClass
from nautilus_trader.model.instruments import BinaryOption

from till_infinity.venues.deriv.common.constants import DERIV_VENUE
from till_infinity.venues.deriv.common.enums import DerivContractType
from till_infinity.venues.deriv.instrument_synth import (
    binary_option_id_for,
    is_binary_contract_type,
    synth_binary_option_for,
)

# ---------------------------------------------------------------------------
# is_binary_contract_type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ct",
    [
        "CALL",
        "PUT",
        "CALLE",
        "PUTE",
        "HIGHER",
        "LOWER",
        "ONETOUCH",
        "NOTOUCH",
        "DIGITMATCH",
        "DIGITDIFF",
        "DIGITEVEN",
        "DIGITODD",
        "DIGITOVER",
        "DIGITUNDER",
        "EXPIRYRANGE",
        "EXPIRYMISS",
        "RANGE",
        "UPORDOWN",
        "ASIANU",
        "ASIAND",
        "RESETCALL",
        "RESETPUT",
        "TICKHIGH",
        "TICKLOW",
        "RUNHIGH",
        "RUNLOW",
    ],
)
def test_binary_predicate_accepts_bounded_payout_types(ct: str) -> None:
    assert is_binary_contract_type(ct) is True


@pytest.mark.parametrize(
    "ct",
    [
        "MULTUP",
        "MULTDOWN",
        "TURBOSLONG",
        "TURBOSSHORT",
        "VANILLALONGCALL",
        "VANILLALONGPUT",
        "ACCU",
        "LBHIGHLOW",
        "LBFLOATCALL",
        "LBFLOATPUT",
    ],
)
def test_binary_predicate_rejects_continuous_pnl_types(ct: str) -> None:
    assert is_binary_contract_type(ct) is False


def test_binary_predicate_rejects_unknown_strings() -> None:
    assert is_binary_contract_type("NOT_A_CONTRACT_TYPE") is False
    assert is_binary_contract_type("") is False


def test_binary_predicate_accepts_enum() -> None:
    assert is_binary_contract_type(DerivContractType.CALL) is True
    assert is_binary_contract_type(DerivContractType.MULTUP) is False


# ---------------------------------------------------------------------------
# binary_option_id_for
# ---------------------------------------------------------------------------


def test_instrument_id_format() -> None:
    iid = binary_option_id_for(123456, "CALL", "R_10")
    assert str(iid) == "R_10-CALL-123456.DERIV"
    assert iid.venue == DERIV_VENUE


def test_instrument_id_accepts_int_or_str_contract_id() -> None:
    a = binary_option_id_for(42, "PUT", "frxEURUSD")
    b = binary_option_id_for("42", "PUT", "frxEURUSD")
    assert a == b


def test_instrument_id_accepts_enum() -> None:
    a = binary_option_id_for(1, DerivContractType.ONETOUCH, "R_50")
    b = binary_option_id_for(1, "ONETOUCH", "R_50")
    assert a == b


def test_instrument_ids_are_unique_per_contract() -> None:
    ids = {binary_option_id_for(cid, "CALL", "R_10") for cid in range(10)}
    assert len(ids) == 10


# ---------------------------------------------------------------------------
# synth_binary_option_for
# ---------------------------------------------------------------------------


def _sample_buy() -> dict:
    return {
        "contract_id": 312646687248,
        "buy_price": 1.0,
        "payout": 1.95,
        "start_time": 1_777_020_000,
        "date_expiry": 1_777_020_300,
        "shortcode": "CALL_R_10_1.95_1777020000F1777020300_S0P_0",
        "transaction_id": "tx-1",
        "longcode": "Win 1.95 if Volatility 10 Index strictly higher than entry in 5 min",
    }


def test_synth_returns_binary_option_with_expected_fields() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        proposal={"duration": 5, "duration_unit": "m"},
        underlying="R_10",
        contract_type="CALL",
        ts_init=1_777_020_000_000_000_000,
    )
    assert isinstance(inst, BinaryOption)
    assert str(inst.id) == "R_10-CALL-312646687248.DERIV"
    assert inst.outcome == "WIN"
    assert inst.asset_class == AssetClass.ALTERNATIVE
    assert inst.quote_currency == USD
    assert inst.price_precision == 2
    assert float(inst.price_increment) == pytest.approx(0.01)


def test_synth_expiration_matches_buy_payload() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        underlying="R_10",
        contract_type="CALL",
        ts_init=0,
    )
    assert inst.expiration_ns == 1_777_020_300 * 1_000_000_000
    assert inst.activation_ns == 1_777_020_000 * 1_000_000_000


def test_synth_info_carries_pricing_and_proposal_fields() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        proposal={"duration": 5, "duration_unit": "m", "barrier": "+2.00"},
        underlying="R_10",
        contract_type="CALL",
        ts_init=0,
    )
    info = inst.info
    assert info["underlying"] == "R_10"
    assert info["contract_type"] == "CALL"
    assert info["contract_id"] == 312646687248
    assert info["buy_price"] == 1.0
    assert info["payout"] == 1.95
    assert info["barrier"] == "+2.00"
    assert info["duration"] == 5
    assert info["duration_unit"] == "m"


def test_synth_works_without_proposal() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        underlying="R_10",
        contract_type="ONETOUCH",
        ts_init=0,
    )
    assert "barrier" not in inst.info  # proposal-only fields absent
    assert inst.info["contract_type"] == "ONETOUCH"


def test_synth_uses_longcode_as_description_when_present() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        underlying="R_10",
        contract_type="CALL",
        ts_init=0,
    )
    assert "Volatility 10 Index" in inst.description


def test_synth_falls_back_to_generated_description() -> None:
    buy = _sample_buy()
    del buy["longcode"]
    inst = synth_binary_option_for(
        buy=buy,
        underlying="R_10",
        contract_type="CALL",
        ts_init=0,
    )
    assert "R_10" in inst.description
    assert "CALL" in inst.description


def test_synth_accepts_enum_contract_type() -> None:
    inst = synth_binary_option_for(
        buy=_sample_buy(),
        underlying="R_10",
        contract_type=DerivContractType.CALL,
        ts_init=0,
    )
    assert inst.info["contract_type"] == "CALL"


def test_synth_currency_override() -> None:
    from nautilus_trader.model.currencies import EUR

    inst = synth_binary_option_for(
        buy=_sample_buy(),
        underlying="R_10",
        contract_type="CALL",
        currency=EUR,
        ts_init=0,
    )
    assert inst.quote_currency == EUR


# ---------------------------------------------------------------------------
# Continuous-PnL: classifier + Cfd synthesis
# ---------------------------------------------------------------------------


from till_infinity.venues.deriv.instrument_synth import (  # noqa: E402
    cfd_id_for_contract,
    is_continuous_pnl_contract_type,
    synth_cfd_for_contract,
)


@pytest.mark.parametrize(
    "ct",
    [
        "MULTUP",
        "MULTDOWN",
        "TURBOSLONG",
        "TURBOSSHORT",
        "VANILLALONGCALL",
        "VANILLALONGPUT",
        "ACCU",
        "LBHIGHLOW",
        "LBFLOATCALL",
        "LBFLOATPUT",
    ],
)
def test_continuous_pnl_predicate_accepts_known(ct: str) -> None:
    assert is_continuous_pnl_contract_type(ct) is True


@pytest.mark.parametrize("ct", ["CALL", "PUT", "ONETOUCH", "DIGITEVEN", "RUNHIGH"])
def test_continuous_pnl_predicate_rejects_binary(ct: str) -> None:
    assert is_continuous_pnl_contract_type(ct) is False


def test_continuous_pnl_predicate_rejects_unknown() -> None:
    assert is_continuous_pnl_contract_type("FUTURE_CONTRACT_TYPE") is False
    assert is_continuous_pnl_contract_type("") is False


def test_classifier_sets_are_disjoint() -> None:
    """A contract type is in exactly one of {binary, continuous, neither}."""
    from till_infinity.venues.deriv.common.enums import DerivContractType

    for ct in DerivContractType:
        b = is_binary_contract_type(ct)
        c = is_continuous_pnl_contract_type(ct)
        assert not (b and c), f"{ct.value} is in BOTH sets"


def test_cfd_id_format() -> None:
    iid = cfd_id_for_contract(987, "MULTUP", "R_10")
    assert str(iid) == "R_10-MULTUP-987.DERIV"


def _sample_multiplier_buy() -> dict:
    return {
        "contract_id": 312700000001,
        "buy_price": 1.0,
        "payout": None,
        "start_time": 1_777_020_000,
        "date_expiry": 0,
        "shortcode": "MULTUP_R_10_1.00_…",
        "transaction_id": "tx-m",
        "longcode": "Multiplier 400x UP on Volatility 10 Index",
    }


def test_synth_cfd_for_multiplier_encodes_leverage_in_margin() -> None:
    inst = synth_cfd_for_contract(
        buy=_sample_multiplier_buy(),
        proposal={"multiplier": 400, "stop_loss": 0.5},
        underlying="R_10",
        contract_type="MULTUP",
        ts_init=1_777_020_000_000_000_000,
    )
    from nautilus_trader.model.instruments import Cfd

    assert isinstance(inst, Cfd)
    assert str(inst.id) == "R_10-MULTUP-312700000001.DERIV"
    # 400x → 1/400 = 0.0025 initial margin.
    assert float(inst.margin_init) == pytest.approx(0.0025)
    assert inst.info["multiplier"] == 400
    assert inst.info["stop_loss"] == 0.5


def test_synth_cfd_for_turbo_uses_stake_margin() -> None:
    inst = synth_cfd_for_contract(
        buy={
            "contract_id": 1,
            "buy_price": 1.0,
            "start_time": 0,
            "date_expiry": 0,
            "transaction_id": "x",
        },
        proposal={"payout_per_point": 0.1},
        underlying="R_10",
        contract_type="TURBOSLONG",
        ts_init=0,
    )
    # Turbos book at stake — margin_init=1.0.
    assert float(inst.margin_init) == pytest.approx(1.0)
    assert inst.info["payout_per_point"] == 0.1


def test_synth_cfd_for_accumulator_full_stake_margin() -> None:
    inst = synth_cfd_for_contract(
        buy={
            "contract_id": 2,
            "buy_price": 1.0,
            "start_time": 0,
            "date_expiry": 0,
            "transaction_id": "x",
        },
        proposal={"growth_rate": 0.02, "take_profit": 5.0},
        underlying="R_100",
        contract_type="ACCU",
        ts_init=0,
    )
    assert float(inst.margin_init) == pytest.approx(1.0)
    assert inst.info["growth_rate"] == 0.02
    assert inst.info["take_profit"] == 5.0


def test_synth_cfd_for_vanilla_records_strike() -> None:
    inst = synth_cfd_for_contract(
        buy={
            "contract_id": 3,
            "buy_price": 1.0,
            "payout": 0,
            "start_time": 0,
            "date_expiry": 0,
            "transaction_id": "x",
        },
        proposal={"barrier": "+3.590", "duration": 1, "duration_unit": "h"},
        underlying="R_10",
        contract_type="VANILLALONGCALL",
        ts_init=0,
    )
    assert inst.info["barrier"] == "+3.590"
    assert inst.info["duration_unit"] == "h"


def test_synth_cfd_falls_back_to_default_multiplier() -> None:
    """Missing multiplier shouldn't crash — use a sane default."""
    inst = synth_cfd_for_contract(
        buy={
            "contract_id": 4,
            "buy_price": 1.0,
            "start_time": 0,
            "date_expiry": 0,
            "transaction_id": "x",
        },
        proposal={},  # no multiplier!
        underlying="R_10",
        contract_type="MULTUP",
        ts_init=0,
    )
    # 1 / 100 default → 0.01.
    assert float(inst.margin_init) == pytest.approx(0.01)


def test_synth_cfd_currency_override() -> None:
    from nautilus_trader.model.currencies import EUR

    inst = synth_cfd_for_contract(
        buy={
            "contract_id": 5,
            "buy_price": 1.0,
            "start_time": 0,
            "date_expiry": 0,
            "transaction_id": "x",
        },
        proposal={"multiplier": 200},
        underlying="R_10",
        contract_type="MULTUP",
        currency=EUR,
        ts_init=0,
    )
    assert inst.quote_currency == EUR
