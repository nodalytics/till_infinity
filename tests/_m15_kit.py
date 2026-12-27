"""EURUSD hourly bars with quotes inside them, and an engine, for running `m15`."""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.strategies.m15.m15 import M15, M15Config

H_NS = 3_600 * 10**9
#: 2026-01-05T00:00Z, a Monday.
MONDAY = 1_767_571_200 * 10**9
EURUSD = TestInstrumentProvider.default_fx_ccy("EUR/USD")
BAR = BarType.from_str(f"{EURUSD.id}-1-HOUR-MID-EXTERNAL")


def rising(n: int = 20, start: float = 1.1000, step: float = 0.0010) -> list[float]:
    """Closes climbing `step` an hour: %K pins near 100 once 14 bars exist."""
    return [start + k * step for k in range(n)]


def bars(closes: list[float], start: int = MONDAY, spread: float = 0.00010):
    """One hourly bar per close, range 5 pips each side, and a quote at each bar's close."""
    out_bars, out_quotes = [], []
    for k, c in enumerate(closes):
        end = start + (k + 1) * H_NS
        o = closes[k - 1] if k else c
        px = EURUSD.make_price
        out_bars.append(
            Bar(BAR, px(o), px(max(o, c) + 0.0005), px(min(o, c) - 0.0005), px(c),
                EURUSD.make_qty(1_000_000), end, end)
        )  # fmt: skip
        q = EURUSD.make_qty(1_000_000)
        bid, ask = px(c - spread / 2), px(c + spread / 2)
        out_quotes.append(QuoteTick(EURUSD.id, bid, ask, q, q, end - 1, end - 1))
    return out_bars, out_quotes


def run(
    closes: list[float],
    *,
    start: int = MONDAY,
    spread: float = 0.00010,
    oms: OmsType = OmsType.HEDGING,
    **config,
):
    """Run one `m15` desk over `closes`; returns the strategy and the engine."""
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=EURUSD.id.venue,
        oms_type=oms,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(100_000, USD)],
    )
    engine.add_instrument(EURUSD)
    b, q = bars(closes, start, spread)
    engine.add_data(q)
    engine.add_data(b)
    params = {"trade_size": Decimal(10_000), "risk": 0.0, **config}
    strategy = M15(M15Config(instrument_id=EURUSD.id, bar_type=BAR, order_id_tag="M15", **params))
    engine.add_strategy(strategy)
    engine.run()
    return strategy, engine
