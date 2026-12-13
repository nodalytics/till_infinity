"""Filling the backtest catalogue from a venue's own history.

`node/corpus.py` fills it from the local price store, which is the record of
one retired collector: 15m bars, a handful of feeds, and modelled quotes. This
fills it from the venue, between two timestamps, for any adapter Nautilus ships
a history client for - so a rule can be measured on Bybit or Binance data
without that data having been collected here first.

## What this gets right and what it does not

**The bars are the venue's own.** Nothing is interpolated, filled or derived.
What arrives is what the exchange serves for that symbol and that interval.

**There are no quotes**, and that is the limit to read first. `corpus.py`
derives one quote per bar so a `BacktestNode` has something to cross; this
writes bars alone, so a run over it costs nothing unless the engine is told to
charge a spread. **A backtest with no spread is not a cheap backtest, it is a
different experiment** - this desk's record is that cost ends most ideas, and
`exotic-spreads-are-a-whole-bar-range` is the measurement. Price the bracket
before believing a result from here.

**The instruments are the venue's**, fetched from it rather than invented, so
quantity, price precision and the tick size are what the exchange enforces.
That is a real advantage over the modelled catalogue, where a CFD is one unit
of the underlying because no terminal was there to ask.

**Crypto venues report real volume and a real book**, which MT5 does not: this
desk has `no-order-flow-and-no-real-volume` on the record, with `real_volume`
at zero and no depth at all. Any gate that wants traded size can be tested on
this data and cannot be tested on the MT5 catalogue.

## The clients

Nautilus's history clients live in `nautilus_trader.core.nautilus_pyo3` as
`<Kind>HttpClient`, and six of the seven take the same `request_bars(bar_type,
start, end, limit)`. Two cases are not that shape:

* **Bybit** prepends a `product_type`, derived from the symbol's suffix. The
  suffix is also why there are two symbols in play - Nautilus names the
  instrument `BTCUSDT-LINEAR` because one exchange serves spot, linear and
  inverse books for the same pair, and the exchange itself knows only
  `BTCUSDT`. Sending the suffixed form answers `params error: symbol invalid`.
* **Binance** has no pyo3 client at all. Its history comes from the older
  Python one, which takes milliseconds rather than a `datetime` and returns
  `BinanceBar`, a `Bar` subclass the catalogue accepts unchanged.

## Writing twice

The catalogue is safe by construction and that was measured rather than
assumed: an identical span is skipped with "already exists, skipping write", a
disjoint span appends cleanly - 6 bars plus 5 gave 11, all distinct - and an
**overlapping span is refused** by Nautilus with "would create non-disjoint
intervals". So a chunked backfill cannot double a bar.

`extend=True` is therefore about this module's own early refusal, which exists
because Nautilus's arrives after the download and names two nanosecond
integers.

They are resolved by name rather than from a table, the way `venues/_resolve.py`
resolves adapters, so a client Nautilus adds works without an edit. Two
spellings defeat a plain prefix match and are handled: `okx` is `OKX`, and
`kraken` has both a spot and a futures client, so a venue on Kraken must say
which. `BybitRawHttpClient` is excluded - it returns undecoded payloads.

Credentials are each client's own, read from its own environment at
construction, which is the arrangement `venues.configs` already documents.
Public market data needs none on some venues and a key on others: Bybit
constructs with nothing, OKX refuses without `OKX_API_KEY`. That refusal names
the variable, so it is surfaced rather than wrapped.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Nanoseconds in a second, for turning a unix timestamp into Nautilus's clock.
NANOS = 1_000_000_000

#: Bar specs by the name this desk uses for an interval, matching
#: `corpus.SPECS` so a feed written by either module reads the same.
SPECS: dict[str, str] = {
    "1m": "1-MINUTE",
    "5m": "5-MINUTE",
    "15m": "15-MINUTE",
    "1h": "1-HOUR",
    "4h": "4-HOUR",
    "1d": "1-DAY",
}

#: Clients that are not history clients, by the name fragment that says so.
#: `Raw` returns undecoded payloads; `Tardis` and `Ax` are not venues this
#: resolves by venue name.
NOT_HISTORY: tuple[str, ...] = ("Raw",)


@dataclass(frozen=True, slots=True)
class Fetched:
    """What one symbol contributed, so a caller can check it rather than trust it."""

    instrument_id: str
    bars: int
    first: int
    last: int

    @property
    def span_days(self) -> float:
        """Calendar days covered, which is not the same as days of data: a
        venue that was down, or a symbol that was not listed yet, returns
        fewer bars over the same span and says nothing about it."""
        return (self.last - self.first) / 86_400.0 if self.last > self.first else 0.0


def clients() -> tuple[str, ...]:
    """Every history client the installed Nautilus has, by kind.

    Read off the package rather than written down, so a version bump that adds
    a venue needs no edit here and one that removes a venue cannot leave a
    stale name in a list.
    """
    from nautilus_trader.core import nautilus_pyo3

    found = {
        name.removesuffix("HttpClient").lower()
        for name in dir(nautilus_pyo3)
        if name.endswith("HttpClient")
        and name != "HttpClient"
        and not any(skip in name for skip in NOT_HISTORY)
    }
    return tuple(sorted(found | {BINANCE}))


def client(kind: str) -> Any:
    """The history client class for one venue kind.

    Ambiguity is refused rather than guessed. `kraken` matches both the spot
    and the futures client, and they serve different instruments with
    different symbols - picking one would quietly fetch the wrong market, so
    the caller says `kraken_spot` or `kraken_futures`.
    """
    from nautilus_trader.core import nautilus_pyo3

    want = kind.replace("_", "").replace("-", "").lower()
    if want == BINANCE:
        from nautilus_trader.adapters.binance.spot.http.market import (
            BinanceSpotMarketHttpAPI,
        )

        return BinanceSpotMarketHttpAPI
    names = sorted(
        name
        for name in dir(nautilus_pyo3)
        if name.endswith("HttpClient")
        and name != "HttpClient"
        and not any(skip in name for skip in NOT_HISTORY)
        and name.removesuffix("HttpClient").lower() == want
    )
    if len(names) == 1:
        return getattr(nautilus_pyo3, names[0])
    if not names:
        wider = sorted(
            name
            for name in dir(nautilus_pyo3)
            if name.endswith("HttpClient")
            and name != "HttpClient"
            and not any(skip in name for skip in NOT_HISTORY)
            and name.removesuffix("HttpClient").lower().startswith(want)
        )
        if len(wider) == 1:
            return getattr(nautilus_pyo3, wider[0])
        if wider:
            kinds = ", ".join(n.removesuffix("HttpClient").lower() for n in wider)
            raise ValueError(
                f"venue kind {kind!r} matches more than one history client: {kinds}. "
                f"They serve different markets under different symbols, so name "
                f"the one you mean rather than letting this pick."
            )
    raise ValueError(
        f"no history client for venue kind {kind!r}. Available: "
        f"{', '.join(clients())}. A kind with no client cannot be backfilled, "
        f"which is different from a kind with no client at all - see venues/_resolve.py."
    )


def _stamp(when: Any) -> int:
    """A unix timestamp in nanoseconds, from a date string, a datetime or a number.

    Seconds are accepted and scaled because every other timestamp on this desk
    is in seconds - the price store's `ts`, the journal's, the bar counters -
    and a caller passing one where nanoseconds were wanted would otherwise ask
    for 1970 and get an empty result with no error.
    """
    import datetime as dt

    if isinstance(when, str):
        text = when.strip()
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return int(parsed.timestamp()) * NANOS
    if isinstance(when, dt.datetime):
        parsed = when if when.tzinfo else when.replace(tzinfo=dt.UTC)
        return int(parsed.timestamp()) * NANOS
    value = int(when)
    # A unix time in seconds is ~1.8e9 now; in nanoseconds it is ~1.8e18. Any
    # plausible seconds value is far below this threshold and any plausible
    # nanosecond value is far above it.
    return value * NANOS if value < 10**12 else value


#: Binance is not in `nautilus_pyo3`: its history comes from the older Python
#: client, whose timestamps are **milliseconds** rather than nanoseconds and
#: whose bars arrive as `BinanceBar`, a `Bar` subclass that the catalogue takes
#: as it is. Named here so `clients()` lists it beside the rest.
BINANCE = "binance"


async def _binance(
    symbol: str, *, spec: str, start: int, end: int, limit: int | None
) -> tuple[Any, list[Any]]:
    """Binance's own path, which is a different client rather than a flag.

    `base_url` is passed explicitly: the default the venue builds depends on
    an account type and an environment, and a silent testnet URL would return
    bars that look real and are not.
    """
    from nautilus_trader.adapters.binance.common.enums import (
        BinanceAccountType,
        BinanceKlineInterval,
    )
    from nautilus_trader.adapters.binance.http.client import BinanceHttpClient
    from nautilus_trader.adapters.binance.spot.http.market import BinanceSpotMarketHttpAPI
    from nautilus_trader.adapters.binance.spot.providers import BinanceSpotInstrumentProvider
    from nautilus_trader.common.component import LiveClock
    from nautilus_trader.model.data import BarType

    clock = LiveClock()
    http = BinanceHttpClient(
        clock=clock,
        api_key=os.environ.get("BINANCE_API_KEY"),
        api_secret=os.environ.get("BINANCE_API_SECRET"),
        base_url=os.environ.get("BINANCE_BASE_URL_HTTP") or "https://api.binance.com",
    )
    try:
        provider = BinanceSpotInstrumentProvider(
            client=http, clock=clock, account_type=BinanceAccountType.SPOT
        )
        await provider.load_all_async()
        wanted = [i for i in provider.list_all() if str(i.id.symbol) == symbol]
        if not wanted:
            raise ValueError(f"Binance lists no instrument for symbol {symbol!r}")
        instrument = wanted[0]

        bar_type = BarType.from_str(f"{instrument.id}-{spec}-LAST-EXTERNAL")
        api = BinanceSpotMarketHttpAPI(http, account_type=BinanceAccountType.SPOT)
        # Milliseconds, not nanoseconds: this client predates the pyo3 ones and
        # takes the exchange's own unit. Passing nanoseconds asks for a date
        # 50,000 years out and comes back empty with no error.
        bars = await api.request_binance_bars(
            bar_type=bar_type,
            interval=BinanceKlineInterval(_KLINES[spec]),
            start_time=start // 1_000_000,
            end_time=end // 1_000_000,
            limit=limit,
        )
        return instrument, list(bars)
    finally:
        await http.disconnect()


#: Binance's own spelling of each interval, for `BinanceKlineInterval`.
_KLINES: dict[str, str] = {
    "1-MINUTE": "1m",
    "5-MINUTE": "5m",
    "15-MINUTE": "15m",
    "1-HOUR": "1h",
    "4-HOUR": "4h",
    "1-DAY": "1d",
}


def _when(nanos: int) -> Any:
    """A timezone-aware UTC `datetime`, which the pyo3 clients take."""
    import datetime as dt

    return dt.datetime.fromtimestamp(nanos / NANOS, tz=dt.UTC)


async def _pull(
    kind: str,
    symbol: str,
    *,
    spec: str,
    start: int,
    end: int,
    limit: int | None,
) -> tuple[Any, list[Any]]:
    """One symbol's instrument and bars, from the venue.

    The instrument is fetched and cached before the bars because the client
    needs it to parse them - Bybit's own error for a missing one is "The
    instrument is not found in cache" - and because an instrument the venue
    describes is worth more than one this desk would invent.
    """
    from nautilus_trader.core import nautilus_pyo3

    if kind == BINANCE:
        return await _binance(symbol, spec=spec, start=start, end=end, limit=limit)

    api = client(kind)()
    product = None
    if hasattr(api, "cache_instrument") and "product_type" in _args(api.request_bars):
        product = nautilus_pyo3.bybit_product_type_from_symbol(symbol)

    if product is not None:
        # **Two symbols, and they are not interchangeable.** Nautilus suffixes
        # the product type onto the symbol - `BTCUSDT-LINEAR` - because one
        # exchange serves spot, linear and inverse books for the same pair
        # under one name. The suffix is what derives `product` above; the
        # exchange itself knows only `BTCUSDT`, and asking it for the suffixed
        # form answers `params error: symbol invalid`.
        instruments = await api.request_instruments(
            product, symbol=symbol.split("-", maxsplit=1)[0]
        )
    else:
        instruments = await api.request_instruments()

    wanted = [i for i in instruments if str(i.id.symbol) == symbol] or list(instruments)
    if not wanted:
        raise ValueError(f"venue kind {kind!r} lists no instrument for symbol {symbol!r}")
    instrument = wanted[0]
    if hasattr(api, "cache_instrument"):
        api.cache_instrument(instrument)

    bar_type = nautilus_pyo3.BarType.from_str(f"{instrument.id}-{spec}-LAST-EXTERNAL")
    # **Three units for one instant, which is why `_stamp` normalises to one.**
    # These clients take `datetime`, Binance's takes milliseconds, and the bars
    # that come back are stamped in nanoseconds. Nanoseconds is the unit held
    # internally because it is the only one that cannot silently truncate.
    since, until = _when(start), _when(end)
    if product is not None:
        bars = await api.request_bars(product, bar_type, start=since, end=until, limit=limit)
    else:
        bars = await api.request_bars(bar_type, start=since, end=until, limit=limit)
    return instrument, list(bars)


def _args(method: Any) -> tuple[str, ...]:
    import inspect

    try:
        return tuple(inspect.signature(method).parameters)
    except (TypeError, ValueError):  # pragma: no cover - a builtin without a signature
        return ()


def write(
    symbols: tuple[str, ...],
    *,
    venue: str,
    start: Any,
    end: Any,
    interval: str = "15m",
    kind: str | None = None,
    limit: int | None = None,
    path: Path | None = None,
    extend: bool = False,
) -> list[Fetched]:
    """Fetch a span of history into the catalogue the backtest reads.

    `kind` defaults to the venue's own kind, so a venue named `BYBIT`
    needs nothing said. It is separate because a venue name is this desk's label
    and a kind is the client - a second MT5 account under its own venue name,
    `TRADING_VENUE_KIND_MT5_DEMO=mt5`, is the arrangement that made the
    distinction necessary.

    `extend` permits adding to a bar type the catalogue already holds, which is
    how a backfill is done in chunks. It is named for what it does: the
    catalogue will not overwrite, so an identical span is skipped and an
    overlapping one is refused - **only a disjoint span lands**. Bars therefore
    cannot be doubled here, which is worth knowing because a backtest over
    duplicated bars would not fail, it would report a different answer.
    """
    from nautilus_trader.model.data import Bar
    from nautilus_trader.model.instruments import instruments_from_pyo3
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    from .backtest import catalogue

    spec = SPECS.get(interval)
    if spec is None:
        raise ValueError(f"{interval!r} is not an interval this writes. Known: {', '.join(SPECS)}.")
    served = kind or _kind_of(venue)
    first, last = _stamp(start), _stamp(end)
    if last <= first:
        raise ValueError(
            f"start {start!r} is not before end {end!r}: an empty span fetches "
            f"nothing and would write an empty catalogue that looks filled."
        )

    where = Path(path) if path is not None else catalogue()
    where.mkdir(parents=True, exist_ok=True)
    book = ParquetDataCatalog(str(where))
    done: list[Fetched] = []

    for symbol in symbols:
        # **The guard runs before the fetch, so a refusal costs no request.**
        # The bar type is derivable from the symbol and the venue, so this can
        # decide before asking the venue for anything.
        #
        # It is not what stops bars being doubled - the catalogue is safe by
        # construction, measured: an identical span is skipped with "already
        # exists, skipping write", a disjoint span appends (6 bars + 5 = 11, 11
        # distinct), and an overlapping span is **refused** by Nautilus with
        # "would create non-disjoint intervals". What this adds is an early,
        # readable refusal, because that message names two nanosecond integers
        # and arrives after the download.
        bar_type = f"{symbol}.{venue.upper()}-{spec}-LAST-EXTERNAL"
        already = len(book.bars(bar_types=[bar_type]))
        if already and not extend:
            raise FileExistsError(
                f"{where} already holds {already} bars for {bar_type}. Pass "
                f"extend=True to add a span to it - an identical span is then "
                f"skipped and an overlapping one is refused by the catalogue, "
                f"so only a disjoint span actually lands."
            )

        instrument, raw = asyncio.run(
            _pull(served, symbol, spec=spec, start=first, end=last, limit=limit)
        )
        if not raw:
            continue
        bars = Bar.from_pyo3_list(raw) if not isinstance(raw[0], Bar) else raw
        served_type = str(bars[0].bar_type)
        if served_type != bar_type:
            # The guard above keyed on a name the venue disagrees with, so it
            # checked the wrong rows and a re-run would double these silently.
            raise ValueError(
                f"the catalogue was checked for {bar_type!r} and the venue "
                f"served {served_type!r}. Those name different rows, so the "
                f"duplicate guard did not cover what is about to be written."
            )

        book.write_data(instruments_from_pyo3([instrument]))
        book.write_data(bars)
        done.append(
            Fetched(
                instrument_id=str(instrument.id),
                bars=len(bars),
                first=bars[0].ts_event // NANOS,
                last=bars[-1].ts_event // NANOS,
            )
        )
    return done


def _kind_of(venue: str) -> str:
    from till_infinity import venues

    return venues.kind(venue)


def main() -> None:
    """`python -m till_infinity.node.history BYBIT BTCUSDT-LINEAR 2026-11-01 2026-12-01`."""
    import sys

    args = sys.argv[1:]
    if len(args) < 4:
        print(main.__doc__)
        print(f"\nhistory clients: {', '.join(clients())}")
        raise SystemExit(2)
    venue, symbol, start, end = args[:4]
    interval = args[4] if len(args) > 4 else "15m"
    for row in write(
        (symbol,),
        venue=venue,
        start=start,
        end=end,
        interval=interval,
        extend=os.environ.get("HISTORY_EXTEND") == "1",
    ):
        print(f"{row.instrument_id}: {row.bars} bars, {row.span_days:.1f} days")


if __name__ == "__main__":
    main()
