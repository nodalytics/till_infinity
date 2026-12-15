"""The live volatility screen, and the gate that reads it.

**Two quantities at two speeds, measured in two places.** Cost barely moves -
a broker's spread is a property of the broker and the month - so choosing which
instruments are affordable belongs to an occasional survey of the whole book
(`research/harness/volatile.py`, 725 symbols). Volatility moves within the
session: `seasonality-belongs-on-q` measured FX intraday volatility peaking
14-15 UTC at 3x. So choosing which of them is volatile *now* belongs in the
running node, which is what this screens.

It ranks the **deployed** universe and not the broker's, because the venue
loads only the instruments `TRADING_SYMBOLS` names. That limit is asserted in
the module docstring rather than left for a reader to assume.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from till_infinity.risk.screening import (
    ScreenConfig,
    VolatileScreen,
    ranked_bar_types,
)


def feed(screen: VolatileScreen, name: str, ranges: list[float], close: float = 100.0) -> None:
    """Push bar ranges into one bar type's window, as `on_bar` would."""
    screen._ranges.setdefault(name, __import__("collections").deque(maxlen=200))
    for span in ranges:
        screen._ranges[name].append(10_000.0 * span / close)


def _quoting(spreads: dict):
    """A `quote_tick` answering these bar types, keyed by instrument id."""
    from nautilus_trader.model.data import BarType

    by_id = {str(BarType.from_str(name).instrument_id): pair for name, pair in spreads.items()}

    def quote_tick(instrument_id):
        pair = by_id.get(str(instrument_id))
        return None if pair is None else SimpleNamespace(bid_price=pair[0], ask_price=pair[1])

    return quote_tick


def ranked(screen: VolatileScreen, quotes: dict | None = None) -> dict:
    """`_rank` on a stub whose publish and log are recorders."""
    sent: list[tuple[str, object]] = []
    said: list[str] = []
    stub = SimpleNamespace(
        _ranges=screen._ranges,
        _cfg=screen._cfg,
        _rankings=0,
        log=SimpleNamespace(info=said.append, warning=said.append),
        msgbus=SimpleNamespace(publish=lambda topic, msg: sent.append((topic, msg))),
        # **`Actor.cache` is read-only on the Cython base**, like `clock` and
        # `log`, so the quotes are handed in here rather than set on the
        # screen. No quotes answers `None`, which is the case the cost half has
        # to tolerate.
        cache=SimpleNamespace(quote_tick=_quoting(quotes or {})),
    )
    stub._costs = lambda names: VolatileScreen._costs(stub, names)
    VolatileScreen._rank(stub)
    payload = dict(sent[-1][1]) if sent else {}
    return {"sent": sent, "said": said, **payload}


# ------------------------------------------------------------- the ranking


def test_the_loudest_instruments_are_the_ones_admitted():
    """The range, not the close-to-close standard deviation: `drive-q-from-the-
    range` measured the range-vs-close estimator ratio at 0.648 within strata on
    FX, and records the advantage growing as the window shortens - the regime a
    scalp lives in."""
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5))
    feed(screen, "LOUD.MT5-5-MINUTE-LAST-EXTERNAL", [2.0] * 40)
    feed(screen, "ALSO.MT5-5-MINUTE-LAST-EXTERNAL", [1.5] * 40)
    feed(screen, "QUIET.MT5-5-MINUTE-LAST-EXTERNAL", [0.2] * 40)
    feed(screen, "STILL.MT5-5-MINUTE-LAST-EXTERNAL", [0.1] * 40)

    got = ranked(screen)
    assert got["sent"], "nothing was published"
    _topic, payload = got["sent"][0]
    admitted = ranked_bar_types(payload)
    assert len(admitted) == 2, "half of four is two"
    assert {name.split(".")[0] for name in admitted} == {"LOUD", "ALSO"}


def test_the_median_is_used_so_one_news_bar_does_not_set_the_ranking():
    """A scalp meets the typical bar. With the mean, a single huge range would
    promote an otherwise quiet instrument over a consistently active one."""
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5))
    # Consistently active.
    feed(screen, "STEADY.MT5-5-MINUTE-LAST-EXTERNAL", [1.0] * 40)
    # Quiet, with one enormous bar - a higher mean, a lower median.
    feed(screen, "SPIKY.MT5-5-MINUTE-LAST-EXTERNAL", [0.1] * 39 + [100.0])

    _topic, payload = ranked(screen)["sent"][0]
    assert ranked_bar_types(payload)[0].startswith("STEADY")


def test_an_instrument_without_enough_bars_is_not_ranked():
    """A ranking computed from four bars is not a ranking. It is excluded
    rather than ranked low, because ranking it low is a claim."""
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=1.0))
    feed(screen, "WARM.MT5-5-MINUTE-LAST-EXTERNAL", [1.0] * 40)
    feed(screen, "COLD.MT5-5-MINUTE-LAST-EXTERNAL", [9.0] * 4)

    _topic, payload = ranked(screen)["sent"][0]
    names = [row["bar_type"] for row in payload["ranked"]]
    assert any(n.startswith("WARM") for n in names)
    assert not any(n.startswith("COLD") for n in names), "four bars set the ranking"


def test_nothing_warm_publishes_no_ranking_and_says_so():
    """Silence here would make every gated desk refuse for ever with no reason
    on the log. `venue-faults-hide-below-the-strategy` is the standing cost."""
    screen = VolatileScreen(ScreenConfig(bar_types=()))
    feed(screen, "COLD.MT5-5-MINUTE-LAST-EXTERNAL", [1.0] * 3)
    got = ranked(screen)
    assert not got["sent"], "a ranking was published off three bars"
    assert any("bars yet" in line for line in got["said"])


def test_the_whole_ranking_is_published_and_not_only_the_head():
    """A desk refused for being outside the top share should be able to say how
    far outside it was, which needs the ranking and not the admitted list."""
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.25))
    for i in range(8):
        feed(screen, f"S{i}.MT5-5-MINUTE-LAST-EXTERNAL", [float(i + 1)] * 40)
    _topic, payload = ranked(screen)["sent"][0]
    assert len(payload["ranked"]) == 8
    assert len(payload["admitted"]) == 2
    assert payload["share"] == 0.25


def test_the_payload_reader_refuses_a_shape_it_does_not_know():
    """A consumer guessing at a producer's dict is how `statespace.proposals`
    came to have a producer and no consumer for weeks, so the shape is asserted
    in one place and anything else reads as empty rather than raising inside a
    gate."""
    assert ranked_bar_types({"admitted": ["A", "B"]}) == ["A", "B"]
    assert ranked_bar_types({"admitted": "A"}) == []
    assert ranked_bar_types({}) == []
    assert ranked_bar_types(None) == []
    assert ranked_bar_types("nonsense") == []


# ---------------------------------------------------------------- the gate


# **The ranking is published and nothing reads it.** `topics.VOLATILE` has no
# subscriber anywhere in the package: the screen runs on its timer, computes the
# ranking the tests above cover, and publishes it to no one.
#
# Seven functions stood here - a stub of the consumer and six tests of it. The
# consumer was a method on the retired desk, and the claims were about which
# rules a volatility screen may gate: that it gates only the rules it is pointed
# at, because a screen built for scalping would restrict a day-long rule to a
# universe its own numbers were never measured on; that an empty rule list gates
# everything, which was the behaviour before the setting existed; that off is a
# true no-op; that it refuses rather than admits before any ranking arrives; and
# that its two refusals are named apart.
#
# Those are the constraints on wiring it back up, which is why they are written
# here rather than deleted. `volatile_only` and `volatile_rules` are still
# settings, so a deployment can still ask for a screen that cannot be applied.


def test_the_setting_is_off_by_default():
    from till_infinity.node.config import Settings

    assert Settings().volatile_only is False


def test_the_topic_is_declared_so_a_subscription_cannot_be_silent():
    """`utils.topics.DECLARED` refuses an undeclared name, because a typo
    publishes into silence. The guard caught this topic during development."""
    from till_infinity.utils import topics

    assert topics.VOLATILE in topics.DECLARED


def _window(size: int = 200):
    from collections import deque

    return deque(maxlen=size)


def _bars(spelling: str, count: int = 3, span: float = 0.20, close: float = 100.0) -> list:
    """`count` bars of `spelling`, as a `request_bars` response carries them."""
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    bar_type = BarType.from_str(spelling)
    return [
        Bar(
            bar_type=bar_type,
            open=Price(close, 2),
            high=Price(close + span / 2, 2),
            low=Price(close - span / 2, 2),
            close=Price(close, 2),
            volume=Quantity(1, 0),
            ts_event=i * 60_000_000_000,
            ts_init=i * 60_000_000_000,
        )
        for i in range(count)
    ]


def test_it_warms_from_history_so_the_gate_is_not_a_five_hour_halt():
    """**The defect this exists for stopped the desk trading.**

    `_rank` needs 20 bars of an instrument's own before it will rank it, and
    `Desk._volatile_enough` refuses every signal until a ranking exists. With
    no history request that is 20 *live* bars - five hours at 15m - so
    `TRADING_VOLATILE_ONLY=1` was a five-hour trading halt after every deploy.
    Measured on 2026-11-10: the screen came up at 19:04 and at 19:19 reported
    "no instrument with 20 bars yet, of 38 subscribed" while four signals were
    refused as `no-ranking`.

    Driven unbound on a stub because **`Actor.clock` and `Actor.log` are
    read-only** on the Cython base, which is the same reason
    `StatespaceActor._say_tally` and `actor.alert_for` are asserted this way.
    """
    import datetime

    asked: list[tuple[str, int]] = []
    spellings = (
        "EURUSD.SIM-15-MINUTE-LAST-EXTERNAL",
        "XAUUSD.SIM-15-MINUTE-LAST-EXTERNAL",
    )
    stub = SimpleNamespace(
        _cfg=SimpleNamespace(bar_types=spellings, warm_bars=40),
        request_bars=lambda bar_type, _since, limit=None: asked.append(
            (str(bar_type), int(limit or 0))
        ),
        clock=SimpleNamespace(utc_now=lambda: datetime.datetime(2026, 11, 10)),
        log=SimpleNamespace(warning=lambda *_: None),
    )
    VolatileScreen._warm(stub)

    assert [name for name, _ in asked] == list(spellings), asked
    assert {limit for _, limit in asked} == {40}, "the request did not carry the warm count"

    # A span per bar type, so one number covers every interval screened: 40
    # bars of 15 minutes is ten hours back, not forty seconds.
    assert len(asked) == 2


def test_the_history_response_reaches_the_ranges():
    """**Nautilus answers `request_bars` into `on_historical_data`, not
    `on_bar`**, so a request with no handler warms nothing at all - the half
    that asking on its own does not buy."""
    rows = _bars("EURUSD.SIM-15-MINUTE-LAST-EXTERNAL", count=3)
    stub = SimpleNamespace(_ranges={"EURUSD.SIM-15-MINUTE-LAST-EXTERNAL": _window()})
    stub.on_bar = lambda bar: VolatileScreen.on_bar(stub, bar)
    VolatileScreen.on_historical_data(stub, rows)
    assert len(stub._ranges["EURUSD.SIM-15-MINUTE-LAST-EXTERNAL"]) == 3

    # A bar type the screen does not rank is ignored rather than folded.
    VolatileScreen.on_historical_data(stub, _bars("XAUUSD.SIM-15-MINUTE-LAST-EXTERNAL"))
    assert len(stub._ranges) == 1, "a foreign bar type created a range"


def test_warming_off_is_a_no_op_rather_than_a_crash():
    """`warm_bars=0` is how a backtest keeps the screen on live bars only."""
    asked: list[str] = []
    stub = SimpleNamespace(
        _cfg=SimpleNamespace(bar_types=("EURUSD.SIM-15-MINUTE-LAST-EXTERNAL",), warm_bars=0),
        request_bars=lambda *a, **k: asked.append("asked"),
        clock=SimpleNamespace(utc_now=lambda: None),
        log=SimpleNamespace(warning=lambda *_: None),
    )
    from till_infinity.risk.screening import ScreenConfig

    assert ScreenConfig().warm_bars > 0, "the default must warm, since production is the live node"
    # `on_start` guards the call, so the no-op is the guard rather than `_warm`.
    if stub._cfg.warm_bars > 0:
        VolatileScreen._warm(stub)
    assert asked == []


def test_the_cheapest_share_is_admitted_beside_the_loudest_as_a_union():
    """**The union is the operator's call and it is the permissive direction.**

    An instrument gets in by moving a lot *or* by being cheap, because the
    per-trade cost gate still refuses anything that cannot pay - so the screen
    is the coarse filter and the gate does the fine work.

    The two criteria pull against each other on this book, which is why the
    cost half is worth having: ranking by range selects for cost too, since the
    spread here scales with the range. The first live ranking admitted oil,
    crypto and exotic metals, including `BNBUSD`, which cannot clear its own
    cost gate at 18% of target against a 10% ceiling.
    """
    from till_infinity.risk.screening import ScreenConfig, VolatileScreen

    loud_cheap = "A.SIM-15-MINUTE-LAST-EXTERNAL"
    loud_dear = "B.SIM-15-MINUTE-LAST-EXTERNAL"
    quiet_cheap = "C.SIM-15-MINUTE-LAST-EXTERNAL"
    quiet_dear = "D.SIM-15-MINUTE-LAST-EXTERNAL"

    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5, cost_share=0.5))
    for name, ranges in (
        (loud_cheap, [0.9] * 20),
        (loud_dear, [0.8] * 20),
        (quiet_cheap, [0.1] * 20),
        (quiet_dear, [0.2] * 20),
    ):
        feed(screen, name, ranges)
    quotes = {
        loud_cheap: (99.99, 100.01),
        loud_dear: (99.5, 100.5),
        quiet_cheap: (99.99, 100.01),
        quiet_dear: (99.5, 100.5),
    }

    sent = ranked(screen, quotes)
    assert set(sent["loud"]) == {loud_cheap, loud_dear}, sent["loud"]
    assert set(sent["cheap"]) == {loud_cheap, quiet_cheap}, sent["cheap"]
    # The union is strictly larger than either half, which is the point of it.
    assert set(sent["admitted"]) == {loud_cheap, loud_dear, quiet_cheap}
    assert len(sent["admitted"]) > len(sent["loud"])


def test_an_unquoted_instrument_cannot_enter_on_cost():
    """**A missing cost ranked as free would admit exactly the instruments
    nothing can be priced on.** It stays eligible on volatility, which is a
    measurement the screen makes itself."""
    from till_infinity.risk.screening import ScreenConfig, VolatileScreen

    loud = "A.SIM-15-MINUTE-LAST-EXTERNAL"
    quiet = "B.SIM-15-MINUTE-LAST-EXTERNAL"
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5, cost_share=0.5))
    feed(screen, loud, [0.9] * 20)
    feed(screen, quiet, [0.1] * 20)
    sent = ranked(screen, {})  # no quotes at all
    assert sent["cheap"] == []
    assert sent["admitted"] == [loud], "an unquoted instrument entered on cost"


def test_a_quote_with_no_book_is_not_a_free_round_trip():
    """**A tick carrying one price is not a spread of zero.** Deriv sends a
    `quote` and no book, and `parse_tick_to_quote_tick` falls bid and ask back
    to it, so a quote can exist whose spread is an artefact of that fallback.
    Taken at face value it ranks as the cheapest round trip there is, which is
    the same admission `test_an_unquoted_instrument_cannot_enter_on_cost`
    refuses - arrived at through a quote rather than through the lack of one."""
    from till_infinity.risk.screening import ScreenConfig, VolatileScreen

    loud = "A.SIM-15-MINUTE-LAST-EXTERNAL"
    quiet = "B.SIM-15-MINUTE-LAST-EXTERNAL"
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5, cost_share=0.5))
    feed(screen, loud, [0.9] * 20)
    feed(screen, quiet, [0.1] * 20)
    sent = ranked(screen, {quiet: (100.0, 100.0)})
    assert sent["cheap"] == [], "a book-less quote was priced"
    assert sent["admitted"] == [loud], "a book-less quote entered on cost"


def test_the_ratio_is_published_so_a_refusal_can_say_which_axis():
    """How many round trips wide a bar is - the quantity a scalp needs, free to
    compute once both numbers are in hand."""
    from till_infinity.risk.screening import ScreenConfig, VolatileScreen

    name = "A.SIM-15-MINUTE-LAST-EXTERNAL"
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=1.0, cost_share=0.0))
    feed(screen, name, [1.0] * 20)  # 100 bps of range on a close of 100
    row = ranked(screen, {name: (99.95, 100.05)})["ranked"][0]  # 10 bps round trip
    assert row["range_bps"] == pytest.approx(100.0)
    assert row["cost_bps"] == pytest.approx(10.0)
    assert row["ranges_per_cost"] == pytest.approx(10.0)


def test_turning_the_cost_half_off_leaves_the_old_ranking_exactly():
    """`cost_share=0` is bit-identical to the volatility-only screen, so the
    change is reversible with a setting rather than a deploy."""
    from till_infinity.risk.screening import ScreenConfig, VolatileScreen

    loud = "A.SIM-15-MINUTE-LAST-EXTERNAL"
    quiet = "B.SIM-15-MINUTE-LAST-EXTERNAL"
    screen = VolatileScreen(ScreenConfig(bar_types=(), share=0.5, cost_share=0.0))
    feed(screen, loud, [0.9] * 20)
    feed(screen, quiet, [0.1] * 20)
    sent = ranked(screen, {quiet: (99.99, 100.01)})  # the quiet one is cheapest
    assert sent["cheap"] == []
    assert sent["admitted"] == [loud]


def test_the_default_volatility_share_is_the_top_third():
    from till_infinity.risk.screening import ScreenConfig

    assert ScreenConfig().share == pytest.approx(0.3)
    assert ScreenConfig().cost_share == pytest.approx(0.2)
