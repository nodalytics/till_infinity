"""Public REST reads and settings for `upbit_listing`: Upbit's KRW board, and the perps on
Binance USD-M and Bybit linear. Every read takes a `get(path) -> json`, so tests feed it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from ...risk.room import market
from ...risk.room.actors import http_get
from ...utils import env as shared_env

HOUR_MS = 3_600_000
UPBIT = "https://api.upbit.com"
#: Kind -> its public REST host.
HOSTS = {"binance": "https://fapi.binance.com", "bybit": "https://api.bybit.com"}
#: Nautilus's perp suffix per kind.
SUFFIX = {"binance": "-PERP", "bybit": "-LINEAR"}
#: How the venue names a coin's USDT perp, in the order the measurement tried them.
PREFIXES = ("", "1000", "10000", "1000000")


def ms(utc: str) -> int:
    """Upbit's `candle_date_time_utc`, which carries no zone, as epoch ms."""
    return int(datetime.fromisoformat(utc).replace(tzinfo=UTC).timestamp() * 1000)


def krw_markets(get: market.Get) -> list[str]:
    rows = get("/v1/market/all")
    return sorted(r["market"] for r in rows if str(r["market"]).startswith("KRW-"))  # type: ignore[union-attr]


def days(get: market.Get, krw: str) -> tuple[list[int], bool]:
    """The market's last 200 daily candle opens, oldest first, and whether that is all it has."""
    rows = get(f"/v1/candles/days?market={krw}&count=200") or []
    return sorted({ms(r["candle_date_time_utc"]) for r in rows}), len(rows) < 200  # type: ignore[union-attr]


def hours(get: market.Get, krw: str) -> list[int]:
    rows = get(f"/v1/candles/minutes/60?market={krw}&count=200") or []
    return sorted({ms(r["candle_date_time_utc"]) for r in rows})  # type: ignore[union-attr]


def perp_symbols(get: market.Get, kind: str) -> set[str]:
    """The venue's trading USDT-settled linear perpetuals, by venue symbol."""
    if kind == "binance":
        info = get("/fapi/v1/exchangeInfo")["symbols"]  # type: ignore[index]
        return {
            s["symbol"]
            for s in info
            if s.get("contractType") == "PERPETUAL"
            and s.get("status") == "TRADING"
            and s.get("marginAsset") == "USDT"
        }
    out: set[str] = set()
    cursor = ""
    for _ in range(20):
        page = get(f"/v5/market/instruments-info?category=linear&limit=1000&cursor={cursor}")
        for s in page["result"]["list"]:  # type: ignore[index]
            if (
                s.get("contractType") == "LinearPerpetual"
                and s.get("status") == "Trading"
                and s.get("settleCoin") == "USDT"
            ):
                out.add(s["symbol"])
        cursor = page["result"].get("nextPageCursor") or ""  # type: ignore[index]
        if not cursor:
            break
    return out


def bars(get: market.Get, kind: str, symbol: str, start_ms: int, end_ms: int) -> list[market.Row]:
    """Hourly bars opening in [start_ms, end_ms], oldest first."""
    if kind == "binance":
        return market.binance_klines(get, symbol, start_ms, end_ms, path="/fapi/v1/klines")
    return market.bybit_klines(get, symbol, start_ms, end_ms, category="linear")


def traded_by(get: market.Get, kind: str, symbol: str, at_ms: int) -> bool:
    """Whether the perp has an hourly bar opening at or before `at_ms`."""
    if kind == "binance":
        rows = get(f"/fapi/v1/klines?symbol={symbol}&interval=1h&endTime={at_ms}&limit=1")
        return bool(rows) and int(rows[0][0]) <= at_ms  # type: ignore[index]
    reply = get(f"/v5/market/kline?category=linear&symbol={symbol}&interval=60&end={at_ms}&limit=1")
    rows = reply["result"]["list"]  # type: ignore[index]
    return bool(rows) and int(rows[0][0]) <= at_ms


def funding(
    get: market.Get, kind: str, symbol: str, start_ms: int, end_ms: int
) -> list[tuple[int, float]]:
    """Settled `(ms, rate)` in [start_ms, end_ms], oldest first; a positive rate pays shorts."""
    got: dict[int, float] = {}
    if kind == "binance":
        rows = get(
            f"/fapi/v1/fundingRate?symbol={symbol}&startTime={start_ms}&endTime={end_ms}&limit=1000"
        )
        for r in rows:  # type: ignore[union-attr]
            got[int(r["fundingTime"])] = float(r["fundingRate"])
    else:
        end = end_ms
        for _ in range(10):
            reply = get(
                f"/v5/market/funding/history?category=linear&symbol={symbol}"
                f"&startTime={start_ms}&endTime={end}&limit=200"
            )
            rows = reply["result"]["list"]  # type: ignore[index]
            for r in rows:
                got[int(r["fundingRateTimestamp"])] = float(r["fundingRate"])
            if len(rows) < 200:
                break
            end = min(int(r["fundingRateTimestamp"]) for r in rows) - 1
    return sorted((t, rate) for t, rate in got.items() if start_ms <= t <= end_ms)


class Reader:
    """The reads the rule makes, each against its own host."""

    def __init__(self, bases: dict[str, str] | None = None) -> None:
        hosts = {"upbit": UPBIT, **HOSTS, **(bases or {})}
        self.get = {name: http_get(host) for name, host in hosts.items()}

    def krw_markets(self) -> list[str]:
        return krw_markets(self.get["upbit"])

    def days(self, krw: str) -> tuple[list[int], bool]:
        return days(self.get["upbit"], krw)

    def hours(self, krw: str) -> list[int]:
        return hours(self.get["upbit"], krw)

    def perp_symbols(self, kind: str) -> set[str]:
        return perp_symbols(self.get[kind], kind)

    def bars(self, kind: str, symbol: str, start_ms: int, end_ms: int) -> list[market.Row]:
        return bars(self.get[kind], kind, symbol, start_ms, end_ms)

    def traded_by(self, kind: str, symbol: str, at_ms: int) -> bool:
        return traded_by(self.get[kind], kind, symbol, at_ms)

    def funding(
        self, kind: str, symbol: str, start_ms: int, end_ms: int
    ) -> list[tuple[int, float]]:
        return funding(self.get[kind], kind, symbol, start_ms, end_ms)


LISTING = "upbit_listing"
DEFAULT_VENUES = ("BINANCEFUT", "BYBIT")


@dataclass(frozen=True, slots=True)
class Settings:
    #: USDT the book trades from; each event's coin notional is 1/150 of its equity.
    sleeve: float
    #: Venues in tie-break order; the desk runs on the first, the rest are traded from it.
    venues: tuple[str, ...]


def settings() -> Settings:
    """`TRADING_UPBIT_SLEEVE` (0: the desk refuses to start) and `TRADING_UPBIT_VENUES`
    (`BINANCEFUT,BYBIT`); a negative sleeve is refused at start."""
    sleeve = shared_env.number("TRADING_UPBIT_SLEEVE", 0.0)
    if sleeve < 0:
        raise ValueError(f"TRADING_UPBIT_SLEEVE={sleeve:g}: a sleeve is not negative")
    named = shared_env.names("TRADING_UPBIT_VENUES", DEFAULT_VENUES)
    return Settings(sleeve=sleeve, venues=tuple(v.upper() for v in named))
