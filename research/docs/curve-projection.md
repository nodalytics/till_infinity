# Curve projection, and what a self-correcting projection is worth

Built 2026-12-09. Code: `till_infinity/indicators/trend.py` (`Curve`, `Slope`),
`till_infinity/indicators/bars.py` (`Scale`), `research/ideas/correctors.py`,
`research/ideas/ema_rls.py`.

## What was built

A polynomial fit over a rolling window, read in volatility units, that
projects forward and then **scores its own projections against what actually
happened** and scales them by what that scoring found.

- `curve(bars, span, degree)` - least squares on a centred, scaled basis
  `u in [-1, 1]`, so degree 3 stays conditioned. Degree 1 reproduces the
  existing `Channel.slope` to 3.8e-15.
- `Curve.project(M)` / `Curve.path(M)` - the fit continued M bars past the
  window. Exact on a planted parabola.
- `Curve.turning` - where the fitted slope crosses zero, which is the reading a
  straight line cannot produce.
- `Slope` - the streaming indicator. `project(M)` and `path(M)` for any M,
  corrected by a gain learned online per horizon.
- `Scale.LOG` - fits `ln(price)` instead of price.

### The log axis changes a dimension, not just a number

`bars.py` already carried a `Dimension` check because dividing a price by a
price distance is a units error that is invisible at a price near 1.0 and wrong
by a factor of the price everywhere else. On a log axis that error cannot be
written: `high - low` becomes `ln(high / low)`, a ratio, so `RANGE` and `BODY`
report `RELATIVE` rather than `DIFFERENCE`, and a level is scaled by the log
range. Measured on one gold bar: linear range 15.0, log range 0.007491, against
a relative range of 0.007481 - the agreement `ln(h/l) ~= (h-l)/l` predicts.

A constant growth rate reads as that rate: 2e-4 per bar comes back as
`ln(1 + 2e-4)` to 1e-6, and the same shape at 1.08 and at 2000.0 returns one
number to 1e-9.

## The correction, and why it exists

`Curve.project` is arithmetic. Whether it says anything about the next bar is a
measurement, so for each horizon `h` the indicator keeps the change it projected
`h` bars ago and the change that then occurred, and fits

    realised  ~=  gain * projected

by recursive least squares with a forgetting factor (`LOOKING = 0.999`).
`project` returns `last + gain(h) * (raw - last)`. A gain near 1 means the
extrapolation paid for itself; near 0 the projection collapses to flat, which is
the honest answer when a window's shape says nothing about the next bar.

`LOOKING` is what makes it keep learning: every update decays what came before,
so an effective window of about `1 / (1 - LOOKING)` carries the estimate and a
regime change is unlearned at the rate it was learned. Nothing converges and
stops.

### It passes both controls

| series | gain(1) | gain(8) |
|---|---|---|
| random walk | -0.006 | +0.003 |
| planted trend | +0.230 | +0.781 |

Trained to +0.78 on a trend and then fed a walk, the gain decays by more than
0.3 - it unlearns. Below `LEAST_EVIDENCE` effective samples `gain` is `None` and
the projection is the bare curve; `corrected_to` reports how far measurement
reaches, so a long path is read as measurement up to there and arithmetic after.

## Finding 1: on EURUSD the projection earns nothing

600,000 EURUSD 5m bars, 2018-10-23 to 2026-11-12, aggregated to 15m/1h/4h.
Log axis, span 40, degree 2.

| clock | bars | h=1 | h=4 | h=12 | shuffled h=12 |
|---|---|---|---|---|---|
| 5m | 600,000 | -0.001 | -0.012 | +0.005 | -0.026 |
| 15m | 200,325 | +0.003 | +0.024 | +0.032 | +0.018 |
| 1h | 50,092 | -0.010 | -0.024 | -0.002 | +0.001 |
| 4h | 12,960 | +0.011 | +0.029 | +0.045 | -0.001 |

Every gain is inside noise, and the shuffled twin sits in the same range - the
15m reading of +0.032 against its own twin at +0.018 is the clearest case. This
is `direction-is-closed` reproducing on a new detector.

## Finding 2: span and degree matter, but only where structure exists

**The power arm first**, because a null from a detector never shown to find
anything is not a result. `persistent` is a known generator: the drift is an
AR(1) with phi 0.99, so a slope genuinely predicts.

Gain at horizon 12:

| series | span | degree 1 | degree 2 | degree 3 |
|---|---|---|---|---|
| persistent | 20 | **+0.801** | +0.664 | +0.334 |
| persistent | 40 | +0.547 | +0.629 | +0.481 |
| persistent | 80 | +0.014 | +0.420 | +0.439 |
| persistent | 160 | **-0.175** | +0.082 | +0.247 |
| eurusd 15m | 20 | +0.053 | +0.031 | -0.001 |
| eurusd 15m | 40 | -0.022 | +0.031 | +0.018 |
| eurusd 15m | 80 | -0.068 | +0.005 | +0.025 |
| eurusd 15m | 160 | -0.032 | -0.010 | -0.033 |

On the power arm the parameters span **+0.80 to -0.18**, and the structure is
interpretable: a short window tracks the drift currently in force, a long window
averages over drift that has already turned over, and raising the degree partly
rescues a long window because bending can follow a change inside it. Short and
straight, or long and curved - not any degree at any span.

On EURUSD the same 12 cells run +0.053 to -0.068 with no pattern. **The null is
not one unlucky configuration.** It holds across every span and degree tried, on
a detector that finds +0.80 when there is something to find.

Horizon behaves as the generator predicts: on the power arm the gain rises with
h (+0.23 at h=1 to +0.78 at h=8), because one bar is mostly noise and drift only
shows up once allowed to accumulate; it decays once h passes the drift's own
half-life.

## Finding 3: EMA crossover on EURUSD is a cost pump

Nautilus `EMACross`, trade size 10,000, 10,000 USD start, fills against the
catalogue quotes so the spread is paid. Same 8 years.

| clock | 10/20 | 20/50 | 50/200 |
|---|---|---|---|
| 5m | -158.4% (27,711) | -74.6% (11,953) | -20.8% (3,604) |
| 15m | -61.0% (8,966) | -28.8% (3,858) | **+1.1%** (1,151) |
| 1h | -15.9% (2,147) | **+4.2%** (933) | -13.9% (315) |
| 4h | -7.3% (559) | -13.2% (269) | **+14.4%** (65) |

Ten of twelve lose; expectancy is negative in ten. **The loss tracks the trade
count, not the market** - this is `a-shorter-clock-multiplies-cost-in-r` on a
new rule. The three positive cells are what a 12-cell grid produces by chance,
and the largest rests on 65 trades in eight years, below any verifiable floor.

The shuffled-return control (same levels, same return distribution, same
spread, no order) is still running. Its first cell, 5m 10/20, lost **-80.5%**
against the real series' -158.4%: both are destroyed by cost, and the real feed
is the *worse* of the two for a trend-following rule at 5m.

## Finding 4: RLS on the crossover raises the win rate and quadruples the loss

`research/ideas/ema_rls.py` keeps the crossover but learns
`forward return ~= gain * (fast - slow) / atr` online, and takes a position only
when the predicted move clears the round-trip spread. Flat is allowed, which the
stock rule never permits. The control is the same code path with `learn=False`.

4h, EMA 10/20:

| arm | positions | PnL% | win rate |
|---|---|---|---|
| raw (learner off) | 559 | -8.4% | 0.306 |
| RLS-gated | 539 | **-34.9%** | **0.531** |

The gate lifted the win rate from 0.31 to 0.53 and made the loss four times
worse, on essentially the same number of positions - so it did not even save
cost. **RLS minimises squared error on forward return, which rewards being
right often; the crossover earns by being right big.** Flattening whenever the
predicted move does not clear the spread banks small winners and cuts the long
tail the rule lives on. This is `fit-on-the-edge-not-the-score` in a new place:
a better-calibrated predictor made a worse trader.

The full 9-cell grid is running. One cell is not a finding, but the mechanism is
legible enough to state as a hypothesis under test.

## What this says about RLS as a model class

RLS is a convex estimator of a **fixed linear model** - here one scalar per
horizon. Its memory is a decaying sufficient statistic, not a representation.
Lengthening it lowers the variance of that scalar and adds no capacity, so RLS
with unbounded memory is a perfectly estimated line, never a curve. An LSTM's
state is a learned feature and can encode regime and interaction; the two are
not the same tool with different memory.

Whether that missing curvature is what was missing is the question
`research/ideas/correctors.py` answers, scoring RLS against KRLS (kernel RLS
with an ALD dictionary), an EKF on a quadratic observation, online SGD, a
passive-aggressive regressor, a Hoeffding adaptive tree, a Mondrian forest
(`AMFRegressor`) and KNN. Every learner is scored prequentially - predict,
score, then learn - against `flat`, which always predicts no change, on
non-overlapping samples, with the shuffled control running the whole pipeline.
Two feature sets: the projected change alone (what the shipped gain sees) and a
wider vector where curvature could actually buy something. Result pending.

## Still open

- The corrector field (above). Pending.
- The shuffled EMA control, cells 2-12. Pending.
- The RLS-gated EMA grid, cells 2-9. Pending.
- Whether `turning` carries anything. It is the one reading a line cannot
  produce and has not been tested on its own.

## Reproducing

    .venv/bin/python research/ideas/correctors.py
    CORPUS_DIR=~/till-data/ema-eurusd PYTHONPATH=research/ideas \
      .venv/bin/python <a runner that builds run_config with ema_rls:EmaRls>

The EMA catalogues are built by aggregating the 5m feed. **`ts_event` is the bar
close**, so the resample must be right-closed and right-labelled; a left label
stamps a bar before data it contains, which is lookahead. Verified by checking
that every 15m close equals the 5m close at the same timestamp (4,987 of 4,987).
