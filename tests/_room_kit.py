"""Hourly bars, the quotes inside them, and the gauges, for running `room` in an engine."""

from __future__ import annotations

import math
from decimal import Decimal

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ActorConfig, LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.risk.room import actors

H_NS = 3_600 * 10**9
#: 2026-01-01T00:00Z, a round hour.
T0 = 1_767_225_600 * 10**9
BTC = TestInstrumentProvider.btcusdt_binance()


def coin(
    symbol: str = "ZKPUSDT", venue: str = "BINANCE", places: int = 3, min_qty: float = 0.0
) -> CurrencyPair:
    """A coin near $1 with a `10**-places` lot, so a buy's fee lot is $1 at the default.

    A coin-charged fee makes a spot buy a multiple of lot x 1000; the median is $2.62 a
    fee lot over the 174 coins the rule traded in its replay, and $121 at the largest.
    """
    base = symbol.removesuffix("USDT")
    step = 10.0**-places
    return CurrencyPair(
        instrument_id=InstrumentId(Symbol(symbol), Venue(venue)),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(base),
        quote_currency=USDT,
        price_precision=5,
        size_precision=places,
        price_increment=Price(1e-05, precision=5),
        size_increment=Quantity(step, precision=places),
        lot_size=None,
        max_quantity=Quantity(9_000_000, precision=places),
        min_quantity=Quantity(max(step, min_qty), precision=places),
        max_notional=None,
        min_notional=Money(5.0, USDT),
        max_price=Price(1000, precision=5),
        min_price=Price(1e-05, precision=5),
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal("0.001"),
        taker_fee=Decimal("0.001"),
        ts_event=0,
        ts_init=0,
    )


def bars(instrument, rows: list[tuple[float, float, float, float, float]], start: int = T0):
    """Hourly `(open, high, low, close, quote_volume)` rows as bars closing on the hour,
    and four quotes inside each: open, then the nearer extreme, the other, the close."""
    bar_type = BarType.from_str(f"{instrument.id}-1-HOUR-LAST-EXTERNAL")
    out_bars, out_quotes = [], []
    for k, (o, h, low, c, qv) in enumerate(rows):
        end = start + (k + 1) * H_NS
        out_bars.append(
            Bar(
                bar_type,
                instrument.make_price(o),
                instrument.make_price(h),
                instrument.make_price(low),
                instrument.make_price(c),
                instrument.make_qty(qv / c),
                end,
                end,
            )
        )
        path = (o, low, h, c) if c >= o else (o, h, low, c)
        for j, px in enumerate(path):
            at = end - H_NS + (j + 1) * (H_NS // 5)
            p = instrument.make_price(px)
            q = instrument.make_qty(1_000_000)
            out_quotes.append(QuoteTick(instrument.id, p, p, q, q, at, at))
    return out_bars, out_quotes


class GaugeReplayConfig(ActorConfig, frozen=True):
    #: `{hour_ms: {topic: payload}}`, published a minute after each hour.
    schedule: dict = {}  # noqa: RUF012 - a frozen config, copied per instance
    #: Published every hour when the schedule has nothing for that hour.
    every_hour: dict = {}  # noqa: RUF012
    start_ns: int = T0
    hours: int = 0


class GaugeReplay(Actor):
    """Publishes the four gauge topics on the hour, as the live actors would."""

    def on_start(self) -> None:
        import pandas as pd

        cfg = self.config
        for k in range(cfg.hours + 1):
            at = cfg.start_ns + k * H_NS + 60 * 10**9
            self.clock.set_time_alert_ns(
                name=f"gauge-{k}", alert_time_ns=at, callback=self._publish
            )
        del pd

    def _publish(self, event) -> None:
        now = self.clock.timestamp_ns() // 1_000_000
        hour = now // 3_600_000 * 3_600_000
        sent = self.config.schedule.get(hour) or self.config.schedule.get(str(hour))
        for topic, payload in (sent or self.config.every_hour).items():
            self.msgbus.publish(topic=topic, msg={**payload, "at": now})


def calm(symbols: list[str], **over) -> dict:
    """Gauges that let every call through: mood up, BTC up, no flush."""
    out = {
        actors.UNIVERSE: {"symbols": symbols},
        actors.MOOD: {"mood": 0.5},
        actors.BTC: {"d30": 0.05, "d7": 0.01},
        actors.FLUSH: {"on": False},
    }
    out.update(over)
    return out


def engine(instruments, usdt: float = 10_000.0, venue: str = "BINANCE") -> BacktestEngine:
    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    e.add_venue(
        venue=Venue(venue),
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(usdt, USDT)],
    )
    for i in instruments:
        e.add_instrument(i)
    return e


def quiet_base(
    q: float = 20_000.0,
    burst: float = 2.9,
    last: float = 1.04,
    swing: float = 0.03,
    month: float = 2.0,
) -> list[tuple[float, ...]]:
    """A week within 6% on half the month's volume, then four hours above its high.

    `swing` is the base's half-width; `month` the volume before the base, in units of it.
    """
    rows = []
    for k in range(900):
        px = 1.0 + swing * math.sin(k / 5)
        rows.append((px, px * 1.005, px * 0.995, px, month * q if k < 730 else q))
    for k in range(880, 900):
        o, h, low, c, _ = rows[k]
        rows[k] = (o, h, low, c, 0.5 * q)
    for k in range(4):
        px = last + 0.005 * k
        rows.append((px, px * 1.002, px * 0.998, px, burst * q))
    return rows
