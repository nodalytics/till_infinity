from __future__ import annotations

from nautilus_trader.model.enums import OrderSide

from till_infinity.venues.deriv.common.enums import DerivContractCategory, DerivContractType

# Directional categories — the chosen contract type depends on OrderSide.
_DIRECTIONAL: dict[DerivContractCategory, tuple[DerivContractType, DerivContractType]] = {
    DerivContractCategory.RISE_FALL: (DerivContractType.CALL, DerivContractType.PUT),
    DerivContractCategory.RISE_FALL_EU: (DerivContractType.CALLE, DerivContractType.PUTE),
    DerivContractCategory.HIGHER_LOWER: (DerivContractType.HIGHER, DerivContractType.LOWER),
    DerivContractCategory.TOUCH: (DerivContractType.ONETOUCH, DerivContractType.NOTOUCH),
    DerivContractCategory.MULTIPLIER: (DerivContractType.MULTUP, DerivContractType.MULTDOWN),
    DerivContractCategory.TURBO: (DerivContractType.TURBOSLONG, DerivContractType.TURBOSSHORT),
    DerivContractCategory.VANILLA: (
        DerivContractType.VANILLALONGCALL,
        DerivContractType.VANILLALONGPUT,
    ),
    DerivContractCategory.RESET: (DerivContractType.RESETCALL, DerivContractType.RESETPUT),
    DerivContractCategory.ASIAN: (DerivContractType.ASIANU, DerivContractType.ASIAND),
}

# Non-directional categories — contract type is fixed regardless of side.
_FIXED: dict[DerivContractCategory, DerivContractType] = {
    DerivContractCategory.ACCUMULATOR: DerivContractType.ACCU,
    DerivContractCategory.DIGIT_MATCH: DerivContractType.DIGITMATCH,
    DerivContractCategory.DIGIT_DIFF: DerivContractType.DIGITDIFF,
    DerivContractCategory.DIGIT_EVEN: DerivContractType.DIGITEVEN,
    DerivContractCategory.DIGIT_ODD: DerivContractType.DIGITODD,
    DerivContractCategory.DIGIT_OVER: DerivContractType.DIGITOVER,
    DerivContractCategory.DIGIT_UNDER: DerivContractType.DIGITUNDER,
    DerivContractCategory.ENDS_BETWEEN: DerivContractType.EXPIRYRANGE,
    DerivContractCategory.ENDS_OUTSIDE: DerivContractType.EXPIRYMISS,
    DerivContractCategory.STAYS_BETWEEN: DerivContractType.RANGE,
    DerivContractCategory.GOES_OUTSIDE: DerivContractType.UPORDOWN,
    DerivContractCategory.LOOKBACK_HIGH: DerivContractType.LBHIGHLOW,
    DerivContractCategory.LOOKBACK_LOW: DerivContractType.LBFLOATPUT,
    DerivContractCategory.LOOKBACK_CLOSE: DerivContractType.LBFLOATCALL,
    DerivContractCategory.RUN_HIGH: DerivContractType.RUNHIGH,
    DerivContractCategory.RUN_LOW: DerivContractType.RUNLOW,
    DerivContractCategory.TICK_HIGH: DerivContractType.TICKHIGH,
    DerivContractCategory.TICK_LOW: DerivContractType.TICKLOW,
}


def contract_type_for(
    category: DerivContractCategory,
    side: OrderSide,
) -> DerivContractType:
    fixed = _FIXED.get(category)
    if fixed is not None:
        return fixed
    pair = _DIRECTIONAL.get(category)
    if pair is None:
        raise ValueError(f"Unknown DerivContractCategory: {category!r}")
    buy, sell = pair
    return buy if side == OrderSide.BUY else sell


def parse_contract_category(value: str) -> DerivContractCategory:
    try:
        return DerivContractCategory(value)
    except ValueError as e:
        raise ValueError(
            f"Unknown Deriv contract category {value!r}. "
            f"Expected one of {[c.value for c in DerivContractCategory]}",
        ) from e
