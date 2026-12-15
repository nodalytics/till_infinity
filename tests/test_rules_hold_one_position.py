"""Seven signal rules hold one position at a time and trail the stop they hold.

On the hedging account an opposite market order opens a second position beside
the first, so a rule that only remembers its side stacks positions - `ema_cross`
on one synthetic month held up to 45 at once. And a `Trailing` that nothing
advances leaves the declared stop where it was put, whatever `trail_atr` says.
"""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise

import pytest

from till_infinity.strategies.bb_reversion import BBReversion, BBReversionConfig
from till_infinity.strategies.conformal_reversion import (
    ConformalReversion,
    ConformalReversionConfig,
)
from till_infinity.strategies.ema_cross import EMACross, EMACrossConfig
from till_infinity.strategies.knn_vote import KNNVote, KNNVoteConfig
from till_infinity.strategies.macd import MACD, MACDConfig
from till_infinity.strategies.rsi import RSI, RSIConfig
from till_infinity.strategies.sma_cross import SMACross, SMACrossConfig

RULES = {
    "ema_cross": (EMACross, EMACrossConfig),
    "sma_cross": (SMACross, SMACrossConfig),
    "macd": (MACD, MACDConfig),
    "rsi": (RSI, RSIConfig),
    "bb_reversion": (BBReversion, BBReversionConfig),
    "conformal_reversion": (ConformalReversion, ConformalReversionConfig),
    "knn_vote": (KNNVote, KNNVoteConfig),
}

#: The five whose opposite signal is a reversal. The two reversion rules also
#: exit at the centre, so most of their closes are not reversals.
REVERSING = ("ema_cross", "sma_cross", "macd", "rsi", "knn_vote")


def most_open_at_once(spans: list[tuple[int, int | None]]) -> int:
    """The largest number of `(opened, closed)` spans live at one instant.

    A close at the same nanosecond as an open counts as before it: a reversal
    closes and reopens on one bar, and that is one position at a time.
    """
    events = []
    for opened, closed in spans:
        events.append((opened, 1))
        if closed is not None:
            events.append((closed, -1))
    live = most = 0
    for _, step in sorted(events):
        live += step
        most = max(most, live)
    return most


def test_the_overlap_count_sees_a_stack_and_passes_a_handover() -> None:
    """The control for the engine assertions below: the counter can fail.

    Two spans overlapping read 2, and a close and an open on the same
    nanosecond - which is what a reversal is - read 1.
    """
    assert most_open_at_once([(0, 10), (5, 20)]) == 2
    assert most_open_at_once([(0, 10), (10, 20)]) == 1
    assert most_open_at_once([(0, None), (5, None), (6, 7)]) == 3


def _bars(n: int = 4000, seed: int = 11):
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    close = 1.10 * np.exp(np.cumsum(rng.standard_normal(n) * 0.0012))
    op = np.r_[close[0], close[:-1]]
    return pd.DataFrame(
        {
            "open": op,
            "high": np.maximum(op, close) * (1 + np.abs(rng.standard_normal(n)) * 0.0006),
            "low": np.minimum(op, close) * (1 - np.abs(rng.standard_normal(n)) * 0.0006),
            "close": close,
            "volume": np.abs(rng.standard_normal(n)) * 400 + 100,
        },
        index=pd.date_range("2024-01-01", periods=n, freq="15min", tz="UTC"),
    )


def _run(name: str) -> dict:
    """One hedging-account engine run; every count is read before `dispose`."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    venue = Venue("SIM")
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1_000_000, USD)],
    )
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD", venue)
    engine.add_instrument(inst)
    bar_type = BarType.from_str(f"{inst.id}-15-MINUTE-LAST-EXTERNAL")
    engine.add_data(BarDataWrangler(bar_type, inst).process(_bars()))
    rule, config = RULES[name]
    # The reversal is under test, not the periods: at 50/200 the trail exits every
    # position on these 4,000 bars before the averages cross back.
    fast = {"fast_period": 10, "slow_period": 20} if name == "ema_cross" else {}
    # A 1,000-row neighbour window is a minute of this run for no change in what is tested.
    fast = {"window": 300} if name == "knn_vote" else fast
    engine.add_strategy(
        rule(config(instrument_id=inst.id, bar_type=bar_type, trade_size=Decimal("10000"), **fast))
    )
    engine.run()

    positions = engine.cache.positions()
    orders = engine.cache.orders()
    stops = [o for o in orders if o.order_type == OrderType.STOP_MARKET]
    opened_at = {p.id: float(p.avg_px_open) for p in positions}
    moves = []
    for stop in stops:
        # The engine also emits `OrderUpdated` without a new trigger, so the
        # trail is read as triggers that differ from the declared one.
        declared = float(stop.events[0].options["trigger_price"])
        asked = [declared] + [
            float(e.trigger_price)
            for e in stop.events
            if type(e).__name__ == "OrderUpdated" and e.trigger_price is not None
        ]
        if any(a != declared for a in asked):
            entry = opened_at.get(stop.position_id)
            moves.append((1 if stop.side == OrderSide.SELL else -1, asked, entry))
    out = {
        "longs": sum(1 for p in positions if p.entry == OrderSide.BUY),
        "shorts": sum(1 for p in positions if p.entry == OrderSide.SELL),
        "most_open": most_open_at_once(
            [(p.ts_opened, p.ts_closed if p.is_closed else None) for p in positions]
        ),
        "closed_by_market": sum(
            1 for o in orders if o.is_reduce_only and o.order_type == OrderType.MARKET
        ),
        "stops": len(stops),
        "moves": moves,
    }
    engine.dispose()
    return out


@pytest.fixture(scope="module", params=list(RULES))
def run(request):
    return request.param, _run(request.param)


def test_the_rule_traded_both_ways(run) -> None:
    """Proves the chain ran: a rule that never entered passes every other test."""
    name, out = run
    assert out["longs"] > 0, f"{name}: no long position in {out['shorts']} shorts"
    assert out["shorts"] > 0, f"{name}: no short position in {out['longs']} longs"


def test_never_more_than_one_position_open(run) -> None:
    """An opposite signal closes the held position before the next one opens."""
    name, out = run
    assert out["most_open"] == 1, f"{name} held {out['most_open']} positions at once"


def test_an_opposite_signal_closes_by_market(run) -> None:
    """The reversal path is exercised, not only the stop."""
    name, out = run
    if name not in REVERSING:
        pytest.skip("its market closes are mostly the centre exit")
    assert out["closed_by_market"] > 0, f"{name}: no position was closed on a reversal"


def test_the_held_stop_is_trailed_and_only_ever_tightened(run) -> None:
    """`trail_atr` reaches the venue, and no modify loosens the stop.

    A long's stop is a SELL (+1 here) and may only rise; a short's only fall.
    """
    name, out = run
    assert out["moves"], f"{name}: {out['stops']} stops held and none was ever moved"
    for direction, asked, _ in out["moves"]:
        steps = [b - a for a, b in pairwise(asked)]
        assert all(direction * s >= 0 for s in steps), f"{name} loosened a stop: {asked}"


def test_the_trail_waits_to_be_armed(run) -> None:
    """The declared stop holds until the close has gone `arm_atr` in the trade's favour.

    With the default 1.0 ATR arm and 1.0 ATR trail, the first tightening lands at
    breakeven or better, so no moved stop may sit on the losing side of the fill.
    Unarmed, the trail tightens from the first bar and this fails on most stops.
    """
    name, out = run
    tick = 1e-5
    losing = [
        (direction, asked[1], entry)
        for direction, asked, entry in out["moves"]
        if entry is not None and direction * (asked[1] - entry) < -tick
    ]
    assert out["moves"], f"{name}: no stop was moved, so arming was never reached"
    assert not losing, f"{name}: {len(losing)} stops tightened before arming: {losing[:3]}"
