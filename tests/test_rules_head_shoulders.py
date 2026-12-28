"""Head and shoulders: the detector reads no future bar, the geometry is the guide's, and the
order the rule sends is the one it names.

Fixtures carry the shape the assertion is about: a rise into a left shoulder, a higher head,
a right shoulder level with the left, then the fall. Each gate has a control that lets the
shape through and a fixture that differs from it in the one thing the gate reads.
"""

from __future__ import annotations

import numpy as np
import pytest
from nautilus_trader.model.data import BarType

from till_infinity.facts.shoulders import Shoulders, weekday_underlying, weekend
from till_infinity.risk.shoulders import Halt
from till_infinity.strategies.head_shoulders import (
    Detector,
    HeadShouldersConfig,
    close_signal,
    entry_signal,
    invalid,
)

#: Rise to 95, left shoulder 110, trough 100, head 120, trough 100, right shoulder 110, fall.
KNOTS = [(0, 90), (8, 80), (14, 95), (20, 110), (30, 100), (40, 120), (50, 100), (60, 110),
         (75, 90), (90, 85)]  # fmt: skip
WICK = 0.3
#: 2026-01-05T00:00Z, a Monday.
MONDAY_MS = 1_767_571_200_000
H_MS = 3_600_000


def path(knots=KNOTS) -> np.ndarray:
    return np.interp(np.arange(knots[-1][0] + 1), [k for k, _ in knots], [v for _, v in knots])


def feed(closes, det: Shoulders | None = None, gaps: dict[int, float] | None = None):
    det = det or Shoulders()
    found = []
    for i, c in enumerate(closes):
        found += det.update(c + WICK, c - WICK, c, (gaps or {}).get(i, 0.0))
    return found, det


def walk(n: int = 6_000, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 100 + np.cumsum(rng.normal(0, 1, n))


class TestTheShape:
    def test_a_top_breaks_once_on_the_close_through_the_neckline_with_the_guides_geometry(self):
        """The control every gate below differs from. The neckline is the troughs' 99.7 wick;
        the measured move is head 120.3 less that, projected down from the break."""
        found, det = feed(path())
        assert len(found) == 1, det.counts
        p = found[0]
        assert (p.side, p.head, p.shoulder, p.neckline) == (-1, 120.3, 110.3, 99.7)
        assert p.height == pytest.approx(20.6)
        assert p.target == pytest.approx(99.7 - 20.6)
        closes = path()
        assert closes[p.at] < p.neckline <= closes[p.at - 1]

    def test_the_inverse_is_the_same_rule_on_the_mirrored_chart(self):
        """Without it a long side written separately could drift from the short one."""
        top = feed(path())[0][0]
        bottom = feed(200 - path())[0][0]
        assert (bottom.side, bottom.at, bottom.height) == (1, top.at, pytest.approx(top.height))
        assert bottom.target == pytest.approx(200 - top.target)

    def test_no_head_no_pattern(self):
        """A middle peak below the left shoulder is three peaks, not a head and shoulders."""
        knots = [(k, 105 if k == 40 else v) for k, v in KNOTS]
        knots = [(k, 118 if k == 20 else v) for k, v in knots]
        found, det = feed(path(knots))
        assert found == []
        assert det.counts["armed"] == 0

    def test_shoulders_beyond_the_tolerance_are_not_at_the_same_area(self):
        """Right shoulder at 104 against a left at 110: 6 of a 20.6 height, past 0.25. The
        control is the same slow fall from a level right shoulder, which breaks."""
        slow = [*KNOTS[:7], (60, 110), (100, 85)]
        assert len(feed(path(slow))[0]) == 1
        found, det = feed(path([(k, 104 if k == 60 else v) for k, v in slow]))
        assert found == []
        assert det.counts["armed"] == det.counts["late"] == 0

    def test_a_right_shoulder_taken_out_fails_the_pattern(self):
        """The guide's failure: price back through the right shoulder before the break."""
        knots = [*KNOTS[:-2], (70, 105), (80, 112), (95, 85)]
        found, det = feed(path(knots))
        assert found == []
        assert det.counts["failed"] == 1

    def test_a_break_before_the_shoulder_is_knowable_is_late_and_not_traded(self):
        """The right shoulder is known 5 bars after it prints; a fall through the neckline
        inside those 5 bars happened before the pattern existed."""
        found, det = feed(path([*KNOTS[:-2], (63, 95), (75, 85)]))
        assert found == []
        assert det.counts["late"] == 1


class TestCausality:
    def test_every_prefix_agrees_with_the_full_series(self):
        """A detector that read ahead would find, in the first n bars, breaks the full run
        does not, or miss ones it does."""
        closes = walk()
        full, _ = feed(closes)
        assert len(full) >= 5, "the walk must break some patterns or this proves nothing"
        for n in (1_000, 2_345, 4_000, 5_999):
            assert feed(closes[:n])[0] == [p for p in full if p.at < n]

    def test_a_break_is_never_on_a_bar_before_its_right_shoulder_is_confirmed(self):
        closes = walk(seed=11)
        for p in feed(closes)[0]:
            assert p.at >= p.start + p.span + Shoulders().reach


class TestSessions:
    def test_a_reopening_gap_inside_the_pattern_is_not_a_leg(self):
        """The same bars with a gap of 8 (0.39 of the height) between head and second trough
        are refused; with no gap they break. A gap under the share is let through."""
        assert len(feed(path())[0]) == 1
        found, det = feed(path(), gaps={45: 8.0})
        assert found == []
        assert det.counts["gapped"] == 1
        assert len(feed(path(), gaps={45: 2.0})[0]) == 1

    def test_a_break_made_by_the_gap_is_not_a_break(self):
        """Opened through the neckline after a closure: the move happened while shut."""
        closes = path()
        top = feed(closes)[0][0]
        found, det = feed(closes, gaps={top.at: closes[top.at] - closes[top.at - 1]})
        assert found == []
        assert det.counts["gap_break"] == 1

    def test_the_weekend_calendar(self):
        friday = MONDAY_MS + 4 * 24 * H_MS
        assert not weekend(friday + 20 * H_MS)
        assert weekend(friday + 21 * H_MS)
        sunday = friday + 48 * H_MS
        assert weekend(sunday + 21 * H_MS)
        assert not weekend(sunday + 22 * H_MS)
        assert weekday_underlying("XAUUSDT-LINEAR")
        assert weekday_underlying("EURUSDUSDT")
        assert not weekday_underlying("BTCUSDT-PERP")
        assert not weekday_underlying("XAUTUSDT")

    def test_a_commodity_perps_weekend_bars_are_dropped_and_the_reopening_gap_passed_on(self):
        """Gold's perp quotes all weekend at a fifth of a weekday's range. Fed through the
        rule's own indicator, Saturday is never a bar and Sunday 22:00 carries the gap."""
        gold = Detector(config("XAUUSDT-LINEAR.BYBIT"))
        btc = Detector(config("BTCUSDT-LINEAR.BYBIT"))
        friday = MONDAY_MS + 4 * 24 * H_MS
        hours = [friday + h * H_MS for h in range(18, 72)]
        for at in hours:
            price = 100.0 if at < friday + 70 * H_MS else 104.0
            volume = 0.0 if weekend(at) else 5.0
            for det in (gold, btc):
                det.update_raw(at, price, price + 0.1, price - 0.1, price, volume)
        assert gold.closed == sum(weekend(at) for at in hours) > 40
        assert btc.closed == 0
        assert list(gold.shoulders.gaps.values()) == [pytest.approx(4.0)]
        assert btc.shoulders.gaps == {}


def config(instrument: str = "BTCUSDT-PERP.BINANCE", **kw) -> HeadShouldersConfig:
    from nautilus_trader.model.identifiers import InstrumentId

    return HeadShouldersConfig(
        instrument_id=InstrumentId.from_str(instrument),
        bar_type=BarType.from_str(f"{instrument}-1-HOUR-LAST-EXTERNAL"),
        **kw,
    )


class TestConfig:
    def test_a_bad_stop_or_session_is_refused_at_start(self):
        assert invalid(config()) == ""
        assert "stop_at" in invalid(config(stop_at="neckline"))
        assert "session" in invalid(config(session="sometimes"))

    def test_volume_with_nothing_to_compare_is_unread_not_zero(self):
        """A synthetic or thin feed reports zero volume; that is no reading, not a quiet bar."""
        det = Detector(config(volume_confirm=True))
        for k in range(25):
            det.update_raw(MONDAY_MS + k * H_MS, 100, 100.1, 99.9, 100, 0.0)
        assert det.volume_ratio() is None
        det.update_raw(MONDAY_MS + 30 * H_MS, 100, 100.1, 99.9, 100, 5.0)
        assert det.volume_ratio() is None
        live = Detector(config())
        for k in range(25):
            live.update_raw(MONDAY_MS + k * H_MS, 100, 100.1, 99.9, 100, 10.0 if k < 24 else 30.0)
        assert live.volume_ratio() == pytest.approx(3.0)


class TestBookHalt:
    def test_a_losing_run_halts_by_hand_and_a_winner_breaks_the_run(self):
        halt = Halt(losers=3)
        assert halt.closed(-1, 0, 1) == ""
        assert halt.closed(-1, 0, 1) == ""
        assert halt.closed(5, 0, 1) == ""
        for _ in range(2):
            halt.closed(-1, 1, 1)
        assert "3 losing" in halt.closed(-1, 1, 1)
        assert Halt.restore(halt.state(), losers=3).blocks(0.0, 99, 1) != ""

    def test_the_day_loss_reads_floating_and_lifts_the_next_day(self):
        halt = Halt(day_loss_r=3.0)
        halt.closed(-1.5, 10, 1.0)
        assert halt.blocks(-1.0, 10, 1.0) == ""
        assert "day loss" in halt.blocks(-1.6, 10, 1.0)
        assert halt.blocks(-1.6, 11, 1.0) == ""

    def test_the_drawdown_counts_from_the_peak(self):
        halt = Halt(drawdown_r=4.0, losers=99)
        halt.closed(10, 0, 1)
        for _ in range(3):
            assert halt.closed(-1, 0, 1) == ""
        assert "below its peak" in halt.closed(-1, 0, 1)

    def test_faults_halt_after_the_count(self):
        halt = Halt(rejects=2)
        assert halt.refused(0) == ""
        assert "2 orders refused" in halt.refused(0)


class TestSignals:
    def test_the_entry_names_its_stop_and_target_and_ends_with_the_rule(self):
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        from till_infinity.notifications.signals import plain

        perp = TestInstrumentProvider.btcusdt_perp_binance()
        got = plain(entry_signal(perp, "1h", -1, 50_000.0, 51_000.0, 47_000.0)["signal"])
        assert got == (
            "🔴 SELL · BTC/USDT  (Binance Perp USDT)\n1h · neckline break\n\n"
            "Entry      50000.0   (market, at the 1h close)\n"
            "Stop       51000.0   (2.0% above entry)\n"
            "Target     47000.0   (\u22126.0%)\n\nNot financial advice · H&S"
        )
        spot = TestInstrumentProvider.btcusdt_binance()
        got = plain(close_signal(spot, "4h", 100.0, 110.0, True)["signal"])
        assert got.startswith("✅ CLOSED · BTC/USDT  (Binance Spot)\n4h")
        assert "+10.0% before fees" in got


def run(closes, instrument=None, account: str = "MARGIN", **kw):
    """The rule in an engine on hourly bars built from `closes`, from a Monday."""
    import pandas as pd
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.strategies.head_shoulders import HeadShoulders

    instrument = instrument or TestInstrumentProvider.btcusdt_perp_binance()
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=instrument.id.venue,
        oms_type=OmsType.HEDGING if account == "MARGIN" else OmsType.NETTING,
        account_type=getattr(AccountType, account),
        base_currency=USDT if account == "MARGIN" else None,
        starting_balances=[Money(1_000_000, USDT)],
    )
    engine.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-1-HOUR-LAST-EXTERNAL")
    # Open at the close, as `feed` has it: a body from the previous close ties each peak's high
    # with its neighbour's, and a strict pivot refuses a tie.
    frame = pd.DataFrame(
        {"open": closes, "high": closes + WICK * 500, "low": closes - WICK * 500,
         "close": closes, "volume": 10.0},
        index=pd.to_datetime(MONDAY_MS + H_MS * np.arange(1, len(closes) + 1), unit="ms", utc=True),
    )  # fmt: skip
    engine.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    rule = HeadShoulders(
        HeadShouldersConfig(instrument_id=instrument.id, bar_type=bar_type, warm_bars=0, **kw)
    )
    engine.add_strategy(rule)
    engine.run()
    return engine, rule


class TestOrders:
    def test_the_short_fills_at_the_deciding_close_with_its_stop_and_target_the_patterns(self):
        """A bars-only venue fills a market order at the bar that decided it; the stop and
        target must be the pattern's own prices, at the instrument's tick."""
        closes = path() * 500
        top = feed(closes / 500)[0][0]
        engine, rule = run(closes)
        orders = engine.cache.orders()
        entry = next(o for o in orders if not o.is_reduce_only)
        assert rule.counts["entries"] == 1, rule.counts
        assert entry.side_string() == "SELL"
        assert float(entry.avg_px) == pytest.approx(closes[top.at], abs=0.1)
        stop = next(o for o in orders if o.is_reduce_only and o.order_type.name == "STOP_MARKET")
        target = next(o for o in orders if o.is_reduce_only and o.order_type.name == "LIMIT")
        head = (120 + WICK) * 500
        assert float(stop.trigger_price) == pytest.approx(head, abs=0.1)
        neckline = (100 - WICK) * 500
        assert float(target.price) == pytest.approx(neckline - (head - neckline), abs=0.1)

    def test_the_shoulder_stop_is_the_right_shoulder(self):
        closes = path() * 500
        engine, _ = run(closes, stop_at="shoulder")
        stop = next(o for o in engine.cache.orders() if o.order_type.name == "STOP_MARKET")
        assert float(stop.trigger_price) == pytest.approx((110 + WICK) * 500, abs=0.1)

    def test_spot_takes_the_inverse_and_refuses_the_top(self):
        """Spot cannot short: the top rests as `spot_long_only`, the mirrored chart buys."""
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        pair = TestInstrumentProvider.btcusdt_binance()
        _, top = run(path() * 500, instrument=pair, account="CASH")
        assert top.counts["spot_long_only"] == 1
        assert top.counts["entries"] == 0
        engine, bottom = run((200 - path()) * 500, instrument=pair, account="CASH")
        assert bottom.counts["entries"] == 1, bottom.counts
        assert next(o for o in engine.cache.orders() if not o.is_reduce_only).side_string() == "BUY"

    def test_a_cost_above_its_share_of_the_stop_rests(self):
        """The control is the first test, at the default 0.25; at 1e-6 two fees exceed it."""
        _, rule = run(path() * 500, max_cost_share=1e-6)
        assert rule.counts["cost"] == 1
        assert rule.counts["entries"] == 0
