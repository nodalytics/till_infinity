# The 4h arms re-run on 28 years instead of 8: one effect bounded, one cell was noise

Run 2026-12-10. The three level studies -
[`levels-papers.md`](levels-papers.md), [`excursion.md`](excursion.md) and
[`touch-classification.md`](touch-classification.md) - all ran their 4h arm on
`~/till-data/ema-eurusd`, which holds **12,963** EURUSD 4h bars from
2018-10-23. 4h was the clock that ran out of sample in every one of them. The
same scripts are re-run here on `~/till-data/deep-eurusd`, built by
`research/ideas/deep_eurusd.py` from the broker's own pull: **44,577 bars from
1999-01-04**, which is 3.44 times the sample.

Cost is pinned from the environment at 1.756e-05 rather than read off the
catalogue, because at five decimals a EURUSD spread quantises to 2e-05
absolute and the relative figure then tracks the price level a series happens
to span - 1.63e-05 here against 1.756e-05 on the shorter pull, for an
identical cost in price terms.

Three things came out of it: one effect got a boundary, one published cell
turned out to be noise, and one result did not move at all.

## Chung and Bellotti's relation has a clock boundary

`levels-papers.md` reported the prior-test gradient reproducing at 5m and 15m
and said of 4h that it "has 858 touches at the first test and 18 at the sixth,
and shows nothing either way". With 3.4 times the data that is no longer a
shortage - it is a measurement, and the answer is **flat**:

| prior tests | n | real | shuffled | gap |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 2,882 | 0.788 | 0.762 | +0.027 |
| 1 | 1,456 | 0.787 | 0.756 | +0.031 |
| 2 | 778 | 0.782 | 0.772 | +0.010 |
| 3 | 401 | 0.764 | 0.765 | -0.000 |
| 4 | 209 | 0.782 | 0.755 | +0.027 |
| 5 | 112 | 0.746 | 0.722 | +0.023 |
| 6-50 | 91 | 0.742 | 0.746 | -0.004 |

Flat to slightly falling, and the gap over the twin is flat at about +0.02
across every bucket rather than widening. Set against 5m running 0.763 to
0.804 and 15m running 0.748 to 0.806, both monotone over six buckets with the
gap opening from -6 points to +4:

**the paper's central claim is a fast-clock effect.** It holds at 5m and 15m,
is absent at 4h on 2,882 first-touches, and the clocks where it lives are
exactly the clocks where `a-shorter-clock-multiplies-cost-in-r` makes it
unaffordable. The fade loses in every 4h bucket here too, -0.042 to -0.250 R.

## One published cell was noise, and it was the one that looked best

`excursion.md`'s surface table reported, for 4h swing levels, a surface
average of **real +0.005 R against shuffled -0.106** - the only block of eight
where the real market clearly beat its twin - on 213 non-overlapping trades.
On 746:

| | real | shuffled |
| --- | ---: | ---: |
| surface average, 42 cells | **-0.073** | **-0.015** |
| best cell | -0.022 R, t -0.6 (stop 2.0 / target 0.5) | +0.077 R, t 1.5 (stop 2.0 / target 1.0) |

Both best-cell t's are maxima over 42 trials, where the bar is **t = 2.21**
(`expected_max(42)`), so neither is close and the twin's +1.5 was never a
near-miss. Added 2026-12-11; the conclusion is unchanged.

**The sign reverses: the real market is now worse than its twin, and the best
real cell is negative while the best shuffled cell is positive.** That is the
file's own conclusion arriving at the one cell that had contradicted it, and
it is what "the best geometry sits somewhere different in all eight blocks"
was already saying. A 213-trade surface average should not have been printed
without that caveat beside it, and the entry in `excursion.md` is corrected to
point here.

The 4h origin arm reads the other way - the time exit is +0.052 R at t 1.6 on
one bar and the best cell is +0.108 at t 1.8, both under the 2.21 bar - but
the **twin matches it**,
posting +0.134 at t 2.2 and +0.293 at t 2.1 in the same columns, so it is the
same null wearing a better face.

## The classification result did not move

| arm | AUC real | AUC shuffled |
| --- | ---: | ---: |
| swing, `bounce` label | 0.8867 | 0.8767 |
| swing, `paid` label | **0.5013** | 0.4997 |
| origin, `bounce` label | 0.8328 | **0.8502** |
| origin, `paid` label | **0.4944** | 0.5060 |

Identical in shape to 1h, 15m and 5m: the direction is easy and the twin is as
good at it, the money is not predictable, and the top quintile reaches 2% of
its bound on swing and 28% at t 0.7 on origin. Four clocks now, two level
sources, and the `paid` AUC has never left the band 0.487 to 0.508.

## What the extra 32,000 bars bought

Not a finding - a boundary and a correction. The honest summary is that
tripling the 4h sample **changed two conclusions and both changed toward the
null**: an effect that was "untested at 4h" is now "absent at 4h", and a cell
that was "the one place real beat the twin" is now "real is worse than the
twin". Nothing moved the other way.

That is worth knowing before the next time a thin cell gets reported with a
hopeful sign on it. The pre-1999 depth, incidentally, is not available for any
of this: the broker's 4h series reaches 1977 but carries ~258 bars a year
before 1999, which is a daily series in the 4h slot, and EURUSD did not exist
to quote.

## Reproducing

    TILL_CATALOGUE=/home/ose/till-data/deep-eurusd \
    TILL_SHUFFLED=/home/ose/till-data/deep-eurusd-shuffled \
    TILL_CLOCKS=4h TILL_COST=1.756e-05 \
      .venv/bin/python -u research/ideas/levels_papers.py
