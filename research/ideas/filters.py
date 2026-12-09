"""Which filters actually separate winning crossover trades from losing ones.

A rule and its filters are different objects. The 4h EMA 10/20 crossover loses
-8.4% over eight years on EURUSD, and the question is not whether it can be
made profitable by trading less - a coin that refuses the same fraction does
that - but whether any filter **separates** winners from losers.

## The instrument

PnL is a bad instrument here: at 558 trades over eight years, one trade moves
the answer more than the whole effect. Separation is far cheaper to measure.
For each filter, over the same base trades:

    keep_win  = fraction of profitable trades the filter keeps
    keep_lose = fraction of losing trades the filter keeps
    lift      = keep_win - keep_lose

**A coin keeps winners and losers at the same rate, so its lift is zero
whatever its keep rate.** That makes `lift` the only number that cannot be
bought by simply trading less, and it is what every filter below is ranked on.
A useful filter cuts 30-50% of losers while keeping 70%+ of winners; one that
cuts 80% of everything is fitting noise, not filtering it.

Confidence comes from a permutation null: the filter's own mask is reshuffled
across trades 2,000 times, which preserves its keep rate exactly and destroys
only its alignment with outcomes. `p` is the share of shuffles reaching the
observed lift.

## Why this runs outside Nautilus

The base trades are simulated directly from the bars, which makes every filter
a mask over one fixed trade list rather than a separate backtest. The filters
are then compared on identical trades, and the whole study is one pass instead
of one engine run per filter. Cost is charged per trade from the catalogue
quotes, in R.
"""

from __future__ import annotations

import math

import numpy as np
from nautilus_trader.persistence.catalog import ParquetDataCatalog

import pandas as pd
from nautilus_trader.indicators.trend import Swings

from till_infinity.indicators.trend import curve
from till_infinity.indicators.candles import Bar as Ohlc

CATALOGUE = "/home/ose/till-data/ema-eurusd"
SHUFFLES = 2_000


def ema(values: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(values)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev = np.concatenate([[close[0]], close[:-1]])
    return np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))


def swings(high: np.ndarray, low: np.ndarray, period: int) -> tuple[np.ndarray, np.ndarray]:
    """Nautilus's `Swings`, as `(direction, changed)` arrays.

    **A swing is confirmed late by construction** - the extreme is identified
    only once `period` bars have passed without exceeding it - so the only bar
    a rule may act on is the one where `changed` is true, not the swing bar
    itself. `since_high`/`since_low` is that lag, and acting on the extreme
    would be reading a price the rule could not have known was an extreme.

    The timestamp is held constant: it feeds only `high_datetime` and
    `low_datetime`, which nothing here reads, and building one Timestamp per
    bar dominates the run on 600,000 bars.
    """
    one = Swings(period)
    when = pd.Timestamp("2020-01-01", tz="UTC")
    direction = np.zeros(len(high))
    changed = np.zeros(len(high), dtype=bool)
    for i in range(len(high)):
        one.update_raw(float(high[i]), float(low[i]), when)
        direction[i] = one.direction
        changed[i] = bool(one.changed)
    return direction, changed


def rolling(values: np.ndarray, span: int) -> tuple[np.ndarray, np.ndarray]:
    """Trailing mean and population sd over `span` bars, ending at each bar."""
    mean = np.full(len(values), np.nan)
    sd = np.full(len(values), np.nan)
    csum = np.concatenate([[0.0], np.cumsum(values)])
    csq = np.concatenate([[0.0], np.cumsum(values * values)])
    for i in range(span - 1, len(values)):
        lo = i - span + 1
        m = (csum[i + 1] - csum[lo]) / span
        var = max((csq[i + 1] - csq[lo]) / span - m * m, 0.0)
        mean[i] = m
        sd[i] = math.sqrt(var)
    return mean, sd


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, span: int = 14) -> np.ndarray:
    """Wilder's ADX. A trendiness reading that says nothing about direction."""
    up = np.diff(high, prepend=high[0])
    down = -np.diff(low, prepend=low[0])
    plus = np.where((up > down) & (up > 0), up, 0.0)
    minus = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(high, low, close)
    atr = ema(tr, span)
    safe = np.where(atr > 0, atr, np.inf)
    di_plus = 100.0 * ema(plus, span) / safe
    di_minus = 100.0 * ema(minus, span) / safe
    total = di_plus + di_minus
    dx = 100.0 * np.abs(di_plus - di_minus) / np.where(total > 0, total, np.inf)
    return ema(dx, span)


def load(spec: str) -> dict[str, np.ndarray]:
    bars = ParquetDataCatalog(CATALOGUE).bars(bar_types=[f"EURUSD.MT5-{spec}"])
    return {
        "open": np.array([float(b.open) for b in bars]),
        "high": np.array([float(b.high) for b in bars]),
        "low": np.array([float(b.low) for b in bars]),
        "close": np.array([float(b.close) for b in bars]),
        "ts": np.array([b.ts_event for b in bars], dtype=np.int64),
    }


def spread_in_r(spec: str, atr: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Round-trip spread per bar, in R, from the catalogue quotes."""
    quotes = ParquetDataCatalog(CATALOGUE).quote_ticks(instrument_ids=["EUR/USD.MT5"])
    rel = np.array(
        [
            (float(q.ask_price) - float(q.bid_price))
            / ((float(q.ask_price) + float(q.bid_price)) / 2.0)
            for q in quotes[: min(len(quotes), 20_000)]
        ]
    )
    typical = float(np.median(rel[rel > 0])) if (rel > 0).any() else 1e-4
    unit = atr / close
    return np.where(unit > 0, typical / unit, np.inf)


def trades(
    data: dict,
    fast: int,
    slow: int,
    atr_span: int,
    curve_span: int,
    rule: str = "cross",
    lean: bool = False,
    delay: int = 0,
    band_span: int | None = None,
    band_k: float | None = None,
) -> list[dict]:
    """Base trades for one rule, each with every filter input at entry.

    Four rules, because the stack describes three separate ideas and only the
    first has ever been given an entry of its own:

    * `cross` - the golden/death crossing of `fast` over `slow`. Always in the
      market, flipping on every crossing.
    * `macro` - the 200 EMA as a bias on its own: long while price is above it,
      short while below. One trade per regime.
    * `pullback` - the 50 EMA as a **trigger**, not a veto. In the bias the 200
      EMA sets, enter when price comes back to within `NEAR` ATR of the 50 EMA,
      and exit when it extends past `FAR` ATR or the bias flips. This is the
      rule the stack actually describes, and it re-enters on each pullback
      rather than holding one position per regime.
    * `stack` - `pullback` with both EMAs required to slope with the trade.

    The exit is the rule's own, so trades are comparable across rules only in R
    per trade and in separation, never in trade count.
    """
    NEAR, FAR = 0.25, 2.0
    #: Bands: how many sd out to fade, and the period, for `bb*` rules.
    BAND_K = 2.0 if band_k is None else float(band_k)
    BAND_SPAN = (10 if "10" in rule else 20) if band_span is None else int(band_span)
    #: Where a fade takes profit. `mid` is fair value, which is a ~2 sd move;
    #: `far` holds for the opposite band, a ~4 sd traverse. The breakeven win
    #: rate is `L / (W + L)`, so a larger target is only worth it if the win
    #: grows faster than the win rate falls.
    BAND_TARGET = BAND_K if rule.endswith("far") else 0.0
    close, high, low = data["close"], data["high"], data["low"]
    quick, steady = ema(close, fast), ema(close, slow)
    big = ema(close, 200)
    mid = ema(close, 50)
    atr = ema(true_range(high, low, close), atr_span)
    cost = spread_in_r(None, atr, close)
    logged = np.log(close)
    hours = ((data["ts"] // 1_000_000_000) % 86_400) // 3_600

    if rule.startswith("swing"):
        swing_dir, swing_turn = swings(high, low, int(rule[5:] or 5))
    else:
        swing_dir = swing_turn = np.zeros(len(close))

    band_mid, band_sd = rolling(close, BAND_SPAN)
    if rule.startswith("zret"):
        # Bollinger divides by the dispersion of the *level*, which grows with
        # the trend it is trying to fade. This divides by the dispersion of
        # one-bar *returns*, scaled to the window, which is the stat-arb
        # normaliser and is a genuinely different statistic rather than a
        # relabelling of the same one.
        step = np.diff(np.log(close), prepend=np.log(close[0]))
        _, step_sd = rolling(step, BAND_SPAN)
        scale = step_sd * math.sqrt(BAND_SPAN) * close
        zed = np.where(scale > 0, (close - band_mid) / np.where(scale > 0, scale, 1.0), 0.0)
    else:
        zed = np.where(
            band_sd > 0, (close - band_mid) / np.where(band_sd > 0, band_sd, 1.0), 0.0
        )
    trend = adx(high, low, close, 14)
    atr_slow = ema(atr, 50)

    span = 10
    slope_q = np.concatenate([np.zeros(span), (quick[span:] - quick[:-span]) / span])
    slope_s = np.concatenate([np.zeros(span), (steady[span:] - steady[:-span]) / span])
    slope_big = np.concatenate([np.zeros(span), (big[span:] - big[:-span]) / span])

    # Curve readings, on the log axis, over the trailing window.
    r2 = np.zeros(len(close))
    turn = np.full(len(close), np.nan)
    shaped = (
        []
        if lean
        else [
            Ohlc(
                open=math.log(o), high=math.log(h), low=math.log(lo),
                close=math.log(c), time=float(i),
            )
            for i, (o, h, lo, c) in enumerate(zip(data["open"], high, low, close, strict=True))
        ]
    )
    for i in range(curve_span if not lean else len(close), len(close)):
        got = curve(shaped[i - curve_span + 1 : i + 1], span=curve_span, degree=2)
        if got is None:
            continue
        r2[i] = got.r2
        found = got.turning
        if found is not None:
            turn[i] = found - (curve_span - 1)

    # trailing ATR percentile, so the volatility filter uses no future bars
    unit = atr / close
    pct = np.zeros(len(close))
    window = 250
    for i in range(window if not lean else len(close), len(close)):
        past = unit[i - window : i]
        pct[i] = float((past < unit[i]).mean())

    # **A decision taken on bar i cannot be filled at bar i's close**: that
    # close is an input to the decision. With `delay=1` every fill is the next
    # bar's close, which is the earliest price a live rule could actually get.
    # For a rule that fades an extreme close, being filled *at* that extreme is
    # how a backtest harvests the bar's own noise and calls it reversion.
    fill = np.concatenate([logged[delay:], np.full(delay, np.nan)]) if delay else logged

    crossing = np.where(quick >= steady, 1.0, -1.0)
    bias = np.where(close > big, 1.0, -1.0)
    gap = np.abs(close - mid) / np.where(atr > 0, atr, np.inf)
    out: list[dict] = []
    start = max(slow, 200, atr_span, curve_span, window) + span
    held: dict | None = None

    def shut(i: int) -> None:
        nonlocal held
        if held is None:
            return
        if not np.isfinite(fill[i]):
            held = None
            return
        held["gross"] = held["side"] * (fill[i] - held["entry"]) / held["unit"]
        held["r"] = held["gross"] - held["cost"]
        held["bars"] = i - held["i"]
        out.append(held)
        held = None

    for i in range(start, len(close)):
        if rule.startswith("swing"):
            # Fade the swing that just ended: take the new swing's direction.
            side = swing_dir[i] if swing_dir[i] != 0 else 1.0
        elif rule == "cross":
            side = crossing[i]
        elif rule.startswith(("bb", "zret")):
            # Fade the stretch: short the upper band, long the lower.
            side = -1.0 if zed[i] > 0 else 1.0
        else:
            side = bias[i]

        if held is not None:
            if rule.startswith("swing"):
                if swing_turn[i] and side != held["side"]:
                    shut(i)
            elif rule.startswith(("bb", "zret")):
                # Target reached, or the stretch doubled **against** us. The
                # stop has to be one-sided: `abs(zed) > 2K` would also fire on
                # a long that ran all the way to the far band, booking the best
                # outcome as if it were the worst.
                here = held["side"] * zed[i]
                if here >= BAND_TARGET or here <= -2.0 * BAND_K:
                    shut(i)
            elif rule in ("cross", "macro"):
                if side != held["side"]:
                    shut(i)
            else:
                if side != held["side"] or gap[i] > FAR:
                    shut(i)

        if held is None:
            if not np.isfinite(cost[i]) or unit[i] <= 0:
                continue
            aligned = slope_q[i] * side > 0 and slope_s[i] * side > 0
            if rule.startswith("swing"):
                ready = bool(swing_turn[i])
            elif rule == "cross":
                ready = side != crossing[i - 1]
            elif rule == "macro":
                ready = side != bias[i - 1]
            elif rule.startswith(("bb", "zret")):
                ready = abs(zed[i]) >= BAND_K and abs(zed[i - 1]) < BAND_K
            elif rule == "pullback":
                ready = gap[i] <= NEAR and gap[i - 1] > NEAR
            else:
                ready = gap[i] <= NEAR and gap[i - 1] > NEAR and aligned
            if not ready:
                continue
            if not np.isfinite(fill[i]):
                continue
            held = {
                "side": side,
                "entry": fill[i],
                "unit": unit[i],
                "cost": cost[i],
                "i": i,
                "macro": side * np.sign(close[i] - big[i]),
                "pullback": abs(close[i] - mid[i]) / atr[i],
                "align": 1.0 if aligned else 0.0,
                "macro_slope": side * np.sign(slope_big[i]),
                "r2": r2[i],
                "turn": turn[i],
                "volpct": pct[i],
                "hour": hours[i],
                "adx": trend[i],
                "atr_vs_slow": atr[i] / atr_slow[i] if atr_slow[i] > 0 else 0.0,
                "cost_r": cost[i],
            }
    return out


FILTERS: dict[str, callable] = {
    "macro bias (price vs 200)": lambda t: t["macro"] > 0,
    "macro slope (200 rising with)": lambda t: t["macro_slope"] > 0,
    "slopes aligned (50 and 200)": lambda t: t["align"] > 0,
    "pullback near 50 (<1 atr)": lambda t: t["pullback"] < 1.0,
    "extended from 50 (>1 atr)": lambda t: t["pullback"] >= 1.0,
    "fit quality r2 > 0.5": lambda t: t["r2"] > 0.5,
    "fit quality r2 > 0.7": lambda t: t["r2"] > 0.7,
    "no imminent turn (|t|>5)": lambda t: not (
        isinstance(t["turn"], float) and math.isfinite(t["turn"]) and abs(t["turn"]) <= 5
    ),
    "vol in middle band (20-80)": lambda t: 0.2 <= t["volpct"] <= 0.8,
    "vol high (>60 pct)": lambda t: t["volpct"] > 0.6,
    "vol low (<40 pct)": lambda t: t["volpct"] < 0.4,
    "london/ny hours (12-17)": lambda t: 12 <= t["hour"] <= 17,
    "macro + aligned": lambda t: t["macro"] > 0 and t["align"] > 0,
    # Session windows, in UTC. The claim was given in WAT, which is UTC+1:
    # London open 08-12 WAT is 07-11 UTC, the overlap 13-17 WAT is 12-16 UTC.
    "london open (07-11 utc)": lambda t: 7 <= t["hour"] <= 11,
    "london/ny overlap (12-16)": lambda t: 12 <= t["hour"] <= 16,
    "either session": lambda t: 7 <= t["hour"] <= 16,
    "not asian (skip 22-06)": lambda t: not (t["hour"] >= 22 or t["hour"] <= 6),
    "adx(14) > 22 (trending)": lambda t: t["adx"] > 22.0,
    "adx(14) > 30 (strong)": lambda t: t["adx"] > 30.0,
    "adx(14) < 20 (ranging)": lambda t: t["adx"] < 20.0,
    "atr above its 50 ma": lambda t: t["atr_vs_slow"] > 1.0,
    "spread < 10% of atr": lambda t: t["cost_r"] < 0.10,
    "spread < 5% of atr": lambda t: t["cost_r"] < 0.05,
}


def judge(rows: list[dict], mask: np.ndarray, rng: np.random.Generator) -> dict:
    r = np.array([t["r"] for t in rows])
    win = r > 0
    kept_win = float(mask[win].mean()) if win.any() else float("nan")
    kept_lose = float(mask[~win].mean()) if (~win).any() else float("nan")
    lift = kept_win - kept_lose
    # Permutation null: same keep rate, alignment destroyed.
    taken = int(mask.sum())
    # Mean R of the kept trades, not the sum: a sum rises with the keep rate
    # on its own, and under a random mask of the same size the expectation of
    # the mean is just the overall mean. This is the size instrument that
    # `lift` cannot see - `pullback near 50` has the worst lift on the board
    # and one of the best mean R, because the winners it keeps are larger.
    each = float(r[mask].mean()) if taken else float("nan")
    hits = 0
    size_hits = 0
    if 0 < taken < len(mask):
        for _ in range(SHUFFLES):
            shot = rng.permutation(mask)
            got = float(shot[win].mean()) - float(shot[~win].mean())
            if got >= lift:
                hits += 1
            if float(r[shot].mean()) >= each:
                size_hits += 1
        p = hits / SHUFFLES
        p_size = size_hits / SHUFFLES
    else:
        p = float("nan")
        p_size = float("nan")
    return {
        "kept": taken,
        "rate": taken / len(mask),
        "keep_win": kept_win,
        "keep_lose": kept_lose,
        "lift": lift,
        "p": p,
        "sumR": float(r[mask].sum()),
        "eachR": each,
        "p_size": p_size,
    }


def compare(data: dict, fast: int, slow: int) -> None:
    """Every rule on its own, with the matched coin beside it."""
    rng = np.random.default_rng(5)
    print(
        f"\n{'rule':12s}{'trades':>8s}{'winners':>9s}{'win rate':>10s}"
        f"{'sum R':>9s}{'R/trade':>9s}   {'coin R/trade (8 seeds)':>24s}"
    )
    for rule in ("cross", "macro", "pullback", "stack", "bb10", "bb20"):
        rows = trades(data, fast, slow, 14, 40, rule=rule)
        if len(rows) < 10:
            print(f"{rule:12s}{len(rows):>8d}   too few trades to judge")
            continue
        r = np.array([t["r"] for t in rows])
        each = r.mean()
        # A coin taking the same share of this rule's own trades.
        keep = 0.5
        draws = []
        for seed in range(8):
            shot = np.random.default_rng(seed).random(len(r)) < keep
            if shot.any():
                draws.append(float(r[shot].mean()))
        spread = f"{np.mean(draws):+.3f} sd {np.std(draws):.3f}"
        print(
            f"{rule:12s}{len(rows):>8d}{int((r > 0).sum()):>9d}{(r > 0).mean():>10.3f}"
            f"{r.sum():>+9.1f}{each:>+9.3f}   {spread:>24s}"
        )


def across_clocks() -> None:
    """Is EURUSD mean-reverting intraday, and does it survive the spread?

    **Gross and net are reported separately on purpose.** Mean reversion can be
    real in the price and still unreachable: the same spread is a far larger
    fraction of a 5m range than a 4h one, so a thesis about the market and a
    thesis about a tradable rule are different claims and the gap between these
    two columns is which one is being made.
    """
    print("\n########## mean reversion across the clocks ##########")
    print(
        f"{'clock':6s}{'rule':14s}{'trades':>8s}{'win':>7s}{'needs':>7s}"
        f"{'meanW':>8s}{'meanL':>8s}{'net R/t':>9s}{'held':>6s}"
    )
    for spec, label in (
        ("5-MINUTE-LAST-EXTERNAL", "5m"),
        ("15-MINUTE-LAST-EXTERNAL", "15m"),
        ("1-HOUR-LAST-EXTERNAL", "1h"),
        ("4-HOUR-LAST-EXTERNAL", "4h"),
    ):
        data = load(spec)
        for rule in ("bb20", "bb20far", "bb10far"):
          for delay in (0, 1):
            rows = trades(data, 10, 20, 14, 40, rule=rule, lean=True, delay=delay)
            if len(rows) < 30:
                print(f"{label:6s}{rule:8s}{len(rows):>8d}   too few")
                continue
            net = np.array([t["r"] for t in rows])
            gross = np.array([t["gross"] for t in rows])
            cost = np.array([t["cost"] for t in rows])
            bars = np.array([t["bars"] for t in rows])
            draws = []
            for seed in range(8):
                shot = np.random.default_rng(seed).random(len(net)) < 0.5
                if shot.any():
                    draws.append(float(net[shot].mean()))
            wins = net[net > 0]
            losses = net[net <= 0]
            meanw = wins.mean() if len(wins) else 0.0
            meanl = -losses.mean() if len(losses) else 0.0
            # The win rate this payoff needs to break even: L / (W + L).
            needs = meanl / (meanw + meanl) if (meanw + meanl) > 0 else float("nan")
            tag = f"{rule}{'' if delay else ' @close'}"
            print(
                f"{label:6s}{tag:14s}{len(rows):>8d}{(net > 0).mean():>7.3f}{needs:>7.3f}"
                f"{meanw:>+8.3f}{-meanl:>+8.3f}{net.mean():>+9.3f}{bars.mean():>6.1f}"
            )


def band_sweep() -> None:
    """The recommended band settings, on the mean, with next-bar fills.

    **Read the shape, not the best cell.** A real parameter dependence is
    smooth: neighbouring settings agree, and the surface has a direction. A
    spiky surface whose maximum moves when the clock changes is a search
    finding the best noise, and this grid is small enough that its single best
    number means nothing on its own.
    """
    print("\n########## band settings, next-bar fills ##########")
    grid = {
        "5m": [(10, 1.5), (10, 2.0), (14, 1.5), (14, 2.0), (20, 2.0)],
        "15m": [(20, 2.0), (20, 2.2), (20, 2.5), (10, 2.0)],
        "1h": [(20, 2.0), (20, 2.2), (20, 2.5), (10, 2.0)],
        "4h": [(20, 2.0), (20, 2.5), (50, 2.0), (50, 2.5)],
    }
    specs = {
        "5m": "5-MINUTE-LAST-EXTERNAL",
        "15m": "15-MINUTE-LAST-EXTERNAL",
        "1h": "1-HOUR-LAST-EXTERNAL",
        "4h": "4-HOUR-LAST-EXTERNAL",
    }
    print(
        f"{'clock':6s}{'span':>5s}{'sd':>5s}{'target':>8s}{'trades':>8s}"
        f"{'win':>7s}{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
    )
    for label, cells in grid.items():
        data = load(specs[label])
        for span, k in cells:
            for target in ("mid", "far"):
                rule = "bb20far" if target == "far" else "bb20"
                rows = trades(
                    data, 10, 20, 14, 40, rule=rule, lean=True, delay=1,
                    band_span=span, band_k=k,
                )
                if len(rows) < 50:
                    print(f"{label:6s}{span:>5d}{k:>5.1f}{target:>8s}{len(rows):>8d}   too few")
                    continue
                net = np.array([t["r"] for t in rows])
                wins, losses = net[net > 0], net[net <= 0]
                mw = wins.mean() if len(wins) else 0.0
                ml = -losses.mean() if len(losses) else 0.0
                needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
                se = net.std(ddof=1) / math.sqrt(len(net))
                print(
                    f"{label:6s}{span:>5d}{k:>5.1f}{target:>8s}{len(rows):>8d}"
                    f"{(net > 0).mean():>7.3f}{needs:>7.3f}{net.mean():>+9.3f}"
                    f"{se:>7.3f}{net.mean() / se if se > 0 else 0:>6.1f}"
                )


def swing_sweep() -> None:
    """Nautilus `Swings` as a fade, on the same instruments as the bands."""
    print("\n########## Swings as mean reversion, next-bar fills ##########")
    specs = {
        "15m": "15-MINUTE-LAST-EXTERNAL",
        "1h": "1-HOUR-LAST-EXTERNAL",
        "4h": "4-HOUR-LAST-EXTERNAL",
    }
    print(
        f"{'clock':6s}{'period':>7s}{'trades':>8s}{'win':>7s}{'needs':>7s}"
        f"{'meanW':>8s}{'meanL':>8s}{'net R/t':>9s}{'se':>7s}{'t':>6s}{'held':>6s}"
    )
    for label, spec in specs.items():
        data = load(spec)
        for period in (3, 5, 10, 20):
            rows = trades(
                data, 10, 20, 14, 40, rule=f"swing{period}", lean=True, delay=1
            )
            if len(rows) < 50:
                print(f"{label:6s}{period:>7d}{len(rows):>8d}   too few")
                continue
            net = np.array([t["r"] for t in rows])
            bars = np.array([t["bars"] for t in rows])
            wins, losses = net[net > 0], net[net <= 0]
            mw = wins.mean() if len(wins) else 0.0
            ml = -losses.mean() if len(losses) else 0.0
            needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
            se = net.std(ddof=1) / math.sqrt(len(net))
            print(
                f"{label:6s}{period:>7d}{len(rows):>8d}{(net > 0).mean():>7.3f}"
                f"{needs:>7.3f}{mw:>+8.3f}{-ml:>+8.3f}{net.mean():>+9.3f}"
                f"{se:>7.3f}{net.mean() / se if se > 0 else 0:>6.1f}{bars.mean():>6.1f}"
            )


def band_by_regime() -> None:
    """Does ADX decide whether a band touch reverts or walks?

    The claim: below ADX 20 an outer-band touch is a reliable fade, above 25
    price hugs the band and the fade becomes consecutive losses. Both halves
    are directional predictions about the *same* trades, which makes this one
    of the few claims here that can be checked without a new rule - the base
    trades are fixed and only the split changes.

    Reported on net R per trade with a standard error, so a regime with few
    trades cannot win on a mean alone.
    """
    print("\n########## band fades by ADX regime, next-bar fills ##########")
    specs = {
        "5m": "5-MINUTE-LAST-EXTERNAL",
        "15m": "15-MINUTE-LAST-EXTERNAL",
        "1h": "1-HOUR-LAST-EXTERNAL",
        "4h": "4-HOUR-LAST-EXTERNAL",
    }
    cuts = (("adx < 20", 0.0, 20.0), ("20-25", 20.0, 25.0), ("adx > 25", 25.0, 1e9))
    print(
        f"{'clock':6s}{'rule':9s}{'regime':10s}{'trades':>8s}{'win':>7s}"
        f"{'needs':>7s}{'net R/t':>9s}{'se':>7s}{'t':>6s}"
    )
    for label, spec in specs.items():
        data = load(spec)
        for rule in ("bb20", "bb20far"):
            rows = trades(data, 10, 20, 14, 40, rule=rule, lean=True, delay=1)
            if len(rows) < 100:
                continue
            for name, lo, hi in cuts:
                part = [t for t in rows if lo <= t["adx"] < hi]
                if len(part) < 50:
                    print(f"{label:6s}{rule:9s}{name:10s}{len(part):>8d}   too few")
                    continue
                net = np.array([t["r"] for t in part])
                wins, losses = net[net > 0], net[net <= 0]
                mw = wins.mean() if len(wins) else 0.0
                ml = -losses.mean() if len(losses) else 0.0
                needs = ml / (mw + ml) if (mw + ml) > 0 else float("nan")
                se = net.std(ddof=1) / math.sqrt(len(net))
                print(
                    f"{label:6s}{rule:9s}{name:10s}{len(part):>8d}"
                    f"{(net > 0).mean():>7.3f}{needs:>7.3f}{net.mean():>+9.3f}"
                    f"{se:>7.3f}{net.mean() / se if se > 0 else 0:>6.1f}"
                )


def main() -> None:
    across_clocks()
    band_sweep()
    swing_sweep()
    band_by_regime()
    for spec, fast, slow in (("4-HOUR-LAST-EXTERNAL", 10, 20), ("4-HOUR-LAST-EXTERNAL", 50, 200)):
        data = load(spec)
        print(f"\n########## EURUSD {spec.split('-LAST')[0]} EMA {fast}/{slow} ##########")
        compare(data, fast, slow)
        for base in ("cross", "bb20"):
            battery(data, fast, slow, base)


def battery(data: dict, fast: int, slow: int, base: str) -> None:
        rows = trades(data, fast, slow, 14, 40, rule=base)
        r = np.array([t["r"] for t in rows])
        rng = np.random.default_rng(5)
        print(f"\n=== base rule: {base} (EMA {fast}/{slow}) ===")
        print(f"base: {len(rows)} trades, {int((r > 0).sum())} winners, sum R {r.sum():+.1f}")
        print(
            f"{'filter':30s}{'kept':>6s}{'rate':>7s}{'keepW':>7s}{'keepL':>7s}"
            f"{'lift':>8s}{'p':>7s}{'R/trade':>9s}{'p_size':>8s}"
        )
        scored = []
        for name, test in FILTERS.items():
            mask = np.array([bool(test(t)) for t in rows])
            got = judge(rows, mask, rng)
            scored.append((got["eachR"], name, got))
        for _, name, got in sorted(scored, reverse=True):
            print(
                f"{name:30s}{got['kept']:>6d}{got['rate']:>7.2f}{got['keep_win']:>7.2f}"
                f"{got['keep_lose']:>7.2f}{got['lift']:>+8.3f}{got['p']:>7.3f}"
                f"{got['eachR']:>+9.3f}{got['p_size']:>8.3f}"
            )


if __name__ == "__main__":
    main()
