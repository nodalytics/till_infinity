"""Hourly bars with a 72-hour range and a break out of it, and an engine to run `coinsig` on."""

from __future__ import annotations

from decimal import Decimal

H = 3_600
#: 2026-01-01T00:00Z.
T0 = 1_767_225_600


def ranged(hours: int = 100, mid: float = 100.0, half: float = 2.0) -> list[tuple[float, ...]]:
    """`(open, high, low, close, volume)` rows oscillating inside `mid +- half`, never closing
    outside the prior bars' range."""
    rows = []
    for k in range(hours):
        c = mid + (0.5 if k % 2 else -0.5)
        rows.append((mid, mid + half, mid - half, c, 10.0))
    return rows


def broken(direction: int = 1, after: int = 100, tail: int = 30) -> list[tuple[float, ...]]:
    """`ranged()` then one bar closing 1 beyond the range in `direction`, then a quiet tail."""
    rows = ranged(after)
    px = 100.0 + direction * 3.0
    rows.append((100.0, max(100.0, px) + 0.1, min(100.0, px) - 0.1, px, 10.0))
    rows += [(px, px + 0.2, px - 0.2, px, 10.0)] * tail
    return rows


def engine(rows: list[tuple[float, ...]]):
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    e = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.btcusdt_binance()
    e.add_venue(
        venue=instrument.id.venue,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(10_000_000, USDT)],
    )
    e.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-1-HOUR-LAST-EXTERNAL")
    frame = pd.DataFrame(
        list(rows),
        columns=["open", "high", "low", "close", "volume"],
        index=pd.to_datetime([T0 + (k + 1) * H for k in range(len(rows))], unit="s", utc=True),
    )
    e.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    return e, instrument, bar_type


def run(rows, halt: bytes | None = None, **settings):
    """The rule over `rows`, sized at a flat 0.01 BTC, with `halt` in the cache before the first
    bar as a restart would leave it; returns the engine and the strategy."""
    from till_infinity.strategies.coinsig.coinsig import HALT_KEY, Coinsig, CoinsigConfig

    e, instrument, bar_type = engine(rows)
    rule = Coinsig(CoinsigConfig(instrument_id=instrument.id, bar_type=bar_type,
                                 trade_size=Decimal("0.01"), **settings))  # fmt: skip
    e.add_strategy(rule)
    if halt is not None:
        e.cache.add(HALT_KEY, halt)
    e.run()
    return e, rule
