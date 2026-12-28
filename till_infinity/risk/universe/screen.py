"""Which spot coins may be traded, and in what order.

Each filter names the first reason a coin fails, so a scan reads as a funnel. Survivors
rank by 24h turnover in dollars, highest first - what a spread and a fill scale with - and
never by recent return, a P&L-chasing score this desk measured as untimeable.
"""

from __future__ import annotations

import itertools
import math
import statistics
from dataclasses import dataclass, field

from ...utils.pairs import DOLLARS, HOME, QUOTES
from .markets import Daily, Listing, Ticker

#: Dollar-pegged and gold-pegged tokens: they do not move enough to trade.
PEGGED: frozenset[str] = frozenset(
    {
        "USDT", "USDC", "FDUSD", "TUSD", "DAI", "USDE", "USDS", "USD1", "USDG", "USDTB",
        "USDY", "PYUSD", "RLUSD", "XUSD", "USAT", "FRAX", "BUSD", "USDP", "USDD", "GUSD",
        "LUSD", "EURC", "EURI", "EURQ", "AEUR", "AEDZ", "BFUSD", "USDQ", "USDR", "SUSDE",
        "XAUT", "PAXG", "RWUSD",
    }
)  # fmt: skip

#: Wrapped or staked duplicates of a coin already in the universe.
WRAPPED: frozenset[str] = frozenset(
    {
        "WBTC", "CBBTC", "LBTC", "TBTC", "SOLVBTC", "WETH", "STETH", "WSTETH", "WBETH",
        "METH", "CMETH", "RETH", "EZETH", "WEETH", "BBSOL", "JITOSOL", "MSOL", "BNSOL",
        "JUPSOL", "BETH", "WBNB",
    }
)  # fmt: skip

#: Leveraged-token suffixes. Read only where the stem is itself listed, so `JUP` is a coin.
LEVERAGED: tuple[str, ...] = ("UP", "DOWN", "BULL", "BEAR", "2L", "2S", "3L", "3S", "5L", "5S")


@dataclass(frozen=True)
class Filters:
    #: The quotes a pair may have, from `utils.pairs.QUOTES`.
    quotes: tuple[str, ...] = (HOME,)
    #: 24h turnover range in USD, every quote converted first: at least `min`, under `max`.
    min_turnover: float = 300_000.0
    max_turnover: float = 15_000_000.0
    #: Median daily turnover in USD over `days` closed days; 0 is off.
    min_median: float = 300_000.0
    max_median: float = 0.0
    #: Closed daily bars required; also the window the median is taken over.
    days: int = 30
    #: (ask - bid) / mid, in basis points.
    max_spread_bps: float = 30.0
    #: The three below are the market makers', each off at 0. A maker is paid the spread
    #: and pays the maker fee twice a round trip, 20 bps on Bybit spot at 0.1% a side.
    min_spread_bps: float = 0.0
    #: A tick this many bps of price leaves a quote few prices inside the spread.
    max_tick_bps: float = 0.0
    #: USD size at the thinner of the best bid and ask.
    min_top_quote: float = 0.0
    #: The spread over the sd of 1-minute log returns, both in bps; 0 is off. A spread
    #: narrow for its coin's own movement is paid less than the markout it is quoted into.
    min_spread_vol: float = 0.0
    skip_flagged: bool = True
    #: Bases the operator names out: Binance lists tokenised equities (`SNDKB`, `ANTB`)
    #: with no field that says so.
    exclude: frozenset[str] = frozenset()


@dataclass
class Coin:
    symbol: str
    base: str
    turnover: float = 0.0
    spread_bps: float = 0.0
    last: float = 0.0
    days: int = 0
    median: float = 0.0
    #: The first filter it failed; empty for a coin that passed.
    why: str = ""
    rank: int = 0
    active: bool = False
    tick_bps: float = 0.0
    top_quote: float = 0.0
    #: The sd of 1-minute log returns, bps; 0 where not read.
    vol_bps: float = 0.0
    #: USD per unit of the pair's quote, which `turnover`, `median` and `top_quote` carry.
    usd: float = 1.0
    quote: str = ""

    def row(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "base": self.base,
            "turnover_24h": round(self.turnover, 2),
            "spread_bps": round(self.spread_bps, 2),
            "last": self.last,
            "days": self.days,
            "median_turnover": round(self.median, 2),
            "why": self.why,
            "rank": self.rank,
            "active": self.active,
            "tick_bps": round(self.tick_bps, 3),
            "top_quote": round(self.top_quote, 2),
            "vol_bps": round(self.vol_bps, 2),
        }


def leveraged(base: str, bases: frozenset[str]) -> bool:
    return any(base.endswith(s) and base[: -len(s)] in bases for s in LEVERAGED)


def spread_bps(ticker: Ticker) -> float:
    mid = (ticker.bid + ticker.ask) / 2
    if ticker.bid <= 0 or ticker.ask <= 0 or mid <= 0:
        return float("inf")
    return (ticker.ask - ticker.bid) / mid * 1e4


def usd_rates(tickers: list[Ticker], quotes: tuple[str, ...]) -> dict[str, float]:
    """USD per unit of each quote, off its `<quote>USDT` mid, USDT itself 1. A dollar quote
    with no such pair is 1; any other is left out, and its pairs fail `no_rate`."""
    quoted = {t.symbol: t for t in tickers}
    out = {HOME: 1.0}
    for quote in quotes:
        ticker = quoted.get(f"{quote}{HOME}")
        mid = (ticker.bid + ticker.ask) / 2 if ticker and ticker.bid > 0 and ticker.ask > 0 else 0
        price = mid or (ticker.last if ticker else 0.0)
        if price > 0 and quote != HOME:
            out[quote] = price
        elif quote in DOLLARS:
            out.setdefault(quote, 1.0)
    return out


def first(
    listings: list[Listing],
    tickers: list[Ticker],
    f: Filters,
    rates: dict[str, float] | None = None,
) -> list[Coin]:
    """Every listed pair, failed on the filters a ticker can settle; no klines needed. Every
    amount is in USD at `rates`, by default `usd_rates` of the same tickers; 0 with no rate."""
    rates = usd_rates(tickers, QUOTES) if rates is None else rates
    quoted = {t.symbol: t for t in tickers}
    bases = frozenset(x.base for x in listings)
    out = []
    for listing in listings:
        ticker = quoted.get(listing.symbol)
        coin = Coin(listing.symbol, listing.base, usd=rates.get(listing.quote, 0.0))
        coin.quote = listing.quote
        if ticker is not None:
            coin.turnover, coin.last = ticker.turnover * coin.usd, ticker.last
            coin.spread_bps = spread_bps(ticker)
            mid = (ticker.bid + ticker.ask) / 2
            coin.tick_bps = listing.tick / mid * 1e4 if mid > 0 else float("inf")
            top = min(ticker.bid * ticker.bid_size, ticker.ask * ticker.ask_size)
            coin.top_quote = top * coin.usd
        coin.why = _cheap(listing, ticker, coin, bases, f)
        out.append(coin)
    return out


def _cheap(listing: Listing, ticker, coin: Coin, bases: frozenset[str], f: Filters) -> str:
    checks = (
        ("quote", listing.quote not in f.quotes),
        ("no_rate", coin.usd <= 0),
        ("not_trading", not listing.trading or ticker is None),
        ("stock", listing.stock),
        ("excluded", listing.base in f.exclude),
        ("flagged", f.skip_flagged and listing.flagged),
        ("stablecoin", listing.base in PEGGED),
        ("leveraged", leveraged(listing.base, bases)),
        ("wrapped", listing.base in WRAPPED),
        ("turnover_low", coin.turnover < f.min_turnover),
        ("turnover_high", coin.turnover >= f.max_turnover),
        ("spread", coin.spread_bps > f.max_spread_bps),
        ("spread_narrow", coin.spread_bps < f.min_spread_bps),
        ("tick_coarse", f.max_tick_bps > 0 and coin.tick_bps > f.max_tick_bps),
        ("top_thin", coin.top_quote < f.min_top_quote),
    )
    return next((reason for reason, failed in checks if failed), "")


def second(coin: Coin, days: list[Daily], f: Filters) -> None:
    """Fail `coin` on its history: too young, or a median turnover out of range. The median is
    in USD at today's rate, so a BTC pair's past days move with BTC's price since."""
    window = days[-f.days :]
    coin.days = len(days)
    coin.median = statistics.median(d.turnover for d in window) * coin.usd if window else 0.0
    if coin.days < f.days:
        coin.why = "young"
    elif f.min_median > 0 and coin.median < f.min_median:
        coin.why = "median_low"
    elif f.max_median > 0 and coin.median > f.max_median:
        coin.why = "median_high"


def minute_vol(klines: list) -> float:
    """The sd of 1-minute log returns of the closes, in bps; 0 under two returns."""
    closes = [k[4] for k in klines if k[4] > 0]
    moves = [math.log(b / a) * 1e4 for a, b in itertools.pairwise(closes)]
    return statistics.pstdev(moves) if len(moves) > 1 else 0.0


def third(coin: Coin, klines: list, f: Filters) -> None:
    """Fail `coin` on a spread narrow for its own minute volatility."""
    coin.vol_bps = minute_vol(klines)
    if coin.vol_bps <= 0 or coin.spread_bps / coin.vol_bps < f.min_spread_vol:
        coin.why = "spread_vol"


def rank(coins: list[Coin]) -> list[Coin]:
    """Number the survivors 1.. by 24h turnover, highest first; returns them in that order.
    One quote a base: ETH in USDT and in BTC is one bet, so the less traded is `same_base`."""
    for coin in coins:
        if coin.why == "same_base":
            coin.why = ""
    passed: list[Coin] = []
    quoted: dict[str, str] = {}
    for coin in sorted((c for c in coins if not c.why), key=lambda c: (-c.turnover, c.symbol)):
        if quoted.setdefault(coin.base, coin.quote) != coin.quote:
            coin.why, coin.rank = "same_base", 0
            continue
        passed.append(coin)
    for place, coin in enumerate(passed, start=1):
        coin.rank = place
    return passed


@dataclass
class Funnel:
    """How many coins were left after each filter, in the order the filters run."""

    listed: int = 0
    left: dict[str, int] = field(default_factory=dict)


ORDER: tuple[str, ...] = (
    "quote", "no_rate", "not_trading", "stock", "excluded", "flagged", "stablecoin", "leveraged",
    "wrapped", "turnover_low", "turnover_high", "spread", "spread_narrow", "tick_coarse",
    "top_thin", "no_history", "young", "median_low",
    "median_high", "spread_vol", "same_base", "taken",
)  # fmt: skip


def funnel(coins: list[Coin]) -> Funnel:
    out = Funnel(listed=len(coins))
    left = len(coins)
    for reason in ORDER:
        left -= sum(1 for c in coins if c.why == reason)
        out.left[reason] = left
    return out
