"""The trend and regime states beside the volatility state, the rule's choice of them,
and the state score that sizes a trade.

All three are folded by `risk/volstate.State` and written to one cache entry; the
choice and the score are read in `strategies/_exit.submit_protected`.
"""

from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

from till_infinity.risk.statescore import Weights, multiplier, score, weights_for
from till_infinity.risk.volstate import State, key, regimes_for, trends_for
from till_infinity.utils import variance_ratio

SPAN = 900
NS = 10**9


def _zigzag(n: int, drift: float, leg: int = 60) -> list[float]:
    """Legs of `leg` bars, each swing `drift * leg` beyond the last: a staircase Fold
    can confirm at its 50-bar reach."""
    out = []
    for i in range(n):
        phase = i % (2 * leg)
        out.append(100 + drift * i + (phase / leg if phase < leg else 2 - phase / leg))
    return out


def _closes(kind: str, n: int = 600, seed: int = 3) -> list[float]:
    rng, price, out = random.Random(seed), 100.0, []
    for _ in range(n):
        step = rng.gauss(0.0, 0.04)
        if kind == "reverting":
            step -= 0.5 * (price - 100.0)
        price += step
        out.append(price)
    return out


def _fold(closes: list[float]) -> list[tuple[int, str | None]]:
    state = State(SPAN)
    out = []
    for i, close in enumerate(closes):
        state.update(close + 0.01, close - 0.01, close, (i + 1) * SPAN * NS)
        out.append((state.trend, state.regime))
    return out


# ------------------------------------------------------- the moved estimator


def _old_ratio(values: list[float], horizon: int) -> float | None:
    """`VarianceRatio.at` as it was written inside the indicator, verbatim."""
    n = len(values)
    if horizon < 2 or n < horizon * 20:
        return None
    mean = sum(values) / n
    one = sum((v - mean) ** 2 for v in values) / (n - 1)
    if one <= 0.0:
        return None
    sums = [sum(values[i : i + horizon]) for i in range(n - horizon + 1)]
    m = horizon * (n - horizon + 1) * (1.0 - horizon / n)
    if m <= 0.0:
        return None
    many = sum((total - horizon * mean) ** 2 for total in sums) / m
    if many <= 0.0:
        return None
    return many / one


@pytest.mark.parametrize("kind", ["walk", "reverting"])
def test_the_indicator_reads_what_it_read_before_its_estimator_moved_to_utils(kind):
    """The estimator moved into `utils/` so `risk/` can use it; a drift between the
    indicator and the copy it was measured as would arrive as a different regime."""
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    from till_infinity.indicators import VarianceRatio

    bar_type = BarType.from_str("EUR/USD.SIM-1-HOUR-LAST-EXTERNAL")
    detector = VarianceRatio(window=200)
    for i, close in enumerate(_closes(kind, n=400)):
        px = Price.from_str(f"{close:.5f}")
        detector.handle_bar(Bar(bar_type, px, px, px, px, Quantity.from_int(1), i, i))
    values = list(detector._values)
    for q in (2, 5, 10):
        assert detector.at(q) == _old_ratio(values, q)
    old = _old_ratio(values, 5)
    assert old is not None
    z = (old - 1.0) / (2.0 * 9.0 * 4.0 / (3.0 * 5.0 * len(values))) ** 0.5
    assert detector.z == pytest.approx(z, rel=1e-12)
    assert detector.regime == ("reverting" if z < -2 else "trending" if z > 2 else "walk")
    assert detector.regime == {"walk": "walk", "reverting": "reverting"}[kind], "control"


# ------------------------------------------------------- the trend and regime labels


def test_a_rising_staircase_reads_up_and_its_mirror_reads_down():
    """`Fold.trend` on the vol actor's own bars: higher highs and higher lows latch +1."""
    up, down = _fold(_zigzag(600, 0.005)), _fold(_zigzag(600, -0.005))
    assert up[-1][0] == 1
    assert down[-1][0] == -1
    assert up[0][0] == 0, "no trend before two swings a side"


def test_the_regime_is_unknown_until_a_window_of_returns_then_reads_the_series():
    """None for the first 200 returns rather than `walk`, which would be a claim; then
    a reverting series reads reverting and a walk reads walk (the control)."""
    reverting, walk = _fold(_closes("reverting")), _fold(_closes("walk"))
    assert {regime for _, regime in reverting[:200]} == {None}
    assert {regime for _, regime in reverting[200:]} == {"reverting"}
    assert {regime for _, regime in walk[200:]} == {"walk"}


def test_the_trend_and_regime_at_a_bar_do_not_change_when_later_bars_do():
    """Two instruments sharing 300 bars must agree on both labels to bar 300, whatever
    follows; the later bars do change them, so the agreement is not a constant."""
    shared = _closes("reverting", n=300)
    a = _fold(shared + _zigzag(400, 0.02))
    b = _fold(shared + _closes("reverting", n=400, seed=9))
    assert a[:300] == b[:300]
    assert a[300:] != b[300:]


def test_the_actor_writes_trend_and_regime_beside_the_volatility_state():
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.objects import Price, Quantity

    from till_infinity.risk.volstate import VolatilityState

    name = "R_75.DERIV-15-MINUTE-LAST-EXTERNAL"
    closes = _zigzag(600, 0.005)
    stub = SimpleNamespace(
        _states={name: State(SPAN)},
        _spans={name: float(SPAN)},
        _spreads={},
        cache=Cache(),
        clock=SimpleNamespace(timestamp_ns=lambda: 10**30),
    )
    for i, close in enumerate(closes):
        px = Price.from_str(f"{close:.4f}")
        ts = (i + 1) * SPAN * NS
        bar = Bar(BarType.from_str(name), px, px, px, px, Quantity.from_int(1), ts, ts)
        VolatilityState.on_bar(stub, bar)
    entry = json.loads(stub.cache.get(key("R_75.DERIV")))
    assert entry["trend"] == 1
    assert entry["regime"] in variance_ratio.REGIMES


# ------------------------------------------------------------- the rule's choice


def _desk(tag: str):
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
        cache=Cache(),
        id=factory.strategy_id,
        log=SimpleNamespace(info=said.append),
        clock=SimpleNamespace(timestamp_ns=lambda: 1_000),
        submit_order_list=submit_order_list,
        sent=sent,
        said=said,
    )
    return desk


def _enter(entry: dict | None, side: int = 1, limit: float | None = None, tag="Bands-X_BND_3m"):
    """One entry on `side` through `submit_protected` with the instrument's cache entry."""
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    desk = _desk(tag)
    if entry is not None:
        desk.cache.add(key(desk.instrument.id), json.dumps(entry).encode())
    qty = desk.instrument.make_qty(1000)
    order_side = OrderSide.BUY if side > 0 else OrderSide.SELL
    if limit is None:
        order = desk.order_factory.market(
            instrument_id=desk.instrument.id, order_side=order_side, quantity=qty, tags=["t"]
        )
    else:
        order = desk.order_factory.limit(
            instrument_id=desk.instrument.id,
            order_side=order_side,
            quantity=qty,
            price=desk.instrument.make_price(limit),
            post_only=True,
        )
    desk.asked = order
    desk.stop = submit_protected(desk, entry=order, side=side, qty=qty, stop=1.0 - 0.1 * side)
    return desk


ALL = ("TRADING_TREND_FOR_BANDS", "TRADING_REGIME_FOR_BANDS", "TRADING_STATE_WEIGHTS_FOR_BANDS")


@pytest.fixture
def unset(monkeypatch):
    for name in (*ALL, "TRADING_VOL_STATES_FOR_BANDS"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize(
    "entry",
    [None, {"state": "calm", "trend": -1, "regime": "reverting"}, {"trend": 1, "regime": None}],
)
def test_no_trend_regime_or_weights_set_changes_nothing(unset, side, entry):
    """The default trades every state at the rule's own size, and the order sent is the
    order the rule built."""
    desk = _enter(entry, side)
    assert len(desk.sent) == 1
    assert desk.sent[0].orders[0] is desk.asked
    assert desk.sent[0].orders[0].quantity == desk.asked.quantity


@pytest.mark.parametrize(
    ("trend", "side", "reads"),
    [(1, 1, "with"), (-1, -1, "with"), (1, -1, "against"), (-1, 1, "against"), (0, 1, "none")],
)
def test_a_trend_choice_is_read_against_the_order_side(unset, trend, side, reads):
    """A buy in an uptrend and a sell in a downtrend are both `with`; flipping either
    the trend or the side makes it `against`. Each choice admits only its own reading."""
    for wanted in ("with", "against", "none"):
        unset.setenv("TRADING_TREND_FOR_BANDS", wanted)
        desk = _enter({"state": "medium", "trend": trend}, side)
        if wanted == reads:
            assert len(desk.sent) == 1, (wanted, reads)
        else:
            assert desk.sent == [], (wanted, reads)
            assert f"trend is {reads}" in desk.said[0]


def test_a_regime_choice_admits_its_regimes_and_refuses_the_rest_and_the_unlabelled(unset):
    unset.setenv("TRADING_REGIME_FOR_BANDS", "trending,walk")
    assert len(_enter({"regime": "trending"}).sent) == 1
    assert len(_enter({"regime": "walk"}).sent) == 1
    assert _enter({"regime": "reverting"}).sent == []
    assert _enter({"regime": None}).sent == []
    assert _enter(None).sent == []
    assert len(_enter({"regime": "reverting"}, tag="Zones-X_ZON_3m").sent) == 1, "other rule"


def test_a_misspelt_trend_or_regime_stops_the_node():
    with pytest.raises(ValueError, match="agianst"):
        trends_for("bands", {"TRADING_TREND_FOR_BANDS": "with,agianst"})
    with pytest.raises(ValueError, match="trend"):
        regimes_for("bands", {"TRADING_REGIME_FOR_BANDS": "trend"})
    assert trends_for("bands", {"TRADING_TREND_FOR_BANDS": " With "}) == {"with"}


# ------------------------------------------------------------------- the score


def test_zero_weights_size_every_state_at_one():
    zero = Weights(k=1.0)
    for state in ("calm", "medium", "high"):
        for trend in (-1, 0, 1):
            for regime in (*variance_ratio.REGIMES, None):
                entry = {"state": state, "trend": trend, "regime": regime}
                assert multiplier(zero, entry, 1) == 1.0
    assert multiplier(None, {"state": "calm"}, 1) == 1.0


def test_the_score_is_the_weighted_sum_and_the_trend_term_flips_with_side():
    weights = Weights(vol=0.5, trend=0.25, regime=0.1, k=1.0)
    entry = {"state": "calm", "trend": 1, "regime": "trending"}
    assert score(weights, entry, 1) == pytest.approx(-0.5 + 0.25 + 0.1)
    assert score(weights, entry, -1) == pytest.approx(-0.5 - 0.25 + 0.1)


def test_the_size_is_clipped_to_between_a_half_and_one():
    weights = Weights(vol=1.0, trend=1.0, regime=1.0, k=1.0)
    worst = {"state": "calm", "trend": -1, "regime": "reverting"}
    best = {"state": "high", "trend": 1, "regime": "trending"}
    assert multiplier(weights, worst, 1) == 0.5
    assert multiplier(weights, best, 1) == 1.0
    assert multiplier(Weights(vol=0.4, k=1.0), worst, 1) == pytest.approx(0.6), "unclipped"


def test_a_label_not_yet_known_contributes_nothing():
    weights = Weights(vol=0.5, trend=0.5, regime=0.5, k=1.0)
    assert multiplier(weights, {}, 1) == 1.0
    assert multiplier(weights, {"state": None, "regime": None}, -1) == 1.0
    assert multiplier(weights, {"regime": "reverting"}, 1) == 0.5, "control: a known one does"


def test_weights_parse_from_the_rules_setting_and_refuse_a_typo_or_no_k():
    got = weights_for("bands", {"TRADING_STATE_WEIGHTS_FOR_BANDS": "vol=0.5, trend=0,k=0.5"})
    assert got == Weights(vol=0.5, trend=0.0, regime=0.0, k=0.5)
    assert weights_for("bands", {}) is None
    with pytest.raises(ValueError, match="volt"):
        weights_for("bands", {"TRADING_STATE_WEIGHTS_FOR_BANDS": "volt=1,k=1"})
    with pytest.raises(ValueError, match="no k"):
        weights_for("bands", {"TRADING_STATE_WEIGHTS_FOR_BANDS": "vol=1"})


@pytest.mark.parametrize("limit", [None, 0.99])
def test_the_score_sizes_the_entry_and_its_stop_together(unset, limit):
    """A calm instrument at `vol=1,k=0.5` is 0.5x: the entry and the reduce-only stop
    both carry half, the entry keeps its id, type and price. High is 1x (the control)."""
    unset.setenv("TRADING_STATE_WEIGHTS_FOR_BANDS", "vol=1,k=0.5")
    desk = _enter({"state": "calm", "trend": 0, "regime": "walk"}, limit=limit)
    entry, stop = desk.sent[0].orders[:2]
    assert float(entry.quantity) == 500
    assert float(stop.quantity) == 500
    assert stop is desk.stop
    assert entry.client_order_id == desk.asked.client_order_id
    assert entry.order_type == desk.asked.order_type
    assert entry.tags == desk.asked.tags
    if limit is not None:
        assert entry.price == desk.asked.price
        assert entry.is_post_only
    high = _enter({"state": "high"}, limit=limit)
    assert float(high.sent[0].orders[0].quantity) == 1000


# ------------------------------------------------------------------ the wiring


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("TRADING_TREND_FOR_BANDS", "with"),
        ("TRADING_REGIME_FOR_BANDS", "walk"),
        ("TRADING_STATE_WEIGHTS_FOR_BANDS", "vol=0.5,k=0.5"),
    ],
)
def test_the_state_actor_is_built_when_any_one_setting_asks_for_it(unset, setting, value):
    from till_infinity.node import desks

    unset.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    unset.setenv("TRADING_STRATEGIES", "bands")
    assert "VolatilityState" not in {type(a).__name__ for a in desks.actors("DERIV")}
    unset.setenv(setting, value)
    assert "VolatilityState" in {type(a).__name__ for a in desks.actors("DERIV")}
