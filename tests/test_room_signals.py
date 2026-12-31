"""`room`'s signal, gates and arithmetic, read through the functions the rule calls.

Each gate is shown blocking and, beside it, a control it lets through, so a
gate that refused everything would fail here rather than read as a quiet market.
"""

from __future__ import annotations

import pytest
from _room_kit import BTC, coin, quiet_base

from till_infinity.risk.room import actors, market
from till_infinity.risk.room.halt import Halt
from till_infinity.strategies._book import book_view
from till_infinity.strategies.room._calls import Call, Rules, budget, legs_of, stop_of, unit_loss
from till_infinity.strategies.room.room import (
    Room,
    RoomConfig,
    Taste,
    Throttle,
    misses,
    shapes,
    taste,
    zone,
)


def at_the_floor(
    low24: float = 1.0, last: float = 1.03, pump: float = 0.5, day_volume: float = 1.0
) -> list[tuple[float, ...]]:
    """A floor of 1.0 three weeks back, a `pump` rise from it, and back to the floor.

    `day_volume` scales the last 24 hours' volume against the month's.
    """
    rows = []
    for k in range(900):
        if k < 500:
            px = 1.2
        elif k < 520:
            px = 1.0
        elif k < 700:
            px = 1.0 + pump * (k - 520) / 180
        else:
            px = max(last, 1.0 + pump - (k - 700) * 0.01)
        rows.append((px, px * 1.001, px * 0.999, px, 20_000.0 * (day_volume if k >= 876 else 1)))
    o, h, _, c, v = rows[-5]
    rows[-5] = (o, h, low24, c, v)
    return rows


def columns(rows):
    return [[r[j] for r in rows] for j in (1, 2, 3, 4)]


class TestShapeA:
    def test_a_quiet_base_breaking_its_high_on_a_burst_fires_a(self) -> None:
        high, low, close, qv = columns(quiet_base())
        assert shapes(high, low, close, qv) == ["A"]

    def test_a_close_more_than_8pc_over_the_base_is_a_near_miss(self) -> None:
        """Bought that far above the base the stop sits under the whole move."""
        high, low, close, qv = columns(quiet_base(last=1.13))
        assert shapes(high, low, close, qv) == []

    def test_a_breakout_without_the_volume_burst_is_a_near_miss(self) -> None:
        high, low, close, qv = columns(quiet_base(burst=1.0))
        assert shapes(high, low, close, qv) == []

    def test_a_base_wider_than_15pc_is_a_near_miss(self) -> None:
        """A base swinging 21% high to low is not a base, whatever breaks out of it."""
        high, low, close, qv = columns(quiet_base(swing=0.09, last=1.14))
        assert shapes(high, low, close, qv) == []

    def test_the_control_with_a_6pc_base_at_the_same_breakout_fires(self) -> None:
        high, low, close, qv = columns(quiet_base(swing=0.03, last=1.06))
        assert shapes(high, low, close, qv) == ["A"]

    def test_a_base_as_busy_as_the_month_is_a_near_miss(self) -> None:
        """The base's day is 0.94 of the month's, over the 0.8 that makes it quiet."""
        high, low, close, qv = columns(quiet_base(month=1.0))
        assert shapes(high, low, close, qv) == []

    def test_fewer_than_721_bars_fire_nothing(self) -> None:
        high, low, close, qv = columns(quiet_base()[-720:])
        assert shapes(high, low, close, qv) == []


class TestShapeA2:
    def test_back_at_the_floor_after_a_pump_fires_a2(self) -> None:
        high, low, close, qv = columns(at_the_floor())
        assert "A2" in shapes(high, low, close, qv)

    def test_a_floor_broken_in_the_last_day_is_a_near_miss(self) -> None:
        """A low 5% under the floor four hours ago: the floor has not held."""
        high, low, close, qv = columns(at_the_floor(low24=0.95))
        assert "A2" not in shapes(high, low, close, qv)

    def test_a_rise_of_30pc_is_too_small_to_come_back_from(self) -> None:
        high, low, close, qv = columns(at_the_floor(pump=0.30))
        assert "A2" not in shapes(high, low, close, qv)

    def test_a_last_day_twice_the_months_volume_is_a_near_miss(self) -> None:
        """Volume back at the floor means selling, not a quiet return: 1.9x the month."""
        high, low, close, qv = columns(at_the_floor(day_volume=2.0))
        assert "A2" not in shapes(high, low, close, qv)

    def test_a_close_9pc_over_the_floor_is_a_near_miss(self) -> None:
        high, low, close, qv = columns(at_the_floor(last=1.09))
        assert "A2" not in shapes(high, low, close, qv)


FITS = Taste(volx=0.9, size=1e6, bigpump=0.3)


class TestTaste:
    def test_a_fitting_coin_in_a_good_market_has_no_misses(self) -> None:
        assert misses(0.5, FITS, False, True) == []

    @pytest.mark.parametrize(
        ("mood", "t", "miss"),
        [
            (0.30, FITS, "mood"),
            (None, FITS, "mood"),
            (0.5, Taste(volx=0.9, size=3.5e6, bigpump=0.3), "size"),
            (0.5, Taste(volx=1.3, size=1e6, bigpump=0.3), "volx"),
            (0.5, Taste(volx=0.9, size=1e6, bigpump=1.2), "bigpump"),
            (0.5, None, "history"),
        ],
    )
    def test_each_check_blocks_on_its_own(self, mood, t, miss) -> None:
        assert misses(mood, t, False, True) == [miss]

    def test_a_flush_blocks_with_the_rule_on_and_not_with_it_off(self) -> None:
        assert misses(0.5, FITS, True, True) == ["flush"]
        assert misses(0.5, FITS, None, True) == ["flush_unmeasured"]
        assert misses(0.5, FITS, True, False) == []

    def test_the_taste_numbers_on_a_quiet_coin(self) -> None:
        high, low, _, qv = columns(quiet_base())
        t = taste(high, low, qv)
        assert t is not None
        assert t.volx < 1.2
        assert t.size == pytest.approx(960_000.0)
        assert t.bigpump < 0.1


def room(**over) -> Room:
    return Room(RoomConfig(instrument_id=BTC.id, host_gauges=False, **over))


def gauges(now: int, **payloads) -> dict:
    return {topic: {**p, "at": now} for topic, p in payloads.items()}


NOW = 1_767_225_600_000


class TestRegime:
    def test_btc_up_over_30_days_opens_at_full_size(self) -> None:
        r = room()
        r.gauges = gauges(
            NOW, **{actors.FLUSH: {"on": False}, actors.BTC: {"d30": 0.02, "d7": -0.01}}
        )
        r.gauges.update(gauges(NOW, **{actors.MOOD: {"mood": 0.5}}))
        assert r.gates(NOW)[:2] == ("", 1.0)

    def test_btc_down_over_30_days_shuts_the_scan(self) -> None:
        r = room()
        r.gauges = gauges(
            NOW,
            **{
                actors.FLUSH: {"on": False},
                actors.BTC: {"d30": -0.02, "d7": 0.01},
                actors.MOOD: {"mood": 0.5},
            },
        )
        assert r.gates(NOW)[0] == "btc"

    def test_a_hard_bounce_opens_at_full_size_and_a_set_bounce_size_cuts_it(self) -> None:
        bounce = {
            actors.FLUSH: {"on": False},
            actors.BTC: {"d30": -0.02, "d7": 0.06},
            actors.MOOD: {"mood": 0.5},
        }
        r = room()
        r.gauges = gauges(NOW, **bounce)
        assert r.gates(NOW)[:2] == ("", 1.0)
        small = room(bounce_size=0.33)
        small.gauges = gauges(NOW, **bounce)
        assert small.gates(NOW)[:2] == ("", 0.33)

    def test_a_flush_shuts_the_scan_and_the_rule_off_lets_it_through(self) -> None:
        on = {
            actors.FLUSH: {"on": True},
            actors.BTC: {"d30": 0.02, "d7": 0.0},
            actors.MOOD: {"mood": 0.5},
        }
        r = room()
        r.gauges = gauges(NOW, **on)
        assert r.gates(NOW)[0] == "flush"
        off = room(flush_rule=False)
        off.gauges = gauges(NOW, **on)
        assert off.gates(NOW)[0] == ""

    def test_a_stale_reading_is_no_reading(self) -> None:
        """A BTC reading two hours old would trade a regime that may have turned."""
        r = room()
        r.gauges = gauges(NOW, **{actors.FLUSH: {"on": False}, actors.MOOD: {"mood": 0.5}})
        r.gauges.update(gauges(NOW - 2 * 3_600_000, **{actors.BTC: {"d30": 0.02, "d7": 0.0}}))
        assert r.gates(NOW)[0] == "btc_unmeasured"

    def test_btc_size_reads_the_bounce_only_with_a_size_set(self) -> None:
        bounce = market.Btc(d30=-0.1, d7=0.06)
        assert market.btc_size(bounce, 0.33) == 0.33
        assert market.btc_size(bounce, 0.0) == 0.0
        assert market.btc_size(market.Btc(d30=-0.1, d7=0.04), 0.33) == 0.0

    def test_btc_reads_the_open_hour_as_now(self) -> None:
        closes = [100.0] * 552 + [110.0] * 168 + [121.0]
        b = market.btc(closes)
        assert b.d30 == pytest.approx(0.21)
        assert b.d7 == pytest.approx(0.10)


def daily(n_coins: int, crash_day: int | None, days: int = 17) -> list[list[list[float]]]:
    """`n_coins` flat coins over `days` days; on `crash_day` a fifth of them dip 12%."""
    start = NOW - days * market.DAY_MS
    out = []
    for c in range(n_coins):
        rows = []
        for d in range(days + 1):
            low = 0.88 if (d == crash_day and c % 5 == 0) else 0.99
            rows.append([start + d * market.DAY_MS, 1.0, 1.01, low, 1.0])
        out.append(rows)
    return out


class TestFlush:
    def test_a_fifth_of_small_coins_falling_10pc_sets_a_seven_day_stay(self) -> None:
        f = market.flush(daily(60, crash_day=13), NOW, stay=7)
        assert f.on
        assert f.share == pytest.approx(0.2)

    def test_the_stay_ends_after_seven_days(self) -> None:
        assert not market.flush(daily(60, crash_day=8), NOW, stay=7).on

    def test_a_calm_market_has_no_flush(self) -> None:
        assert not market.flush(daily(60, crash_day=None), NOW, stay=7).on


class TestUniverse:
    def test_the_pool_is_small_usdt_coins_without_btc_stables_or_leverage(self) -> None:
        pairs = [
            market.Pair("ZKPUSDT", "ZKP", "USDT", True, 1e6),
            market.Pair("BTCUSDT", "BTC", "USDT", True, 1e6),
            market.Pair("FDUSDUSDT", "FDUSD", "USDT", True, 1e6),
            market.Pair("ETHUPUSDT", "ETHUP", "USDT", True, 1e6),
            market.Pair("AAPLBUSDT", "AAPLB", "USDT", True, 1e6),
            market.Pair("BIGUSDT", "BIG", "USDT", True, 20e6),
            market.Pair("TINYUSDT", "TINY", "USDT", True, 1e5),
            market.Pair("ZKPBTC", "ZKP", "BTC", True, 1e6),
            market.Pair("ARBUSDT", "ARB", "USDT", True, 1e6),
        ]
        assert market.universe(pairs) == ["ZKPUSDT", "ARBUSDT"]

    @pytest.mark.parametrize(
        ("volume", "inside"),
        [(299_999.0, False), (300_000.0, True), (14_999_999.0, True), (15_000_000.0, False)],
    )
    def test_the_pool_is_24h_volume_from_300k_up_to_not_including_15m(self, volume, inside) -> None:
        pairs = [market.Pair("ZKPUSDT", "ZKP", "USDT", True, volume)]
        assert market.universe(pairs) == (["ZKPUSDT"] if inside else [])

    def test_a_halted_pair_is_out_and_its_trading_twin_in(self) -> None:
        pairs = [
            market.Pair("ZKPUSDT", "ZKP", "USDT", False, 1e6),
            market.Pair("DIAUSDT", "DIA", "USDT", True, 1e6),
        ]
        assert market.universe(pairs) == ["DIAUSDT"]

    def test_the_flush_counts_small_coins_under_3m_and_mood_all_over_300k(self) -> None:
        """Three universes, three bounds: a 5M coin is in the pool and the mood, not the flush."""
        seen: list[str] = []

        def get(path: str):
            if "interval=1d" in path:
                seen.append(path.split("symbol=")[1].split("&", maxsplit=1)[0])
                return []
            return [{"openPrice": "1", "lastPrice": "2"}] * path.count('"')

        pairs = [
            market.Pair(f"C{k}USDT", f"C{k}", "USDT", True, v)
            for k, v in enumerate((2.9e5, 3e5, 2_999_999.0, 3e6, 5e6))
        ]
        with pytest.raises(ValueError, match="only 0 small coins"):
            market.binance_flush(get, pairs, NOW, 7)
        assert seen == ["C1USDT", "C2USDT"]
        assert market.binance_mood(get, pairs) == 1.0
        assert market.universe(pairs) == ["C1USDT", "C2USDT", "C3USDT", "C4USDT"]

    def test_every_bound_defaults_to_the_measured_value(self) -> None:
        """These numbers are the rule's; a changed default is a different rule."""
        c = RoomConfig(instrument_id=BTC.id)
        assert (c.pool_low, c.pool_high, c.liquid, c.small_high) == (3e5, 15e6, 3e5, 3e6)
        assert (c.mood_min, c.size_cap, c.volx_cap, c.bigpump_cap) == (0.35, 3e6, 1.2, 1.0)

    def test_a_configured_pool_moves_the_bound(self) -> None:
        pairs = [market.Pair("ZKPUSDT", "ZKP", "USDT", True, 20e6)]
        assert market.universe(pairs) == []
        assert market.universe(pairs, market.Screen(pool_high=30e6)) == ["ZKPUSDT"]

    def test_mood_is_the_share_up(self) -> None:
        assert market.mood([(1.0, 1.1), (1.0, 0.9), (1.0, 1.2), (0.0, 5.0)]) == pytest.approx(2 / 3)
        assert market.mood([]) is None


class TestThrottle:
    def test_once_a_week_and_twice_a_month(self) -> None:
        t = Throttle()
        assert t.allow("A:ZKP", 0)
        assert not t.allow("A:ZKP", 100)
        assert t.allow("A:ZKP", 168)
        assert not t.allow("A:ZKP", 400), "a third inside 720 hours"
        assert t.allow("A:ZKP", 720), "the first has aged out"

    def test_rules_and_coins_are_counted_apart(self) -> None:
        t = Throttle()
        assert t.allow("A:ZKP", 0)
        assert t.allow("A2:ZKP", 0)
        assert t.allow("A:DIA", 0)


class TestSizing:
    CALL = Call(coin().id, lo=1.0, hi=1.036, target=0.15, source="scanner A")

    def test_sixty_at_the_top_and_forty_mid_zone(self) -> None:
        parts = legs_of(self.CALL, Rules(), 1e-5)
        assert parts == [(1.036, 0.6), (1.018, 0.4)]
        assert stop_of(self.CALL, Rules(), 1e-5) == pytest.approx(0.93)

    def test_a_fixed_loss_at_the_stop_is_the_budget_fees_included(self) -> None:
        r = Rules(loss=10.0, max_notional=0.25)
        parts = legs_of(self.CALL, r, 1e-5)
        loss = budget(parts, 0.93, r, 1.0, eq=500.0)
        k = loss / unit_loss(parts, 0.93, r.cost)
        lost = sum(w * k * (p - 0.93 + r.cost * p) for p, w in parts)
        assert loss == 10.0
        assert lost == pytest.approx(10.0)

    def test_the_notional_cap_cuts_the_budget_on_a_small_equity(self) -> None:
        r = Rules(loss=10.0, max_notional=0.25)
        parts = legs_of(self.CALL, r, 1e-5)
        loss = budget(parts, 0.93, r, 1.0, eq=200.0)
        k = loss / unit_loss(parts, 0.93, r.cost)
        assert sum(w * p for p, w in parts) * k == pytest.approx(50.0)
        assert loss < 10.0

    def test_a_bounce_trade_risks_its_share(self) -> None:
        r = Rules(loss=10.0, max_notional=0.25)
        parts = legs_of(self.CALL, r, 1e-5)
        assert budget(parts, 0.93, r, 0.33, eq=500.0) == pytest.approx(3.3)

    def test_by_default_a_call_risks_1_02pc_of_the_rules_equity(self) -> None:
        """The loss follows the equity, so it grows and shrinks with what the rule made."""
        r = Rules(max_notional=0.25)
        parts = legs_of(self.CALL, r, 1e-5)
        assert budget(parts, 0.93, r, 1.0, eq=500.0) == pytest.approx(5.10)
        assert budget(parts, 0.93, r, 1.0, eq=800.0) == pytest.approx(8.16)

    def test_a_fixed_loss_wins_over_the_fraction(self) -> None:
        parts = legs_of(self.CALL, Rules(), 1e-5)
        assert budget(
            parts, 0.93, Rules(loss=7.0, max_notional=1.0), 1.0, eq=500.0
        ) == pytest.approx(7.0)

    def test_by_default_the_notional_is_capped_at_a_tenth_of_equity(self) -> None:
        """5.10 over this zone's 0.102 loss a unit buys 51.50; the cap holds it to 50."""
        r = Rules()
        parts = legs_of(self.CALL, r, 1e-5)
        loss = budget(parts, 0.93, r, 1.0, eq=500.0)
        k = loss / unit_loss(parts, 0.93, r.cost)
        assert sum(w * p for p, w in parts) * k == pytest.approx(50.0)
        assert 4.9 < loss < 5.10
        wide = Rules(max_notional=0.25)
        assert budget(parts, 0.93, wide, 1.0, eq=500.0) == pytest.approx(5.10)

    def test_the_zone_is_3_6pc_under_the_price_at_five_figures(self) -> None:
        assert zone(0.0123456) == (0.011917, 0.012346)


class TestBook:
    def test_depth_wall_ladder_and_ratio_near_the_mid(self) -> None:
        bids = [(0.99, 1000.0), (0.985, 1000.0), (0.95, 99_999.0)]
        asks = [(1.01, 500.0), (1.015, 4000.0), (1.05, 99_999.0)]
        view = book_view(bids, asks, 1.0)
        assert view["bid_usd_2pct"] == (990 + 985)
        assert view["ask_usd_2pct"] == (505 + 4060)
        assert view["wall_usd"] == 104_999
        assert view["wall_pct"] == pytest.approx(5.0)
        assert view["ladder"] == 0.5
        assert view["bid_ask"] == pytest.approx(1975 / 4565, abs=1e-3)

    def test_no_asks_within_2pc_is_absent_not_zero_and_the_wall_search_reaches_past(self) -> None:
        view = book_view([(0.99, 10.0)], [(1.05, 10.0)], 1.0)
        assert "bid_ask" not in view
        assert view["ask_usd_2pct"] == 0
        assert view["wall_pct"] == pytest.approx(2.94, abs=0.01)


class TestHalt:
    def test_a_quarter_under_the_peak_halts_once(self) -> None:
        h = Halt(capital=500.0, drawdown=0.25)
        assert h.check(600.0) == ""
        assert h.check(451.0) == "", "24.8% under the peak"
        assert h.check(449.0)
        assert h.check(400.0) == "", "said once"
        assert h.halted

    def test_the_halt_survives_a_restart(self) -> None:
        h = Halt(capital=500.0, drawdown=0.25)
        h.check(300.0)
        back = Halt(capital=500.0, drawdown=0.25)
        back.restore(h.state())
        assert back.halted


H = market.HOUR_MS


class TestSweep:
    """The live feed: each wanted coin's closed hours by REST, from where its record ends."""

    @staticmethod
    def binance(first: int, last: int):
        calls: list[str] = []

        def get(path: str):
            calls.append(path)
            q = dict(kv.split("=") for kv in path.split("?")[1].split("&"))
            start, end, limit = int(q["startTime"]), int(q["endTime"]), int(q["limit"])
            ts = range(max(start, first), min(end, last) + 1, H)
            return [[t, "1", "1.1", "0.9", "1.0", "5", 0, "7.5"] for t in list(ts)[:limit]]

        return get, calls

    def test_2000_hours_come_in_two_pages_oldest_first(self) -> None:
        get, calls = self.binance(0, 10**13)
        end = 5000 * H
        rows = market.binance_klines(get, "ZKPUSDT", end - 1999 * H, end)
        assert len(calls) == 2
        assert len(rows) == 2000
        assert rows[0][0] == end - 1999 * H
        assert rows[-1] == (end, 1.1, 0.9, 1.0, 7.5), "quote volume is field 7"

    def test_bybit_lists_newest_first_and_its_turnover_is_the_quote_volume(self) -> None:
        def get(path: str):
            q = dict(kv.split("=") for kv in path.split("?")[1].split("&"))
            start, end = int(q["start"]), int(q["end"])
            ts = sorted(range(start, end + 1, H), reverse=True)[:1000]
            rows = [[str(t), "1", "1.1", "0.9", "1.0", "5", "7.5"] for t in ts]
            return {"retCode": 0, "result": {"list": rows}}

        rows = market.bybit_klines(get, "ZKPUSDT", 0, 1499 * H)
        assert [r[0] for r in rows] == [k * H for k in range(1500)]
        assert rows[0][4] == 7.5

    def sweep(self, get, monkeypatch, source="binance"):
        monkeypatch.setattr(actors, "PACE", 0.0)
        monkeypatch.setattr(actors, "BACKOFF", (0.0, 0.0, 0.0))
        s = actors.BarSweep(actors.GaugeConfig(source=source), history=2000)
        s._get = get
        return s

    def test_a_known_coin_is_asked_only_for_the_hours_after_its_last(self, monkeypatch) -> None:
        get, _ = self.binance(0, 10**13)
        s = self.sweep(get, monkeypatch)
        now = 5000 * H + 90_000
        s.wanted = {"OLDUSDT": 4997 * H, "NEWUSDT": 0}
        out = s.read(now)
        assert [r[0] for r in out["bars"]["OLDUSDT"]] == [4998 * H, 4999 * H]
        assert len(out["bars"]["NEWUSDT"]) == 2000
        assert out["hour"] == 4999 * H, "the hour still open is never fetched"

    def test_coins_are_fetched_several_at_once_with_the_same_bars(self, monkeypatch) -> None:
        """220 coins one at a time put Binance's scan at :05; the workers overlap their
        requests and return exactly the bars a single worker does - the control."""
        import threading
        import time as clock

        good, _ = self.binance(0, 10**13)
        lock, flying, most = threading.Lock(), [0], [0]

        def get(path: str):
            with lock:
                flying[0] += 1
                most[0] = max(most[0], flying[0])
            clock.sleep(0.02)
            with lock:
                flying[0] -= 1
            return good(path)

        wanted = {f"C{i}USDT": 4997 * H for i in range(12)}
        outs = {}
        for workers in (1, actors.WORKERS):
            monkeypatch.setattr(actors, "WORKERS", workers)
            most[0] = 0
            s = self.sweep(get, monkeypatch)
            s.wanted = dict(wanted)
            outs[workers] = (s.read(5000 * H + 90_000), most[0])
        (one, one_most), (many, many_most) = outs[1], outs[actors.WORKERS]
        assert one_most == 1
        assert many_most > 1
        assert many == one

    def test_the_universe_is_read_15_seconds_after_the_hour_not_a_minute(self) -> None:
        """The scan starts from the universe read; the control is the same hour 1 s earlier."""
        u = actors.UniverseScreen(actors.GaugeConfig())
        u._tried_ms = 4999 * H
        assert not u.due(5000 * H + actors.AFTER_MS - 1_000)
        assert u.due(5000 * H + actors.AFTER_MS)
        assert actors.AFTER_MS < 60_000

    def test_a_rate_limit_backs_off_and_then_reads(self, monkeypatch) -> None:
        import io
        import urllib.error

        good, _ = self.binance(0, 10**13)
        refusals = iter([429, 429])

        def get(path: str):
            code = next(refusals, None)
            if code is not None:
                raise urllib.error.HTTPError(path, code, "slow", None, io.BytesIO())  # type: ignore[arg-type]
            return good(path)

        s = self.sweep(get, monkeypatch)
        s.wanted = {"ZKPUSDT": 4997 * H}
        out = s.read(5000 * H + 90_000)
        assert out["failed"] == []
        assert len(out["bars"]["ZKPUSDT"]) == 2

    def test_past_the_backoffs_the_coin_waits_an_hour_and_others_still_read(
        self, monkeypatch
    ) -> None:
        import io
        import urllib.error

        good, _ = self.binance(0, 10**13)

        def get(path: str):
            if "ZKPUSDT" in path:
                raise urllib.error.HTTPError(path, 429, "slow", None, io.BytesIO())  # type: ignore[arg-type]
            return good(path)

        s = self.sweep(get, monkeypatch)
        s.wanted = {"ZKPUSDT": 4997 * H, "DIAUSDT": 4997 * H}
        out = s.read(5000 * H + 90_000)
        assert out["failed"] == ["ZKPUSDT"]
        assert len(out["bars"]["DIAUSDT"]) == 2
