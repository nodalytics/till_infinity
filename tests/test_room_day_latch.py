"""A flush or pump day, once found, holds to its `until` across re-reads and restarts.

The small coins are picked by the day's volume, so the 2026-12-30 pump read 15% at 00:05 and
under the 15% bar after a restart, which reopened the short side for the rest of the day."""

from __future__ import annotations

import json
from types import SimpleNamespace

from till_infinity.risk.room import actors, market

PUMP_ON = {"today": "2026-12-31", "on": True, "last": "2026-12-30", "share": 0.15,
           "until": "2027-01-06", "stay": 7}  # fmt: skip
LOST = {"today": "2026-12-31", "on": False, "last": None, "share": 0.0, "until": None, "stay": 7}


def test_a_re_read_that_lost_the_day_keeps_it():
    held = {"last": "2026-12-30", "share": 0.15, "until": "2027-01-06"}
    out = market.latch(LOST, held)
    assert (out["on"], out["last"], out["until"]) == (True, "2026-12-30", "2027-01-06")
    assert out["today"] == "2026-12-31"


def test_the_control_a_held_day_lifts_after_its_until():
    held = {"last": "2026-12-30", "share": 0.15, "until": "2027-01-06"}
    assert market.latch({**LOST, "today": "2027-01-07"}, held)["on"] is False
    assert market.latch({**LOST, "today": "2027-01-06"}, held)["on"] is True


def test_a_newer_day_replaces_the_held_one_and_nothing_held_passes_through():
    held = {"last": "2026-12-30", "share": 0.15, "until": "2027-01-06"}
    newer = {**PUMP_ON, "today": "2027-01-03", "last": "2027-01-02", "until": "2027-01-09"}
    assert market.latch(newer, held)["last"] == "2027-01-02"
    assert market.latch(LOST, None) == LOST


class Cache(dict):
    def get(self, key):  # type: ignore[override]
        return super().get(key)

    def add(self, key, value):
        self[key] = value


def settle(cache: Cache, payload: dict) -> dict:
    """Calls the production `settle` with the actor's cache and log swapped for stand-ins."""
    g = SimpleNamespace(
        topic=actors.PumpWatch.topic, said=actors.PumpWatch.said,
        _cfg=SimpleNamespace(scope="Room-X", stay_days=7),
        cache=cache, log=SimpleNamespace(info=lambda _m: None),
    )  # fmt: skip
    g._announced = lambda: actors.PumpWatch._announced(g)  # type: ignore[attr-defined]
    return actors.PumpWatch.settle(g, payload)  # type: ignore[arg-type]


def test_a_restart_keeps_the_day_the_gauge_found_before_it():
    cache = Cache()
    assert settle(cache, PUMP_ON)["on"] is True
    assert settle(cache, LOST)["on"] is True


def test_a_node_from_before_the_latch_takes_the_day_the_watch_announced():
    """Production ran without the latch: the watch's cached `pump_day` is the only record."""
    cache = Cache({"room-watch-Room-X": json.dumps({"pump_day": "2026-12-30"}).encode()})
    out = settle(cache, LOST)
    assert (out["on"], out["until"]) == (True, "2027-01-06")


def test_the_control_nothing_found_and_nothing_announced_stays_off():
    assert settle(Cache(), LOST)["on"] is False
