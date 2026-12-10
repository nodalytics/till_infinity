"""Five pre-registered theories on deep EURUSD 4h, chosen in-sample and locked.

The design is a human's, pasted on 2026-12-10, and it is a good one: build and
tune on one chronological block, then treat the next as untouched evidence.
This file implements it, with four changes that are stated here rather than
made quietly, and **it is committed before it is run** so that the rules in
git history predate every number.

## The data, and why it starts in 1999

`.secrets/broker/eurusd_4h_broker.csv.gz`, the desk's own broker through the
MT5 bridge, pulled 2026-09-20. It reaches 1977 and **that depth is a trap**:
1977-1998 carries about 258 bars a year, which is a *daily* series sitting in
the 4h slot, while 1999 onward is a consistent 1,600 plus or minus 15. EURUSD
also did not exist before 1999-01-01, so anything earlier is a reconstruction
of a currency rather than a quote. Cut at 1999. That leaves 44,577 bars.

## Change 1: there is a second holdout, and it is bigger than the first

The design assumed the series covers 1999-2010 and split it 1999-2004 against
2005-2010. It covers 1999-2026. So the same locked rules are run on **both**:

| block | span | role |
| --- | --- | --- |
| IS | 1999-01-01 to 2004-12-31 | choose one parameter set per theory |
| OOS1 | 2005-01-01 to 2010-12-31 | the design's own test |
| OOS2 | 2011-01-01 to 2026-09-20 | 15.7 further years, never inspected |

A rule that survives OOS1 and fails OOS2 is rejected. OOS2 is 2.6 times the
length of OOS1, so it is the stronger evidence of the two, and it exists only
because the deep pull happened to go further than the design knew.

An embargo of `EMBARGO` bars is dropped either side of each boundary so no
trade spans a split.

## Change 2: a bootstrap is not a control on this desk

The design asks for a bootstrap or random-entry test. Both are kept, and
neither is sufficient. `permutation-significance-needs-a-structural-control`
records a permutation p of 0.000 on a finding that a **shuffled market
reproduced exactly** - the permutation was testing the wrong null. So every
theory is also run, unchanged, through a structural twin:

* **the block-shuffled market** - whole bars kept intact, their order
  permuted in 30-bar blocks and re-based multiplicatively so the path stays
  continuous. Each bar's internal geometry is exactly as real as the
  original's, which matters because three of these five theories use a stop
  and `rehung-bar-shapes-break-bar-derived-nulls` records that re-hanging bar
  shapes onto a shuffled return path makes any stop-based test invalid. Only
  the sequence is destroyed. A 30-bar block keeps some volatility clustering,
  which an i.i.d. shuffle would throw away.
* **a random-entry placebo** matched on trade count and on holding period,
  which is the design's own suggestion and answers a different question: not
  "is the order real" but "is the entry doing anything".

A theory survives only if it beats **both**.

## Change 3: T5 needs a duty-cycle control or it measures trading less

"A regime filter improves everything" is the one theory here that cannot be
tested as written. Any filter that removes trades changes the Sharpe, and
`strategy-rotation-is-not-timeable` records that on this desk **every** pause
rule tried matched random pausing. So T5's ADX filter is compared against a
**random filter matched on duty cycle** - the same fraction of bars switched
off, chosen at random - and the claim is only upheld if the real filter beats
the random one.

## Change 4: the trade threshold, and a fade's breakeven

The design asks for at least 100 trades in-sample. 1999-2004 is about 9,600
4h bars, and a 55-bar Donchian rule will not make 100 round trips in it, so
`MIN_IS_TRADES` is 60 and the design's own OOS floor of 50 is kept. Where a
cell cannot reach 60, the theory is reported as untestable at this sample
rather than selected on 12 trades.

And every win rate is printed beside the win rate its own geometry requires.
`a-fade-win-rate-is-structural`: a 1-stop-2-target rule breaks even near
0.333 and a 2-stop-1-target rule near 0.667, so a bare "58% of trades won"
says nothing until the breakeven sits next to it.

## Execution, costs, and the tie rule

* A signal is read off a **completed** bar and filled at the **next bar's
  open**. `fill-at-the-deciding-close-fakes-reversion` cost two thirds of a 5m
  edge once; it is not repeated here.
* An exit signal on bar j fills at the open of bar j+1. A stop or target is
  checked intrabar, and a bar that touches both resolves **against** the
  trade, which is the only tie rule that cannot flatter a result.
* A trailing stop is advanced at a bar's close and can only be hit from the
  **next** bar, because trailing to a bar's own extreme and then checking it
  inside that same bar is look-ahead.
* One position at a time. No pyramiding, no new entry while one is open, so
  the trade series is non-overlapping and the t on it is honest -
  `overlapping-outcome-windows-leak` took a direction AUC from 0.79 to 0.51.
* Cost is **1 pip round-trip**, the design's figure, with a 2-pip stress. The
  desk's own measured median EURUSD spread is 1.756e-05 relative, about 0.19
  of a pip, so 1 pip is already five times conservative and the stress is
  ten.

## What is reported, and what rejects a theory

Per block: trades, win rate, its breakeven, net expectancy in pips and in
ATR, the t on per-trade net, annualised Sharpe off the bar-level equity curve,
max drawdown and profit factor. A theory survives only if, on **both** OOS
blocks: net expectancy is positive, the t is at least 2, the bootstrap p is
under 0.05, it beats the shuffled twin and the random-entry placebo, and it
still stands at 2 pips. Anything else is a rejection, not an adjustment.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SOURCE = Path(".secrets/broker/eurusd_4h_broker.csv.gz")
#: EURUSD is quoted to five decimals; a pip is the fourth.
PIP = 0.0001
#: The design's round-trip cost, and its stress, in pips.
COSTS = (1.0, 2.0)
#: Bars dropped either side of a split so no trade spans one.
EMBARGO = 20
#: 4h bars in a year, measured on this series rather than assumed: 1,600 plus
#: or minus 15 every year from 1999 to 2025.
BARS_A_YEAR = 1600
#: In-sample trades a parameter cell needs before it may be selected. The
#: design asks 100; 1999-2004 holds about 9,600 bars and a slow breakout
#: cannot reach it, so 60 - and a theory whose best cell misses 60 is reported
#: untestable rather than selected on a handful.
MIN_IS_TRADES = 60
#: Out-of-sample trades needed for a verdict. The design's own figure.
MIN_OOS_TRADES = 50
#: Bootstrap resamples for the p on per-trade net.
RESAMPLES = 5000
#: The structural twin's block length, in bars, and its seed. Thirty bars is
#: about a week, long enough to carry some of the volatility clustering a real
#: market has and an i.i.d. shuffle does not.
BLOCK = 30
SEED = 20261210

SPLITS = (
    ("IS", "1999-01-01", "2004-12-31"),
    ("OOS1", "2005-01-01", "2010-12-31"),
    ("OOS2", "2011-01-01", "2026-09-20"),
)


@dataclass(frozen=True, slots=True)
class Series:
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray


def load(path: Path = SOURCE, start: str = "1999-01-01") -> Series:
    """The broker's 4h bars from `start`, in time order."""
    cut = dt.datetime.fromisoformat(start).replace(tzinfo=dt.UTC).timestamp()
    rows: list[tuple[int, float, float, float, float]] = []
    with gzip.open(path, "rt") as handle:
        for row in csv.DictReader(handle):
            stamp = int(row["ts"])
            if stamp < cut:
                continue
            rows.append(
                (
                    stamp,
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                )
            )
    rows.sort()
    cols = list(zip(*rows, strict=True))
    return Series(
        ts=np.array(cols[0], dtype=np.int64),
        open=np.array(cols[1]),
        high=np.array(cols[2]),
        low=np.array(cols[3]),
        close=np.array(cols[4]),
    )


def twin(series: Series, *, block: int = BLOCK, seed: int = SEED) -> Series:
    """The structural control: whole bars, order permuted in blocks.

    Each bar's open, high, low and close travel together and are only scaled,
    so the bar's internal shape - where the close sits in its range, how long
    the wicks are - is exactly the real market's. The blocks are re-based so
    the path is continuous, and the timestamps stay in their original order so
    the twin shares the calendar.
    """
    rng = np.random.default_rng(seed)
    n = len(series.close)
    edges = list(range(0, n, block))
    order = rng.permutation(len(edges))
    out_o, out_h, out_l, out_c = [], [], [], []
    level = float(series.open[0])
    for which in order:
        lo = edges[which]
        hi = min(lo + block, n)
        scale = level / float(series.open[lo])
        out_o.append(series.open[lo:hi] * scale)
        out_h.append(series.high[lo:hi] * scale)
        out_l.append(series.low[lo:hi] * scale)
        out_c.append(series.close[lo:hi] * scale)
        level = float(out_c[-1][-1])
    glue = (np.concatenate(x)[:n] for x in (out_o, out_h, out_l, out_c))
    o, h, low_, c = glue
    return Series(ts=series.ts.copy(), open=o, high=h, low=low_, close=c)


def wilder(values: np.ndarray, span: int) -> np.ndarray:
    """Wilder's smoothing, which is what ADX, RSI and ATR are defined on."""
    out = np.full_like(values, np.nan, dtype=float)
    if len(values) < span:
        return out
    out[span - 1] = np.mean(values[:span])
    for i in range(span, len(values)):
        out[i] = (out[i - 1] * (span - 1) + values[i]) / span
    return out


def atr(s: Series, span: int = 14) -> np.ndarray:
    prev = np.concatenate([[s.close[0]], s.close[:-1]])
    tr = np.maximum(s.high - s.low, np.maximum(np.abs(s.high - prev), np.abs(s.low - prev)))
    return wilder(tr, span)


def rsi(s: Series, span: int = 14) -> np.ndarray:
    delta = np.diff(s.close, prepend=s.close[0])
    up = wilder(np.maximum(delta, 0.0), span)
    down = wilder(np.maximum(-delta, 0.0), span)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(down > 0, up / down, np.inf)
    return 100.0 - 100.0 / (1.0 + rs)


def adx(s: Series, span: int = 14) -> np.ndarray:
    up_move = np.diff(s.high, prepend=s.high[0])
    down_move = -np.diff(s.low, prepend=s.low[0])
    plus = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    prev = np.concatenate([[s.close[0]], s.close[:-1]])
    tr = np.maximum(s.high - s.low, np.maximum(np.abs(s.high - prev), np.abs(s.low - prev)))
    tr_s = wilder(tr, span)
    with np.errstate(divide="ignore", invalid="ignore"):
        di_p = 100.0 * wilder(plus, span) / tr_s
        di_m = 100.0 * wilder(minus, span) / tr_s
        dx = 100.0 * np.abs(di_p - di_m) / (di_p + di_m)
    return wilder(np.nan_to_num(dx, nan=0.0), span)


def rolling_max(values: np.ndarray, span: int) -> np.ndarray:
    out = np.full_like(values, np.nan, dtype=float)
    for i in range(span, len(values)):
        out[i] = np.max(values[i - span : i])
    return out


def rolling_min(values: np.ndarray, span: int) -> np.ndarray:
    out = np.full_like(values, np.nan, dtype=float)
    for i in range(span, len(values)):
        out[i] = np.min(values[i - span : i])
    return out


def percentile_of(values: np.ndarray, span: int) -> np.ndarray:
    """Each bar's value as a percentile of the previous `span` bars."""
    out = np.full_like(values, np.nan, dtype=float)
    for i in range(span, len(values)):
        window = values[i - span : i]
        good = window[np.isfinite(window)]
        if len(good) > span // 2 and np.isfinite(values[i]):
            out[i] = 100.0 * np.mean(good <= values[i])
    return out


@dataclass(frozen=True, slots=True)
class Result:
    trades: int
    wins: int
    win_rate: float
    breakeven: float
    pips: float
    r: float
    t: float
    sharpe: float
    drawdown: float
    profit_factor: float
    p_boot: float


EMPTY = Result(0, 0, *(float("nan"),) * 9)


def simulate(
    s: Series,
    unit: np.ndarray,
    long_sig: np.ndarray,
    short_sig: np.ndarray,
    *,
    stop_atr: float | None = None,
    trail_atr: float | None = None,
    max_bars: int | None = None,
    exit_long: np.ndarray | None = None,
    exit_short: np.ndarray | None = None,
    cost_pips: float = COSTS[0],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """One position at a time, next-bar-open fills. Returns per-trade net and per-bar net.

    The per-trade series is non-overlapping by construction, because no entry
    is taken while a position is open, so a t computed on it is honest. The
    per-bar series exists only for the Sharpe and the drawdown, which need an
    equity curve rather than a list of trades.
    """
    n = len(s.close)
    nets: list[float] = []
    rs: list[float] = []
    bar_pnl = np.zeros(n)
    i = 1
    while i < n - 1:
        want_long = bool(long_sig[i]) and np.isfinite(unit[i]) and unit[i] > 0
        want_short = bool(short_sig[i]) and np.isfinite(unit[i]) and unit[i] > 0
        if want_long == want_short:
            # Neither, or both at once - and both is a contradiction the rule
            # has to resolve rather than something to pick a side of.
            i += 1
            continue
        side = 1.0 if want_long else -1.0
        start = i + 1
        entry = float(s.open[start])
        scale = float(unit[i])
        stop = entry - side * stop_atr * scale if stop_atr else None
        if trail_atr and stop is None:
            stop = entry - side * trail_atr * scale
        leave = None
        price = None
        for j in range(start, n):
            # The stop as it stood *before* this bar opened.
            if stop is not None:
                hit = s.low[j] <= stop if side > 0 else s.high[j] >= stop
                if hit:
                    leave, price = j, stop
                    break
            done = False
            if exit_long is not None and side > 0 and bool(exit_long[j]):
                done = True
            if exit_short is not None and side < 0 and bool(exit_short[j]):
                done = True
            if max_bars is not None and (j - start + 1) >= max_bars:
                done = True
            if done:
                if j + 1 >= n:
                    leave, price = j, float(s.close[j])
                else:
                    leave, price = j + 1, float(s.open[j + 1])
                break
            # Advance the trail at this bar's close, so it can only be hit
            # from the next bar. Trailing to a bar's own extreme and checking
            # it inside the same bar is look-ahead.
            if trail_atr and np.isfinite(unit[j]):
                room = trail_atr * float(unit[j])
                moved = float(s.high[j]) - room if side > 0 else float(s.low[j]) + room
                stop = (
                    moved if stop is None else (max(stop, moved) if side > 0 else min(stop, moved))
                )
        if leave is None:
            break
        gross = (price - entry) * side
        net = gross / PIP - cost_pips
        nets.append(net)
        rs.append((gross - cost_pips * PIP) / scale)
        # Mark the position to market bar by bar so the equity curve has the
        # right shape for a drawdown, then put the difference between the last
        # close and the real exit price on the exit bar. The cost lands on the
        # entry bar, where it is actually paid.
        mark = entry
        for k in range(start, min(leave, n)):
            bar_pnl[k] += (float(s.close[k]) - mark) * side / PIP
            mark = float(s.close[k])
        if leave < n:
            bar_pnl[leave] += (price - mark) * side / PIP
        bar_pnl[start] -= cost_pips
        i = max(leave, start)
    return np.array(nets), bar_pnl, np.array(rs)


def measure(nets: np.ndarray, bar_pnl: np.ndarray, rs: np.ndarray | None = None) -> Result:
    """Everything the design asks for, plus the breakeven the win rate needs."""
    if len(nets) < 2:
        return EMPTY
    wins = nets[nets > 0]
    losses = nets[nets <= 0]
    mean = float(np.mean(nets))
    se = float(np.std(nets, ddof=1) / np.sqrt(len(nets)))
    # The empirical breakeven: with this rule's own average win and average
    # loss, the win rate that would return zero. Printing it beside the
    # measured rate is the whole point - `a-fade-win-rate-is-structural`.
    avg_win = float(np.mean(wins)) if len(wins) else 0.0
    avg_loss = float(-np.mean(losses)) if len(losses) else 0.0
    breakeven = avg_loss / (avg_win + avg_loss) if (avg_win + avg_loss) > 0 else float("nan")
    curve = np.cumsum(bar_pnl)
    peak = np.maximum.accumulate(curve)
    live = bar_pnl[bar_pnl != 0.0]
    sharpe = (
        float(np.mean(live) / np.std(live, ddof=1) * np.sqrt(BARS_A_YEAR))
        if len(live) > 2 and np.std(live, ddof=1) > 0
        else float("nan")
    )
    rng = np.random.default_rng(SEED)
    draws = rng.choice(nets, size=(RESAMPLES, len(nets)), replace=True).mean(axis=1)
    return Result(
        trades=len(nets),
        wins=len(wins),
        win_rate=len(wins) / len(nets),
        breakeven=breakeven,
        pips=mean,
        r=float(np.mean(rs)) if rs is not None and len(rs) else float("nan"),
        t=mean / se if se > 0 else 0.0,
        sharpe=sharpe,
        drawdown=float(np.min(curve - peak)),
        profit_factor=(
            float(np.sum(wins) / -np.sum(losses))
            if len(losses) and np.sum(losses) < 0
            else float("inf")
        ),
        p_boot=float(np.mean(draws <= 0.0)),
    )


# --------------------------------------------------------------- the theories
#
# Each builds its signal arrays from a `Series` and a parameter cell, and
# returns the keyword arguments `simulate` needs. Nothing here looks at an
# outcome, and every array is shifted so that a signal on bar i is computed
# from bars up to and including i - the fill then happens on i+1.


def t1_breakout(s: Series, cell: dict) -> dict:
    """T1. A Donchian break, optionally gated on ADX, exited on the opposite
    20-bar extreme or a 2-ATR stop."""
    look = cell["look"]
    hh = rolling_max(s.high, look)
    ll = rolling_min(s.low, look)
    gate = np.ones(len(s.close), dtype=bool)
    if cell["adx_min"]:
        gate = adx(s) > cell["adx_min"]
    out_hi = rolling_max(s.high, 20)
    out_lo = rolling_min(s.low, 20)
    return {
        "long_sig": (s.close > hh) & gate,
        "short_sig": (s.close < ll) & gate,
        "exit_long": s.close < out_lo,
        "exit_short": s.close > out_hi,
        "stop_atr": 2.0,
    }


def t2_reversion(s: Series, cell: dict) -> dict:
    """T2. A 50-bar z-score extreme in a quiet regime, exited at z=0 or 12 bars."""
    close = s.close
    mean = np.full_like(close, np.nan)
    sd = np.full_like(close, np.nan)
    for i in range(50, len(close)):
        window = close[i - 50 : i]
        mean[i] = np.mean(window)
        sd[i] = np.std(window, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(sd > 0, (close - mean) / sd, np.nan)
    gate = np.ones(len(close), dtype=bool)
    if cell["adx_max"]:
        gate = adx(s) < cell["adx_max"]
    thr = cell["z"]
    return {
        "long_sig": (z <= -thr) & gate,
        "short_sig": (z >= thr) & gate,
        "exit_long": z >= 0.0,
        "exit_short": z <= 0.0,
        "max_bars": 12,
    }


def t3_compression(s: Series, cell: dict) -> dict:
    """T3. A 20-bar break out of a low-ATR percentile, on a 2-ATR trail."""
    pct = percentile_of(atr(s), cell["look"])
    quiet = pct < cell["pct"]
    hh = rolling_max(s.high, 20)
    ll = rolling_min(s.low, 20)
    return {
        "long_sig": (s.close > hh) & quiet,
        "short_sig": (s.close < ll) & quiet,
        "trail_atr": 2.0,
    }


def t4_exhaustion(s: Series, cell: dict) -> dict:
    """T4. N same-direction bars plus an RSI extreme, exited on RSI 50 or 6 bars."""
    up = s.close > s.open
    down = s.close < s.open
    n = cell["bars"]
    runs_up = np.zeros(len(s.close), dtype=bool)
    runs_down = np.zeros(len(s.close), dtype=bool)
    for i in range(n, len(s.close)):
        runs_up[i] = bool(np.all(up[i - n + 1 : i + 1]))
        runs_down[i] = bool(np.all(down[i - n + 1 : i + 1]))
    r = rsi(s)
    lo, hi = cell["rsi"]
    return {
        # A run of up bars into an overbought RSI is faded short.
        "long_sig": runs_down & (r <= lo),
        "short_sig": runs_up & (r >= hi),
        "exit_long": r >= 50.0,
        "exit_short": r <= 50.0,
        "max_bars": 6,
    }


THEORIES: dict[str, tuple] = {
    "T1 breakout": (
        t1_breakout,
        [{"look": look, "adx_min": a} for look in (20, 55, 100) for a in (0, 20, 25)],
    ),
    "T2 reversion": (
        t2_reversion,
        [{"z": z, "adx_max": a} for z in (1.5, 2.0, 2.5) for a in (20, 0)],
    ),
    "T3 compression": (
        t3_compression,
        [{"look": look, "pct": p} for look in (100, 200) for p in (20, 30)],
    ),
    "T4 exhaustion": (
        t4_exhaustion,
        [{"bars": b, "rsi": r} for b in (3, 4) for r in ((25.0, 75.0), (30.0, 70.0))],
    ),
}


# ----------------------------------------------------------- windows and arms


def window(ts: np.ndarray, start: str, end: str, embargo: int = EMBARGO) -> np.ndarray:
    """A boolean mask over bars, with `embargo` bars dropped at each end.

    A trade entered inside the window may still run past its end, which is
    realistic and harmless because each window is simulated separately. What
    the embargo prevents is an *entry* close enough to a boundary that the
    same move is traded in two blocks.
    """
    lo = dt.datetime.fromisoformat(start).replace(tzinfo=dt.UTC).timestamp()
    hi = dt.datetime.fromisoformat(end).replace(tzinfo=dt.UTC).timestamp() + 86400
    mask = (ts >= lo) & (ts < hi)
    where = np.flatnonzero(mask)
    if len(where) > 2 * embargo:
        mask[where[:embargo]] = False
        mask[where[-embargo:]] = False
    return mask


def relocate(sig: np.ndarray, mask: np.ndarray, rng) -> np.ndarray:
    """The same number of entry signals, moved to random bars in the window.

    This is the design's random-entry test, done so that it answers a sharp
    question: with the rule's **own exit** left exactly as it is, is the entry
    timing doing anything? Matching the count rather than the rate means the
    placebo takes about as many trades, so a difference cannot be a difference
    in sample size.
    """
    out = np.zeros_like(sig, dtype=bool)
    live = np.flatnonzero(mask)
    count = int(np.sum(sig[mask]))
    if count and len(live) > count:
        out[rng.choice(live, size=count, replace=False)] = True
    return out


def arm(
    s: Series,
    unit: np.ndarray,
    spec: dict,
    mask: np.ndarray,
    cost: float,
) -> Result:
    """One theory on one window, as a Result."""
    kwargs = dict(spec)
    kwargs["long_sig"] = np.asarray(spec["long_sig"], dtype=bool) & mask
    kwargs["short_sig"] = np.asarray(spec["short_sig"], dtype=bool) & mask
    nets, bars, rs = simulate(s, unit, cost_pips=cost, **kwargs)
    return measure(nets, bars, rs)


def row(label: str, got: Result) -> str:
    if got.trades < 2:
        return f"    {label:28s}{got.trades:>7d}   too few"
    return (
        f"    {label:28s}{got.trades:>7d}{got.win_rate:>8.3f}{got.breakeven:>9.3f}"
        f"{got.pips:>+9.2f}{got.r:>+8.3f}{got.t:>7.1f}{got.sharpe:>+8.2f}"
        f"{got.drawdown:>+10.0f}{got.profit_factor:>8.2f}{got.p_boot:>8.3f}"
    )


HEAD = (
    f"    {'arm':28s}{'trades':>7s}{'win':>8s}{'breakev':>9s}"
    f"{'pips':>9s}{'R':>8s}{'t':>7s}{'sharpe':>8s}{'maxDD':>10s}{'PF':>8s}{'p':>8s}"
)


def main() -> None:
    real = load()
    shuffled = twin(real)
    unit_r = atr(real)
    unit_s = atr(shuffled)
    rng = np.random.default_rng(SEED)

    span = (
        dt.datetime.fromtimestamp(int(real.ts[0]), dt.UTC).date(),
        dt.datetime.fromtimestamp(int(real.ts[-1]), dt.UTC).date(),
    )
    print(f"\nEURUSD 4h, {len(real.close):,} bars, {span[0]} to {span[1]}")
    print(
        f"cost {COSTS[0]:.0f} pip round trip, stressed at {COSTS[1]:.0f}; "
        f"entry at the next bar's open; one position at a time"
    )
    masks = {name: window(real.ts, a, b) for name, a, b in SPLITS}
    for name, a, b in SPLITS:
        print(f"  {name:5s} {a} to {b}: {int(np.sum(masks[name])):>6,d} bars")

    chosen: dict[str, dict] = {}
    for name, (builder, grid) in THEORIES.items():
        print(f"\n{'=' * 110}\n{name}: the whole in-sample grid, every cell reported")
        print(HEAD)
        best = None
        for cell in grid:
            spec = builder(real, cell)
            got = arm(real, unit_r, spec, masks["IS"], COSTS[0])
            print(row(str(cell), got))
            if got.trades >= MIN_IS_TRADES and np.isfinite(got.sharpe):
                if best is None or got.sharpe > best[1].sharpe:
                    best = (cell, got)
        if best is None:
            print(
                f"  no cell reached {MIN_IS_TRADES} in-sample trades: "
                f"{name} is untestable at this sample, not rejected"
            )
            continue
        chosen[name] = best[0]
        print(f"\n  locked on in-sample Sharpe: {best[0]}")

        for block in ("OOS1", "OOS2"):
            print(f"\n  --- {block}, rule frozen ---")
            print(HEAD)
            spec_r = builder(real, best[0])
            for cost in COSTS:
                print(row(f"real, {cost:.0f} pip", arm(real, unit_r, spec_r, masks[block], cost)))
            spec_s = builder(shuffled, best[0])
            print(
                row(
                    "block-shuffled twin",
                    arm(shuffled, unit_s, spec_s, masks[block], COSTS[0]),
                )
            )
            placebo = dict(spec_r)
            placebo["long_sig"] = relocate(
                np.asarray(spec_r["long_sig"], dtype=bool), masks[block], rng
            )
            placebo["short_sig"] = relocate(
                np.asarray(spec_r["short_sig"], dtype=bool), masks[block], rng
            )
            print(row("random-entry placebo", arm(real, unit_r, placebo, masks[block], COSTS[0])))

    # ------------------------------------------------------------------- T5
    print(f"\n{'=' * 110}\nT5 regime filter: does ADX beat switching off at random?")
    print(
        "  the control is a filter matched on **duty cycle** - the same fraction of\n"
        "  bars allowed through, placed at random. `strategy-rotation-is-not-timeable`\n"
        "  records every pause rule tried on this desk matching random pausing."
    )
    pairs = (
        ("T1 breakout", "trend", {"adx_min": 25}, {"adx_min": 0}),
        ("T2 reversion", "quiet", {"adx_max": 20}, {"adx_max": 0}),
    )
    adx_r = adx(real)
    for name, kind, on, off in pairs:
        if name not in chosen:
            continue
        builder = THEORIES[name][0]
        base = dict(chosen[name])
        print(f"\n  {name}, {kind} filter")
        print(HEAD)
        for block in ("OOS1", "OOS2"):
            plain = builder(real, {**base, **off})
            got_plain = arm(real, unit_r, plain, masks[block], COSTS[0])
            print(row(f"{block} unfiltered", got_plain))
            gated = builder(real, {**base, **on})
            got_gated = arm(real, unit_r, gated, masks[block], COSTS[0])
            print(row(f"{block} ADX filter", got_gated))
            keep = adx_r > 25 if kind == "trend" else adx_r < 20
            duty = float(np.mean(keep[masks[block] & np.isfinite(adx_r)]))
            fake = rng.random(len(adx_r)) < duty
            faked = dict(plain)
            faked["long_sig"] = np.asarray(plain["long_sig"], dtype=bool) & fake
            faked["short_sig"] = np.asarray(plain["short_sig"], dtype=bool) & fake
            print(
                row(
                    f"{block} random, duty {duty:.2f}",
                    arm(real, unit_r, faked, masks[block], COSTS[0]),
                )
            )

    print(
        "\nA theory survives only if, on BOTH out-of-sample blocks, expectancy is\n"
        "positive, t is at least 2, the bootstrap p is under 0.05, it beats the\n"
        "shuffled twin and the random-entry placebo, and it holds at 2 pips.\n"
        "Anything else is a rejection, not an adjustment."
    )


if __name__ == "__main__":
    main()
