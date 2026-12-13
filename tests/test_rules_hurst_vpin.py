"""Hurst/VPIN: a persistence regime, an informed-flow side, and the exits the tutorial names.

Every gate below runs beside a control that passes, so a dead gate cannot read
as a strict one, and the engine runs prove the chain was exercised before any
zero is read as a decline.
"""

from __future__ import annotations

import math
import random
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.model.data import BarType

from till_infinity.indicators.hurst import LAGS, noise_slope, rescaled_range
from till_infinity.strategies.nfi.hurst_vpin import HurstVpin, HurstVpinConfig, bucket_for

VENUE = "BINANCE"
BUCKET = 500_000
VALUE_BARS = f"BTCUSDT.{VENUE}-{BUCKET}-VALUE-LAST-INTERNAL"


def _config(**kw) -> HurstVpinConfig:
    base = {
        "instrument_id": f"BTCUSDT.{VENUE}",
        "bar_type": BarType.from_str(VALUE_BARS),
        "trade_size": Decimal("0.01"),
        "risk": 0.0,
    }
    return HurstVpinConfig(**(base | kw))


# ------------------------------------------------------------------ the regime


def _noise_windows(count: int, seed: int, phi: float = 0.0) -> list[float]:
    rng = random.Random(seed)
    out = []
    for _ in range(count):
        previous, returns = 0.0, []
        for _ in range(128):
            previous = phi * previous + rng.gauss(0.0, 1.0)
            returns.append(previous)
        out.append(rescaled_range(returns, LAGS))
    return out


def test_raw_rescaled_range_reads_above_one_half_on_noise() -> None:
    """The tutorial's 0.55 gate on the raw estimate passes most noise windows.

    Anis and Lloyd's small-sample expectation puts iid noise at 0.624 for lags
    4-32. If this stops failing the tutorial, `hurst_corrected` is unneeded.
    """
    raw = _noise_windows(300, seed=1)
    assert noise_slope(LAGS) == pytest.approx(0.624, abs=0.002)
    assert np.mean(raw) == pytest.approx(0.624, abs=0.02)
    assert np.mean([h >= 0.55 for h in raw]) > 0.8, "the raw gate no longer passes noise"


def test_the_corrected_gate_admits_persistence_and_little_noise() -> None:
    """The control: the same gate passes AR(+0.3) returns most of the time."""
    bias = noise_slope(LAGS) - 0.5
    noise = [h - bias for h in _noise_windows(300, seed=2)]
    trend = [h - bias for h in _noise_windows(300, seed=3, phi=0.3)]
    revert = [h - bias for h in _noise_windows(300, seed=4, phi=-0.3)]
    assert np.mean(noise) == pytest.approx(0.5, abs=0.02)
    assert np.mean([h >= 0.55 for h in noise]) < 0.25
    assert np.mean([h >= 0.55 for h in trend]) > 0.6, "the gate refuses real persistence"
    assert np.mean(revert) < np.mean(noise) < np.mean(trend)


# --------------------------------------------------------------------- the flow


def test_the_ramp_is_a_distance_from_the_noise_floor() -> None:
    """Zero at the floor, full at the threshold, linear between, never above one."""
    w = HurstVpin.weight
    assert w(0.10, 0.10, 0.30, True) == 0.0
    assert w(0.20, 0.10, 0.30, True) == pytest.approx(0.5)
    assert w(0.30, 0.10, 0.30, True) == 1.0
    assert w(0.90, 0.10, 0.30, True) == 1.0
    assert w(math.nan, 0.10, 0.30, True) == 0.0


def test_the_published_gate_is_a_step_at_the_threshold() -> None:
    """`vpin_ramp=False` is the tutorial: anything under 0.30 trades nothing."""
    w = HurstVpin.weight
    assert w(0.29, 0.10, 0.30, False) == 0.0
    assert w(0.30, 0.10, 0.30, False) == 1.0


def test_a_floor_above_the_threshold_still_needs_flow_above_the_floor() -> None:
    """With few trades per bucket random signs read above 0.30; that is not flow."""
    assert HurstVpin.weight(0.35, 0.40, 0.30, True) == 0.0
    assert HurstVpin.weight(0.45, 0.40, 0.30, True) == 1.0


# ------------------------------------------------------------- configuration


def test_the_bucket_comes_from_a_value_bar_or_from_the_config() -> None:
    assert bucket_for(_config()) == BUCKET
    minute = BarType.from_str(f"BTCUSDT.{VENUE}-15-MINUTE-LAST-EXTERNAL")
    assert bucket_for(_config(bar_type=minute)) == 0.0
    assert bucket_for(_config(bar_type=minute, bucket_value=1e6)) == 1e6


def test_an_exit_threshold_above_the_entry_is_refused() -> None:
    """It would close every position on the bar after opening it."""
    with pytest.raises(ValueError, match="hurst_exit"):
        HurstVpin(_config(hurst_enter=0.5, hurst_exit=0.6))


def test_the_rule_is_nameable_and_is_not_in_the_traded_book() -> None:
    from till_infinity.node import desks
    from till_infinity.strategies._leaves import BY_RULE

    assert BY_RULE["hurst_vpin"].strategy is HurstVpin
    assert BY_RULE["hurst_vpin"].tag == "HVP"
    assert "hurst_vpin" not in desks.rules(), "hurst_vpin was promoted into the default book"


# ------------------------------------------------------------------ the engine


def _tape(n: int, seed: int, informed: float, aggressor: bool = True):
    """Trades at BTC scale whose drift persists for a few bars, so bar returns are
    autocorrelated, and whose takers lean with it by `informed` (0 is random signs)."""
    rng = np.random.default_rng(seed)
    shocks = rng.standard_normal(n) * 1.2e-5
    drift = np.zeros(n)
    for i in range(1, n):
        drift[i] = (1.0 - 1.0 / 150.0) * drift[i - 1] + shocks[i]
    regime = np.sign(drift)
    steps = rng.standard_normal(n) * 2e-4 + drift
    prices = 60_000.0 * np.exp(np.cumsum(steps))
    sizes = np.round(rng.exponential(0.25, n) + 0.001, 6)
    buys = rng.random(n) < 0.5 + informed * regime
    stamps = 1_700_000_000_000_000_000 + np.arange(n, dtype=np.int64) * 1_000_000_000
    return prices, sizes, buys if aggressor else None, stamps


class _Recorded(HurstVpin):
    """Records what `on_bar` saw, so the tests can assert on the reading and the fill."""

    def __init__(self, config: HurstVpinConfig) -> None:
        super().__init__(config)
        self.seen: list[tuple[int, int]] = []
        self.decided: list[float] = []

    def _decide(self, close: float, regime: float) -> None:
        assert self.vpin is not None
        self.seen.append((self.counts["bars"], self.vpin.closed))
        super()._decide(close, regime)

    def _enter(self, side: int, weight: float, price: float, regime: float) -> None:
        self.decided.append(price)
        super()._enter(side, weight, price, regime)


def _run(n: int = 30_000, seed: int = 5, informed: float = 0.2, aggressor: bool = True, **kw):
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.data import QuoteTick, TradeTick
    from nautilus_trader.model.enums import AccountType, AggressorSide, OmsType
    from nautilus_trader.model.identifiers import TradeId, Venue
    from nautilus_trader.model.objects import Money, Price, Quantity
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.btcusdt_binance()
    engine.add_venue(
        venue=Venue(VENUE),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(50_000_000, instrument.quote_currency)],
    )
    engine.add_instrument(instrument)
    prices, sizes, buys, stamps = _tape(n, seed, informed, aggressor)
    data = []
    for i in range(n):
        price, at = float(prices[i]), int(stamps[i])
        half = price * 0.5e-4
        data.append(
            QuoteTick(
                instrument_id=instrument.id,
                bid_price=Price(price - half, 2),
                ask_price=Price(price + half, 2),
                bid_size=Quantity(100, 6),
                ask_size=Quantity(100, 6),
                ts_event=at - 1,
                ts_init=at - 1,
            )
        )
        if buys is None:
            side = AggressorSide.NO_AGGRESSOR
        else:
            side = AggressorSide.BUYER if buys[i] else AggressorSide.SELLER
        data.append(
            TradeTick(
                instrument_id=instrument.id,
                price=Price(price, 2),
                size=Quantity(float(sizes[i]), 6),
                aggressor_side=side,
                trade_id=TradeId(str(i)),
                ts_event=at,
                ts_init=at,
            )
        )
    engine.add_data(data)
    strategy = _Recorded(_config(instrument_id=instrument.id, trade_size=Decimal("0.01"), **kw))
    engine.add_strategy(strategy)
    engine.run()
    out = {
        "counts": dict(strategy.counts),
        "orders": list(engine.cache.orders()),
        "positions": list(engine.cache.positions()),
        "seen": list(strategy.seen),
        "decided": list(strategy.decided),
        "hurst_warm": strategy.hurst.initialized,
    }
    engine.dispose()
    return out


@pytest.fixture(scope="module")
def informed():
    return _run()


def test_the_bucket_is_the_bar(informed) -> None:
    """At the bar's own step, the decision reads VPIN with this bar's bucket closed.

    Read in `on_bar` it is one bucket late on every bar: the aggregator takes the
    closing trade at a higher priority than the rule's own trade handler.
    """
    seen = informed["seen"]
    assert len(seen) > 5, f"only {len(seen)} decisions: the tape is too short to test anything"
    late = [(bars, buckets) for bars, buckets in seen if bars != buckets]
    assert not late, f"{len(late)} bars read a bucket count that was not theirs: {late[:3]}"


def test_informed_flow_trades_both_sides_and_closes_what_it_opens(informed) -> None:
    counts, orders = informed["counts"], informed["orders"]
    from nautilus_trader.model.enums import OrderSide

    assert counts["entries"] > 2, f"counts {counts}"
    sides = {o.side for o in _entries(orders)}
    assert sides == {OrderSide.BUY, OrderSide.SELL}, "one side is dead"
    refused = [o for o in orders if str(o.status) in {"DENIED", "REJECTED"}]
    assert refused == [], f"{len(refused)} orders refused"
    assert sum(1 for p in informed["positions"] if p.is_open) <= 1


def _entries(orders):
    from nautilus_trader.model.enums import OrderType

    return [
        o for o in orders if o.order_type == OrderType.MARKET and not o.is_reduce_only and o.tags
    ]


def test_every_entry_carries_a_venue_held_stop(informed) -> None:
    """The tutorial has no stop; this desk sizes from one and the venue holds it."""
    from nautilus_trader.model.enums import OrderType

    stops = [o for o in informed["orders"] if o.order_type == OrderType.STOP_MARKET]
    assert len(stops) == len(_entries(informed["orders"])) == informed["counts"]["entries"]
    assert all(o.is_reduce_only for o in stops)
    assert any(o.is_closed and o.filled_qty > 0 for o in stops), "no stop ever fired"


def test_the_entry_fills_within_a_spread_of_the_deciding_close(informed) -> None:
    """A tick-fed engine fills a market order at the live quote, not a bar's open."""
    fills = [float(o.avg_px) for o in _entries(informed["orders"])]
    decided = informed["decided"]
    assert fills, "no entry filled"
    assert len(fills) == len(decided)
    worst = max(abs(f - d) / d for f, d in zip(fills, decided, strict=True))
    assert worst < 2e-4, f"an entry filled {worst:.2e} away from the close that decided it"


def test_random_signs_do_not_clear_the_published_gate() -> None:
    """At ~130 trades a bucket random signs read VPIN near 0.11, under the 0.30 gate.

    At ~33 a bucket they read 0.18 to 0.34 and do clear it, which is what
    `floor` and the ramp are for. The control is the same tape with leaning takers.
    """
    gate = {"vpin_ramp": False, "bucket_value": 2_000_000.0}
    flat = _run(informed=0.0, **gate)
    counts = flat["counts"]
    assert flat["hurst_warm"], "Hurst never warmed, so the gate was not reached"
    assert counts["balanced"] > 50, f"the flow gate was barely exercised: {counts}"
    assert counts["entries"] == 0, f"random signs cleared a 0.30 VPIN: {counts}"
    leaning = _run(informed=0.2, **gate)["counts"]
    assert leaning["entries"] > 0, f"informed flow could not clear the gate either: {leaning}"


def test_a_feed_without_aggressor_sides_says_so_rather_than_reading_quiet() -> None:
    """MT5 publishes no trades: VPIN never warms, and that is a break, not a decline."""
    blind = _run(n=12_000, aggressor=False)
    counts = blind["counts"]
    assert blind["hurst_warm"], "Hurst never warmed, so this proves nothing"
    assert counts["no_flow"] > 0, counts
    assert counts["entries"] == 0, counts


def test_a_position_held_past_the_cap_is_closed() -> None:
    """With the regime exit disabled, the holding cap is the only exit besides the stop."""
    capped = _run(max_holding_secs=120, hurst_exit=-10.0)
    counts = capped["counts"]
    assert counts["entries"] > 0, counts
    assert counts["timeouts"] > 0, counts
    assert counts["regime_exits"] == 0


def test_a_regime_that_decays_below_the_exit_closes_the_position() -> None:
    """Gates set inside the tape's own Hurst range, so the regime both opens and closes."""
    decaying = _run(hurst_enter=0.70, hurst_exit=0.69, max_holding_secs=10**6)
    counts = decaying["counts"]
    assert counts["calm"] > 0, f"the entry gate refused nothing, so it was not exercised: {counts}"
    assert counts["regime_exits"] > 0, counts
    assert counts["timeouts"] == 0
