"""`LiquidityErosion`: top-of-book depth over its own time-clock EWMA.

A failure here means a veto built on this ratio fires on the wrong quotes. The
indicator is unmeasured against outcomes; these pin its arithmetic, the time
normalisation on and off, and that an unreported size is not an empty book.
"""

from __future__ import annotations

import pytest
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.indicators.erosion import LiquidityErosion

NS = 1_000_000_000
T0 = 1_765_000_000 * NS


def test_ratio_matches_a_hand_computed_ewma_with_time_to_close() -> None:
    """Three quotes, 60 s apart at a 60 s half-life, so each step decays by exactly 0.5.

    Close is 1,000 s after the first quote. raw = depth / seconds left:
    1000/1000 = 1.0, 1880/940 = 2.0, 440/880 = 0.5. EWMA 1.0, then 1.5, then 1.0.
    """
    e = LiquidityErosion(close_time_ns=T0 + 1_000 * NS, warmup_samples=1)
    assert e.update_raw(bid_size=600, ask_size=400, ts_ns=T0) == pytest.approx(1.0)
    assert e.update_raw(bid_size=1000, ask_size=880, ts_ns=T0 + 60 * NS) == pytest.approx(2.0 / 1.5)
    assert e.ewma == pytest.approx(1.5)
    assert e.update_raw(bid_size=220, ask_size=220, ts_ns=T0 + 120 * NS) == pytest.approx(0.5)
    assert e.ewma == pytest.approx(1.0)
    assert e.raw == pytest.approx(0.5)


def _run(depths: list[float], close_time_ns: int | None) -> list[tuple[bool, bool, float]]:
    """Quotes every 5 s; `(is_eroding, is_thickening, value)` after each."""
    e = LiquidityErosion(close_time_ns=close_time_ns)
    out = []
    for i, depth in enumerate(depths):
        e.update_raw(bid_size=depth / 2, ask_size=depth / 2, ts_ns=T0 + 5 * i * NS)
        out.append((e.is_eroding(), e.is_thickening(), e.value))
    return out


def test_depth_falling_faster_than_time_left_reads_eroding_and_a_steady_book_does_not() -> None:
    """Planted: 10 minutes of constant depth, then depth falls to 40% on one quote.

    Control: the same 10 minutes and on, depth unchanged. Close is an hour out,
    so time left shrinks normally throughout. Without the control, "it reads
    eroding" cannot be told from "it always reads eroding".
    """
    close = T0 + 3_600 * NS
    steady = [100.0] * 150
    planted = _run(steady[:120] + [40.0] * 30, close)
    control = _run(steady, close)

    assert not any(eroding for eroding, _, _ in planted[:120])
    assert planted[120][0], f"the fall read {planted[120][2]:.3f}, not below 0.5"
    assert not any(eroding for eroding, _, _ in control)
    assert not any(thick for _, thick, _ in control)
    # Constant depth over shrinking time left is a slowly rising raw, which the
    # 60 s EWMA trails by about 3%: steady, not exactly 1.0.
    assert all(v == pytest.approx(1.0, abs=0.05) for _, _, v in control[5:])


def test_without_a_close_time_raw_is_plain_depth() -> None:
    """`close_time_ns=None` is for instruments that never expire: no division.

    Same quotes as the hand computation, read as depth: 1000, 1880, 440. A close
    time would have divided them, so the two paths must disagree here.
    """
    e = LiquidityErosion(warmup_samples=1)
    e.update_raw(bid_size=600, ask_size=400, ts_ns=T0)
    e.update_raw(bid_size=1000, ask_size=880, ts_ns=T0 + 60 * NS)
    assert e.ewma == pytest.approx(1440.0)
    assert e.update_raw(bid_size=220, ask_size=220, ts_ns=T0 + 120 * NS) == pytest.approx(440 / 940)
    assert e.raw == pytest.approx(440.0)


def test_a_quote_with_both_sizes_zero_is_skipped_and_counted() -> None:
    """MT5 often reports 0/0. Read as depth zero, it would make every such feed erode.

    One side zero is still a real quote and is read.
    """
    e = LiquidityErosion()
    for i in range(10):
        e.update_raw(bid_size=50, ask_size=50, ts_ns=T0 + i * NS)
    before = (e.value, e.ewma, e.samples)

    for i in range(10, 13):
        e.update_raw(bid_size=0, ask_size=0, ts_ns=T0 + i * NS)
    assert (e.value, e.ewma, e.samples) == before
    assert e.unreported == 3
    assert not e.is_eroding()

    e.update_raw(bid_size=0, ask_size=100, ts_ns=T0 + 13 * NS)
    assert e.samples == 11
    assert e.raw == pytest.approx(100.0)


def test_warmup_pins_the_value_to_one_and_reset_restores_it() -> None:
    """A ratio over an EWMA of one or two samples is noise; the first four read 1.0."""
    e = LiquidityErosion(warmup_samples=5)
    for i, depth in enumerate([100.0, 1.0, 1.0, 1.0]):
        assert e.update_raw(bid_size=depth, ask_size=0, ts_ns=T0 + 60 * i * NS) == 1.0
        assert not e.initialized
        assert not e.is_eroding()
    assert e.update_raw(bid_size=1.0, ask_size=0, ts_ns=T0 + 240 * NS) < 0.5
    assert e.initialized
    assert e.is_eroding()

    e.update_raw(bid_size=0, ask_size=0, ts_ns=T0 + 300 * NS)
    e.reset()
    assert (e.value, e.samples, e.unreported, e.initialized) == (1.0, 0, 0, False)


def test_a_quote_tick_is_read_by_its_sizes_not_its_price() -> None:
    """At BTC's price a leak of price into depth would read 97,000 times too big."""
    iid = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    ticked, raw = LiquidityErosion(), LiquidityErosion()
    for i, (bid_qty, ask_qty) in enumerate([(1.2, 0.8), (1.5, 0.9), (0.4, 0.3)] * 3):
        ts = T0 + 2 * i * NS
        bid = 97_000.0 + i * 0.1
        ticked.handle_quote_tick(
            QuoteTick(
                iid,
                Price(bid, 1),
                Price(bid + 0.1, 1),
                Quantity(bid_qty, 3),
                Quantity(ask_qty, 3),
                ts,
                ts,
            )
        )
        raw.update_raw(bid_size=bid_qty, ask_size=ask_qty, ts_ns=ts)
    assert ticked.value == pytest.approx(raw.value)
    assert ticked.raw == pytest.approx(0.7)
    assert ticked.ewma < 3.0
