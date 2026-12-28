"""One pass over a venue's whole spot book: two bulk requests, then one per survivor.

The ticker and listing calls settle every cheap filter for every pair at once, so
daily klines are fetched only for coins still in the turnover range - about one
request per survivor, plus one for BTC's context.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import httpx

from ...utils.pairs import QUOTES
from .markets import Binance, Bybit, Daily, Fetcher
from .screen import Coin, Filters, first, funnel, rank, second, third, usd_rates

#: Minutes of 1-minute candles `third` reads, about the last 17 hours.
VOL_MINUTES = 1000

#: BTC's own pair, read for context whether or not it passes the filters.
BTC = "BTCUSDT"


@dataclass
class Sweep:
    at: float
    took_s: float
    requests: int
    throttled: int
    coins: list[Coin]
    ranked: list[Coin]
    btc: dict[str, float] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    #: USD per unit of each scanned quote, as `screen.usd_rates` read it.
    rates: dict[str, float] = field(default_factory=dict)

    def ranks(self) -> dict[str, int]:
        return {c.symbol: c.rank for c in self.ranked}

    def listed(self) -> set[str]:
        return {c.symbol for c in self.coins if c.why != "not_trading"}


def context(days: list[Daily]) -> dict[str, float]:
    """Where BTC sits in its 7- and 30-day ranges (0 low, 1 high) and its 30-day change.

    A reading for the operator; nothing gates on it, because no gate on it is measured.
    """
    out: dict[str, float] = {}
    if not days:
        return out
    last = days[-1].close
    for n in (7, 30):
        window = days[-n:]
        low, high = min(d.low for d in window), max(d.high for d in window)
        out[f"range_{n}d"] = round((last - low) / (high - low), 4) if high > low else 0.5
    if len(days) >= 30 and days[-30].open > 0:
        out["change_30d"] = round(last / days[-30].open - 1, 4)
    return out


async def sweep(market: Bybit | Binance, f: Filters, fetch: Fetcher) -> Sweep:
    started = time.monotonic()
    listings, tickers = await asyncio.gather(market.listings(fetch), market.tickers(fetch))
    rates = usd_rates(tickers, QUOTES)
    coins = first(listings, tickers, f, rates)
    deep = [c for c in coins if not c.why]
    failed: list[str] = []

    async def one(coin: Coin) -> None:
        try:
            second(coin, await market.daily(fetch, coin.symbol, f.days), f)
            if f.min_spread_vol > 0 and not coin.why:
                start = int(time.time()) - VOL_MINUTES * 60
                third(coin, await market.klines(fetch, coin.symbol, 1, start), f)
        except Exception as exc:  # one coin's history must not sink the sweep
            coin.why = "no_history"
            failed.append(f"{coin.symbol}: {type(exc).__name__}")

    async def btc() -> list[Daily]:
        try:
            return await market.daily(fetch, BTC, 30)
        except Exception as exc:
            failed.append(f"{BTC}: {type(exc).__name__}")
            return []

    *_, btc_days = await asyncio.gather(*(one(c) for c in deep), btc())
    return Sweep(
        at=time.time(),
        took_s=round(time.monotonic() - started, 2),
        requests=fetch.requests,
        throttled=fetch.throttled,
        coins=coins,
        ranked=rank(coins),
        btc=context(btc_days),
        failed=failed,
        rates=rates,
    )


def run(market: Bybit | Binance, f: Filters, *, timeout: float = 20.0) -> Sweep:
    """`sweep` on a fresh client and loop, for a thread with no loop of its own."""

    async def go() -> Sweep:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await sweep(market, f, Fetcher(client))

    return asyncio.run(go())


def report(result: Sweep) -> dict[str, object]:
    """The scan as plain data: what the bus carries and the snapshot file holds."""
    shape = funnel(result.coins)
    return {
        "at": result.at,
        "took_s": result.took_s,
        "requests": result.requests,
        "throttled": result.throttled,
        "listed": shape.listed,
        "left_after": shape.left,
        "passed": len(result.ranked),
        "btc": result.btc,
        "usd": result.rates,
        "failed": result.failed,
        "coins": [c.row() for c in sorted(result.coins, key=lambda c: (c.rank or 10**9, c.symbol))],
    }
