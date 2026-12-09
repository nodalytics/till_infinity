"""Mathematical curves on EURUSD 4h: which are the same curve, and what is left.

The idea under test is a list of five ways to fit a curve to price - quadratic
and cubic polynomials, Bezier curves, cubic splines, Gaussian kernel smoothing,
and Legendre and Chebyshev polynomials - plus a second family derived from
market structure. This script sorts the first list into three piles before
measuring anything, because two of the piles need no measurement.

## Pile one: already closed

`research/docs/curve-projection.md` measured a rolling least-squares polynomial
of degree 1, 2 and 3 at spans 20, 40, 80 and 160 on four clocks, projected 1 to
12 bars, with a learned gain and a shuffled control. Every gain on EURUSD sat
inside noise with its shuffled twin in the same range, on a detector that reads
+0.80 on a planted AR(1) drift. That is the polynomial family, and it is done.

## Pile two: the same curve under a different name

**A least-squares fit of degree d is one function, whatever basis writes it
down.** Monomials, Legendre polynomials and Chebyshev polynomials of the first
kind all span the same space of polynomials of degree <= d, and the
least-squares fit is the orthogonal projection of the data onto that space. A
projection does not know which basis you used to describe its target. So a
"Legendre smoothing" and a "Chebyshev smoothing" of degree 3 return the *same
fitted values* as an ordinary cubic fit - to floating point, not approximately -
and differ only in the conditioning of the normal equations and in what the
coefficients mean individually.

`identity()` below checks this rather than asserting it, because that is the
cheaper half of the lesson: the same shape of claim - "a monotone transform of
a score under a percentile trigger is the same rule" - produced byte-identical
results once already this week, and the way to know is to run both.

Degree 1 and 2 are likewise not separate ideas from degree 3: they are the same
estimator at a different capacity, which the grid above already swept.

## Pile three: genuinely different operators, and they are measured here

- **A cubic smoothing spline** is piecewise, so it can bend differently in
  different parts of one window. A global cubic cannot.
- **Gaussian kernel smoothing** is a local weighted mean - a degree-zero local
  regression - so it has no slope of its own and the slope must be differenced
  out of it.
- **A Bezier curve** over the window's prices as control points is a Bernstein
  polynomial, and it *interpolates its endpoints*. Read at parameter 1, which
  is where the present bar is, it returns the present price exactly. That is an
  identity and it is worth printing, because it means a causal Bezier is either
  the last price or a lag, and neither is a new reading.

## Two rules this file does not break

**Everything is one-sided.** A spline or a kernel centred on bar `t` reads bars
after `t`. Fitted over a whole series and plotted, it produces the beautiful
picture that every "curves on a chart" demonstration shows, and it is not
available at `t`. The `centred` arm below is run on purpose and reported on
purpose, as the measure of what that look-ahead is worth - it is the trap, not
a result.

**Outcomes are non-overlapping and the fill is the next bar's open.** An
overlapping window inflates a null (`overlapping-outcome-windows-leak`), and
filling at the close that produced the reading took two thirds of a 5m edge
once (`fill-at-the-deciding-close-fakes-reversion`).
"""

from __future__ import annotations

import math
import warnings

import numpy as np

warnings.filterwarnings("ignore")

from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402
from numpy.polynomial import chebyshev as cheb  # noqa: E402
from numpy.polynomial import legendre as leg  # noqa: E402
from scipy.interpolate import make_smoothing_spline  # noqa: E402

CATALOGUE = "/home/ose/till-data/ema-eurusd"
SHUFFLED = "/home/ose/till-data/ema-eurusd-shuffled"

#: The fit window, in bars. 40 is the span `curve-projection.md` swept around,
#: so a spline measured here is comparable with the polynomial measured there.
SPAN = 40
DEGREE = 3
#: Kernel width in bars. Half the span, so the weights have decayed to about
#: 1.8% of the peak at the window's far end rather than being effectively flat.
SIGMA = SPAN / 4.0
ATR_SPAN = 14
HORIZONS = (1, 4, 12)


def ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_range(high, low, close):
    prev = np.concatenate([[close[0]], close[:-1]])
    return np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))


def score(net: np.ndarray) -> tuple:
    """Win rate, the rate it needs, the mean, its standard error and t."""
    wins, losses = net[net > 0], net[net <= 0]
    mw = wins.mean() if len(wins) else 0.0
    ml = -losses.mean() if len(losses) else 0.0
    needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
    se = net.std(ddof=1) / math.sqrt(len(net)) if len(net) > 1 else float("nan")
    return (net > 0).mean(), needs, net.mean(), se, net.mean() / se if se > 0 else 0.0


# --------------------------------------------------------------- the identity


def identity(y: np.ndarray, degree: int = DEGREE) -> dict[str, float]:
    """How far three bases disagree about one least-squares fit.

    `u` runs over [-1, 1], which is the domain Legendre and Chebyshev
    polynomials are orthogonal on and the scaling the shipped `curve()` already
    uses - so the monomial arm here is well conditioned too and the comparison
    is about the basis rather than about numerical luck.
    """
    u = np.linspace(-1.0, 1.0, len(y))
    fits = {
        "monomial": np.polynomial.polynomial.Polynomial.fit(u, y, degree)(u),
        "legendre": leg.Legendre.fit(u, y, degree)(u),
        "chebyshev": cheb.Chebyshev.fit(u, y, degree)(u),
    }
    base = fits["monomial"]
    scale = float(np.abs(base).max()) or 1.0
    return {
        name: float(np.abs(values - base).max() / scale) for name, values in fits.items()
    }


# ------------------------------------------------------------- the smoothers
#
# Each returns `(value, slope)` at the window's right edge, with the slope in
# price per bar. A smoother with no slope of its own is differenced, which is
# stated on the function rather than hidden in the caller.


def poly_at(y: np.ndarray, where: float, degree: int = DEGREE) -> tuple[float, float, float]:
    """A global polynomial: value, slope and curvature at `where` in [-1, 1].

    `where` is the evaluation point in the fit's own coordinate, so `1.0` is the
    window's right edge - the present bar for a causal window - and `0.0` is
    its centre, which is the only sound place to read a *symmetric* window.
    Reading a centred window at its right edge would be a third thing again:
    the slope half a window into the future, which answers no question.

    Curvature is the one reading a straight line cannot produce, and
    `curve-projection.md` leaves it as the open question - so it is returned
    here rather than dropped.
    """
    n = len(y)
    u = np.linspace(-1.0, 1.0, n)
    fit = np.polynomial.polynomial.Polynomial.fit(u, y, degree)
    # d/dbar = d/du * du/dbar, and u spans 2 over (n - 1) bars.
    per_bar = 2.0 / (n - 1)
    return (
        float(fit(where)),
        float(fit.deriv(1)(where)) * per_bar,
        float(fit.deriv(2)(where)) * per_bar**2,
    )


def spline_at(y: np.ndarray, index: float) -> tuple[float, float]:
    """A cubic smoothing spline, read at the right edge.

    `make_smoothing_spline` chooses its own penalty by generalised cross
    validation, so the smoothness is not a parameter this file tuned into
    whatever it wanted. Read at the edge, which is an extrapolation of the last
    knot interval rather than an interpolation - that is the cost of being
    causal and it is why a spline can look so much better in a picture.
    """
    x = np.arange(len(y), dtype=float)
    fit = make_smoothing_spline(x, y)
    return float(fit(index)), float(fit.derivative(1)(index))


def gauss_at(y: np.ndarray, index: int, sigma: float = SIGMA) -> tuple[float, float]:
    """Gaussian kernel smoothing at bar `index`: a local weighted mean and rise.

    Nadaraya-Watson is degree zero, so it has no slope. Differencing two kernel
    means one bar apart is the cheapest honest slope and it is what the reading
    is - not a fitted derivative, a difference of two averages.

    The kernel is centred on `index`, so with `index` at the window's right edge
    it is one-sided by construction - half a Gaussian - and with `index` at the
    centre it is the symmetric smoother, which reads the future.
    """
    n = len(y)
    lag = np.arange(n, dtype=float) - index
    w = np.exp(-0.5 * (lag / sigma) ** 2)
    now = float((w * y).sum() / w.sum())
    shifted = np.exp(-0.5 * ((lag - 1.0) / sigma) ** 2)
    then = float((shifted * y).sum() / shifted.sum())
    return now, now - then


def bezier_at(y: np.ndarray, at: float = 1.0) -> float:
    """A Bezier curve over the window as control points, at parameter `at`.

    de Casteljau rather than Bernstein weights written out, because the
    binomial coefficient of a 40-point curve overflows a float long before the
    recursion does.
    """
    points = y.astype(float).copy()
    for step in range(len(points) - 1, 0, -1):
        points[:step] = (1.0 - at) * points[:step] + at * points[1 : step + 1]
    return float(points[0])


# ----------------------------------------------------------------- the trades


def readings(close: np.ndarray, atr: np.ndarray, *, centred: bool) -> dict[str, np.ndarray]:
    """Each smoother's slope at every bar, in ATR per bar.

    `centred` fits the window symmetrically around the bar instead of ending on
    it, which reads bars that have not happened. It is the look-ahead arm.
    """
    n = len(close)
    half = SPAN // 2
    out = {name: np.full(n, np.nan) for name in ("poly", "curv", "spline", "gauss", "turn")}
    for i in range(SPAN, n - (half + 1 if centred else 0)):
        lo = i - half if centred else i - SPAN + 1
        hi = i + half + 1 if centred else i + 1
        window = close[lo:hi]
        unit = atr[i]
        if unit <= 0:
            continue
        # Bar `i` sits at the window's centre when centred and at its right
        # edge otherwise, in both the fit's coordinate and the array's.
        where = 0.0 if centred else 1.0
        at = i - lo
        _value, slope, curvature = poly_at(window, where)
        out["poly"][i] = slope / unit
        out["curv"][i] = curvature / unit
        # Where the fitted slope reaches zero, in bars from bar `i`. The reading
        # a line cannot produce: positive means the fit says the move rolls over
        # ahead of here, negative that it already did inside the window.
        out["turn"][i] = -slope / curvature if curvature != 0 else np.nan
        out["spline"][i] = spline_at(window, float(at))[1] / unit
        out["gauss"][i] = gauss_at(window, at)[1] / unit
    return out


def net_of(
    signal: np.ndarray,
    open_: np.ndarray,
    close: np.ndarray,
    atr: np.ndarray,
    cost_r: np.ndarray,
    *,
    horizon: int,
    floor: float,
) -> np.ndarray:
    """Signed forward return in ATR, cost charged, on non-overlapping bars.

    The fill is bar `i + 1`'s open and the exit is bar `i + horizon`'s close, so
    the bar that produced the reading is never traded inside. Samples step by
    `horizon`, so no two outcomes share a bar.
    """
    rows = []
    i = SPAN
    n = len(close)
    while i < n - horizon - 1:
        reading = signal[i]
        if not np.isfinite(reading) or abs(reading) < floor or atr[i] <= 0:
            i += 1
            continue
        side = 1.0 if reading > 0 else -1.0
        move = (close[i + horizon] - open_[i + 1]) / atr[i]
        rows.append(side * move - cost_r[i])
        i += horizon
    return np.array(rows)


def frame(cat: ParquetDataCatalog, spec: str, cost_rel: float):
    bars = cat.bars(bar_types=[f"EURUSD.MT5-{spec}"])
    if not bars:
        return None
    open_ = np.array([float(b.open) for b in bars])
    high = np.array([float(b.high) for b in bars])
    low = np.array([float(b.low) for b in bars])
    close = np.array([float(b.close) for b in bars])
    atr = ema(true_range(high, low, close), ATR_SPAN)
    unit = atr / close
    cost_r = np.where(unit > 0, cost_rel / unit, np.inf)
    return open_, high, low, close, atr, cost_r


def spread_of(cat: ParquetDataCatalog) -> float:
    quotes = cat.quote_ticks(instrument_ids=["EUR/USD.MT5"])
    rel = np.array(
        [
            (float(q.ask_price) - float(q.bid_price))
            / ((float(q.ask_price) + float(q.bid_price)) / 2.0)
            for q in quotes[:20_000]
        ]
    )
    return float(np.median(rel[rel > 0]))


def report(name: str, arm: str, net: np.ndarray) -> None:
    if len(net) < 40:
        print(f"{name:12s}{arm:10s}{len(net):>7d}   too few")
        return
    win, needs, mean, se, t = score(net)
    print(
        f"{name:12s}{arm:10s}{len(net):>7d}{win:>8.3f}{needs:>8.3f}"
        f"{mean:>+9.3f}{se:>7.3f}{t:>6.1f}"
    )


def main() -> None:
    print("\n########## one fit, three bases ##########\n")
    rng = np.random.default_rng(7)
    for label, y in (
        ("a walk", np.cumsum(rng.standard_normal(SPAN)) + 1.1),
        ("a parabola", 1.1 + 0.001 * (np.arange(SPAN) - SPAN / 2) ** 2),
        ("eurusd-like", 1.1 + np.cumsum(rng.standard_normal(SPAN)) * 3e-4),
    ):
        gaps = identity(y)
        print(
            f"{label:14s}"
            + "  ".join(f"{k}={v:.2e}" for k, v in gaps.items())
            + "   (relative to the fit's own scale)"
        )
    print(
        "\nLegendre and Chebyshev of degree 3 return the monomial fit to floating\n"
        "point. They are the same curve, so they are the same rule, and the\n"
        "polynomial grid in curve-projection.md already closed it."
    )

    print("\n########## a causal Bezier is not a smoother ##########\n")
    y = 1.1 + np.cumsum(rng.standard_normal(SPAN)) * 3e-4
    for at in (1.0, 0.99, 0.9, 0.5):
        value = bezier_at(y, at)
        print(f"  at parameter {at:<5}  {value:.6f}   last price {y[-1]:.6f}")
    print(
        "\nA Bezier interpolates its endpoints, so at parameter 1 it *is* the\n"
        "present bar's price. Below 1 it is a lag. Neither is a new reading."
    )

    cat = ParquetDataCatalog(CATALOGUE)
    cost_rel = spread_of(cat)
    print(f"\nmedian relative spread {cost_rel:.3e}\n")

    for spec, label in (("4-HOUR-LAST-EXTERNAL", "4h"),):
        print(f"\n########## {label}: the two operators a polynomial is not ##########\n")
        print(f"{'reading':12s}{'arm':10s}{'n':>7s}{'win':>8s}{'needs':>8s}{'mean R':>9s}{'se':>7s}{'t':>6s}")
        for arm, source in (("real", cat), ("shuffled", ParquetDataCatalog(SHUFFLED))):
            got = frame(source, spec, cost_rel)
            if got is None:
                print(f"{'':12s}{arm:10s}   no bars")
                continue
            open_, _high, _low, close, atr, cost_r = got
            causal = readings(close, atr, centred=False)
            for horizon in HORIZONS:
                for reading in ("poly", "spline", "gauss"):
                    net = net_of(
                        causal[reading], open_, close, atr, cost_r, horizon=horizon, floor=0.0
                    )
                    report(f"{reading} h{horizon}", arm, net)
            # The turn: fade the current slope when the fit says it rolls over
            # within the next three bars. Positive `turn` is ahead of the edge.
            ahead = np.where(
                (causal["turn"] > 0) & (causal["turn"] <= 3.0), -causal["poly"], np.nan
            )
            for horizon in HORIZONS:
                net = net_of(ahead, open_, close, atr, cost_r, horizon=horizon, floor=0.0)
                report(f"turn h{horizon}", arm, net)

        print("\n--- the look-ahead arm, which is the trap and not a result ---\n")
        got = frame(cat, spec, cost_rel)
        open_, _high, _low, close, atr, cost_r = got
        looking = readings(close, atr, centred=True)
        for reading in ("poly", "spline", "gauss"):
            net = net_of(looking[reading], open_, close, atr, cost_r, horizon=1, floor=0.0)
            report(f"{reading} h1", "centred", net)


if __name__ == "__main__":
    main()
