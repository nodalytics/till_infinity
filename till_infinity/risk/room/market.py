"""The `room` rule's market gauges, as pure functions over public market data.

Four reads, each one number or set for the whole market rather than one coin:
the screened universe, the mood, the flush stay-away and BTC's regime. The
fetchers take a `get(path) -> json` so the arithmetic is testable without a
network, and the backtest feeds the same functions from recorded bars.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..universe.screen import PEGGED, WRAPPED

HOUR_MS = 3_600_000
DAY_MS = 86_400_000

STABLE = frozenset(
    {
        "USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "EURI", "AEUR", "XUSD", "USD1",
        "BFUSD", "RLUSD", "PAXG", "WBTC", "WBETH", "BNSOL", "USDE",
    }
) | PEGGED | WRAPPED  # fmt: skip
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


class SlowDownError(Exception):
    """The venue's rate limit answered, inside a 200 reply."""


@dataclass(frozen=True, slots=True)
class Screen:
    """The volume bounds of the three universes, in USDT of 24h quote volume."""

    #: The scanned pool, [pool_low, pool_high).
    pool_low: float = POOL_LOW
    pool_high: float = POOL_HIGH
    #: Mood counts coins at or above this.
    liquid: float = LIQUID
    #: A flush counts small coins, [liquid, small_high).
    small_high: float = SMALL_HIGH


SCREEN = Screen()


def is_stock(symbol: str) -> bool:
    return symbol.endswith("BUSDT") and symbol not in CRYPTO_B


def tradable(base: str, quote: str, trading: bool) -> bool:
    """A USDT coin pair the mood counts: not a stablecoin, not a leveraged token."""
    return quote == "USDT" and trading and base not in STABLE and not LEVERAGED.search(base)


def screened(
    symbol: str, base: str, quote: str, trading: bool, volume: float, screen: Screen = SCREEN
) -> bool:
    """In the rule's pool: a small coin, not BTC, not a tokenised stock."""
    return (
        tradable(base, quote, trading)
        and symbol != "BTCUSDT"
        and not is_stock(symbol)
        and screen.pool_low <= volume < screen.pool_high
    )


@dataclass(frozen=True, slots=True)
class Pair:
    symbol: str
    base: str
    quote: str
    trading: bool
    #: 24h quote volume, USDT.
    volume: float


def universe(pairs: Iterable[Pair], screen: Screen = SCREEN) -> list[str]:
    """The pool in the order the venue listed it, which is the order the scan takes."""
    return [
        p.symbol for p in pairs if screened(p.symbol, p.base, p.quote, p.trading, p.volume, screen)
    ]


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


def latch(reading: Mapping[str, Any], held: Mapping[str, Any] | None) -> dict[str, Any]:
    """A flush or pump day once found stays found until its `until`. The small coins are picked
    by today's volume, so a re-read can drop a day that sat near FLUSH_SHARE."""
    out = dict(reading)
    if not held or not held.get("until") or str(held["until"]) < str(reading.get("today", "")):
        return out
    if out.get("on") and str(out.get("until") or "") >= str(held["until"]):
        return out
    out.update(on=True, last=held.get("last"), share=held.get("share"), until=held["until"])
    return out


def held(day: str, stay: int) -> dict[str, Any]:
    """A latch for `day` whose share was not kept: the bar it cleared stands in for it."""
    opened = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000
    return {"last": day, "share": FLUSH_SHARE, "until": _day(int(opened) + stay * DAY_MS)}


def flush(
    candles: Iterable[Sequence[Sequence[float]]], now_ms: int, stay: int, rise: bool = False
) -> Flush:
    """A day on which FLUSH_SHARE of small coins' lows fell FLUSH_DROP under the prior close;
    with `rise`, the pump: their highs rose FLUSH_DROP over it, which rests the short side.

    `candles` are daily `[open_ms, open, high, low, close]` per coin, oldest first. Only
    days before `now`'s UTC day count; a day is counted when at least half the most-read
    day's coins (and 20) have a candle on it."""
    today = now_ms // DAY_MS * DAY_MS
    by: dict[str, list[int]] = {}
    for rows in candles:
        full = [r for r in rows if r[0] < today]
        for k in range(1, len(full)):
            tally = by.setdefault(_day(int(full[k][0])), [0, 0])
            tally[1] += 1
            move = full[k][2 if rise else 3] / full[k - 1][4] - 1
            if (move >= FLUSH_DROP) if rise else (move <= -FLUSH_DROP):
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
    """BTC's change over 30 days and over 7, and its last closed hour's move with that move's
    size ranked among the 30 days of hours before it (1.0 larger than all)."""

    d30: float
    d7: float
    hour_move: float = 0.0
    hour_rank: float = 0.0


def btc(closes: Sequence[float]) -> Btc:
    """From 721 hourly closes, oldest first. The last is the hour still open: the price now."""
    if len(closes) < 721:
        raise ValueError(f"only {len(closes)} hours of BTC prices")
    now = closes[720]
    moves = [abs(closes[k] / closes[k - 1] - 1) for k in range(1, 719)]
    last = closes[719] / closes[718] - 1
    rank = sum(m < abs(last) for m in moves) / len(moves)
    return Btc(d30=now / closes[0] - 1, d7=now / closes[552] - 1, hour_move=last, hour_rank=rank)


def btc_short(b: Btc, low: float, high: float) -> bool:
    """The short side's BTC window: 30-day change strictly inside `(low, high)`."""
    return low < b.d30 < high


def short_market_on(b: Btc) -> bool:
    """The short side's market, mirrored from the long side's: BTC down over 30 days, or down
    at least `BOUNCE_7D` over 7. Turning off moves open shorts in profit to break-even."""
    return b.d30 < 0 or b.d7 <= -BOUNCE_7D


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


def binance_mood(get: Get, pairs: Sequence[Pair], screen: Screen = SCREEN) -> float | None:
    liquid = [
        p.symbol
        for p in pairs
        if tradable(p.base, p.quote, p.trading) and p.volume >= screen.liquid
    ]
    moves: list[tuple[float, float]] = []
    failed: Exception | None = None
    for k in range(0, len(liquid), 100):
        # Binance refuses a whole batch for one bad symbol, so a refused batch is re-read
        # a coin at a time and only the coins that still fail are left out.
        try:
            moves.extend(_moves(get, liquid[k : k + 100]))
        except Exception:
            for symbol in liquid[k : k + 100]:
                try:
                    moves.extend(_moves(get, [symbol]))
                except Exception as exc:
                    failed = exc
    if failed is not None and not moves:
        raise failed
    return mood(moves)


def _moves(get: Get, symbols: Sequence[str]) -> list[tuple[float, float]]:
    batch = ",".join(f'"{s}"' for s in symbols)
    rows = get(f"/api/v3/ticker?windowSize=7d&type=MINI&symbols=[{batch}]")
    return [(float(r["openPrice"]), float(r["lastPrice"])) for r in rows]  # type: ignore[union-attr]


def binance_flush(
    get: Get,
    pairs: Sequence[Pair],
    now_ms: int,
    stay: int,
    screen: Screen = SCREEN,
    rise: bool = False,
) -> Flush:
    small = [
        p.symbol
        for p in pairs
        if tradable(p.base, p.quote, p.trading)
        and not is_stock(p.symbol)
        and screen.liquid <= p.volume < screen.small_high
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
    return flush(candles, now_ms, stay, rise)


def binance_btc(get: Get) -> Btc:
    rows = get("/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=721")
    return btc([float(r[4]) for r in rows])  # type: ignore[union-attr]


#: One hourly bar: open ms, high, low, close, quote volume.
Row = tuple[float, float, float, float, float]


def last_closed(now_ms: int) -> int:
    """The open of the last hour that has closed."""
    return now_ms // HOUR_MS * HOUR_MS - HOUR_MS


def binance_klines(
    get: Get, symbol: str, start_ms: int, end_ms: int, path: str = "/api/v3/klines"
) -> list[Row]:
    """Closed hourly bars opening in [start_ms, end_ms], oldest first, 1,000 a request.
    `path` is `/fapi/v1/klines` for a USDⓈ-M perpetual, whose rows have the same columns."""
    out: list[Row] = []
    while start_ms <= end_ms:
        rows = get(
            f"{path}?symbol={symbol}&interval=1h&startTime={start_ms}&endTime={end_ms}&limit=1000"
        )
        for r in rows:  # type: ignore[union-attr]
            t = int(r[0])
            if t <= end_ms and (not out or t > out[-1][0]):
                out.append((t, float(r[2]), float(r[3]), float(r[4]), float(r[7])))
        if len(rows) < 1000:  # type: ignore[arg-type]
            break
        start_ms = int(rows[-1][0]) + HOUR_MS  # type: ignore[index]
    return out


def bybit_klines(
    get: Get, symbol: str, start_ms: int, end_ms: int, category: str = "spot"
) -> list[Row]:
    """As `binance_klines`; Bybit lists newest first and its `turnover` is the quote volume."""
    got: dict[int, Row] = {}
    end = end_ms
    while end >= start_ms:
        reply = get(
            f"/v5/market/kline?category={category}&symbol={symbol}&interval=60"
            f"&start={start_ms}&end={end}&limit=1000"
        )
        if reply.get("retCode") in (10006, 10018):  # type: ignore[union-attr]
            raise SlowDownError(str(reply.get("retMsg")))  # type: ignore[union-attr]
        rows = reply["result"]["list"]  # type: ignore[index]
        for r in rows:
            t = int(r[0])
            if start_ms <= t <= end_ms:
                got[t] = (t, float(r[2]), float(r[3]), float(r[4]), float(r[6]))
        if len(rows) < 1000:
            break
        end = min(int(r[0]) for r in rows) - HOUR_MS
    return [got[t] for t in sorted(got)]


# ---- perpetuals, for the short side ----

#: The settle coins a room short may trade in, each its own contract per coin.
PERP_SETTLES = ("USDT", "USDC")


@dataclass(frozen=True, slots=True)
class Contract:
    """One linear perpetual as the venue lists it."""

    symbol: str
    base: str
    settle: str
    trading: bool
    #: 24h turnover in the settle coin.
    volume: float
    #: The current funding rate scaled to 8 hours; negative is paid by shorts.
    funding8h: float
    max_leverage: float
    #: Best ask less best bid over their mid at the read; nan where the book was empty.
    spread: float = math.nan


def perp_spread(ticker: dict, bid: str = "bid1Price", ask: str = "ask1Price") -> float:
    b, a = float(ticker.get(bid) or 0), float(ticker.get(ask) or 0)
    return (a - b) / ((a + b) / 2) if b > 0 and a >= b else math.nan


def perp_universe(contracts: Iterable[Contract], screen: Screen = SCREEN) -> list[Contract]:
    """The short side's pool: USDT and USDC perps of small coins, each screened on its own."""
    return [
        c
        for c in contracts
        if c.settle in PERP_SETTLES
        and tradable(c.base, "USDT", c.trading)
        and c.base != "BTC"
        and screen.pool_low <= c.volume < screen.pool_high
    ]


def bybit_perps(get: Get) -> list[Contract]:
    tickers = get("/v5/market/tickers?category=linear")["result"]["list"]  # type: ignore[index]
    info: list[dict] = []
    cursor = ""
    for _ in range(20):
        page = get(f"/v5/market/instruments-info?category=linear&limit=1000&cursor={cursor}")
        info += page["result"]["list"]  # type: ignore[index]
        cursor = page["result"].get("nextPageCursor") or ""  # type: ignore[index]
        if not cursor:
            break
    meta = {s["symbol"]: s for s in info if s.get("contractType") == "LinearPerpetual"}
    out = []
    for t in tickers:
        s = meta.get(t["symbol"])
        if s is None:
            continue
        hours = float(s.get("fundingInterval") or 480) / 60
        out.append(
            Contract(
                t["symbol"], s["baseCoin"], s["settleCoin"], s["status"] == "Trading",
                float(t.get("turnover24h") or 0), float(t.get("fundingRate") or 0) * 8 / hours,
                float((s.get("leverageFilter") or {}).get("maxLeverage") or 1), perp_spread(t),
            )
        )  # fmt: skip
    return out


def binance_perps(get: Get) -> list[Contract]:
    """Binance USDⓈ-M coin perpetuals. `max_leverage` is 0: its brackets need a key, so the
    execution client publishes them under `topics.brackets_key` instead."""
    info = get("/fapi/v1/exchangeInfo")["symbols"]  # type: ignore[index]
    meta = {s["symbol"]: s for s in info if s.get("contractType") == "PERPETUAL"}

    def by(path: str, key: str, default: float) -> dict[str, float]:
        rows: Any = get(path)
        return {t["symbol"]: float(t.get(key) or default) for t in rows}

    volume = by("/fapi/v1/ticker/24hr", "quoteVolume", 0.0)
    funding = by("/fapi/v1/premiumIndex", "lastFundingRate", 0.0)
    hours = by("/fapi/v1/fundingInfo", "fundingIntervalHours", 8.0)
    rows: Any = get("/fapi/v1/ticker/bookTicker")
    book = {t["symbol"]: t for t in rows}
    out = []
    for symbol, s in meta.items():
        out.append(
            Contract(
                symbol, s["baseAsset"], s["marginAsset"], s.get("status") == "TRADING",
                volume.get(symbol, 0.0), funding.get(symbol, 0.0) * 8 / hours.get(symbol, 8.0),
                0.0, perp_spread(book.get(symbol) or {}, "bidPrice", "askPrice"),
            )
        )  # fmt: skip
    return out
