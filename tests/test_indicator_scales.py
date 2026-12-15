"""What each framework indicator emits, asserted rather than assumed.

**`RelativeStrengthIndex` emits a 0..1 fraction. Every other indicator this
desk reads is in price units.** Two rules compared it against a conventional
30/70 and so could never meet it: `bb_reversion` admitted every long with its
filter rejecting nothing and could not fire a short at all, and `rsi` fired
nothing whatever. Neither raised, and an engine probe reported the second as
quiet rather than broken.

A scale is a contract, and nothing carries it: every value here is a `float`,
so a fraction and a percentage are indistinguishable to the type checker, to
`ruff`, and to a reader who knows the convention and assumes the library shares
it.

This file drives each indicator and asserts its range, which is the only check
that survives a framework release changing one. A failure here does not mean
adjust the constant - it means the contract moved, and every rule reading that
indicator needs revisiting.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable

import pytest
from nautilus_trader.indicators import (
    BollingerBands,
    DonchianChannel,
    ExponentialMovingAverage,
    MovingAverageConvergenceDivergence,
    RateOfChange,
    RelativeStrengthIndex,
    SimpleMovingAverage,
    Stochastics,
)
from nautilus_trader.indicators.averages import MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange


def series(n: int = 600, seed: int = 11) -> list[float]:
    """A trending-then-reverting walk at FX scale.

    Not at 1.0: a synthetic at price one hides a scale bug, because a factor of
    one is the identity.
    """
    rng = random.Random(seed)
    price, out = 1.10, []
    for i in range(n):
        price += rng.gauss(0, 0.0008) + (0.0004 if i % 120 < 60 else -0.0004)
        out.append(price)
    return out


PRICES = series()


def _ma(indicator, prices: list[float]) -> list[float]:
    out = []
    for price in prices:
        indicator.update_raw(price)
        if indicator.initialized:
            out.append(float(indicator.value))
    return out


def _atr(prices: list[float]) -> list[float]:
    atr = AverageTrueRange(14)
    out = []
    for price in prices:
        atr.update_raw(price * 1.0005, price * 0.9995, price)
        if atr.initialized:
            out.append(float(atr.value))
    return out


def _sma(prices: list[float]) -> list[float]:
    return _ma(SimpleMovingAverage(20), prices)


def _ema(prices: list[float]) -> list[float]:
    return _ma(ExponentialMovingAverage(20), prices)


def _bands(prices: list[float]) -> list[float]:
    bands = BollingerBands(20, 2.0)
    out = []
    for price in prices:
        bands.update_raw(price, price, price)
        if bands.initialized:
            out.append(float(bands.middle))
    return out


def _donchian(prices: list[float]) -> list[float]:
    channel = DonchianChannel(20)
    out = []
    for price in prices:
        channel.update_raw(price, price)
        if channel.initialized:
            out.append(float(channel.upper))
    return out


# ------------------------------------------------------------------ the fraction


def test_the_relative_strength_index_emits_a_fraction_not_a_percentage() -> None:
    """The defect this file exists for.

    `strategies/_cross.percent` rescales it. If this fails because the reading
    exceeds 1, `percent` has become a bug and must be deleted - not retuned -
    and both rules calling it re-read.
    """
    rsi = RelativeStrengthIndex(14)
    seen = []
    for price in PRICES:
        rsi.update_raw(price)
        if rsi.initialized:
            seen.append(float(rsi.value))
    assert seen, "the indicator never initialised, so this asserts nothing"
    assert max(seen) <= 1.0, (
        f"RSI reached {max(seen):.4f}. It is documented here as a 0..1 fraction and "
        "`_cross.percent` multiplies by 100 on that basis - the contract has moved"
    )
    # And it spans the range, or the bound above would hold for a dead indicator.
    span = f"RSI only spanned {min(seen):.3f} to {max(seen):.3f}"
    assert min(seen) < 0.2, f"{span}, so an upper bound of 1.0 proves nothing"
    assert max(seen) > 0.8, f"{span}, so an upper bound of 1.0 proves nothing"


# -------------------------------------------------------------- the price units


@pytest.mark.parametrize(
    ("name", "reader"),
    [
        ("SimpleMovingAverage", _sma),
        ("ExponentialMovingAverage", _ema),
        ("BollingerBands.middle", _bands),
        ("DonchianChannel.upper", _donchian),
    ],
)
def test_the_level_indicators_stay_in_price_units(
    name: str, reader: Callable[[list[float]], list[float]]
) -> None:
    """Everything but RSI and MACD is comparable with a close.

    A rule comparing one of these against a close would be wrong by the
    instrument's scale rather than by a factor of 100, which is louder - but
    only if something asserts it, and nothing did.
    """
    values = reader(PRICES)
    assert values, f"{name} never initialised"
    low, high = min(PRICES), max(PRICES)
    bounds = (
        f"{name} spanned {min(values):.6f} to {max(values):.6f}, outside the "
        f"{low:.6f} to {high:.6f} prices that produced it"
    )
    assert min(values) >= low * 0.9, bounds
    assert max(values) <= high * 1.1, bounds


def test_the_average_true_range_is_a_range_not_a_level() -> None:
    """`risk_vol` and every stop distance read this, so its units matter."""
    values = _atr(PRICES)
    assert values, "ATR never initialised"
    move = max(PRICES) - min(PRICES)
    assert min(values) > 0.0, "a zero ATR would make every stop distance zero"
    assert max(values) < move, (
        f"ATR reached {max(values):.6f}, which is not a bar range within a "
        f"{move:.6f} move - it is being read as a level"
    )


# -------------------------------------------------------------- the difference


def test_the_macd_is_a_difference_and_carries_no_signal_line() -> None:
    """Both halves of the defect that cost an afternoon.

    The third constructor argument is a `MovingAverageType`, so a signal period
    passed there configures the inner average and the indicator never
    initialises - failing inside the framework's own dispatch, below the
    handler, where `@guarded` cannot contain it. `strategies/macd_pullback`
    therefore reads two MACD lines and their signs, and no signal line.
    """
    macd = MovingAverageConvergenceDivergence(12, 26)
    seen = []
    for price in PRICES:
        macd.update_raw(price)
        if macd.initialized:
            seen.append(float(macd.value))
    assert seen, "MACD never initialised"
    # A difference of two means straddles zero; a level never would.
    assert min(seen) < 0.0, "MACD never went negative, so it is not a difference"
    assert max(seen) > 0.0, "MACD never went positive, so it is not a difference"
    assert not hasattr(macd, "signal"), (
        "MACD now exposes a signal line; re-read `strategies/macd_pullback`, which "
        "assumes it has none"
    )


# ---------------------------------------------------------- the regime and the flow


def _btc(n: int, seed: int) -> list[float]:
    """A walk at BTC scale, where a price-unit leak would be 60,000 times too big."""
    rng = random.Random(seed)
    price, out = 60_000.0, []
    for _ in range(n):
        price *= math.exp(rng.gauss(0.0, 0.002))
        out.append(price)
    return out


def test_the_hurst_exponent_is_dimensionless_and_near_one_half() -> None:
    """Log returns, so the same path at FX and at BTC scale reads identically.

    `value` is the raw R/S slope, about 0.62 on noise; `corrected` about 0.5.
    Gating `value` against 0.55 is the tutorial's gate and passes most noise.
    """
    from till_infinity.indicators.hurst import RescaledRange

    btc, fx = RescaledRange(), RescaledRange()
    raw, corrected = [], []
    for price in _btc(3_000, seed=5):
        btc.update_raw(price)
        fx.update_raw(price / 60_000.0 * 1.10)
        if btc.initialized:
            raw.append(btc.value)
            corrected.append(btc.corrected)
            assert btc.value == pytest.approx(fx.value, abs=1e-9)
    assert raw, "RescaledRange never initialised"
    span = f"raw R/S spanned {min(raw):.3f} to {max(raw):.3f}"
    assert min(raw) > 0.3, span
    assert max(raw) < 1.0, span
    assert sum(raw) / len(raw) == pytest.approx(0.62, abs=0.05)
    assert sum(corrected) / len(corrected) == pytest.approx(0.50, abs=0.05)


def test_vpin_is_a_fraction_and_random_signs_read_its_floor() -> None:
    """VPIN, its floor and |signed| sit in [0, 1], at BTC prices and sizes.

    Random signs read the floor; takers leaning 70/30 read far above it. A
    threshold in percent (30 for 0.30) would never be met.
    """
    from till_infinity.indicators.vpin import Vpin

    rng = random.Random(9)
    for lean, low, high in ((0.5, -0.03, 0.03), (0.7, 0.15, 0.6)):
        vpin, seen = Vpin(500_000.0, 50), []
        for price in _btc(20_000, seed=6):
            vpin.update_raw(price, rng.expovariate(4.0) + 0.001, 1 if rng.random() < lean else -1)
            if vpin.initialized:
                seen.append((vpin.value, vpin.floor, vpin.signed))
        assert seen, "VPIN never initialised"
        for value, floor, signed in seen:
            assert 0.0 <= value <= 1.0, value
            assert 0.0 <= floor <= 1.0, floor
            assert -1.0 <= signed <= 1.0
        excess = sum(v - f for v, f, _ in seen) / len(seen)
        assert low < excess < high, f"lean {lean}: VPIN minus floor averaged {excess:.3f}"


def test_liquidity_erosion_is_a_unitless_ratio_near_one_at_steady_state() -> None:
    """Depth over its own EWMA: ~1.0 on a steady book at any size scale.

    Same noisy book at BTC lot sizes and at 1,000x them reads identically, so a
    threshold in depth units (or in percent, 50 for 0.5) would never be met.
    """
    from till_infinity.indicators.erosion import LiquidityErosion

    readings = []
    for scale in (1.0, 1_000.0):
        rng, erosion, seen = random.Random(4), LiquidityErosion(), []
        for i in range(2_000):
            bid, ask = (scale * math.exp(rng.gauss(0.0, 0.2)) for _ in range(2))
            erosion.update_raw(bid_size=bid, ask_size=ask, ts_ns=i * 1_000_000_000)
            if erosion.initialized:
                seen.append(erosion.value)
        readings.append(seen)
    small, large = readings
    assert small == pytest.approx(large, rel=1e-9)
    mean = sum(small) / len(small)
    assert mean == pytest.approx(1.0, abs=0.02), mean
    assert min(small) > 0.3, min(small)
    assert max(small) < 3.0, max(small)


def _gold_bars(n: int, close_step: float, high_step: float, low_step: float):
    """Bars at gold's price and five-decimal precision, each field on its own drift."""
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    bar_type = BarType.from_str("XAU/USD.SIM-1-HOUR-MID-EXTERNAL")
    rng = random.Random(5)
    out = []
    for i in range(n):
        close = 2000.0 + close_step * i + rng.gauss(0, 0.3)
        high = max(close, 2000.0 + high_step * i + 2.0 + rng.gauss(0, 0.3))
        low = min(close, 2000.0 + low_step * i - 2.0 + rng.gauss(0, 0.3))
        out.append(
            Bar(
                bar_type,
                Price(close, 5),
                Price(high, 5),
                Price(low, 5),
                Price(close, 5),
                Quantity(1, 0),
                i,
                i,
            )
        )
    return out


def test_rate_of_change_period_n_plus_one_sums_n_log_returns() -> None:
    """`RateOfChange(period, use_log=True)` holds `period` closes, so it sums
    `period - 1` log returns: on 100..105 period 5 reads log(105/101), not
    log(105/100). `zma`'s `cumsum` builds it at `slope_bars + 1` for this."""
    from nautilus_trader.indicators.momentum import RateOfChange

    roc = RateOfChange(5, use_log=True)
    for price in range(100, 106):
        roc.update_raw(float(price))
    assert roc.value == pytest.approx(math.log(105 / 101))
    assert roc.value != pytest.approx(math.log(105 / 100)), "control: five returns read apart"


def test_the_zma_cumsum_reads_log_return_per_bar_in_the_bar_range() -> None:
    """`zma`'s `cumsum` is the summed log return per bar over `log(high/low)`
    of the last closed bar, the unit the regression slopes had. A 0.5-a-bar
    ramp at gold's price over a ~4-dollar bar reads ~0.12 ranges a bar, about
    one `slope_unit`. The flat series is the control that it does not read the
    price level."""
    from till_infinity.strategies.zma import Zma, ZmaConfig

    def last_cumsum(bars) -> float:
        cfg = ZmaConfig(
            instrument_id="XAU/USD.SIM",
            bar_type=bars[0].bar_type,
            timeframes=("1h",),
            momentum="on",
        )
        strategy = Zma(cfg)
        frame = next(iter(strategy.frames.values()))
        for bar in bars:
            for indicator in frame.indicators:
                indicator.handle_bar(bar)
            strategy._fold(frame, bar)
        return frame.reading.cumsum

    rising = last_cumsum(_gold_bars(120, close_step=0.5, high_step=0.5, low_step=0.5))
    flat = last_cumsum(_gold_bars(120, close_step=0.0, high_step=0.0, low_step=0.0))
    assert 0.05 < rising < 0.2
    assert abs(flat) < 0.02


def test_the_zma_trend_fit_reads_price_per_bar_and_zma_divides_by_the_bar_range() -> None:
    """`zma`'s trend is a 50-bar `LinearRegression` slope over the slowest
    frame's last closed range. The slope is price per bar, not a fraction or a
    percentage: a 0.5-a-bar ramp at gold's price reads 0.5, and divided by a
    ~4-dollar bar it is ~0.12 ranges a bar, about one `trend_unit`. The flat
    series is the control that the fit is not reading the price level."""
    from nautilus_trader.indicators.trend import LinearRegression

    rising, flat = LinearRegression(50), LinearRegression(50)
    bars = _gold_bars(120, close_step=0.5, high_step=0.5, low_step=0.5)
    for bar in bars:
        rising.handle_bar(bar)
    for bar in _gold_bars(120, close_step=0.0, high_step=0.0, low_step=0.0):
        flat.handle_bar(bar)
    assert rising.slope == pytest.approx(0.5, abs=0.02)
    assert abs(flat.slope) < 0.02
    last = bars[-1]
    span = float(last.high) - float(last.low)
    assert 3.0 < span < 6.0
    assert 0.05 < rising.slope / span < 0.2


def test_the_bollinger_z_is_typical_price_based_with_population_sd() -> None:
    """`zma` derives z from `BollingerBands` as `(x - middle) / ((upper - middle) / k)`.
    The framework centres and spreads the HLC3 typical price, ddof 0; read as a
    close z-score it is off by up to half a sigma, so the convention is pinned."""
    from nautilus_trader.indicators.volatility import BollingerBands

    from till_infinity.strategies.zma import band_z

    period, bands = 20, BollingerBands(20, 2.0)
    bars = _gold_bars(120, close_step=0.02, high_step=0.05, low_step=-0.03)
    apart = 0.0
    for i, bar in enumerate(bars):
        bands.handle_bar(bar)
        if not bands.initialized:
            continue
        window = bars[i - period + 1 : i + 1]
        typical = [(float(b.high) + float(b.low) + float(b.close)) / 3.0 for b in window]
        mean = sum(typical) / period
        sd = math.sqrt(sum((t - mean) ** 2 for t in typical) / period)
        for field in ("close", "high", "low"):
            x = float(getattr(bar, field))
            derived = band_z(x, bands.middle, bands.upper, bands.k)
            assert derived == pytest.approx((x - mean) / sd, abs=0.01), field
        closes = [float(b.close) for b in window]
        c_mean = sum(closes) / period
        c_sd = math.sqrt(sum((c - c_mean) ** 2 for c in closes) / period)
        z = band_z(float(bar.close), bands.middle, bands.upper, bands.k)
        apart = max(apart, abs(z - (float(bar.close) - c_mean) / c_sd))
    assert apart > 0.05, f"band z matched a close z-score to {apart:.3f}: is it HLC3 still?"


def test_the_nfi_frame_reads_its_oscillators_as_percentages() -> None:
    """The opposite convention to Nautilus's RSI: NFI's thresholds (`rsi < 36.64`) are on
    0..100, so the frame emits 0..100. A 0..1 reading would pass every `rsi <` gate at once.

    CMF is a fraction of volume and EWO a percentage of price, so neither may scale with it.
    """
    from till_infinity.strategies.nfi._nfi import STEP, Frame

    frame = Frame()
    seen: dict[str, list[float]] = {}
    closes = _btc(12 * 260, seed=7)
    previous = closes[0]
    for i, close in enumerate(closes):
        high, low = max(previous, close) * 1.001, min(previous, close) * 0.999
        frame.update_raw(STEP * i, previous, high, low, close, 5.0 + i % 7)
        previous = close
        for name in ("rsi", "mfi", "chop", "rsi_1h", "cmf_1h", "ewo", "ema_200_1h"):
            if not math.isnan(frame.now[name]):
                seen.setdefault(name, []).append(frame.now[name])
    assert frame.initialized, "the 1h EMA200 never seeded, so nothing below was read warm"
    for name in ("rsi", "mfi", "chop", "rsi_1h"):
        assert min(seen[name]) >= 0.0, name
        assert max(seen[name]) <= 100.0, name
        assert max(seen[name]) > 1.0, f"{name} reads as a fraction"
    assert min(seen["cmf_1h"]) >= -1.0
    assert max(seen["cmf_1h"]) <= 1.0
    assert max(abs(x) for x in seen["ewo"]) < 50.0
    assert min(closes) * 0.5 < seen["ema_200_1h"][-1] < max(closes) * 2


def test_the_stochastic_is_a_percentage_unlike_the_rsi() -> None:
    """`macd_pullback` compares %K with 20 and 80. Here, unlike RSI, that is right: the
    stochastic emits 0..100. If it ever emits 0..1, the oversold side always fires and
    the overbought side never does, which is RSI's defect again."""
    stoch = Stochastics(
        7, 3, slowing=3, ma_type=MovingAverageType.SIMPLE, d_method="moving_average"
    )
    seen = []
    for price in PRICES:
        stoch.update_raw(price * 1.0005, price * 0.9995, price)
        if stoch.initialized:
            seen.append(float(stoch.value_k))
    assert seen, "the stochastic never initialised"
    left = f"%K left 0..100: {min(seen)}..{max(seen)}"
    assert min(seen) >= 0.0, left
    assert max(seen) <= 100.0, left
    span = f"%K only spanned {min(seen):.1f}..{max(seen):.1f}: a 0..1 scale would read here"
    assert max(seen) > 80.0, span
    assert min(seen) < 20.0, span


def test_the_rate_of_change_is_a_signed_fraction() -> None:
    """`acceleration` reads only its sign, so it must straddle zero, and be a fraction of
    price rather than a percentage or a price difference."""
    roc = RateOfChange(10)
    seen = []
    for price in PRICES:
        roc.update_raw(price)
        if roc.initialized:
            seen.append(float(roc.value))
    assert seen, "RateOfChange never initialised"
    assert min(seen) < 0.0 < max(seen), "the rate of change never changed sign"
    assert max(abs(v) for v in seen) < 0.5, f"a {max(map(abs, seen))} rate is not a fraction"


def test_the_nearest_neighbours_vote_is_a_sign_not_a_price() -> None:
    """A direction vote in {-1, 0, +1} from bars at 20,000, and identical at FX scale.

    Its features are log returns, so the price level cannot reach it. Both signs
    must occur, or a gate on `> 0` or `< 0` is reading a rule that never fires.
    """
    from till_infinity.indicators.knn import NearestNeighbours

    index, fx, seen = NearestNeighbours(window=200), NearestNeighbours(window=200), []
    previous = None
    for price in _btc(1_500, seed=13):
        close = price / 3.0
        open_ = previous or close
        bar = (open_, max(open_, close) * 1.001, min(open_, close) * 0.999, close)
        previous = close
        index.update_raw(*bar)
        fx.update_raw(*(x / 20_000.0 * 1.10 for x in bar))
        if index.initialized:
            seen.append(index.value)
            assert index.value == fx.value
    assert seen, "NearestNeighbours never initialised"
    assert set(seen) <= {-1.0, 0.0, 1.0}, set(seen)
    assert {-1.0, 1.0} <= set(seen), set(seen)
