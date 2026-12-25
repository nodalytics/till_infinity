"""The `room` rule's market gauges, as pure functions over public market data.

Four reads, each one number or set for the whole market rather than one coin:
the screened universe, the mood, the flush stay-away and BTC's regime. The
fetchers take a `get(path) -> json` so the arithmetic is testable without a
network, and the backtest feeds the same functions from recorded bars.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

HOUR_MS = 3_600_000
DAY_MS = 86_400_000

STABLE = frozenset(
    {
        "USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "EURI", "AEUR", "XUSD", "USD1",
        "BFUSD", "RLUSD", "PAXG", "WBTC", "WBETH", "BNSOL", "USDE",
    }
)  # fmt: skip
#: Symbols ending in `BUSDT` that are coins and not tokenised stocks.
CRYPTO_B = frozenset(
    {"ARBUSDT", "BBUSDT", "BNBUSDT", "CKBUSDT", "DGBUSDT", "SHIBUSDT", "TRBUSDT", "YBUSDT"}
)
LEVERAGED = re.compile(r"(UP|DOWN|BULL|BEAR)$")

#: The screened pool: 24h quote volume in [LOW, HIGH) USDT.
POOL_LOW, POOL_HIGH = 3e5, 15e6
#: Mood counts coins at or above this 24h quote volume.
LIQUID = 3e5
#: A flush counts small coins, 24h quote volume in [LIQUID, SMALL_HIGH).
SMALL_HIGH = 3e6
FLUSH_SHARE, FLUSH_DROP = 0.15, 0.10
#: Fewer readable small coins than this and the flush is unmeasured, not off.
FLUSH_MIN_COINS = 50
#: A hard bounce: BTC down over 30 days and up at least this over 7.
BOUNCE_7D = 0.05

Get = Callable[[str], object]


def is_stock(symbol: str) -> bool:
    return symbol.endswith("BUSDT") and symbol not in CRYPTO_B


def tradable(base: str, quote: str, trading: bool) -> bool:
    """A USDT coin pair the mood counts: not a stablecoin, not a leveraged token."""
    return quote == "USDT" and trading and base not in STABLE and not LEVERAGED.search(base)


def screened(symbol: str, base: str, quote: str, trading: bool, volume: float) -> bool:
    """In the rule's pool: a small coin, not BTC, not a tokenised stock."""
    return (
        tradable(base, quote, trading)
        and symbol != "BTCUSDT"
        and not is_stock(symbol)
        and POOL_LOW <= volume < POOL_HIGH
    )


@dataclass(frozen=True, slots=True)
class Pair:
    symbol: str
    base: str
    quote: str
    trading: bool
    #: 24h quote volume, USDT.
    volume: float


def universe(pairs: Iterable[Pair]) -> list[str]:
    """The pool in the order the venue listed it, which is the order the scan takes."""
    return [p.symbol for p in pairs if screened(p.symbol, p.base, p.quote, p.trading, p.volume)]


def mood(moves: Iterable[tuple[float, float]]) -> float | None:
    """Share of `(open, last)` pairs up over the window; None when none has an open."""
    up = n = 0
    for opened, last in moves:
        if opened > 0:
            n += 1
            up += last > opened
    return up / n if n else None


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


@dataclass(frozen=True, slots=True)
class Flush:
    """Whether the stay-away is on for `today`, and the flush day that set it."""

    today: str
    on: bool
    last: str | None
    share: float
    until: str | None
    stay: int


def flush(candles: Iterable[Sequence[Sequence[float]]], now_ms: int, stay: int) -> Flush:
    """A day on which FLUSH_SHARE of small coins' lows fell FLUSH_DROP under the prior close.

    `candles` are daily `[open_ms, open, high, low, close]` per coin, oldest first. Only
    days before `now`'s UTC day count; a day is counted when at least half the most-read
    day's coins (and 20) have a candle on it.
    """
    today = now_ms // DAY_MS * DAY_MS
    by: dict[str, list[int]] = {}
    for rows in candles:
        full = [r for r in rows if r[0] < today]
        for k in range(1, len(full)):
            tally = by.setdefault(_day(int(full[k][0])), [0, 0])
            tally[1] += 1
            if full[k][3] / full[k - 1][4] - 1 <= -FLUSH_DROP:
                tally[0] += 1
    most = max((n for _, n in by.values()), default=0)
    days = sorted((d, f / n) for d, (f, n) in by.items() if n >= max(20, most * 0.5))
    start = _day(today - stay * DAY_MS)
    hits = [(d, s) for d, s in days if d >= start and s >= FLUSH_SHARE]
    if not hits:
        return Flush(_day(today), False, None, 0.0, None, stay)
    day, share = hits[-1]
    opened = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000)
    return Flush(_day(today), True, day, share, _day(opened + stay * DAY_MS), stay)


@dataclass(frozen=True, slots=True)
class Btc:
    """BTC's change over 30 days and over 7."""

    d30: float
    d7: float


def btc(closes: Sequence[float]) -> Btc:
    """From 721 hourly closes, oldest first. The last is the hour still open: the price now."""
    if len(closes) < 721:
        raise ValueError(f"only {len(closes)} hours of BTC prices")
    now = closes[720]
    return Btc(d30=now / closes[0] - 1, d7=now / closes[552] - 1)


def btc_size(b: Btc, bounce: float) -> float:
    """1 while BTC is up over 30 days, `bounce` in a hard bounce, 0 otherwise."""
    if b.d30 > 0:
        return 1.0
    return bounce if bounce > 0 and b.d7 >= BOUNCE_7D else 0.0


# ---- fetchers: one venue's public REST, through `get` ----


def binance_pairs(get: Get) -> list[Pair]:
    tickers = get("/api/v3/ticker/24hr")
    info = get("/api/v3/exchangeInfo?permissions=SPOT")
    meta = {s["symbol"]: s for s in info["symbols"]}  # type: ignore[index]
    out = []
    for t in tickers:  # type: ignore[union-attr]
        s = meta.get(t["symbol"])
        if s is None:
            continue
        out.append(
            Pair(
                t["symbol"], s["baseAsset"], s["quoteAsset"],
                s["status"] == "TRADING", float(t["quoteVolume"]),
            )
        )  # fmt: skip
    return out


def bybit_pairs(get: Get) -> list[Pair]:
    tickers = get("/v5/market/tickers?category=spot")["result"]["list"]  # type: ignore[index]
    info = get("/v5/market/instruments-info?category=spot&limit=1000")["result"]["list"]  # type: ignore[index]
    meta = {s["symbol"]: s for s in info}
    out = []
    for t in tickers:
        s = meta.get(t["symbol"])
        if s is None:
            continue
        out.append(
            Pair(
                t["symbol"], s["baseCoin"], s["quoteCoin"],
                s["status"] == "Trading", float(t["turnover24h"]),
            )
        )  # fmt: skip
    return out


def binance_mood(get: Get, pairs: Sequence[Pair]) -> float | None:
    liquid = [
        p.symbol for p in pairs if tradable(p.base, p.quote, p.trading) and p.volume >= LIQUID
    ]
    moves: list[tuple[float, float]] = []
    for k in range(0, len(liquid), 100):
        batch = ",".join(f'"{s}"' for s in liquid[k : k + 100])
        rows = get(f"/api/v3/ticker?windowSize=7d&type=MINI&symbols=[{batch}]")
        moves.extend((float(r["openPrice"]), float(r["lastPrice"])) for r in rows)  # type: ignore[union-attr]
    return mood(moves)


def binance_flush(get: Get, pairs: Sequence[Pair], now_ms: int, stay: int) -> Flush:
    small = [
        p.symbol
        for p in pairs
        if tradable(p.base, p.quote, p.trading)
        and not is_stock(p.symbol)
        and LIQUID <= p.volume < SMALL_HIGH
    ]
    limit = max(stay, 14) + 3
    candles = []
    for symbol in small:
        try:
            rows = get(f"/api/v3/klines?symbol={symbol}&interval=1d&limit={limit}")
        except Exception:
            continue
        candles.append([[float(x) for x in r[:5]] for r in rows])  # type: ignore[union-attr]
    read = sum(1 for c in candles if c)
    if read < FLUSH_MIN_COINS:
        raise ValueError(f"only {read} small coins could be read")
    return flush(candles, now_ms, stay)


def binance_btc(get: Get) -> Btc:
    rows = get("/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=721")
    return btc([float(r[4]) for r in rows])  # type: ignore[union-attr]
