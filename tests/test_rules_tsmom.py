"""Time-series momentum: the weight it reads, the carry it pays, and the exits it waits for.

The rule is always in, so the two ways it can go wrong are both silent: an exit
that the venue refused leaves a second position open beside the first, and a
weight that is never cut leaves full notional paying financing on both sides.
Each gate below has a control that passes, so a dead gate cannot read as a
strict one.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from till_infinity.strategies.tsmom import LOOKBACKS, Tsmom, TsmomConfig

VENUE = "BINANCE"


def _config(**kw) -> TsmomConfig:
    from nautilus_trader.model.data import BarType

    base = {
        "instrument_id": f"BTCUSDT.{VENUE}",
        "bar_type": BarType.from_str(f"BTCUSDT.{VENUE}-1-DAY-LAST-EXTERNAL"),
        "trade_size": Decimal("1.0"),
        "risk": 0.0,
    }
    return TsmomConfig(**(base | kw))


# ---------------------------------------------------------------- the weight


def test_the_weight_is_the_mean_of_three_signs() -> None:
    """Four values and no others: -1, -1/3, +1/3, +1. The fractional ones are
    the reason the rule pays 28% less financing than its own sign does."""
    rising = [100.0 + i for i in range(40)]
    assert Tsmom.read(rising) == pytest.approx(1.0)
    falling = list(reversed(rising))
    assert Tsmom.read(falling) == pytest.approx(-1.0)


def test_the_lookbacks_can_disagree_and_the_weight_is_then_fractional() -> None:
    """A market up over 7 days and down over 14 and 30 is the case a sign-only
    reading throws away, and it is 40% of the days this rule holds."""
    closes = [105.0] * 40
    closes[-1], closes[-8], closes[-15], closes[-31] = 100.0, 90.0, 110.0, 110.0
    weight = Tsmom.read(closes)
    assert weight == pytest.approx(-1 / 3), f"7 up, 14 and 30 down should be -1/3, got {weight}"
    assert abs(weight) < 1.0


def test_a_cold_window_reads_zero_rather_than_a_short_lookback() -> None:
    """Scoring early would score on a shorter lookback than the one published,
    which is a different rule with the same name."""
    for count in range(max(LOOKBACKS) + 1):
        assert Tsmom.read([100.0 + i for i in range(count)]) == 0.0
    assert Tsmom.read([100.0 + i for i in range(max(LOOKBACKS) + 2)]) == pytest.approx(1.0)


def test_an_unchanged_close_is_neither_side() -> None:
    """A flat market must not read as momentum; a `>=` here would make it long."""
    assert Tsmom.read([100.0] * 40) == 0.0


def test_the_harness_reads_the_rule_and_does_not_copy_it() -> None:
    """`docs/tsmom.py` produced every number in `docs/tsmom.md`. A second copy
    of the signal there would stop that being a measurement of what trades."""
    source = (_repo() / "docs" / "tsmom.py").read_text()
    assert "from till_infinity.strategies.tsmom import" in source
    assert "Tsmom.read(" in source
    assert "def read(" not in source, "the harness has grown its own signal"


def _repo():
    from pathlib import Path

    return Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- the carry


def test_the_recorded_financing_is_the_broker_s_own_and_charges_both_sides() -> None:
    """Read from `symbol_info` on 2026-11-29 and corroborated by the deal
    history on 2026-09-20. A positive rate here would read as a credit and
    invert the whole arithmetic in `docs/tsmom.md`."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("tsmom_doc", _repo() / "docs" / "tsmom.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.ANNUAL_SWAP_PCT == {"btcusd": 20.0, "ethusd": 15.0}
    assert module.nightly_bps(["btcusd"], 7.0) == pytest.approx(5.479, abs=0.01)
    assert module.nightly_bps(["btcusd", "ethusd"], 7.0) == pytest.approx(4.795, abs=0.01)
    assert module.nightly_bps(["btcusd"], 9.0) > module.nightly_bps(["btcusd"], 7.0)


def test_financing_takes_a_third_of_the_edge_and_not_all_of_it() -> None:
    """The arithmetic the decision rests on, pinned so a later edit cannot move
    it quietly: +12.73 gross, -1.02 spread, -3.46 carry, +8.25 net."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("tsmom_doc", _repo() / "docs" / "tsmom.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    carry = module.nightly_bps(["btcusd", "ethusd"], 7.0) * 0.721
    assert carry == pytest.approx(3.46, abs=0.05)
    assert 0.25 < carry / (12.73 - 1.02) < 0.35, "the share of the edge carry takes has moved"


# ------------------------------------------------------------ configuration


def test_a_lookback_under_one_bar_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one bar"):
        Tsmom(_config(lookbacks=(0, 14, 30)))
    with pytest.raises(ValueError, match="at least one bar"):
        Tsmom(_config(lookbacks=()))


def test_a_sizing_distance_of_zero_is_refused() -> None:
    """Zero would divide the risk budget by nothing and size the whole account."""
    with pytest.raises(ValueError, match="size_vol must be positive"):
        Tsmom(_config(size_vol=0.0))


def test_the_published_lookbacks_are_the_default_and_are_not_swept() -> None:
    """Three numbers the source names. A default that drifted off them would
    make every figure in `docs/tsmom.md` a measurement of something else."""
    assert LOOKBACKS == (7, 14, 30)
    assert tuple(_config().lookbacks) == (7, 14, 30)


# -------------------------------------------------------------- the engine


def _bars(n: int, seed: int, trend: float = 0.0):
    """Daily bars with enough drift to turn the weight over several times."""
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    steps = rng.standard_normal(n) * 0.03 + trend
    close = 30_000.0 * np.exp(np.cumsum(steps))
    op = np.r_[close[0], close[:-1]]
    return pd.DataFrame(
        {
            "open": op,
            "high": np.maximum(op, close) * 1.004,
            "low": np.minimum(op, close) * 0.996,
            "close": close,
            "volume": np.abs(rng.standard_normal(n)) * 100 + 10,
        },
        index=pd.date_range("2020-01-01", periods=n, freq="1D", tz="UTC"),
    )


def _run(bars_bps: float = 4.0, **kw):
    """One engine run; returns the counts and orders collected before dispose.

    **Collected before `dispose`**, which zeroes `total_orders` while keeping
    `stats_pnls` - so a report assembled afterwards reads a run that placed no
    orders and still made money.
    """
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.data import BarType, QuoteTick
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import InstrumentId, Venue
    from nautilus_trader.model.objects import Money, Price
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    instrument = TestInstrumentProvider.btcusdt_binance()
    engine.add_venue(
        venue=Venue(VENUE),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=None,
        starting_balances=[Money(5_000_000, instrument.quote_currency)],
    )
    engine.add_instrument(instrument)
    bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
    frame = _bars(400, seed=7)
    engine.add_data(BarDataWrangler(bar_type, instrument).process(frame))
    engine.add_data(_quotes(frame, instrument, bars_bps, QuoteTick, Price, InstrumentId))
    strategy = Tsmom(
        TsmomConfig(
            instrument_id=instrument.id,
            bar_type=bar_type,
            trade_size=Decimal("1.0"),
            risk=0.0,
            warm_bars=0,
            **kw,
        )
    )
    engine.add_strategy(strategy)
    engine.run()
    orders = list(engine.cache.orders())
    positions = list(engine.cache.positions())
    counts = dict(strategy.counts)
    engine.dispose()
    return counts, orders, positions


def _quotes(frame, instrument, bps, QuoteTick, Price, InstrumentId):  # noqa: N803
    """A quote a minute before each bar closes, at a known round-trip in bps.

    The cost gate reads a quote and nothing else, so a bar-only run would
    refuse every entry and the whole engine test would read as a dead rule.
    """
    out = []
    one = instrument.make_qty(1)
    for stamp, row in frame.iterrows():
        mid = float(row["close"])
        half = mid * bps / 1e4 / 2.0
        at = int(stamp.value) - 60_000_000_000
        out.append(
            QuoteTick(
                instrument_id=InstrumentId.from_str(str(instrument.id)),
                bid_price=Price(mid - half, instrument.price_precision),
                ask_price=Price(mid + half, instrument.price_precision),
                bid_size=one,
                ask_size=one,
                ts_event=at,
                ts_init=at,
            )
        )
    return out


def test_the_rule_takes_both_sides_and_closes_what_it_opens() -> None:
    """A one-sided regression is invisible otherwise - `a quiet rule and a dead
    rule read alike` - and an exit the venue refused leaves a second position
    open beside the first, which is the netting failure this account cannot
    net away."""
    counts, orders, _ = _run()
    entries = [o for o in orders if not o.is_reduce_only]
    longs = sum(1 for o in entries if str(o.side) == "1")
    assert longs > 0, "no long entries: the up side is dead"
    assert len(entries) - longs > 0, "no short entries: the mirror is dead"
    assert counts["entries"] > 10, f"only {counts['entries']} entries in 400 daily bars"
    assert counts["dear"] == 0, "the cost gate refused a 4 bps round trip"
    assert counts["unquoted"] == 0, "the quotes did not reach the gate"


def test_every_exit_is_accepted_and_never_leaves_two_positions_open() -> None:
    """`close_position` names the position, which is the only close that reduces
    on this account. 217 of 302 hand-built reduce-only exits were refused once,
    and the trades that survived read +0.44 R with a target and no stop."""
    counts, orders, positions = _run()
    refused = [o for o in orders if str(o.status) in {"DENIED", "REJECTED"}]
    assert refused == [], f"{len(refused)} orders refused: {[str(o.status) for o in refused]}"
    assert counts["exits"] > 0, "nothing was ever closed, so the rule never flipped"
    assert sum(1 for p in positions if p.is_open) <= 1, "more than one position left open"
    assert counts["exits"] >= counts["entries"] - 1, (
        f"{counts['entries']} entries against {counts['exits']} exits: a flip opened "
        f"without closing what it held"
    )


def test_a_dear_round_trip_refuses_every_entry() -> None:
    """The gate that keeps BNBUSD's 19.18 bps out. The control above runs the
    identical engine at 4 bps and enters freely, so this cannot pass by being
    broken."""
    counts, orders, _ = _run(bars_bps=40.0)
    assert counts["dear"] > 0, "a 40 bps round trip passed a 10.5 bps limit"
    assert counts["entries"] == 0, "an entry got through a refused cost gate"
    assert [o for o in orders if not o.is_reduce_only] == []


def test_the_weight_cuts_the_size_and_only_ever_downwards() -> None:
    """Sizing on this desk is reduction-only: every scaler clamps at 1.0. A
    weight of 1/3 that bought full size would pay three times the financing
    the measurement in `docs/tsmom.md` charges."""
    _, orders, _ = _run()
    entries = [o for o in orders if not o.is_reduce_only]
    sizes = {round(float(o.quantity), 6) for o in entries}
    assert max(sizes) <= 1.0, f"a weight bought more than the full size: {max(sizes)}"
    assert len(sizes) > 1, "every entry was the same size, so the weight is not cutting it"
    assert any(s < 1.0 for s in sizes), "no fractional weight was ever sized"


def test_a_pending_weight_does_not_outlive_its_bar() -> None:
    """The exit may not be confirmed before the next bar arrives. Entering on a
    stale weight would be a trade on a reading the market has moved past."""
    rule = Tsmom(_config())
    rule.wanted = 1.0
    rule.on_bar.__wrapped__(rule, _foreign_bar())
    assert rule.wanted is None, "a pending weight survived a bar it was not read on"


def _foreign_bar():
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    return Bar(
        bar_type=BarType.from_str(f"ETHUSDT.{VENUE}-1-DAY-LAST-EXTERNAL"),
        open=Price.from_str("100.00"),
        high=Price.from_str("101.00"),
        low=Price.from_str("99.00"),
        close=Price.from_str("100.50"),
        volume=Quantity.from_str("1.0"),
        ts_event=1,
        ts_init=1,
    )


def test_a_foreign_bar_type_and_a_repeat_are_both_refused() -> None:
    """A desk is delivered history it never asked for, and the same bar arrives
    as history and then live. Folding either shifts every lookback by one bar,
    which is a changed detector rather than a duplicate trade."""
    rule = Tsmom(_config())
    assert rule._fold(_foreign_bar()) is False
    assert len(rule.closes) == 0

    own = _own_bar(ts=10, close="100.00")
    assert rule._fold(own) is True
    assert rule._fold(_own_bar(ts=10, close="200.00")) is False
    assert list(rule.closes) == [100.0], "a repeat of the same stamp was folded twice"
    assert rule._fold(_own_bar(ts=11, close="200.00")) is True
    assert list(rule.closes) == [100.0, 200.0]


def _own_bar(ts: int, close: str):
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    return Bar(
        bar_type=BarType.from_str(f"BTCUSDT.{VENUE}-1-DAY-LAST-EXTERNAL"),
        open=Price.from_str("100.00"),
        high=Price.from_str("201.00"),
        low=Price.from_str("99.00"),
        close=Price.from_str(close),
        volume=Quantity.from_str("1.0"),
        ts_event=ts,
        ts_init=ts,
    )


# -------------------------------------------------------------- the registry


def test_the_rule_is_nameable_and_is_not_in_the_traded_book() -> None:
    """Listing makes it selectable by `TRADING_STRATEGIES`, which a forward
    record needs; it does not put it in the book. `docs/tsmom.md` says why it
    is not promoted: +8.25 bps a basket-day at t +1.54 after financing."""
    from till_infinity.node import desks
    from till_infinity.strategies._leaves import BY_RULE

    assert "tsmom" in BY_RULE
    assert BY_RULE["tsmom"].tag == "TSM"
    assert BY_RULE["tsmom"].strategy is Tsmom
    assert "tsmom" not in desks.rules(), "tsmom was promoted into the default book"


def test_the_daily_clock_this_rule_needs_is_one_the_desk_can_subscribe_to() -> None:
    """The clock-fit question, answered in code rather than in prose: `1d` has
    to be nameable by a deploy, be a Nautilus bar spec, and be a timeframe the
    MT5 adapter serves. A gap in any one of the three makes the rule unrunnable."""
    from till_infinity.adapters.mt5.data import TIMEFRAMES
    from till_infinity.facts.timeframes import SECONDS
    from till_infinity.node import desks

    assert desks.spec_for("1d") == "1-DAY"
    assert "1-DAY" in TIMEFRAMES
    assert SECONDS["1d"] == 86_400.0
    assert desks.cost_of("1d") < desks.cost_of("15m"), "a daily desk costs less than a 15m one"
