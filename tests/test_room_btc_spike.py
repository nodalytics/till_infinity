"""The BTC volatility-spike alert: the last closed hour's move against the 30 days before it.

A spike is said once, by whichever room reads it first; both rooms read the same BTC.
"""

from till_infinity.risk.room import actors
from till_infinity.risk.room.gates import LongBounds
from till_infinity.risk.room.market import btc
from till_infinity.risk.room.watch import GRACE_MS, Watch

T0 = 1_800_000_000_000
MIN = 60_000
LONG = LongBounds(flush_rule=False, btc_filter=True, bounce_size=1.0, mood_min=0.35)


def path(last: float) -> list[float]:
    """721 hourly closes moving +-0.5% in turn, the last closed hour moving `last`, and the
    open hour flat on it."""
    closes = [100.0]
    for k in range(1, 720):
        closes.append(closes[-1] * (1.005 if k % 2 else 0.995))
    closes[719] = closes[718] * (1 + last)
    return [*closes, closes[719]]


def test_the_last_closed_hour_is_ranked_among_the_30_days_before_it():
    big, usual = btc(path(-0.03)), btc(path(0.004))
    assert round(big.hour_move, 4) == -0.03
    assert big.hour_rank == 1.0
    assert usual.hour_rank == 0.0


def gauges(now: int, b) -> dict:
    return {
        actors.BTC: {"d30": b.d30, "d7": b.d7, "hour_move": b.hour_move,
                     "hour_rank": b.hour_rank, "at": now},
        actors.MOOD: {"mood": 0.5, "at": now},
    }  # fmt: skip


def watch(venue: str) -> Watch:
    w = Watch(venue, f"BTCUSDT.{venue.upper()}", LONG, None, 60 * MIN, T0 - GRACE_MS, 0.98)
    w.step(gauges(T0, btc(path(0.004))), T0, "")
    return w


def test_a_spike_is_said_once_and_an_ordinary_hour_says_nothing():
    w = watch("Binance")
    assert w.step(gauges(T0 + 5 * MIN, btc(path(0.003))), T0 + 5 * MIN, "") == []
    spike = gauges(T0 + 10 * MIN, btc(path(-0.03)))
    said = w.step(spike, T0 + 10 * MIN, "")
    assert [a["title"] for a in said if "signal" not in a] == [
        "⚡ BTC moved \u22123.0% in an hour, more than any hour in the last 30 days"
    ]
    assert w.step(spike, T0 + 40 * MIN, "") == []


def test_both_rooms_send_the_same_finding_so_the_repeat_check_keeps_one():
    """Each room hosts its own watcher on the same BTC; the alert names no venue and no
    instrument, so the second is the first's repeat."""
    spike = gauges(T0 + 10 * MIN, btc(path(-0.03)))
    a, _ = watch("Binance").step(spike, T0 + 10 * MIN, "")
    b, _ = watch("Bybit").step(spike, T0 + 10 * MIN, "")
    assert a == b


def test_a_zero_threshold_turns_the_spike_alert_off():
    w = Watch("Binance", "BTCUSDT.BINANCE", LONG, None, 60 * MIN, T0 - GRACE_MS, 0.0)
    w.step(gauges(T0, btc(path(0.004))), T0, "")
    assert w.step(gauges(T0 + 10 * MIN, btc(path(-0.03))), T0 + 10 * MIN, "") == []
