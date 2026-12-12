"""The computations: a detector, a shape, a reading off a bar. No policy.

Decides nothing - `strategies` decides, `risk` sizes. A leaf package, pinned by
`test_indicators_import_nothing_but_utils`. Check `nautilus_trader.indicators`
before adding: it ships most of the standard set.
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable

from .bars import (
    CAN_SCALE,
    DIMENSION,
    NEEDS_PREVIOUS,
    SCALED_BY,
    Dimension,
    Reading,
    check_scale,
    read,
    unit_for,
)
from .candles import Candles
from .fuzzy import FuzzyCandles
from .grouping import Anchor, Group, cluster, common, crowding, modes, nearest, residual
from .levels import (
    BjorgumLevels,
    Clock,
    Detect,
    Displacement,
    Forget,
    Gap,
    Gaps,
    Imbalance,
    Kind,
    Leg,
    Level,
    Levels,
    Origin,
    Pips,
    PivotSource,
    Point,
    Sided,
    Structure,
    Swing,
    Visit,
    Zone,
)
from .momentum import Basis, Cusum, Ensemble, Event, SlopeMomentum, Speeds, TickMomentum
from .pivots import Pivots, Session, Sessions, levels_from
from .spread import RollingSpread
from .trend import Channel, Pivot, Trend, Trendline, Trendlines, VarianceRatio

#: What a discovery sweep may instantiate, and on which sources. Each listed
#: source is one the detector's question is *about*: a pointless pairing still
#: costs a trial, and at Sharpe 1.5 a month of data supports about one. Build
#: through `build_detector`, which picks the unit via `bars.unit_for` - a
#: source must not inherit whatever default the class carries.
BAR_DETECTORS: dict[str, tuple[Callable[..., object], tuple[Reading, ...]]] = {
    "cusum": (Cusum, (Reading.CLOSE, Reading.TYPICAL, Reading.MEDIAN)),
    "trend": (Trend, (Reading.CLOSE, Reading.TYPICAL)),
    # **The same class under the name it is actually known by.** `Trend` *is*
    # Kaufman's efficiency ratio - net travel over gross - and a config that
    # wants an efficiency ratio should be able to say so and get ours rather
    # than reaching for `momentum.EfficiencyRatio`, which reports
    # `(period-1)/period` on a straight line where the answer is 1.0 by
    # definition. Deliberately absent from `FRAMEWORK` for that reason, and
    # named here so the absence does not read as an omission.
    "efficiency": (Trend, (Reading.CLOSE, Reading.TYPICAL)),
    "speeds": (Speeds, (Reading.LOG_RETURN, Reading.RETURN)),
    "displacement": (Displacement, (Reading.CLOSE,)),
    "gaps": (Gaps, (Reading.CLOSE,)),
    "trendlines": (Trendlines, (Reading.CLOSE,)),
    # The one trend statistic here with a **null**: VR = 1 under a random walk
    # by construction, so "is this trending" has a reference point rather than
    # a threshold somebody chose. `efficiency` is the readable heuristic;
    # this is what a claim is checked against.
    "variance_ratio": (VarianceRatio, (Reading.LOG_RETURN, Reading.RETURN)),
    "slope": (SlopeMomentum, (Reading.CLOSE, Reading.TYPICAL)),
    "levels": (Levels, (Reading.CLOSE,)),
    # No `source`: these read a bar's whole shape rather than one float off it.
    # `build_detector` only passes what a constructor takes.
    "pips": (Pips, ()),
    "bjorgum": (BjorgumLevels, ()),
    # Nautilus grades the shape; the level question is ours. `candles.Candles`
    # wrote the instruction - "theirs for how big, this for where" - and
    # `FRAMEWORK`'s own `fuzzy` entry had exactly one reference in the
    # repository, its registration. No source and no unit: the grades are
    # ordinals against a rolling window, which is what makes them mean the
    # same thing on gold as on EURUSD without a scale to get wrong.
    "fuzzy_candles": (FuzzyCandles, ()),
    # Reads a bar's whole shape, so no source. **An experiment**: the halves
    # are exposed because the direction half is measured closed here and the
    # volatility half is measured large, and a claim on the composite cannot
    # Arithmetic on the prior period's range, so no source and no scale - and
    # **the control the swing book has never had**: no parameters, no
    # detector, nothing to fit. If `levels` does not beat this, the swing
    # detection is not earning its complexity.
    "pivots": (Pivots, ()),
}


#: The framework's own indicators, by a short name a config can carry.
#:
#: **Take these rather than writing them.** The audit above found two of
#: Nautilus's arithmetically wrong and the rest sound, so a strategy wanting a
#: moving average, an RSI, an ATR, a Bollinger band or a fuzzy candle should
#: name one here. The tuple is the default arguments; a config may override the
#: first with `name:n`, which is the period for every one of them.
#:
#: `EfficiencyRatio` and `SpreadAnalyzer` are deliberately absent - they are
#: the two that are wrong, and `trend.ratio` and `spread.RollingSpread` replace
#: them.
FRAMEWORK: dict[str, tuple[str, str, tuple]] = {
    # name          module                  class                     defaults
    "sma": ("averages", "SimpleMovingAverage", (20,)),
    "ema": ("averages", "ExponentialMovingAverage", (20,)),
    "hma": ("averages", "HullMovingAverage", (20,)),
    "rsi": ("momentum", "RelativeStrengthIndex", (14,)),
    "roc": ("momentum", "RateOfChange", (14,)),
    "stochastics": ("momentum", "Stochastics", (14, 3)),
    "atr": ("volatility", "AverageTrueRange", (14,)),
    "bollinger": ("volatility", "BollingerBands", (20, 2.0)),
    "donchian": ("volatility", "DonchianChannel", (20,)),
    "keltner": ("volatility", "KeltnerChannel", (20, 2.0)),
    "macd": ("trend", "MovingAverageConvergenceDivergence", (12, 26)),
    "linreg": ("trend", "LinearRegression", (20,)),
    "swings": ("trend", "Swings", (5,)),
    "aroon": ("trend", "AroonOscillator", (14,)),
    "obv": ("volume", "OnBalanceVolume", ()),
    "vwap": ("volume", "VolumeWeightedAveragePrice", ()),
    "fuzzy": ("fuzzy_candlesticks", "FuzzyCandlesticks", (10,)),
}


def framework(name: str, period: int | None = None) -> object:
    """One of Nautilus's own indicators, by short name.

    `period` replaces the first default argument. An indicator taking none
    ignores it rather than raising: naming a period for something periodless
    is a harmless mistake and should not stop a node.
    """
    if name not in FRAMEWORK:
        raise ValueError(
            f"{name!r} is not a framework indicator. Known: {', '.join(sorted(FRAMEWORK))}."
        )
    module, cls_name, defaults = FRAMEWORK[name]
    cls = getattr(importlib.import_module(f"nautilus_trader.indicators.{module}"), cls_name)
    args = list(defaults)
    if period is not None and args:
        args[0] = period
    return cls(*args)


#: Detectors the engine feeds with **ticks** rather than bars, by name.
#:
#: Separate from `BAR_DETECTORS` because the registration call differs -
#: `register_indicator_for_quote_ticks` and
#: `register_indicator_for_trade_ticks` rather than `..._for_bars` - and a
#: catalogue that mixed them would need a flag per entry saying which.
#:
#: `spread` is **ours**, and the reason is the same as `efficiency`'s:
#: `SpreadAnalyzer.average` stops updating once its window fills, measured on
#: 1.221.0, because it appends a value and then subtracts the one it just
#: appended. So it is absent from `FRAMEWORK` and present here, and a config
#: that wants a rolling spread gets the one that keeps moving.
TICK_DETECTORS: dict[str, tuple[Callable[..., object], tuple[str, ...]]] = {
    "spread": (RollingSpread, ("quotes",)),
    # Quotes *and* trades: it signs by `aggressor_side` where a venue sends
    # trades and by which side of the quote moved where it does not.
    "ticks": (TickMomentum, ("quotes", "trades")),
}


#: The side words a declaration may use, and the field suffix each one names.
#:
#: `up` and `down` are this package's own vocabulary - `momentum.Event.side` is
#: already one of those two words, and a leaf of computations has no business
#: knowing what a desk does with a direction. `buy`, `sell`, `long` and `short`
#: are accepted because they are the spelling the desk's own side-keyed
#: configuration already uses: `risk/scaling.overshoot_for` prefers
#: `boom_500_index.sell` over `boom_500_index`, and `strategies/exits.py` reads
#: the same spelling. Two spellings for one idea across one config file would
#: be a second syntax, which is the thing `name:source` exists not to be.
SIDES: dict[str, str] = {
    "up": "up",
    "buy": "up",
    "long": "up",
    "down": "down",
    "sell": "down",
    "short": "down",
}


def declaration(rest: object) -> tuple[str | None, dict[str, float | int]]:
    """A detector's `name:` tail, split into the source and the parameters.

    `source,param=value,param.side=value`; the source may be omitted. A bare
    tail is the source it always was, so `cusum:typical` still parses.
    `param.side` becomes `param_up`/`param_down` per `SIDES`. Parsed here
    because `strategies/desk.py` and `statespace/actor.py` both pass the tail.
    """
    if rest is None:
        return None, {}
    source: str | None = None
    params: dict[str, float | int] = {}
    for position, part in enumerate(str(rest).split(",")):
        term = part.strip()
        if not term:
            continue
        if "=" not in term:
            if position or source is not None:
                raise ValueError(
                    f"{rest!r} names {term!r} where a parameter was expected. "
                    f"The source comes first and there is one of it: "
                    f"`source,param=value,param.side=value`."
                )
            source = term
            continue
        key, _, value = term.partition("=")
        field_name, dot, side = key.strip().partition(".")
        if not field_name:
            raise ValueError(f"{rest!r} has a value with no parameter name in {term!r}.")
        if dot:
            suffix = SIDES.get(side.strip().lower())
            if suffix is None:
                raise ValueError(
                    f"{term!r} names the side {side.strip()!r}, which is not a "
                    f"side. Known: {', '.join(sorted(SIDES))}."
                )
            field_name = f"{field_name}_{suffix}"
        params[field_name] = _number(term, value)
    return source, params


def _number(term: str, value: str) -> float | int:
    """A declared parameter's value, as an int where it was written as one.

    An int where the text has no point or exponent, because a window or a span
    is a count of bars and handing a dataclass `5.0` for one is a float that
    reads as an integer everywhere it is printed.
    """
    text = value.strip()
    try:
        return int(text) if text.lstrip("+-").isdigit() else float(text)
    except ValueError:
        raise ValueError(f"{term!r} has no number in it: {text!r} is not one.") from None


def _accepted(
    build: Callable[..., object], name: str, params: dict[str, object]
) -> dict[str, object]:
    """`params`, having refused any this detector does not take.

    Asked of the signature, like `_takes`, so a detector that gains or loses a
    per-side pair needs nothing updated here. A declared parameter the detector
    silently dropped would be a sweep reporting a null for a question it never
    asked - the same failure `Desk._register` raises on an unknown name for.
    """
    for key in params:
        if _takes(build, key):
            continue
        base, _, side = key.rpartition("_")
        if side in ("up", "down") and _takes(build, base):
            raise ValueError(
                f"{name} has one {base} for both sides, so {key!r} cannot be "
                f"declared. A per-side parameter needs the detector to hold a "
                f"{base}_up and a {base}_down - which doubles its search, so a "
                f"detector only grows them where the two sides were measured "
                f"to differ."
            )
        raise ValueError(f"{name} takes no {key!r}.")
    return params


def build_detector(name: str, source: object = None, **kwargs: object) -> object:
    """One catalogued detector on one source, scaled correctly for it.

    The single entry point a discovery sweep should use. Picking the unit here
    rather than at each call site is what stops a sweep spending a trial on a
    detector whose threshold is in the wrong units - and trials are the scarce
    thing: at a target Sharpe of 1.5, one month of data supports about one.

    `source` carries the whole tail a config wrote after the colon, so it may
    name parameters as well as the reading - see `declaration`. An explicit
    keyword argument wins over a declared one, because a caller holding the
    object is more specific than a string a config carried.
    """
    source, declared = declaration(source)
    kwargs = {**declared, **kwargs}
    if name in TICK_DETECTORS:
        if source is not None:
            raise ValueError(
                f"{name!r} is fed ticks and takes no `source`: a tick has no "
                f"high, low or close for a `Reading` to pick."
            )
        build, _ = TICK_DETECTORS[name]
        return build(**_accepted(build, name, kwargs))  # type: ignore[arg-type]
    if name in FRAMEWORK:
        # **The framework's, where it has one.** A strategy may use ours and
        # Nautilus's as it wishes, and one entry point resolving both means a
        # config names an indicator without naming where it came from.
        if source is not None:
            raise ValueError(
                f"{name!r} is one of Nautilus's indicators and takes no "
                f"`source`: it reads the bar the engine gives it. A period "
                f"goes in the name, as {name}:20."
            )
        if set(declared) - {"period"}:
            raise ValueError(
                f"{name!r} is one of Nautilus's indicators and takes a period "
                f"and nothing else, so {sorted(set(declared) - {'period'})} "
                f"cannot be declared on it. Its parameters are not ours to "
                f"add sides to."
            )
        return framework(name, kwargs.get("period"))  # type: ignore[arg-type]
    if name not in BAR_DETECTORS:
        raise ValueError(
            f"{name!r} is not a detector. Ours, on bars: "
            f"{sorted(BAR_DETECTORS)}. Ours, on ticks: "
            f"{sorted(TICK_DETECTORS)}. Nautilus's: {sorted(FRAMEWORK)}."
        )
    build, sources = BAR_DETECTORS[name]
    if not sources:
        # A shape detector: no `Reading` applies, so there is nothing to pick.
        if source is not None:
            raise ValueError(
                f"{name} takes no source: it reads a bar's whole shape - the "
                f"open, high, low and close together - rather than one float "
                f"off it, so there is nothing for a `Reading` to select."
            )
        return build(**_accepted(build, name, kwargs))  # type: ignore[arg-type]
    chosen = sources[0] if source is None else Reading(source)
    if chosen not in sources:
        raise ValueError(
            f"{name} does not read {chosen}: its question is about "
            f"{', '.join(sources)}. A level detector fed returns runs, reports, "
            f"answers nothing, and costs a trial."
        )
    if "unit" not in kwargs and "unit_from" not in kwargs and _takes(build, "unit_from"):
        kwargs["unit_from"] = unit_for(chosen)
    if _takes(build, "source"):
        kwargs["source"] = chosen
    elif source is not None:
        raise ValueError(
            f"{name} takes no source: it reads a bar's whole shape - the open, "
            f"high, low and close together - rather than one float off it, so "
            f"there is nothing for a `Reading` to select."
        )
    return build(**_accepted(build, name, kwargs))  # type: ignore[arg-type]


def _takes(build: Callable[..., object], name: str) -> bool:
    """Whether this detector's constructor accepts `name`.

    Asked of the signature rather than listed in a table, so a detector that
    gains or loses a parameter does not need a second place updated to match.

    Two real cases. `Speeds` takes no scale, on purpose: `agree` is a test of
    three signs and a sign has no units, so there is nothing for a unit to
    divide. `Pips` and `BjorgumLevels` take no `source`, because they read a
    bar's whole shape rather than one float off it.
    """
    return name in inspect.signature(build).parameters


__all__ = [
    "BAR_DETECTORS",
    "CAN_SCALE",
    "DIMENSION",
    "NEEDS_PREVIOUS",
    "SCALED_BY",
    "SIDES",
    "TICK_DETECTORS",
    "Anchor",
    "Basis",
    "BjorgumLevels",
    "Candles",
    "Channel",
    "Clock",
    "Cusum",
    "Detect",
    "Dimension",
    "Displacement",
    "Ensemble",
    "Event",
    "Forget",
    "Gap",
    "Gaps",
    "Group",
    "Imbalance",
    "Kind",
    "Leg",
    "Level",
    "Levels",
    "Origin",
    "Pips",
    "Pivot",
    "PivotSource",
    "Pivots",
    "Point",
    "Reading",
    "RollingSpread",
    "Session",
    "Sessions",
    "Sided",
    "SlopeMomentum",
    "Speeds",
    "Structure",
    "Swing",
    "TickMomentum",
    "Trend",
    "Trendline",
    "Trendlines",
    "VarianceRatio",
    "Visit",
    "Zone",
    "build_detector",
    "check_scale",
    "cluster",
    "common",
    "crowding",
    "declaration",
    "levels_from",
    "modes",
    "nearest",
    "read",
    "residual",
    "unit_for",
]
