"""The node's cache keeps a short tick history, and nothing reads further back.

Nautilus keeps 10,000 quotes per instrument by default, ~200 bytes each, so every
quoted feed held ~2 MB that no rule read. The cap is safe only while every reader
takes the latest tick, which the scan below pins.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.node import live

PACKAGE = Path(live.__file__).resolve().parents[1]
#: A call that reads more than the latest tick, or the latest by index.
HISTORY = re.compile(
    r"\.(quote_ticks|trade_ticks|mark_prices|index_prices)\(|\.(quote|trade)_tick\([^)]*index"
)
LATEST = re.compile(r"\.quote_tick\(")


def _fill(cache: Cache, n: int):
    inst = TestInstrumentProvider.btcusdt_binance()
    cache.add_instrument(inst)
    for k in range(n):
        px = 50_000 + k * 0.01
        cache.add_quote_tick(
            QuoteTick(inst.id, Price(px, 2), Price(px + 1, 2), Quantity(1, 6), Quantity(1, 6), k, k)
        )
    return inst


@pytest.mark.parametrize("redis", ["", "127.0.0.1:6379"])
def test_the_node_keeps_a_short_tick_history(monkeypatch, redis):
    """Both cache configs, in memory and on Redis, carry the cap."""
    monkeypatch.setenv("TRADING_CACHE_REDIS", redis)
    assert live._cache().tick_capacity == live.TICKS_KEPT


def test_the_cap_drops_old_quotes_and_serves_the_latest():
    """Past the cap the oldest go and the latest is still the one served; a cache
    left at Nautilus's default keeps all of them, which is what the cap saves."""
    capped = Cache(config=live._cache())
    inst = _fill(capped, 1_000)
    assert capped.quote_tick_count(inst.id) == live.TICKS_KEPT
    assert capped.quote_tick(inst.id).ts_event == 999

    default = Cache()
    _fill(default, 1_000)
    assert default.quote_tick_count(inst.id) == 1_000


def test_no_rule_reads_tick_history():
    """A reader of older ticks would see at most `TICKS_KEPT` of them and act on
    less history than it was written for. The control proves the scan reads source."""
    readers, latest = [], 0
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text()
        readers += [f"{path.relative_to(PACKAGE)}" for _ in HISTORY.finditer(text)]
        latest += len(LATEST.findall(text))
    assert latest > 0
    assert readers == [], f"reads tick history, raise TICKS_KEPT or read the latest: {readers}"
