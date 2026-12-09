"""Does a nonlinear online learner correct a curve projection better than RLS?

`till_infinity.indicators.trend.Slope` corrects its polynomial projection with
one scalar per horizon, fitted by recursive least squares with a forgetting
factor. That is a *linear* estimator of a *fixed* model: more memory makes the
scalar better estimated, never makes it a curve. This asks whether the curve is
what was missing.

Every learner is scored **prequentially** - predict, score, then learn, so no
model is ever scored on a sample it has seen. Everything is measured against
`flat`, which always predicts no change, because beating zero is the only bar
that matters: a model with a worse-than-flat score is one that would have been
better off saying nothing.

Two controls run the whole pipeline:

* **shuffled** - the same bars with the order of returns destroyed. Any score a
  learner posts here is what its own flexibility manufactures, not structure.
* **non-overlapping sampling** - samples are taken every `h` bars, so no two
  outcomes share a bar. Overlapping windows have inflated a finding on this
  desk before (direction AUC 0.79 -> 0.51).

Two feature sets, because "nonlinear" can mean two different things:

* **thin** - the projected change alone, which is exactly what the shipped RLS
  sees. Here a nonlinear learner can only bend one axis.
* **wide** - projected change, slope, bend, fit quality and volatility. This is
  where a curve could actually buy something, and where it can also overfit.

Run:  .venv/bin/python research/ideas/correctors.py
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

from nautilus_trader.persistence.catalog import ParquetDataCatalog  # noqa: E402
from river import forest, linear_model, neighbors, preprocessing, tree  # noqa: E402

from till_infinity.indicators.bars import Scale  # noqa: E402
from till_infinity.indicators.trend import Slope  # noqa: E402

CATALOGUE = "/home/ose/till-data/mt5-deep"
FEED = "EURUSD.MT5-5-MINUTE-LAST-EXTERNAL"
SPAN = 40
DEGREE = 2
LOOKING = 0.999
#: Past this a predicted log return is a diverged learner, not a forecast.
WILDEST = 0.5

#: Samples per cell. KRLS is quadratic in its dictionary and the forests are
#: not cheap either; 20k non-overlapping outcomes settle an R2 comparison and
#: keep the whole sweep to one sitting.
MOST_SAMPLES = 10_000


# ----------------------------------------------------------------------------
# the data, and the features the shipped indicator actually computes
# ----------------------------------------------------------------------------


def load() -> pd.DataFrame:
    raw = ParquetDataCatalog(CATALOGUE).bars(bar_types=[FEED])
    return pd.DataFrame(
        {
            "t": pd.to_datetime([b.ts_event for b in raw], unit="ns", utc=True),
            "open": [float(b.open) for b in raw],
            "high": [float(b.high) for b in raw],
            "low": [float(b.low) for b in raw],
            "close": [float(b.close) for b in raw],
        }
    ).sort_values("t").drop_duplicates("t")


def clock(frame: pd.DataFrame, rule: str) -> pd.DataFrame:
    got = (
        frame.set_index("t")
        .resample(rule)
        .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        .dropna()
    )
    return got.reset_index()


def shuffle_returns(frame: pd.DataFrame, seed: int = 11) -> pd.DataFrame:
    """Same bars, same return distribution, no order. The arithmetic control."""
    close = frame["close"].to_numpy()
    step = np.diff(np.log(close))
    rng = np.random.default_rng(seed)
    rng.shuffle(step)
    walk = close[0] * np.exp(np.concatenate([[0.0], np.cumsum(step)]))
    out = frame.copy()
    scale = walk / close
    for col in ("open", "high", "low", "close"):
        out[col] = out[col].to_numpy() * scale
    return out


class _Bar:
    __slots__ = ("open", "high", "low", "close", "ts_event")

    def __init__(self, o: float, h: float, lo: float, c: float) -> None:
        self.open, self.high, self.low, self.close, self.ts_event = o, h, lo, c, 0


def observe(frame: pd.DataFrame, horizon: int) -> tuple[np.ndarray, np.ndarray]:
    """`(features, realised)` per bar, on the log axis the indicator fits.

    The projection is taken `corrected=False`, so the learners are all
    correcting the *same* raw arithmetic the shipped gain corrects.
    """
    one = Slope(span=SPAN, degree=DEGREE, horizon=horizon, axis=Scale.LOG, looking=LOOKING)
    opens, highs, lows, closes = (frame[c].to_numpy() for c in ("open", "high", "low", "close"))
    rows: list[list[float]] = []
    for i in range(len(closes)):
        one.handle_bar(_Bar(opens[i], highs[i], lows[i], closes[i]))
        fit = one.fitted
        if fit is None:
            rows.append([np.nan] * 6)
            continue
        here = fit.last
        rows.append(
            [
                here,
                one.project(horizon, corrected=False) - here,
                fit.slope,
                fit.bend,
                fit.r2,
                math.log(highs[i] / lows[i]) if lows[i] > 0 else 0.0,
            ]
        )
    table = np.asarray(rows, dtype=float)
    here = table[:, 0]
    realised = np.full(len(table), np.nan)
    realised[:-horizon] = here[horizon:] - here[:-horizon]
    return table[:, 1:], realised


# ----------------------------------------------------------------------------
# the learners
# ----------------------------------------------------------------------------


@dataclass
class Rls:
    """The shipped corrector: one gain per horizon, forgetting factor."""

    looking: float = LOOKING
    width: int = 1
    _xx: np.ndarray = field(default=None, repr=False)
    _xy: np.ndarray = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._xx = np.zeros((self.width, self.width))
        self._xy = np.zeros(self.width)

    def predict(self, x: np.ndarray) -> float:
        x = x[: self.width]
        try:
            beta = np.linalg.solve(self._xx + 1e-12 * np.eye(self.width), self._xy)
        except np.linalg.LinAlgError:
            return 0.0
        return float(beta @ x)

    def learn(self, x: np.ndarray, y: float) -> None:
        x = x[: self.width]
        self._xx = self._xx * self.looking + np.outer(x, x)
        self._xy = self._xy * self.looking + x * y


@dataclass
class Krls:
    """Kernel RLS, RBF, with an approximate-linear-dependence dictionary.

    The direct nonlinear cousin of RLS: the same recursive solve, in the
    feature space an RBF kernel induces. `budget` caps the dictionary so one
    pass over 100k bars stays finite.
    """

    width: float = 1.0
    ridge: float = 1e-3
    budget: int = 200
    novel: float = 0.1
    _keys: list = field(default_factory=list, repr=False)
    _mat: np.ndarray = field(default=None, repr=False)
    _alpha: np.ndarray = field(default=None, repr=False)
    _inv: np.ndarray = field(default=None, repr=False)

    def _k(self, a: np.ndarray, b: np.ndarray) -> float:
        d = a - b
        return math.exp(-float(d @ d) / (2.0 * self.width**2))

    def _kv(self, x: np.ndarray) -> np.ndarray:
        if self._mat is None:
            return np.zeros(0)
        gap = self._mat - x
        return np.exp(-np.einsum("ij,ij->i", gap, gap) / (2.0 * self.width**2))

    def predict(self, x: np.ndarray) -> float:
        if not self._keys:
            return 0.0
        return float(self._kv(x) @ self._alpha)

    def learn(self, x: np.ndarray, y: float) -> None:
        if not self._keys:
            self._keys = [x.copy()]
            self._mat = np.vstack(self._keys)
            self._inv = np.array([[1.0 / (1.0 + self.ridge)]])
            self._alpha = np.array([y / (1.0 + self.ridge)])
            return
        kv = self._kv(x)
        best = self._inv @ kv
        delta = 1.0 - float(kv @ best)
        if delta > self.novel and len(self._keys) < self.budget:
            self._keys.append(x.copy())
            self._mat = np.vstack(self._keys)
            size = len(self._keys)
            grown = np.zeros((size, size))
            grown[:-1, :-1] = self._inv + np.outer(best, best) / delta
            grown[:-1, -1] = grown[-1, :-1] = -best / delta
            grown[-1, -1] = 1.0 / delta
            self._inv = grown
            err = y - float(kv @ self._alpha)
            self._alpha = np.append(self._alpha - best * err / delta, err / delta)
        else:
            err = y - float(kv @ self._alpha)
            self._alpha = self._alpha + best * err / max(delta + self.ridge, 1e-9)


@dataclass
class Ekf:
    """Extended Kalman filter on a quadratic observation.

    State is `[gain, bend]` and the observation is `gain * p + bend * p**2`,
    so the measurement is nonlinear in the state's effect on the projection
    and the filter tracks the uncertainty of both while adapting.
    """

    noise: float = 1e-7
    seen: float = 1e-5
    _x: np.ndarray = field(default=None, repr=False)
    _p: np.ndarray = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._x = np.zeros(2)
        self._p = np.eye(2)

    def predict(self, x: np.ndarray) -> float:
        p = float(x[0])
        return float(self._x[0] * p + self._x[1] * p * p)

    def learn(self, x: np.ndarray, y: float) -> None:
        p = float(x[0])
        jac = np.array([p, p * p])
        self._p = self._p + self.noise * np.eye(2)
        s = float(jac @ self._p @ jac) + self.seen
        gain = (self._p @ jac) / s
        self._x = self._x + gain * (y - self.predict(x))
        self._p = (np.eye(2) - np.outer(gain, jac)) @ self._p


@dataclass
class River:
    """Any river estimator, scaled, behind the same predict/learn pair."""

    make: object = None
    _model: object = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._model = preprocessing.StandardScaler() | self.make()

    @staticmethod
    def _as_dict(x: np.ndarray) -> dict:
        return {f"f{i}": float(v) for i, v in enumerate(x)}

    def predict(self, x: np.ndarray) -> float:
        try:
            return float(self._model.predict_one(self._as_dict(x)) or 0.0)
        except Exception:
            return 0.0

    def learn(self, x: np.ndarray, y: float) -> None:
        self._model.learn_one(self._as_dict(x), float(y))


def builders(wide: bool) -> dict:
    """The field. `thin` gets the projection alone, `wide` the whole vector."""
    width = 5 if wide else 1
    out = {
        "rls": lambda: Rls(width=width),
        "krls": lambda: Krls(),
        "ekf": lambda: Ekf(),
        "sgd": lambda: River(linear_model.LinearRegression),
        "pa": lambda: River(linear_model.PARegressor),
        "tree": lambda: River(tree.HoeffdingAdaptiveTreeRegressor),
        "mondrian": lambda: River(forest.AMFRegressor),
        "knn": lambda: River(neighbors.KNNRegressor),
    }
    return out


# ----------------------------------------------------------------------------
# prequential scoring
# ----------------------------------------------------------------------------


def score(features: np.ndarray, realised: np.ndarray, horizon: int, wide: bool) -> dict:
    """Predict-then-learn over non-overlapping samples. R2 is against flat."""
    usable = ~(np.isnan(features).any(axis=1) | np.isnan(realised))
    index = np.flatnonzero(usable)[::horizon]
    if len(index) < 500:
        return {}
    if len(index) > MOST_SAMPLES:
        # The most recent span, so every learner sees the same regime.
        index = index[-MOST_SAMPLES:]
    cols = slice(0, 5) if wide else slice(0, 1)
    models = {name: make() for name, make in builders(wide).items()}
    errs = {name: 0.0 for name in models}
    hits = {name: 0 for name in models}
    wild = {name: 0 for name in models}
    flat = 0.0
    count = 0
    for i in index:
        x = features[i, cols]
        y = float(realised[i])
        for name, model in models.items():
            try:
                guess = model.predict(x)
            except (OverflowError, ValueError, ZeroDivisionError):
                guess = float("nan")
            # A log return past WILDEST is not a forecast, it is a diverged
            # learner. Clamping keeps the pass finite; the count is the finding.
            if not math.isfinite(guess) or abs(guess) > WILDEST:
                wild[name] += 1
                guess = max(-WILDEST, min(WILDEST, guess)) if math.isfinite(guess) else 0.0
            errs[name] += (y - guess) ** 2
            hits[name] += int(guess * y > 0.0)
            try:
                model.learn(x, y)
            except (OverflowError, ValueError, ZeroDivisionError):
                pass
        flat += y * y
        count += 1
    return {
        name: (
            1.0 - errs[name] / flat if flat > 0 else float("nan"),
            hits[name] / count,
            wild[name] / count,
        )
        for name in models
    }


def main() -> None:
    frame = load()
    print(f"EURUSD 5m: {len(frame):,} bars  {frame.t.min():%Y-%m-%d} -> {frame.t.max():%Y-%m-%d}")
    print(f"span {SPAN}  degree {DEGREE}  forgetting {LOOKING}  samples non-overlapping\n")
    names = list(builders(False))
    for rule, label in (("15min", "15m"),):
        bars = clock(frame, rule)
        for horizon in (4, 12):
            seen = observe(bars, horizon)
            twin = observe(shuffle_returns(bars), horizon)
            for wide in (False, True):
                kind = "wide" if wide else "thin"
                print(f"   .. {label} h={horizon} {kind}", flush=True)
                real = score(*seen, horizon, wide)
                ctrl = score(*twin, horizon, wide)
                if not real:
                    continue
                print(f"-- {label}  h={horizon}  features={kind} " + "-" * 38)
                head = f"{'learner':10s}{'R2 vs flat':>12s}{'hit rate':>10s}"
                print(head + f"{'diverged':>10s}   {'shuffled R2':>12s}")
                for name in names:
                    r2, hit, bad = real[name]
                    cr2 = ctrl.get(name, (float("nan"),))[0]
                    print(
                        f"{name:10s}{r2:>+12.4f}{hit:>10.3f}{bad:>10.1%}   {cr2:>+12.4f}"
                    )
                print()


if __name__ == "__main__":
    main()
