from __future__ import annotations

import pytest
from nautilus_trader.model.enums import OrderSide

from till_infinity.venues.deriv.common.enums import (
    DERIV_LONG_CONTRACT_TYPES,
    DerivContractCategory,
    DerivContractType,
)
from till_infinity.venues.deriv.common.parsing import contract_type_for, parse_contract_category


@pytest.mark.parametrize(
    ("category", "buy", "sell"),
    [
        (DerivContractCategory.RISE_FALL, DerivContractType.CALL, DerivContractType.PUT),
        (DerivContractCategory.RISE_FALL_EU, DerivContractType.CALLE, DerivContractType.PUTE),
        (
            DerivContractCategory.HIGHER_LOWER,
            DerivContractType.HIGHER,
            DerivContractType.LOWER,
        ),
        (DerivContractCategory.TOUCH, DerivContractType.ONETOUCH, DerivContractType.NOTOUCH),
        (DerivContractCategory.MULTIPLIER, DerivContractType.MULTUP, DerivContractType.MULTDOWN),
        (DerivContractCategory.TURBO, DerivContractType.TURBOSLONG, DerivContractType.TURBOSSHORT),
        (
            DerivContractCategory.VANILLA,
            DerivContractType.VANILLALONGCALL,
            DerivContractType.VANILLALONGPUT,
        ),
        (DerivContractCategory.RESET, DerivContractType.RESETCALL, DerivContractType.RESETPUT),
        (DerivContractCategory.ASIAN, DerivContractType.ASIANU, DerivContractType.ASIAND),
    ],
)
def test_contract_type_for_directional(
    category: DerivContractCategory,
    buy: DerivContractType,
    sell: DerivContractType,
) -> None:
    assert contract_type_for(category, OrderSide.BUY) == buy
    assert contract_type_for(category, OrderSide.SELL) == sell


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        (DerivContractCategory.ACCUMULATOR, DerivContractType.ACCU),
        (DerivContractCategory.DIGIT_MATCH, DerivContractType.DIGITMATCH),
        (DerivContractCategory.DIGIT_DIFF, DerivContractType.DIGITDIFF),
        (DerivContractCategory.DIGIT_EVEN, DerivContractType.DIGITEVEN),
        (DerivContractCategory.DIGIT_ODD, DerivContractType.DIGITODD),
        (DerivContractCategory.DIGIT_OVER, DerivContractType.DIGITOVER),
        (DerivContractCategory.DIGIT_UNDER, DerivContractType.DIGITUNDER),
        (DerivContractCategory.ENDS_BETWEEN, DerivContractType.EXPIRYRANGE),
        (DerivContractCategory.ENDS_OUTSIDE, DerivContractType.EXPIRYMISS),
        (DerivContractCategory.STAYS_BETWEEN, DerivContractType.RANGE),
        (DerivContractCategory.GOES_OUTSIDE, DerivContractType.UPORDOWN),
        (DerivContractCategory.LOOKBACK_HIGH, DerivContractType.LBHIGHLOW),
        (DerivContractCategory.LOOKBACK_LOW, DerivContractType.LBFLOATPUT),
        (DerivContractCategory.LOOKBACK_CLOSE, DerivContractType.LBFLOATCALL),
        (DerivContractCategory.RUN_HIGH, DerivContractType.RUNHIGH),
        (DerivContractCategory.RUN_LOW, DerivContractType.RUNLOW),
        (DerivContractCategory.TICK_HIGH, DerivContractType.TICKHIGH),
        (DerivContractCategory.TICK_LOW, DerivContractType.TICKLOW),
    ],
)
def test_contract_type_for_fixed(
    category: DerivContractCategory,
    expected: DerivContractType,
) -> None:
    # Non-directional categories ignore the side.
    for side in (OrderSide.BUY, OrderSide.SELL):
        assert contract_type_for(category, side) == expected


def test_parse_contract_category_unknown_raises() -> None:
    with pytest.raises(ValueError, match="Unknown Deriv contract category"):
        parse_contract_category("not-a-real-category")


def test_parse_contract_category_roundtrip() -> None:
    for cat in DerivContractCategory:
        assert parse_contract_category(cat.value) == cat


def test_long_contract_type_set_is_disjoint_from_shorts() -> None:
    """
    Every DerivContractType is either in the LONG set or is its SHORT
    counterpart — the set must never accidentally include both legs.
    """
    shorts = {
        DerivContractType.PUT,
        DerivContractType.PUTE,
        DerivContractType.LOWER,
        DerivContractType.NOTOUCH,
        DerivContractType.MULTDOWN,
        DerivContractType.TURBOSSHORT,
        DerivContractType.VANILLALONGPUT,
        DerivContractType.RESETPUT,
        DerivContractType.ASIAND,
        DerivContractType.DIGITODD,
        DerivContractType.DIGITDIFF,
        DerivContractType.DIGITUNDER,
        DerivContractType.LBFLOATPUT,
        DerivContractType.EXPIRYMISS,
        DerivContractType.UPORDOWN,
        DerivContractType.RUNLOW,
        DerivContractType.TICKLOW,
    }
    assert DERIV_LONG_CONTRACT_TYPES.isdisjoint(shorts)
