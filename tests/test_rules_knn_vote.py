"""The nearest-neighbours vote as a rule (`knn_vote`) and as a record on `bands`.

The rule enters on a change of vote, never on a held one. On `bands` the vote is
written beside each entry and must decide nothing, so a run with it and a run
without it place the same orders.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.indicators.knn import agreement
from till_infinity.strategies.knn_vote import KNNVote, KNNVoteConfig, step


def _entries(votes: list[int], min_agree: int = 1) -> list[int]:
    run, out = None, []
    for vote in votes:
        run, side = step(run, vote, min_agree)
        out.append(side)
    return out


def test_a_held_vote_is_one_entry_and_a_change_of_side_is_another() -> None:
    """Fifty bars of +1 enter once; turning to -1 enters short on the bar it turns.

    If the first number is above one the rule re-enters a held state every bar,
    which on a hedging account stacks positions.
    """
    entries = _entries([-1] + [1] * 50 + [-1] * 10 + [1])
    assert [(i, e) for i, e in enumerate(entries) if e] == [(1, 1), (51, -1), (61, 1)]


def test_the_first_vote_seen_enters_nothing() -> None:
    """A restart sees a vote already running: no entry until it changes.

    The control is the change itself, which enters on the bar it happens.
    """
    assert _entries([1, 1, 1]) == [0, 0, 0]
    assert _entries([1, 1, -1]) == [0, 0, -1]


def test_a_zero_vote_neither_breaks_nor_extends_a_run() -> None:
    """+1, 0, +1 is one run, as two lines touching is no cross in `_cross`.

    Were 0 a break, every flat-return bar inside a run would be a fresh entry.
    """
    assert _entries([-1, 1, 0, 1, 0, 1]) == [0, 1, 0, 0, 0, 0]
    assert _entries([0, 0, 1, -1]) == [0, 0, 0, -1]
    assert _entries([1, 0, -1]) == [0, 0, -1]
    assert _entries([-1, 1, 0, 1], 2) == [0, 0, 0, 1]


def test_min_agree_waits_for_that_many_equal_votes() -> None:
    """At 3 a side enters on its third consecutive vote, and a flicker resets the count.

    The control is min_agree 1 on the same votes, which enters on the first.
    """
    votes = [-1, 1, 1, -1, 1, 1, 1, 1]
    assert _entries(votes, 3) == [0, 0, 0, 0, 0, 0, 1, 0]
    assert _entries(votes, 1) == [0, 1, 0, -1, 1, 0, 0, 0]


def test_min_agree_below_one_is_refused() -> None:
    """At 0 the run length never equals it, so the rule would never trade and say nothing."""
    from nautilus_trader.model.data import BarType

    bar_type = BarType.from_str("EUR/USD.SIM-5-MINUTE-LAST-EXTERNAL")
    with pytest.raises(ValueError, match="min_agree"):
        KNNVote(
            KNNVoteConfig(
                instrument_id=bar_type.instrument_id,
                bar_type=bar_type,
                trade_size=1,
                min_agree=0,
            )
        )


@pytest.mark.parametrize(
    ("vote", "side", "expected"),
    [(1.0, 1, 1), (-1.0, -1, 1), (1.0, -1, -1), (-1.0, 1, -1), (0.0, 1, None), (math.nan, 1, None)],
)
def test_agreement_is_signed_by_the_trade_and_absent_when_there_is_no_vote(
    vote, side, expected
) -> None:
    """A 0 or cold vote is no tag, not a tag of 0: absent is not a measurement of zero."""
    assert agreement(vote, side) == expected


def _bands_run(knn: bool) -> tuple[list[tuple], list[str]]:
    """Every order `bands` placed on three synthetic weeks, and the `knn_agrees` tags."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.wranglers import BarDataWrangler
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from test_rules_hold_one_position import _bars

    from till_infinity.strategies.bands import Bands, BandsConfig

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    venue = Venue("SIM")
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(1_000_000, USD)],
    )
    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD", venue)
    engine.add_instrument(inst)
    bar_type = BarType.from_str(f"{inst.id}-15-MINUTE-LAST-EXTERNAL")
    engine.add_data(BarDataWrangler(bar_type, inst).process(_bars(n=2000)))
    engine.add_strategy(
        Bands(
            BandsConfig(
                instrument_id=inst.id, bar_type=bar_type, warm_bars=0, knn=knn, knn_window=300
            )
        )
    )
    engine.run()
    orders = [
        (o.ts_init, o.side, o.order_type, str(o.quantity), str(getattr(o, "trigger_price", "")))
        for o in engine.cache.orders()
    ]
    tags = [t for o in engine.cache.orders() for t in (o.tags or ()) if t.startswith("knn_")]
    engine.dispose()
    return sorted(orders), tags


@pytest.fixture(scope="module")
def bands_runs():
    return _bands_run(knn=True), _bands_run(knn=False)


def test_the_vote_on_bands_is_recorded_both_ways(bands_runs) -> None:
    """Entries carry `knn_agrees`, and both signs occur: a vote read is not a constant.

    All +1 or all -1 would mean the sign is taken from the vote alone, not against the side.
    """
    (_, tags), _ = bands_runs
    assert "knn_agrees=1" in tags, tags
    assert "knn_agrees=-1" in tags, tags
    assert set(tags) <= {"knn_agrees=1", "knn_agrees=-1"}


def test_the_vote_on_bands_changes_no_order(bands_runs) -> None:
    """The same entries, sizes and stops with the vote present and absent.

    A difference means the vote has started to gate or size `bands`, which it was
    never measured to do. The control: the run with it off carries no tag at all.
    """
    (with_knn, _), (without, untagged) = bands_runs
    assert len(with_knn) > 10, "bands placed too few orders for the comparison to mean anything"
    assert with_knn == without
    assert untagged == []
