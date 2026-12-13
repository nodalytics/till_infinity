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
class DerivContractType(Enum):
    """The contract types the options API accepts; the lookbacks were withdrawn."""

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
    EXPIRYRANGEE = "EXPIRYRANGEE"
    EXPIRYMISSE = "EXPIRYMISSE"
    RANGE = "RANGE"
    UPORDOWN = "UPORDOWN"
    RUNHIGH = "RUNHIGH"
    RUNLOW = "RUNLOW"
    TICKHIGH = "TICKHIGH"
    TICKLOW = "TICKLOW"
