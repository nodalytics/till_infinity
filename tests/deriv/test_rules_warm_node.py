"""`bands` and `zones` warm from history at start, on a real node against the local Deriv.

Without it a restart leaves them blind for their longest window: `bands`' 50-bar average
is 12.5 hours at 15m, and every deploy is a restart. Nautilus hands requested bars to the
registered indicators and never to `on_bar`, so warming must trade nothing.
"""

from __future__ import annotations

import asyncio
import random
import time
from decimal import Decimal

from till_infinity.strategies.bands import Bands, BandsConfig
from till_infinity.strategies.zones import Zones, ZonesConfig

from .fake_server import FakeDeriv, until
from .test_node_e2e import BAR_TYPE, UNDERLYING, Recorder, _drive

HISTORY = 600  # one-minute candles the venue holds


def history(server: FakeDeriv) -> None:
    live = server._replies["ticks_history"]
    rng = random.Random(3)
    now = int(time.time()) // 60 * 60
    candles, price = [], 40_000.0
    for i in range(HISTORY, 0, -1):
        opened = now - 60 * i
        high, low = price + abs(rng.gauss(0, 20)), price - abs(rng.gauss(0, 20))
        close = rng.uniform(low, high)
        candles.append({"epoch": opened, "open": price, "high": high, "low": low, "close": close})
        price = close

    def reply(request: dict) -> dict:
        if request.get("subscribe") or "start" not in request:
            return live(request) if callable(live) else live
        return {"candles": candles[-int(request["count"]) :]}

    server.on("ticks_history", reply)


def _rules(warm_bars: int | None):
    extra = {} if warm_bars is None else {"warm_bars": warm_bars}
    bands = Bands(
        BandsConfig(instrument_id=UNDERLYING, bar_type=BAR_TYPE, order_id_tag="B", **extra)
    )
    zones = Zones(
        ZonesConfig(
            instrument_id=UNDERLYING,
            bar_type=BAR_TYPE,
            trade_size=Decimal("0.01"),
            order_id_tag="Z",
            **extra,
        )
    )
    return bands, zones


def _warm(bands: Bands, zones: Zones) -> bool:
    ready = bands.slow.initialized and bands.atr.initialized and bands.knn.initialized
    return ready and zones.levels.initialized


def test_both_rules_are_warm_moments_after_start_and_traded_none_of_the_history() -> None:
    """`bands` asks for 200 bars and `zones` for 500; both are ready within seconds, with
    no order placed on any of the history."""
    bands, zones = _rules(None)

    async def body(node, probe, server, issued) -> None:
        await until(lambda: _warm(bands, zones), timeout=15.0)
        asked = sorted(r["count"] for r in server.requests("ticks_history") if "start" in r)
        assert asked == [200, 500]
        for rule in (bands, zones):
            assert probe.cache.orders(strategy_id=rule.id) == []

    _drive(body, strategy=Recorder(buy=False), setup=history, others=(bands, zones))


def test_with_warming_off_they_stay_cold_as_they_did_before() -> None:
    """The control: the same start with `warm_bars = 0` asks for no history, and the
    indicators are still cold, so the test above is measuring the warm-up."""
    bands, zones = _rules(0)

    async def body(node, probe, server, issued) -> None:
        await until(lambda: probe.is_running, timeout=15.0)
        await asyncio.sleep(2.0)
        assert [r for r in server.requests("ticks_history") if "start" in r] == []
        assert not bands.slow.initialized
        assert not bands.knn.initialized
        assert not zones.levels.initialized

    _drive(body, strategy=Recorder(buy=False), setup=history, others=(bands, zones))
