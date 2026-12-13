from __future__ import annotations

from enum import Enum, unique


@unique
class DerivDurationUnit(Enum):
    TICK = "t"
    SECOND = "s"
    MINUTE = "m"
    HOUR = "h"
    DAY = "d"


@unique
class DerivContractCategory(Enum):
    """
    Logical grouping of Deriv contract types. A category + an OrderSide
    resolves to a concrete ``contract_type`` (CALL / PUT / MULTUP / ...).
    See ``parsing.contract_type_for``.
    """

    RISE_FALL = "rise_fall"
    RISE_FALL_EU = "rise_fall_eu"
    HIGHER_LOWER = "higher_lower"
    TOUCH = "touch"
    MULTIPLIER = "multiplier"
    TURBO = "turbo"
    VANILLA = "vanilla"
    RESET = "reset"
    ASIAN = "asian"
    ACCUMULATOR = "accumulator"
    DIGIT_MATCH = "digit_match"
    DIGIT_DIFF = "digit_diff"
    DIGIT_EVEN = "digit_even"
    DIGIT_ODD = "digit_odd"
    DIGIT_OVER = "digit_over"
    DIGIT_UNDER = "digit_under"
    ENDS_BETWEEN = "ends_between"
    ENDS_OUTSIDE = "ends_outside"
    STAYS_BETWEEN = "stays_between"
    GOES_OUTSIDE = "goes_outside"
    LOOKBACK_HIGH = "lookback_high"
    LOOKBACK_LOW = "lookback_low"
    LOOKBACK_CLOSE = "lookback_close"
    RUN_HIGH = "run_high"
    RUN_LOW = "run_low"
    TICK_HIGH = "tick_high"
    TICK_LOW = "tick_low"


@unique
class DerivContractType(Enum):
    CALL = "CALL"
    PUT = "PUT"
    CALLE = "CALLE"
    PUTE = "PUTE"
    HIGHER = "HIGHER"
    LOWER = "LOWER"
    ONETOUCH = "ONETOUCH"
    NOTOUCH = "NOTOUCH"
    MULTUP = "MULTUP"
    MULTDOWN = "MULTDOWN"
    TURBOSLONG = "TURBOSLONG"
    TURBOSSHORT = "TURBOSSHORT"
    VANILLALONGCALL = "VANILLALONGCALL"
    VANILLALONGPUT = "VANILLALONGPUT"
    RESETCALL = "RESETCALL"
    RESETPUT = "RESETPUT"
    ASIANU = "ASIANU"
    ASIAND = "ASIAND"
    ACCU = "ACCU"
    DIGITMATCH = "DIGITMATCH"
    DIGITDIFF = "DIGITDIFF"
    DIGITEVEN = "DIGITEVEN"
    DIGITODD = "DIGITODD"
    DIGITOVER = "DIGITOVER"
    DIGITUNDER = "DIGITUNDER"
    EXPIRYRANGE = "EXPIRYRANGE"
    EXPIRYMISS = "EXPIRYMISS"
    RANGE = "RANGE"
    UPORDOWN = "UPORDOWN"
    LBHIGHLOW = "LBHIGHLOW"
    LBFLOATPUT = "LBFLOATPUT"
    LBFLOATCALL = "LBFLOATCALL"
    RUNHIGH = "RUNHIGH"
    RUNLOW = "RUNLOW"
    TICKHIGH = "TICKHIGH"
    TICKLOW = "TICKLOW"


# A contract type represents a LONG exposure (buy = filled, sell = auto on expiry
# with a payout). Used when reconstructing OrderSide from a contract report.
DERIV_LONG_CONTRACT_TYPES: frozenset[DerivContractType] = frozenset(
    {
        DerivContractType.CALL,
        DerivContractType.CALLE,
        DerivContractType.HIGHER,
        DerivContractType.ONETOUCH,
        DerivContractType.MULTUP,
        DerivContractType.TURBOSLONG,
        DerivContractType.VANILLALONGCALL,
        DerivContractType.RESETCALL,
        DerivContractType.ASIANU,
        DerivContractType.ACCU,
        DerivContractType.DIGITEVEN,
        DerivContractType.DIGITMATCH,
        DerivContractType.DIGITOVER,
        DerivContractType.LBHIGHLOW,
        DerivContractType.LBFLOATCALL,
        DerivContractType.EXPIRYRANGE,
        DerivContractType.RANGE,
        DerivContractType.RUNHIGH,
        DerivContractType.TICKHIGH,
    },
)
