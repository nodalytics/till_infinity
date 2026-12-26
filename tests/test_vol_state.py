"""The volatility state an instrument is in, and a rule choosing which states it trades.

The label is a tercile of the instrument's own trailing week of forecasts; the choice
is `TRADING_VOL_STATES_FOR_<RULE>`, checked where every protected entry is submitted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from till_infinity.risk.volstate import State, VolatilityState, key, states_for

#: 15-minute bars: a 4h half-life is 16 bars, a day 96, a week 672.
SPAN = 900
NS = 10**9


def _labels(ranges: list[float], close: float = 100.0) -> list[str | None]:
    state = State(SPAN)
    return [
        state.update(close + r / 2, close - r / 2, close, (i + 1) * SPAN * NS)
        for i, r in enumerate(ranges)
    ]


# ------------------------------------------------------------------ the label


def test_no_instrument_is_labelled_before_a_day_of_its_own_bars():
    """A tercile of a few bars is a tercile of noise, so the first day reads None and
    the first bar after it is labelled."""
    labels = _labels([0.1] * 120)
    assert labels[:96] == [None] * 96
    assert labels[96] is not None


def test_a_step_up_in_range_reads_high_and_a_step_down_reads_calm():
    """Two quiet days, a loud day, then a quieter one. Once the 4h forecast has caught
    up with each step the label is the step's: above every forecast of the trailing
    week is high, below every one is calm, and the decay between passes through medium."""
    quiet, loud, hushed = [0.10] * 192, [0.40] * 96, [0.02] * 96
    labels = _labels(quiet + loud + hushed)
    loud_at, hushed_at = 192, 288
    # Three half-lives into each step: the forecast is 7/8 of the way there.
    assert set(labels[loud_at + 48 : hushed_at]) == {"high"}
    assert set(labels[hushed_at + 48 :]) == {"calm"}
    assert "medium" in labels[hushed_at : hushed_at + 48], "the decay crosses the middle third"


def test_the_forecast_is_in_basis_points_of_the_close():
    """A constant range of 0.1% reads 10bps at a price of 100 and of 10,000, so the
    published forecast compares across instruments though the label never does."""
    for close in (100.0, 10_000.0):
        state = State(SPAN)
        for i in range(50):
            state.update(close * 1.0005, close * 0.9995, close, (i + 1) * SPAN * NS)
        assert state.bps == pytest.approx(10.0)


def test_on_a_steady_cycle_each_state_holds_about_a_third_of_the_bars():
    """Terciles of the instrument's own week: a range cycling every two days, read over
    a fortnight, spends roughly a third of its labelled bars in each state."""
    import math

    ranges = [0.1 + 0.05 * math.sin(2 * math.pi * i / 192) for i in range(96 * 14)]
    labels = _labels(ranges)[96 * 7 :]
    for state in ("calm", "medium", "high"):
        assert 0.25 < labels.count(state) / len(labels) < 0.42, state


def test_the_label_at_a_bar_does_not_change_when_later_bars_do():
    """Causal: two instruments sharing their first 250 bars and nothing after must
    have the same labels to bar 250. Fed interleaved, so state shared between two
    instruments' folds would leak one's later bars into the other's labels."""
    common = [0.10 + 0.05 * ((i // 30) % 3) for i in range(250)]
    a, b = State(SPAN), State(SPAN)
    out_a, out_b = [], []
    for i in range(400):
        ts = (i + 1) * SPAN * NS
        ra = common[i] if i < 250 else 0.9
        rb = common[i] if i < 250 else 0.01
        out_a.append(a.update(100 + ra / 2, 100 - ra / 2, 100, ts))
        out_b.append(b.update(100 + rb / 2, 100 - rb / 2, 100, ts))
    assert out_a[:250] == out_b[:250]
    assert out_a[250:] != out_b[250:], "control: the later bars do differ in label"


def test_a_repeated_bar_is_folded_once():
    """History and the live stream can both deliver the last bar; folding it twice
    would put it in the tercile twice."""
    once, twice = State(SPAN), State(SPAN)
    for i in range(150):
        ts, r = (i + 1) * SPAN * NS, 0.1 + 0.01 * (i % 7)
        once.update(100 + r, 100 - r, 100, ts)
        twice.update(100 + r, 100 - r, 100, ts)
        twice.update(100 + r, 100 - r, 100, ts)
    assert twice._sorted == once._sorted


# ------------------------------------------------------------------ the actor


def _bar(ts_ns: int, r: float):
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    return Bar(
        BarType.from_str("R_75.DERIV-15-MINUTE-LAST-EXTERNAL"),
        Price.from_str(f"{100 + r / 2:.4f}"),
        Price.from_str(f"{100 + r / 2:.4f}"),
        Price.from_str(f"{100 - r / 2:.4f}"),
        Price.from_str("100.0000"),
        Quantity.from_int(1),
        ts_ns,
        ts_ns,
    )


def test_the_actor_writes_each_instrument_state_to_the_cache_and_lists_live_changes():
    """The entry gate reads the cache entry, so it is written on every bar. A change is
    logged and published only for a bar near the clock: replayed history changes state
    hundreds of times and would bury the live list."""
    from nautilus_trader.cache.cache import Cache

    name = "R_75.DERIV-15-MINUTE-LAST-EXTERNAL"
    ranges = [0.10] * 192 + [0.40] * 96
    now = len(ranges) * SPAN * NS
    said, sent = [], []
    stub = SimpleNamespace(
        _states={name: State(SPAN)},
        _spans={name: float(SPAN)},
        _spreads={},
        cache=Cache(),
        clock=SimpleNamespace(timestamp_ns=lambda: now),
        log=SimpleNamespace(info=said.append),
        msgbus=SimpleNamespace(publish=lambda topic, msg: sent.append(msg)),
    )
    for i, r in enumerate(ranges[:-1]):
        VolatilityState.on_bar(stub, _bar((i + 1) * SPAN * NS, r))
    assert said == [], "history is not listed"
    assert sent == []
    entry = json.loads(stub.cache.get(key("R_75.DERIV")))
    assert entry["state"] == "high"

    stub._states[name].label = "calm"  # so the live bar is a change
    VolatilityState.on_bar(stub, _bar(now, ranges[-1]))
    assert len(said) == 1
    assert "R_75.DERIV" in said[0]
    assert "high" in said[0]
    bps = pytest.approx(entry["bps"], rel=0.05)
    assert sent == [{"instrument": "R_75.DERIV", "state": "high", "bps": bps}]


# ------------------------------------------------------------- the rule's choice


def _desk(tag: str, cache):
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.identifiers import StrategyId, TraderId
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    factory = OrderFactory(
        trader_id=TraderId("T-1"), strategy_id=StrategyId(tag), clock=TestClock()
    )
    sent, said = [], []

    def submit_order_list(order_list, position_id=None, **_):
        for order in order_list.orders:
            desk.cache.add_order(order, position_id)
        sent.append(order_list)

    desk = SimpleNamespace(
        instrument=inst,
        order_factory=factory,
        cache=cache if cache is not None else Cache(),
        id=factory.strategy_id,
        log=SimpleNamespace(info=said.append),
        clock=SimpleNamespace(timestamp_ns=lambda: 1_000),
        submit_order_list=submit_order_list,
        sent=sent,
        said=said,
    )
    return desk


def _enter(state: str | None, tag: str = "HurstVpin-EURUSD_HVP_3m"):
    """One long through `submit_protected` with the instrument in `state`."""
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    cache = Cache()
    desk = _desk(tag, cache)
    if state != "absent":
        cache.add(key(desk.instrument.id), json.dumps({"state": state}).encode())
    qty = desk.instrument.make_qty(1000)
    entry = desk.order_factory.market(
        instrument_id=desk.instrument.id, order_side=OrderSide.BUY, quantity=qty
    )
    submit_protected(desk, entry=entry, side=1, qty=qty, stop=1.08)
    return desk


@pytest.mark.parametrize("state", ["calm", "medium", "high", None, "absent"])
def test_an_unset_setting_changes_nothing(monkeypatch, state):
    """The default trades every state, and an instrument with no label yet too."""
    monkeypatch.delenv("TRADING_VOL_STATES_FOR_HURST_VPIN", raising=False)
    assert len(_enter(state).sent) == 1


def test_a_rule_naming_states_trades_those_and_refuses_the_rest(monkeypatch):
    """`high` admits high and refuses calm and medium, saying the rule, the instrument
    and the state it found."""
    monkeypatch.setenv("TRADING_VOL_STATES_FOR_HURST_VPIN", "high")
    assert len(_enter("high").sent) == 1
    for other in ("calm", "medium"):
        desk = _enter(other)
        assert desk.sent == []
        for named in ("hurst_vpin", "EUR/USD", other):
            assert named in desk.said[0]


def test_an_unlabelled_instrument_is_refused_only_for_a_rule_that_named_states(monkeypatch):
    monkeypatch.setenv("TRADING_VOL_STATES_FOR_HURST_VPIN", "calm,medium")
    assert _enter("absent").sent == []
    assert _enter(None).sent == []
    assert len(_enter("absent", tag="LevelAware-EURUSD_LVA_3m").sent) == 1, (
        "another rule is untouched"
    )


def test_the_rule_is_read_from_a_tag_whose_symbol_has_underscores():
    from till_infinity.strategies._exit import rule_of

    def of(tag):
        return rule_of(SimpleNamespace(id=SimpleNamespace(get_tag=lambda: tag)))

    assert of("R_75_HVP_3m_DERIV") == "hurst_vpin"
    assert of("EURUSD_LVA") == "level_aware"
    assert of("GLF_X_HVP_5m") == "hurst_vpin", "a symbol part that spells a tag is not the tag"
    assert of("EURUSD") == ""


def test_a_misspelt_state_stops_the_node_rather_than_refusing_everything():
    with pytest.raises(ValueError, match="hihg"):
        states_for("hurst_vpin", {"TRADING_VOL_STATES_FOR_HURST_VPIN": "calm,hihg"})
    spaced = {"TRADING_VOL_STATES_FOR_HURST_VPIN": " High , calm "}
    assert states_for("hurst_vpin", spaced) == {"high", "calm"}
    assert states_for("hurst_vpin", {}) is None


# ------------------------------------------------------------- the actor's wiring


def test_the_actor_runs_only_when_a_rule_names_states_on_each_instrument_finest_bars(monkeypatch):
    """No rule asking means no actor and no extra bar stream (the control). With one
    asking, one bar type per instrument, the finest a desk reads: hurst_vpin on 3m and 5m."""
    from till_infinity.node import desks

    monkeypatch.setattr(desks, "clocks_of", lambda rule: ("3m", "5m"))
    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.delenv("TRADING_VOL_STATES_FOR_HURST_VPIN", raising=False)
    assert "VolatilityState" not in {type(a).__name__ for a in desks.actors("DERIV")}

    monkeypatch.setenv("TRADING_VOL_STATES_FOR_HURST_VPIN", "high")
    found = {type(a).__name__: a for a in desks.actors("DERIV")}
    bars = found["VolatilityState"]._cfg.bar_types
    assert len(bars) == 2
    assert all("-3-MINUTE-" in b for b in bars)
    assert any(a.actor_path.endswith(":VolatilityState") for a in desks.importable_actors("DERIV"))
