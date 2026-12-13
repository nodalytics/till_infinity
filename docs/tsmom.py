"""What TSMOM 7/14/30 earns on this venue's crypto CFDs, against what it pays to hold.

    python docs/tsmom.py [.secrets/broker]

Reads the cached daily broker bars and the rule's own `Tsmom.read`, so the
signal measured here is the signal that trades. Prints the table in
`docs/tsmom.md`; every number there comes from one run of this.
"""

from __future__ import annotations

import csv
import gzip
import itertools
import math
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from till_infinity.strategies.tsmom import LOOKBACKS, Tsmom

#: Round trip in basis points, at the median close over each feed's whole
#: history, from the quotes this desk recorded on 2026-11-07. The stored
#: `spread` column is not used: it is in points and reads 2,460 bps on ETHUSD.
ROUND_TRIP_BPS = {"btcusd": 4.51, "ethusd": 6.70}

#: `swap_long` and `swap_short`, percent a year, `swap_mode` 5, **both sides
#: charged**. Read from the broker's own `symbol_info` on 2026-11-29 and
#: corroborated by `quant-research/research/docs/carrying-cost.md`, which
#: measured BTC at -20% from the deal history on 2026-09-20.
ANNUAL_SWAP_PCT = {"btcusd": 20.0, "ethusd": 15.0}

#: Rollovers charged a week. 7 is every night once; 9 adds the broker's
#: declared triple day (`swap_rollover3days` 1, Monday) on a feed that also
#: rolls at the weekend. Which of the two applies is unmeasured, so both run.
NIGHTS_A_WEEK = (7.0, 9.0)

DAYS_A_YEAR = 365.0


def load(broker: Path, feed: str) -> dict[int, tuple[float, float]]:
    with gzip.open(broker / f"{feed}_1d_broker.csv.gz", "rt") as handle:
        return {
            int(row["ts"]): (float(row["open"]), float(row["close"]))
            for row in csv.DictReader(handle)
        }


def mean(values) -> float:
    return sum(values) / len(values)


def stdev(values) -> float:
    average = mean(values)
    return math.sqrt(sum((v - average) ** 2 for v in values) / (len(values) - 1))


def runs(values) -> list[int]:
    """Length of each unbroken run, which is this rule's realised hold."""
    out, length = [], 1
    for before, after in itertools.pairwise(values):
        if before == after:
            length += 1
        else:
            out.append(length)
            length = 1
    out.append(length)
    return out


def arm(series, feeds, days):
    """The basket's daily return, and what the rule's own trading cost it.

    Turnover is `|held| + |wanted|` on every weight change, not `|difference|`:
    the rule closes its position and opens the new one, because a hand-built
    partial reduce was refused on 217 of 302 positions once.
    """
    per_day, exposure, holds, spread = {}, [], [], []
    for feed in feeds:
        closes = [series[feed][t][1] for t in days]
        opens = [series[feed][t][0] for t in days]
        weights, traded, held = [], 0.0, 0.0
        for i in range(max(LOOKBACKS), len(days) - 2):
            weight = Tsmom.read(closes[: i + 1])
            per_day.setdefault(days[i], []).append(weight * (opens[i + 2] / opens[i + 1] - 1.0))
            if weight != held:
                traded += abs(held) + abs(weight)
                held = weight
            weights.append(weight)
        exposure.extend(abs(w) for w in weights)
        holds.extend(runs([(w > 0) - (w < 0) for w in weights]))
        spread.append(traded / len(weights) * ROUND_TRIP_BPS[feed] / 2.0)
    stamps = sorted(per_day)
    return (
        [mean(per_day[d]) for d in stamps],
        mean(exposure),
        mean(holds),
        mean(spread),
    )


def nightly_bps(feeds, nights: float) -> float:
    """Financing a full unit of the basket pays a day, in basis points."""
    week = nights / 7.0
    return mean([ANNUAL_SWAP_PCT[f] / 100.0 / DAYS_A_YEAR * 1e4 * week for f in feeds])


def twin(series, feeds, days, block: int, seeds: int = 8):
    """The same detector on a block-shuffled market, which is the bar to beat."""
    out = []
    for seed in range(seeds):
        rng = random.Random(0xC0FFEE + seed)
        shuffled = {}
        for feed in feeds:
            opens = [series[feed][t][0] for t in days]
            steps = [math.log(b / a) for a, b in itertools.pairwise(opens)]
            blocks = [steps[i : i + block] for i in range(0, len(steps), block)]
            rng.shuffle(blocks)
            price, path = opens[0], [opens[0]]
            for step in [s for b in blocks for s in b][: len(steps)]:
                price *= math.exp(step)
                path.append(price)
            shuffled[feed] = {t: (path[i], path[i]) for i, t in enumerate(days)}
        out.append(mean(arm(shuffled, feeds, days)[0]) * 1e4)
    return mean(out), stdev(out), max(out)


def buy_and_hold(series, feeds, days):
    """The basket held long, which on a CFD pays financing on a full unit.

    The comparison the published claim loses on - its Sharpe is below the
    basket's own buy-and-hold - is a spread-only one. Long-only carries
    `|weight| = 1` where the rule carries 0.72, so the venue charges it more.
    """
    return [
        mean([series[f][days[i + 2]][0] / series[f][days[i + 1]][0] - 1.0 for f in feeds])
        for i in range(max(LOOKBACKS), len(days) - 2)
    ]


def report(series, feeds, days, *, control: bool) -> None:
    basket, exposure, hold, spread = arm(series, feeds, days)
    gross = mean(basket) * 1e4
    sd = stdev(basket) * 1e4
    n = len(basket)
    first, second = basket[: n // 2], basket[n // 2 :]
    print(
        f"\n## {'+'.join(feeds)}  {datetime.fromtimestamp(days[0], UTC).date()} to "
        f"{datetime.fromtimestamp(days[-1], UTC).date()}  ({n} basket-days)"
    )
    print(
        f"  gross           {gross:+7.2f} bps/day   t {gross / (sd / math.sqrt(n)):+.2f}   "
        f"sharpe {gross / sd * math.sqrt(DAYS_A_YEAR):.2f}"
    )
    print(
        f"  halves          {mean(first) * 1e4:+7.2f} (t "
        f"{mean(first) / (stdev(first) / math.sqrt(len(first))):+.2f})   "
        f"{mean(second) * 1e4:+7.2f} (t "
        f"{mean(second) / (stdev(second) / math.sqrt(len(second))):+.2f})"
    )
    print(
        f"  mean |weight| {exposure:.3f}   realised hold {hold:.2f} days   "
        f"edge a hold {gross * hold:+.0f} bps"
    )
    print(f"  spread          {-spread:+7.2f} bps/day")
    for nights in NIGHTS_A_WEEK:
        carry = nightly_bps(feeds, nights) * exposure
        net = gross - spread - carry
        t = net / (sd / math.sqrt(n))
        print(
            f"  financing, {nights:.0f}/week {-carry:+7.2f} bps/day   "
            f"net {net:+7.2f}   t {t:+.2f}   "
            f"sharpe {net / sd * math.sqrt(DAYS_A_YEAR):.2f}   "
            f"{carry / (gross - spread) * 100:.0f}% of the edge taken"
        )
    held = buy_and_hold(series, feeds, days)
    held_sd = stdev(held) * 1e4
    for nights in NIGHTS_A_WEEK:
        net = mean(held) * 1e4 - nightly_bps(feeds, nights)
        print(
            f"  buy and hold, {nights:.0f}/week  {mean(held) * 1e4:+7.2f} gross, "
            f"net {net:+7.2f}, sharpe {net / held_sd * math.sqrt(DAYS_A_YEAR):.2f}"
        )
    if control:
        average, spread_sd, best = twin(series, feeds, days, 7)
        print(
            f"  block-7 twin, 8 seeds: mean {average:+.2f}, sd {spread_sd:.2f}, "
            f"best {best:+.2f}; real sits {(gross - average) / spread_sd:+.1f} twin sd above"
        )


def main() -> None:
    broker = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".secrets/broker")
    feeds = sorted(ROUND_TRIP_BPS)
    series = {f: load(broker, f) for f in feeds}
    whole = sorted(set.intersection(*(set(s) for s in series.values())))
    for feed in feeds:
        rate = ANNUAL_SWAP_PCT[feed]
        print(f"{feed} pays {rate:.0f}% a year = {rate / 100 / DAYS_A_YEAR * 1e4:.2f} bps a night")
    for cut in ("", "2019-05-24", "2022-09-19"):
        days = whole
        if cut:
            edge = datetime.fromisoformat(cut).replace(tzinfo=UTC).timestamp()
            days = [t for t in whole if t >= edge]
        report(series, feeds, days, control=cut != "2022-09-19")
        if cut == "2019-05-24":
            for feed in feeds:
                report(series, [feed], days, control=False)


if __name__ == "__main__":
    main()
