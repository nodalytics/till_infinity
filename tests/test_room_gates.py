"""Room's two market gates as pure functions, which room and the market watcher both call.

An alert that disagrees with what room does is worse than none, so the watcher cannot
keep its own copy of these rules; these tests pin the reasons and their order.
"""

from till_infinity.risk.room import actors
from till_infinity.risk.room.gates import (
    LongBounds,
    ShortBounds,
    fresh,
    long_gate,
    short_gate,
)

NOW = 1_800_000_000_000
H = 3_600_000
LONG = LongBounds(flush_rule=True, btc_filter=True, bounce_size=1.0, mood_min=0.35)
SHORT = ShortBounds(btc_min=-0.20, btc_max=0.0, stale_hours=2.0, margin="isolated")


def gauges(**over) -> dict:
    """A market every gate lets through: no flush, BTC up, mood 0.5, no pump."""
    g = {
        actors.FLUSH: {"on": False, "at": NOW},
        actors.BTC: {"d30": 0.05, "d7": 0.01, "at": NOW},
        actors.MOOD: {"mood": 0.5, "at": NOW},
        actors.PUMP: {"on": False, "at": NOW},
        actors.PERPS: {"symbols": [], "at": NOW},
    }
    for k, v in over.items():
        g[getattr(actors, k)] = v
    return g


def test_a_healthy_market_opens_the_long_gate():
    """The control: without it, a gate that always closes would pass every test below."""
    assert long_gate(gauges(), NOW, LONG) == ("", 1.0, 0.5, False)


def test_the_long_gate_names_each_reason_in_rooms_order():
    """Flush first, then BTC, then mood: the order room has always applied them in."""
    assert long_gate(gauges(FLUSH={"on": True, "at": NOW}), NOW, LONG)[0] == "flush"
    assert long_gate(gauges(FLUSH=None), NOW, LONG)[0] == "flush_unmeasured"
    assert long_gate(gauges(BTC=None), NOW, LONG)[0] == "btc_unmeasured"
    shut = long_gate(gauges(BTC={"d30": -0.05, "d7": 0.0, "at": NOW}), NOW, LONG)
    assert shut[:2] == ("btc", 0.0)
    assert long_gate(gauges(MOOD={"mood": 0.30, "at": NOW}), NOW, LONG)[:3] == ("mood", 1.0, 0.30)
    assert long_gate(gauges(MOOD={"mood": 0.35, "at": NOW}), NOW, LONG)[0] == ""


def test_a_reading_older_than_its_window_is_no_reading():
    """BTC is read every 30 minutes and trusted for an hour; a minute past that it is gone."""
    old = {"d30": 0.05, "d7": 0.01, "at": NOW - H - 60_000}
    assert long_gate(gauges(BTC=old), NOW, LONG)[0] == "btc_unmeasured"
    assert fresh({"at": NOW - H}, NOW, 1) is not None
    assert fresh(None, NOW, 1) is None


def test_the_short_gate_rests_on_stale_margin_btc_and_pump_in_that_order():
    """Each reason only binds once every earlier one has passed."""
    assert short_gate(gauges(), NOW, SHORT, "ISOLATED_MARGIN") == (
        "btc",
        "BTC 30d +5.0% outside -20%..+0%",
    )
    down = {"d30": -0.05, "d7": 0.0, "at": NOW}
    assert short_gate(gauges(BTC=down), NOW, SHORT, "ISOLATED_MARGIN") == ("", "")
    assert short_gate(gauges(BTC=down, PERPS=None), NOW, SHORT, "ISOLATED_MARGIN") == (
        "stale",
        actors.PERPS,
    )
    assert short_gate(gauges(BTC=down), NOW, SHORT, "unread")[0] == "margin"
    pump = {"on": True, "last": "2026-12-30", "until": "2027-01-06", "at": NOW}
    assert short_gate(gauges(BTC=down, PUMP=pump), NOW, SHORT, "ISOLATED_MARGIN") == (
        "pump",
        "pump day 2026-12-30 until 2027-01-06",
    )
