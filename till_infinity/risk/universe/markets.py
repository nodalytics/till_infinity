"""Public spot market data over REST: tickers, listings and klines, per exchange.

No key and no account: every endpoint here is public. Kept free of the scan's
filters so another scanner can reuse the fetching and choose its own coins.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

DAY_MS = 86_400_000

#: Bybit answers a throttled request with HTTP 200 and one of these `retCode`s.
BYBIT_THROTTLED = frozenset({10006, 10018})


class ThrottledError(Exception):
    """The exchange asked us to slow down; `wait` is its Retry-After in seconds, if given."""

    def __init__(self, wait: float | None = None) -> None:
        super().__init__(f"throttled, retry after {wait}s")
        self.wait = wait


@dataclass
class Fetcher:
    """GETs JSON with at most `concurrency` in flight, backing off when throttled."""

    client: httpx.AsyncClient
    concurrency: int = 5
    tries: int = 5
    #: Seconds before the first retry; doubles each time unless the venue names a wait.
    backoff: float = 1.0
    requests: int = 0
    throttled: int = 0
    sleep: Any = asyncio.sleep
    _gate: asyncio.Semaphore | None = field(default=None, repr=False)

    async def get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        if self._gate is None:
            self._gate = asyncio.Semaphore(self.concurrency)
        delay = self.backoff
        for attempt in range(self.tries):
            try:
                async with self._gate:
                    self.requests += 1
                    return _body(await self.client.get(url, params=params))
            except ThrottledError as slow:
                self.throttled += 1
                if attempt == self.tries - 1:
                    raise
                await self.sleep(slow.wait if slow.wait is not None else delay)
                delay *= 2
        raise AssertionError("unreachable")


def _body(response: httpx.Response) -> Any:
    if response.status_code in (418, 429):
        after = response.headers.get("Retry-After")
        raise ThrottledError(
            float(after) if after and after.replace(".", "", 1).isdigit() else None
        )
    response.raise_for_status()
    body = response.json()
    if isinstance(body, dict) and body.get("retCode") in BYBIT_THROTTLED:
        raise ThrottledError()
    if isinstance(body, dict) and body.get("retCode") not in (None, 0):
        raise RuntimeError(f"{response.url}: retCode {body.get('retCode')} {body.get('retMsg')}")
    return body


@dataclass(frozen=True)
class Listing:
    symbol: str
    base: str
    quote: str
    trading: bool
    #: A tokenised equity rather than a coin.
    stock: bool = False
    #: The venue's own risk flag on the pair (Bybit's special treatment tag).
    flagged: bool = False
    #: The price increment, in the quote currency; 0 when the venue did not say.
    tick: float = 0.0


@dataclass(frozen=True)
class Ticker:
    symbol: str
    bid: float
    ask: float
    last: float
    #: 24h traded value in the quote currency.
    turnover: float
    #: Size at the best bid and ask, in the coin; 0 when the venue did not say.
    bid_size: float = 0.0
    ask_size: float = 0.0


@dataclass(frozen=True)
class Daily:
    """One closed UTC day."""

    start_ms: int
    open: float
    high: float
    low: float
    close: float
    turnover: float


#: (open in seconds, open, high, low, close, base volume): what `_nfi.Frame.update_raw` takes.
Kline = tuple[int, float, float, float, float, float]


def _kline(row: list) -> Kline:
    return (int(row[0]) // 1000, *(float(x) for x in row[1:6]))  # type: ignore[return-value]


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def closed(days: list[Daily], now_ms: int) -> list[Daily]:
    """Oldest first, without the day still in progress: its turnover is a partial day."""
    return sorted((d for d in days if d.start_ms + DAY_MS <= now_ms), key=lambda d: d.start_ms)


#: Bybit's word for the product, by Nautilus's suffix for it.
CATEGORIES: dict[str, str] = {"spot": "SPOT", "linear": "LINEAR"}


class Bybit:
    """Bybit v5, `category=spot` or `linear`. `api.bytick.com` is the same API on another
    host. On linear only perpetuals are listed as trading; a dated future is not."""

    kind = "bybit"

    def __init__(self, base_url: str = "https://api.bybit.com", category: str = "spot") -> None:
        self.base = base_url.rstrip("/")
        if category not in CATEGORIES:
            raise ValueError(f"no Bybit category {category!r}; one of {', '.join(CATEGORIES)}")
        self.category = category

    def instrument(self, symbol: str) -> str:
        """The symbol a desk names: Nautilus suffixes the product on Bybit."""
        return f"{symbol}-{CATEGORIES[self.category]}"

    def _perpetual(self, row: dict) -> bool:
        return self.category != "linear" or row.get("contractType") == "LinearPerpetual"

    async def listings(self, fetch: Fetcher) -> list[Listing]:
        params = {"category": self.category, "limit": 1000}
        body = await fetch.get(f"{self.base}/v5/market/instruments-info", params)
        return [
            Listing(
                symbol=row["symbol"],
                base=row.get("baseCoin", ""),
                quote=row.get("quoteCoin", ""),
                trading=row.get("status") == "Trading" and self._perpetual(row),
                stock=row.get("symbolType") == "xstocks",
                flagged=str(row.get("stTag", "0")) == "1",
                tick=_float((row.get("priceFilter") or {}).get("tickSize")),
            )
            for row in body["result"]["list"]
        ]

    async def tickers(self, fetch: Fetcher) -> list[Ticker]:
        body = await fetch.get(f"{self.base}/v5/market/tickers", {"category": self.category})
        return [
            Ticker(
                symbol=row["symbol"],
                bid=_float(row.get("bid1Price")),
                ask=_float(row.get("ask1Price")),
                last=_float(row.get("lastPrice")),
                turnover=_float(row.get("turnover24h")),
                bid_size=_float(row.get("bid1Size")),
                ask_size=_float(row.get("ask1Size")),
            )
            for row in body["result"]["list"]
        ]

    async def daily(self, fetch: Fetcher, symbol: str, days: int) -> list[Daily]:
        params = {"category": self.category, "symbol": symbol, "interval": "D"} | {
            "limit": days + 1
        }
        body = await fetch.get(f"{self.base}/v5/market/kline", params)
        rows = body["result"]["list"]
        out = [Daily(int(r[0]), *(_float(x) for x in r[1:5]), _float(r[6])) for r in rows]
        return closed(out, int(time.time() * 1000))

    async def klines(self, fetch: Fetcher, symbol: str, minutes: int, start_s: int) -> list[Kline]:
        """Up to 1,000 candles opening at or after `start_s`, oldest first, the open one too."""
        params = {"category": self.category, "symbol": symbol, "interval": str(minutes)}
        params |= {"start": start_s * 1000, "limit": 1000}
        body = await fetch.get(f"{self.base}/v5/market/kline", params)
        return sorted(_kline(r) for r in body["result"]["list"])


class Binance:
    """Binance spot `/api/v3`. `data-api.binance.vision` serves the same market data."""

    kind = "binance"

    def __init__(self, base_url: str = "https://api.binance.com") -> None:
        self.base = base_url.rstrip("/")

    def instrument(self, symbol: str) -> str:
        return symbol

    async def listings(self, fetch: Fetcher) -> list[Listing]:
        params = {"symbolStatus": "TRADING", "showPermissionSets": "false"}
        body = await fetch.get(f"{self.base}/api/v3/exchangeInfo", params)
        return [
            Listing(
                symbol=row["symbol"],
                base=row.get("baseAsset", ""),
                quote=row.get("quoteAsset", ""),
                trading=row.get("status") == "TRADING" and row.get("isSpotTradingAllowed", True),
                tick=_float(
                    next(
                        (
                            f.get("tickSize")
                            for f in row.get("filters", [])
                            if f.get("filterType") == "PRICE_FILTER"
                        ),
                        0,
                    )
                ),
            )
            for row in body["symbols"]
        ]

    async def tickers(self, fetch: Fetcher) -> list[Ticker]:
        body = await fetch.get(f"{self.base}/api/v3/ticker/24hr")
        return [
            Ticker(
                symbol=row["symbol"],
                bid=_float(row.get("bidPrice")),
                ask=_float(row.get("askPrice")),
                last=_float(row.get("lastPrice")),
                turnover=_float(row.get("quoteVolume")),
                bid_size=_float(row.get("bidQty")),
                ask_size=_float(row.get("askQty")),
            )
            for row in body
        ]

    async def daily(self, fetch: Fetcher, symbol: str, days: int) -> list[Daily]:
        params = {"symbol": symbol, "interval": "1d", "limit": days + 1}
        rows = await fetch.get(f"{self.base}/api/v3/klines", params)
        out = [Daily(int(r[0]), *(_float(x) for x in r[1:5]), _float(r[7])) for r in rows]
        return closed(out, int(time.time() * 1000))

    async def klines(self, fetch: Fetcher, symbol: str, minutes: int, start_s: int) -> list[Kline]:
        interval = f"{minutes // 60}h" if minutes >= 60 and minutes % 60 == 0 else f"{minutes}m"
        params = {"symbol": symbol, "interval": interval, "startTime": start_s * 1000}
        rows = await fetch.get(f"{self.base}/api/v3/klines", params | {"limit": 1000})
        return sorted(_kline(r) for r in rows)


MARKETS: dict[str, type[Bybit] | type[Binance]] = {"bybit": Bybit, "binance": Binance}


def market(kind: str, base_url: str = "", product: str = "spot") -> Bybit | Binance:
    """The market for a venue kind; an empty `base_url` is the exchange's own host. Only
    Bybit takes a `product` other than spot."""
    found = MARKETS.get(kind)
    if found is None:
        raise ValueError(f"no spot scanner for venue kind {kind!r}; one of {', '.join(MARKETS)}")
    if found is Bybit:
        return Bybit(base_url or "https://api.bybit.com", category=product)
    if product != "spot":
        raise ValueError(f"no {product!r} scanner for venue kind {kind!r}; spot only")
    return found(base_url) if base_url else found()
