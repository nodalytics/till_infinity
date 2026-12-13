"""The overnight swap a position pays for being held across the rollover.

`research/docs/carry.md` measured what the broker charges to hold: about the interbank
differential plus a markup on FX, and on the 24/7 synthetics an annual rate on **both** sides -
Boom 1000 36% a year, about 10 bps a night, Crash 1000 about 5. A trade planned to hold across the
17:00 New York rollover pays it, and neither spread gate sees it. `expected` prices it for the
risk check, over the strategy's planned hold, from the broker's own symbol info:

  swap_mode 1  points: a night costs `-swap * point` in price (EURUSD long -11.42, Range Break 100
               -30 on both sides)
  swap_mode 5  annual interest % of the current price: a night costs `-price * swap / 100 / 365`
               (every Deriv index and crypto on this broker)

Nights are the 17:00 New York rollovers the hold crosses. The one on the broker's triple day
(`swap_rollover3days`, Wednesday for FX) is charged three times, and a market that shuts at the
weekend is not charged for Saturday or Sunday. Whether it shuts is `rolls_weekend`, and it is a
fact about the market: a 24/7 feed that names a triple day is still charged nine nights a week,
and reading the triple day as the answer charged it seven. Where the broker's symbol
info carries no swap, the Deriv table below - measured from this broker on 2026-09-30 - stands in.
A negative swap is a cost; a positive one, a credit, is not counted as a reason to trade.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from ..facts.models import Side

NEW_YORK = ZoneInfo("America/New_York")
ROLLOVER = time(17, 0)
POINTS, INTEREST = 1, 5
DAYS_A_YEAR = 365.0
NO_TRIPLE = 7

#: `(long, short, mode)` for Deriv indices when the broker's symbol info carries no swap. Read from
#: the broker's symbol info on 2026-09-30; all roll every night (no triple day).
DERIV_FALLBACK: dict[str, tuple[float, float, int]] = {
    "boom_1000_index": (-36.0, -36.0, INTEREST),
    "crash_1000_index": (-18.0, -18.0, INTEREST),
    "volatility_75_index": (-7.5, -7.5, INTEREST),
    "volatility_10_index": (-1.0, -1.0, INTEREST),
    "jump_50_index": (-7.0, -7.0, INTEREST),
    "step_index": (-1.0, -1.0, INTEREST),
    "range_break_100_index": (-30.0, -30.0, POINTS),
}


#: Feeds the venue publishes as trading every day of the week, from its own market pages on
#: 2026-12-13: all 37 crypto rows and every synthetic index, each "Sun 00:00 - Sat 24:00 GMT".
CONTINUOUS: frozenset[str] = frozenset(
    {
        "aavusd",
        "adausd",
        "algusd",
        "apeusd",
        "aptusd",
        "avausd",
        "batusd",
        "bchusd",
        "bnbusd",
        "btceth",
        "btcltc",
        "btcusd",
        "comusd",
        "dogusd",
        "dotusd",
        "dshusd",
        "etcusd",
        "ethusd",
        "filusd",
        "imxusd",
        "iotusd",
        "lnkusd",
        "ltcusd",
        "mlnusd",
        "neousd",
        "nerusd",
        "sanusd",
        "shbusd",
        "solusd",
        "truusd",
        "trxusd",
        "uniusd",
        "xlmusd",
        "xmrusd",
        "xrpusd",
        "xtzusd",
        "zecusd",
    }
)


#: The seven synthetic families, every one named "<family> <n> Index". **Both the family
#: and the `index` token are required**, so a real instrument that merely carries one of
#: these words - a volatility index on an exchange, `spx500`, `us_500` - is not swept in.
#: Checked against all 192 published instruments: no weekend feed missed, none claimed
#: that keeps exchange hours.
SYNTHETIC_FAMILIES: frozenset[str] = frozenset(
    {"boom", "crash", "drift", "jump", "range", "step", "volatility"}
)


def canon(feed: str) -> str:
    """A feed name as every table in this module is keyed.

    **A space and an underscore are the same character here, and that is a fix
    rather than a convenience.** The feed these functions are asked about comes
    from `venues/mt5/symbols.feed_of`, which keeps the spaces in a broker's name -
    `boom 1000 index` - while `DERIV_FALLBACK` and `CONTINUOUS` are written
    `boom_1000_index`. So the lookup asked for one and the table held the other,
    and **every synthetic fell through to unrated**: a 10 bps-a-night financing
    charge read as zero on the instruments that carry the highest one.

    `risk/scaling.overshoot_for` folds the two forms for the same reason and
    records what the same mismatch already cost in the stop-overshoot book.
    """
    return feed.strip().lower().replace(" ", "_")


def rolls_weekend(feed: str, triple_day: int) -> bool:
    """Whether this symbol is charged a rollover on Saturday and Sunday.

    **A property of the market, not of whether the broker named a triple day.**
    Reading `swap_rollover3days != 7` as "closes at the weekend" under-charges a
    24/7 symbol that declares one: seven nights a week instead of nine, 29% light.
    """
    # Through `canon`, or a space-spelled name is one token and no family matches.
    key = canon(feed)
    tokens = key.split("_")
    return (
        triple_day == NO_TRIPLE
        or key in CONTINUOUS
        or (tokens[0] in SYNTHETIC_FAMILIES and "index" in tokens)
    )


def _mt5_weekday(day: datetime) -> int:
    """MetaTrader numbers weekdays from Sunday = 0; Python from Monday = 0."""
    return (day.weekday() + 1) % 7


def nights(start: float, hold_s: float, triple_day: int, *, weekend: bool | None = None) -> float:
    """Swap nights charged over `[start, start + hold_s]`, counting the triple day three times.

    `weekend` is whether Saturday and Sunday are charged. `None` means the caller does not know,
    and falls back to the broker's triple day - which is an **unsound** proxy, so pass the fact.
    """
    if hold_s <= 0:
        return 0.0
    charges_weekend = triple_day == NO_TRIPLE if weekend is None else weekend
    end = start + hold_s
    local = datetime.fromtimestamp(start, UTC).astimezone(NEW_YORK)
    day = local.date()
    total = 0.0
    while True:
        at = datetime.combine(day, ROLLOVER, NEW_YORK)
        stamp = at.timestamp()
        if stamp > end:
            return total
        if stamp > start:
            weekday = _mt5_weekday(at)
            # Saturday is 6 and Sunday 0; Sunday 17:00 New York is the week's open.
            if charges_weekend or weekday not in (6, 0):
                total += 3.0 if weekday == triple_day else 1.0
        day += timedelta(days=1)


@runtime_checkable
class Financed(Protocol):
    """What pricing a hold needs off an instrument, and nothing else.

    **Named here because `SymbolSpec` moved to the venue and this could not
    follow it.** The class is MT5's `SymbolInfo` and belongs there; this module
    is reached by `risk/guard.py`, which may not import `venues` - risk
    applies across venues, so it cannot depend on one. Naming the five fields
    read here keeps both facts true, and is the third time this contract shape
    has resolved the same tension: `risk.guard.Conditions` for the desk's
    context, `risk.sizing.Sizable` for sizing, this for carry.

    The fields are MT5's words because they are the broker's own statement of
    its financing, and that is what `expected` is translating. A venue with a
    different encoding supplies an implementation that answers these, which is
    the venue's job and not this module's.
    """

    #: Price of one point, which `swap_mode` 1 is denominated in.
    point: float
    #: 1 for points, 5 for an annual interest percentage, -1 when unstated.
    swap_mode: int
    swap_long: float
    swap_short: float
    #: The weekday the rollover is charged three times, MetaTrader's 0=Sunday.
    swap_triple_day: int


def _terms(spec: Financed | None, feed: str) -> tuple[float, float, int, int] | None:
    if spec is not None and spec.swap_mode in (POINTS, INTEREST):
        return spec.swap_long, spec.swap_short, spec.swap_mode, spec.swap_triple_day
    got = DERIV_FALLBACK.get(canon(feed))
    if got is not None:
        return got[0], got[1], got[2], NO_TRIPLE
    return None


def expected(
    spec: Financed | None, feed: str, side: Side, price: float, start: float, hold_s: float
) -> float:
    """The swap cost, in price units, of holding one unit from `start` for `hold_s` seconds.

    Positive is a cost. Zero when the hold crosses no rollover, when nothing is known about the
    symbol's swap, or when the side is credited rather than charged.
    """
    terms = _terms(spec, feed)
    if terms is None or price <= 0:
        return 0.0
    long_, short, mode, triple = terms
    count = nights(start, hold_s, triple, weekend=rolls_weekend(feed, triple))
    if count <= 0:
        return 0.0
    rate = long_ if side is Side.BUY else short
    if mode == POINTS:
        point = spec.point if spec is not None else 0.1
        per_night = -rate * point
    else:
        per_night = -price * rate / 100.0 / DAYS_A_YEAR
    return max(0.0, per_night * count)
