"""NFI's 4h and 1d trend readings: read only from closed candles, published, and gating V2.

The readings were measured as entry gates on closed 4h candles and on UTC days closed with
their 20:00 candle (`quant-research` `research/docs/nfi-htf.md`); a reading that saw a candle
still forming would be a different filter from the one that passed. Through `_nfi.Frame`,
`_slow.Slow` and the production desks in a backtest engine.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from test_nfi_stop import _engine, _fills
from test_rules_nfi import walk

from till_infinity.strategies.nfi import _nfi, _slow, nfi_v2, nfi_v3, nfi_v6
from till_infinity.strategies.nfi._nfi import STEP, Frame

H4, DAY = _slow.H4, _slow.DAY
#: A Monday 00:00 UTC, so 4h and day boundaries fall on whole candles.
T0 = 1_798_243_200 - 400 * DAY


def _candles(frame: Frame, start: int, count: int, price: float = 10.0, high: float = 0.0):
    for i in range(count):
        t = start + i * STEP
        frame.update_raw(t, price, high or price, price, price, 1.0)


def test_a_4h_candle_is_read_only_after_its_last_5m_candle_folds():
    """47 of a 4h candle's 48 five-minute candles leave it unread; the 48th adds it with the
    highest high and the last close. Reading it earlier would let the gate see the future of
    the hour it decides in."""
    frame = Frame()
    _candles(frame, T0, 47, high=11.0)
    assert T0 not in frame.slow.bars
    frame.update_raw(T0 + 47 * STEP, 10.0, 10.5, 9.0, 9.5, 1.0)
    assert frame.slow.bars[T0] == (11.0, 9.5)


def test_a_4h_candle_whose_first_5m_candles_were_not_seen_is_not_added():
    """A frame warmed from the middle of a 4h candle saw only part of its high; the venue's
    history has the whole one, and a partial must not overwrite it. Control: the next candle,
    seen from its first 5m candle, is added."""
    frame = Frame()
    frame.slow.add(T0, 12.0, 10.0)
    _candles(frame, T0 + 12 * STEP, 36 + 48)
    assert frame.slow.bars[T0] == (12.0, 10.0)
    assert frame.slow.bars[T0 + H4] == (10.0, 10.0)


def _rise(slow: _slow.Slow, n: int, step: float = 0.01, start: int = T0) -> float:
    price = 100.0
    for i in range(n):
        price *= 1 + step
        slow.add(start + i * H4, price, price)
    return price


def test_readings_appear_when_their_windows_fill_and_not_before():
    """An EMA50 is read from 150 bars, 4h candles or closed days, and the 30-day high from 30
    days. One short, the key is absent rather than a reading of a barely seeded average."""
    slow = _slow.Slow()
    _rise(slow, 149)
    assert "trend_4h" not in slow.readings()
    slow.add(T0 + 149 * H4, 1e6, 1e6)
    assert slow.readings()["trend_4h"] == "up"
    slow = _slow.Slow()
    _rise(slow, 149 * 6, step=0.0005)
    assert "trend_1d" not in slow.readings()
    assert "dd_30d" in slow.readings()
    _rise(slow, 150 * 6, step=0.0005)
    assert slow.readings()["trend_1d"] == "up"


def test_the_4h_slope_is_read_over_six_candles():
    """A dip six candles back and a partial recovery: the EMA is above its value five candles
    back and below its value six back, so the measured six-candle slope reads down."""
    slow = _slow.Slow()
    for i in range(200):
        slow.add(T0 + i * H4, 100.0, 100.0)
    slow.add(T0 + 200 * H4, 100.0, 50.0)
    for i in range(201, 206):
        slow.add(T0 + i * H4, 101.0, 101.0)
    assert slow.readings()["trend_4h"] == "down"


def test_a_rise_reads_up_and_a_fall_reads_down_with_signed_distances():
    up, down = _slow.Slow(), _slow.Slow()
    _rise(up, 160 * 6, step=0.002)
    _rise(down, 160 * 6, step=-0.002)
    r, f = up.readings(), down.readings()
    assert (r["trend_4h"], r["trend_1d"]) == ("up", "up")
    assert (f["trend_4h"], f["trend_1d"]) == ("down", "down")
    assert r["dist_4h"] > 0 > f["dist_4h"]
    assert r["dist_1d"] > 0 > f["dist_1d"]
    assert r["dd_30d"] == 0.0
    assert f["dd_30d"] == pytest.approx((1 - 0.002) ** (29 * 6 + 5) - 1, abs=1e-4)


def test_the_day_is_read_only_once_its_20_00_candle_closes():
    """A crash inside today moves the 4h reading at once and the 1d reading only when the
    day's last 4h candle closes. Control: after that candle, the 1d reading turns."""
    slow = _slow.Slow()
    price = _rise(slow, 160 * 6, step=0.001)
    today = T0 + 160 * DAY
    for i in range(5):
        slow.add(today + i * H4, price, price * 0.5)
    mid = slow.readings()
    assert (mid["trend_4h"], mid["trend_1d"]) == ("down", "up")
    slow.add(today + 5 * H4, price, price * 0.5)
    assert slow.readings()["trend_1d"] == "down"


@pytest.mark.parametrize(
    ("readings", "gate", "admits"),
    [
        ({}, "h4", True),
        ({"trend_4h": "down"}, "h4", False),
        ({"trend_4h": "up", "trend_1d": "down"}, "h4", True),
        ({"trend_4h": "up", "trend_1d": "down"}, "d1", False),
        ({"trend_4h": "up", "trend_1d": "down"}, "both", False),
        ({"trend_4h": "up", "trend_1d": "up"}, "both", True),
        ({"trend_4h": "down", "trend_1d": "down"}, "", True),
    ],
)
def test_a_gate_refuses_only_on_a_reading_against_it(readings, gate, admits):
    """A reading not yet available admits, as the measured arm did; "" gates nothing."""
    assert _slow.admits(readings, gate) is admits


def test_v2_gates_on_4h_by_default_and_the_env_sets_each_rule(monkeypatch):
    """V2 is the one rule whose gate passed; V3 and V6 ship ungated. The env names a rule and
    leaves the others to their config, and a gate that was not offered is off."""
    iid = InstrumentId.from_str("BTCUSDT.BYBIT")
    bar_type = BarType.from_str("BTCUSDT.BYBIT-5-MINUTE-LAST-EXTERNAL")
    desks = {
        m.RULE: SimpleNamespace(config=c(instrument_id=iid, bar_type=bar_type))
        for m, c in ((nfi_v2, nfi_v2.NfiV2Config), (nfi_v3, nfi_v3.NfiV3Config),
                     (nfi_v6, nfi_v6.NfiV6Config))
    }  # fmt: skip

    def gates(env: str | None = None) -> list[str]:
        if env is not None:
            monkeypatch.setenv("TRADING_NFI_TREND_GATE", env)
        return [_nfi.trend_gate(desk, rule) for rule, desk in desks.items()]

    assert gates() == ["h4", "", ""]
    assert gates("nfi_v3=both") == ["h4", "both", ""]
    assert gates("nfi_v2=off, nfi_v6=d1") == ["", "", "d1"]
    assert gates("nfi_v2=btc") == ["", "", ""]


def test_the_signal_line_drops_a_reading_that_is_absent():
    assert _slow.line({"trend_4h": "up", "trend_1d": "down"}) == "4h ⬆️ · 1d ⬇️"
    assert _slow.line({"trend_4h": "down"}) == "4h ⬇️"
    assert _slow.line({}) == ""


class Fixed:
    """A trend reading that does not move, so the desk's own wiring is what is under test."""

    def __init__(self, readings: dict) -> None:
        self.fixed = readings

    def fold(self, *_: object) -> None:
        pass

    def readings(self) -> dict:
        return dict(self.fixed)


def _desk(readings: dict, **settings):
    engine, instrument, bar_type = _engine(walk())
    config = nfi_v2.NfiV2Config(
        instrument_id=instrument.id, bar_type=bar_type, trade_size=Decimal("0.01"), risk=0.0,
        **settings,
    )  # fmt: skip
    desk = nfi_v2.NfiV2(config)
    desk.frame.slow = Fixed(readings)
    engine.add_strategy(desk)
    engine.run()
    return engine, desk


def test_a_desk_refuses_on_a_4h_reading_against_it_and_tags_the_entries_it_takes():
    """V2's default gate refuses every signal while the 4h reads down, counting each; with
    it reading up the same signals enter and each entry order carries the readings. Control:
    the gate off, a down reading enters as often as an up one."""
    down, refused = _desk({"trend_4h": "down", "dist_4h": -0.05})
    up, taken = _desk({"trend_4h": "up", "trend_1d": "down", "dist_4h": 0.02})
    off, _ = _desk({"trend_4h": "down"}, trend_gate="")
    assert _fills(down, OrderSide.BUY) == []
    assert refused.counts["gated"] > 0
    assert taken.counts["gated"] == 0
    entries = _fills(up, OrderSide.BUY)
    assert entries
    assert len(_fills(off, OrderSide.BUY)) == len(entries)
    assert {"trend_4h=up", "trend_1d=down", "dist_4h=0.02"} <= set(entries[0].tags)


class Klines:
    """A venue serving `minutes` candles from `start`, 1,000 at most, the open one included."""

    def __init__(self, now: int, fail_4h: bool = False) -> None:
        self.now, self.fail_4h = now, fail_4h

    async def klines(self, fetch, raw, minutes, start):
        step = minutes * 60
        if step == H4 and self.fail_4h:
            raise RuntimeError("no 4h")
        first = -(-start // step) * step
        opens = range(first, min(self.now + 1, first + 1000 * step), step)
        return [(t, 10.0, 11.0, 9.0, 10.0 + t / 1e9, 1.0) for t in opens]


def _screener(market: Klines):
    from till_infinity.strategies.nfi._screener import Screener, ScreenerConfig

    screener = Screener(ScreenerConfig(venue="BYBIT", kind="bybit", warm_bars=100))
    screener.market, screener.http = market, object()
    screener.frames["X"], screener.raw["X"], screener.cold["X"] = Frame(), "X", []
    return screener


def test_the_screener_hands_a_frame_250_days_of_closed_4h_candles_and_not_the_open_one():
    """The readings need 55 days the 5m warm-up does not cover, so the screener reads them from
    the venue. The candle still forming is served too and must not be read. Control: a venue
    that refuses the 4h read leaves the frame without them and says so, and the 5m warm-up
    still happens."""
    now = T0 + 300 * DAY + 2 * H4 + 7 * STEP + 3
    screener = _screener(Klines(now))
    screener.warm("X", now)
    bars = screener.frames["X"].slow.bars
    forming = now - now % H4
    assert forming not in bars
    assert max(bars) == forming - H4
    assert len(bars) == _slow.KEEP

    failed = _screener(Klines(now, fail_4h=True))
    failed.warm("X", now)
    assert failed.frames["X"].last_open == now - now % STEP - STEP
    assert len(failed.frames["X"].slow.bars) < 56
    assert any("no 4h history" in e for e in failed.errors)


class Counting(Klines):
    def __init__(self, now: int, fail_4h: bool = False) -> None:
        super().__init__(now, fail_4h)
        self.asked: list[str] = []

    async def klines(self, fetch, raw, minutes, start):
        self.asked.append(raw)
        return await super().klines(fetch, raw, minutes, start)


def test_the_screener_reads_btc_4h_candles_once_each_and_never_the_forming_one():
    """Every desk's BTC line comes from here: the first read takes 250 days of BTCUSDT's
    closed 4h candles, the next read in the same 4h asks for nothing, and the next 4h adds
    one. Control: a venue refusing the read publishes nothing and says why."""
    now = T0 + 300 * DAY + 2 * H4 + 7 * STEP + 3
    venue = Counting(now)
    screener = _screener(venue)
    screener.read_leader(now)
    assert set(venue.asked) == {_slow.LEADER}
    assert max(screener.leader.bars) == now - now % H4 - H4
    assert len(screener.leader.bars) == _slow.KEEP
    assert screener.leader_new
    assert "trend_4h" in screener.leader_new
    asked, screener.leader_new = len(venue.asked), None
    screener.read_leader(now + STEP)
    assert len(venue.asked) == asked
    assert screener.leader_new is None, "nothing new, so nothing to republish"
    venue.now += H4
    newest = max(screener.leader.bars)
    screener.read_leader(now + H4)
    assert max(screener.leader.bars) == newest + H4
    assert len(screener.leader.bars) == _slow.KEEP

    failed = _screener(Klines(now, fail_4h=True))
    failed.read_leader(now)
    assert failed.leader_new is None
    assert any(f"{_slow.LEADER}: no 4h history" in e for e in failed.errors)


class Cache(dict):
    def add(self, key: str, value: bytes) -> None:
        self[key] = value


def test_btc_readings_reach_a_desk_prefixed_and_only_while_fresh():
    """A desk reads the screener's BTC readings as `btc_` keys, so they can never be taken
    for the coin's own. Controls: older than six hours, another venue's, or unreadable, they
    are absent rather than stale or wrong."""
    cache = Cache()
    _slow.write_leader(cache, "BYBIT", {"trend_4h": "up", "trend_1d": "down", "dd_30d": -0.1}, 1e6)
    got = _slow.read_leader(cache, "BYBIT", 1e6 + 60)
    assert got == {"btc_trend_4h": "up", "btc_trend_1d": "down"}
    assert _slow.line(got, "btc_") == "4h ⬆️ · 1d ⬇️"
    assert _slow.line(got) == ""
    assert _slow.read_leader(cache, "BYBIT", 1e6 + _slow.LEADER_AGE_S + 1) == {}
    assert _slow.read_leader(cache, "BINANCE", 1e6 + 60) == {}
    cache[_slow.LEADER_KEY.format(venue="BYBIT")] = b"not json"
    assert _slow.read_leader(cache, "BYBIT", 1e6 + 60) == {}


def test_btc_down_is_shown_and_tagged_but_never_refuses_an_entry():
    """BTC's trend measured worse than random as a gate, so it is display and record only:
    with the coin's 4h up and BTC's down the same signals enter, and each entry carries
    BTC's readings. Control: with no BTC readings the entries carry none."""
    engine, instrument, bar_type = _engine(walk())
    config = nfi_v2.NfiV2Config(
        instrument_id=instrument.id, bar_type=bar_type, trade_size=Decimal("0.01"), risk=0.0
    )
    desk = nfi_v2.NfiV2(config)
    desk.frame.slow = Fixed({"trend_4h": "up"})
    engine.add_strategy(desk)
    # Written ahead of any backtest clock, so it reads as fresh throughout the run.
    _slow.write_leader(engine.cache, instrument.id.venue.value, {"trend_4h": "down"}, 4e9)
    engine.run()
    plain, _ = _desk({"trend_4h": "up"})
    entries = _fills(engine, OrderSide.BUY)
    assert entries
    assert len(entries) == len(_fills(plain, OrderSide.BUY))
    assert desk.counts["gated"] == 0
    assert "btc_trend_4h=down" in entries[0].tags
    assert not any(t.startswith("btc_") for t in _fills(plain, OrderSide.BUY)[0].tags)
