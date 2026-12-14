"""`strategies/mm/stacked.py`: Avellaneda-Stoikov plus an OU fair value, a
Hawkes widening and a Kelly size, each a switch.

The tests a reader needs first are the identity ones: with every switch off
the rule must quote exactly what `avellaneda_stoikov` quotes, so any measured
difference between the two belongs to a layer and not to a retyping.
"""

from __future__ import annotations

import math
import random
from decimal import Decimal

import numpy as np
import pytest
from nautilus_trader.model.enums import AggressorSide, OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from test_rules_mm import BOUND, MID, SIZE, T0, _book, _run, _trend, _wiggle

from till_infinity.strategies.mm import avellaneda_stoikov, stacked
from till_infinity.strategies.mm.avellaneda_stoikov import (
    AvellanedaStoikov,
    AvellanedaStoikovConfig,
)
from till_infinity.strategies.mm.stacked import (
    HawkesIntensity,
    KellyEstimate,
    OrnsteinUhlenbeck,
    OuFit,
    Stacked,
    StackedConfig,
    kelly,
    kelly_size,
    widening,
)

GAMMA, K, H = 30.0, 2000.0, 300.0
NS = 1_000_000_000


def _common(**fields):
    base = {
        "instrument_id": InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        "trade_size": SIZE,
        "max_inventory": BOUND,
        "quote_interval_seconds": 2,
        "close_positions_on_stop": False,
        "vol_window": 5,
        "vol_sample_seconds": 1.0,
        "horizon_seconds": 1.0,
    }
    return {**base, **fields}


def _orders(engine):
    """Every order as the venue saw it: what an identity has to match."""
    return [
        (o.side, o.price, o.quantity, o.status, o.ts_init, o.ts_last, o.filled_qty)
        for o in sorted(engine.cache.orders(), key=lambda o: (o.ts_init, o.side))
    ]


def _last_pair(engine):
    orders = engine.cache.orders()
    bid = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.BUY)
    ask = next(float(o.price) for o in reversed(orders) if o.side == OrderSide.SELL)
    return bid, ask


# ------------------------------------------------------------------ the identity


def test_the_arithmetic_with_no_layer_is_avellaneda_stoikov_to_the_bit():
    """Exact equality, not approx: a reordered product would still pass approx
    and then drift a tick at some price, which is how two copies of one
    formula come to disagree."""
    rng = random.Random(11)
    for _ in range(2_000):
        args = (
            rng.uniform(1.0, 1e5),
            rng.uniform(-5.0, 5.0),
            10 ** rng.uniform(-12, -5),
            rng.uniform(0.1, 100.0),
            rng.uniform(10.0, 1e4),
            rng.uniform(0.1, 1e3),
        )
        assert stacked.quotes(*args) == avellaneda_stoikov.quotes(*args)


def _book_with_tape(mids):
    """`_book` plus a trade every second, so a Hawkes subscription has input."""
    return _book(mids, trades=lambda s: AggressorSide.BUYER if s % 3 else AggressorSide.SELLER)


@pytest.mark.parametrize(
    "mids", [_wiggle(60), _trend(-1), _trend(1)], ids=["still", "falling", "rising"]
)
def test_every_switch_off_quotes_exactly_what_avellaneda_stoikov_quotes(mids):
    """Through the engine, fills included: the same book must give the same
    orders at the same prices, sizes and times. The layer parameters are set
    to odd values to show the switches, not the defaults, are what disable them."""
    data = _book_with_tape(mids)
    plain = _run(AvellanedaStoikov(AvellanedaStoikovConfig(**_common())), data)
    off = StackedConfig(**_common(), ou_window=7, hawkes_kappa=9.0, kelly_fraction=1.0)
    stack = _run(Stacked(off), data)
    assert _orders(plain), "nothing quoted, so the identity is vacuous"
    assert _orders(stack) == _orders(plain)


def test_each_switch_on_departs_from_the_identity():
    """The control for the identity: a test that compared two runs of one rule
    would pass too. Each layer alone must change at least one order on a book
    where it has something to read."""
    mids = [MID + 30.0 * math.sin(s / 5.0) for s in range(80)]
    tape = _tape_ticks(_bursts(2.0, 80.0, every=6.0, size=12, seed=4), 80)
    data = sorted(_book(mids) + tape, key=lambda d: d.ts_init)
    plain = _orders(_run(AvellanedaStoikov(AvellanedaStoikovConfig(**_common())), data))
    layers = {
        "ou": {"fair": "ou", "ou_window": 20},
        "hawkes": {"flow": "hawkes", "hawkes_bins": 6, "hawkes_bin_seconds": 2.0},
        "kelly": {"kelly": True},
    }
    for name, fields in layers.items():
        on = _orders(_run(Stacked(StackedConfig(**_common(**fields))), data))
        assert on != plain, f"{name} on quoted exactly like plain AS"


# ------------------------------------------------------------------ reservation and spread


@pytest.mark.parametrize("q", [2.0, -2.0])
@pytest.mark.parametrize("lean", [0.0, 1e-4])
def test_inventory_moves_both_quotes_against_it_around_any_fair(q, lean):
    """Long lowers both quotes and short raises them, against q = 0 at the
    same fair value - including a leaned one, so the OU layer does not undo
    the inventory term. The spread does not move with q."""
    flat = stacked.quotes(MID, 0.0, 1e-6, GAMMA, K, H, lean=lean)
    held = stacked.quotes(MID, q, 1e-6, GAMMA, K, H, lean=lean)
    direction = -1 if q > 0 else 1
    assert (held[0] - flat[0]) * direction > 0
    assert (held[1] - flat[1]) * direction > 0
    assert held[1] - held[0] == pytest.approx(flat[1] - flat[0])


def test_higher_volatility_widens_the_spread_against_a_calm_control():
    calm = stacked.quotes(MID, 0.0, 1e-9, GAMMA, K, H)
    wild = stacked.quotes(MID, 0.0, 1e-6, GAMMA, K, H)
    assert wild[1] - wild[0] > calm[1] - calm[0]
    assert (calm[0] + calm[1]) / 2 == pytest.approx(MID)


# ------------------------------------------------------------------ the OU fair value


def test_the_ou_lean_points_toward_mu_and_is_zero_at_it():
    """Above mu the reservation leans down, below it up, at mu not at all; and
    no fitted reversion (theta 0) leans nowhere."""
    fit = OuFit(theta=0.01, mu=math.log(MID), sigma=1e-4)
    above, below = math.log(MID * 1.001), math.log(MID * 0.999)
    assert fit.lean(above, H) < 0.0 < fit.lean(below, H)
    assert fit.lean(math.log(MID), H) == 0.0
    assert OuFit(0.0, math.log(MID), 1e-4).lean(above, H) == 0.0
    small = fit.lean(above, 1.0)
    assert small == pytest.approx(0.01 * (math.log(MID) - above), rel=0.01)
    assert abs(fit.lean(above, 1e9)) <= abs(math.log(MID) - above)


def _feed(ou, xs):
    for s, x in enumerate(xs):
        ou.update(s * NS, math.exp(x))
    ou.update(len(xs) * NS, math.exp(xs[-1]))


def _ou_path(theta, n, seed):
    rng = np.random.default_rng(seed)
    mu, sigma = math.log(MID), 1e-4
    x = [mu + 0.002]
    for _ in range(n - 1):
        x.append(x[-1] + theta * (mu - x[-1]) + sigma * rng.standard_normal())
    return x


def test_the_ou_estimator_recovers_a_planted_reversion_and_mean():
    """A path with theta 0.05/s must read near it and centre on its mu; a
    random walk of the same noise - the control - must read far slower, so the
    estimator is reading the reversion and not its own small-sample bias."""
    planted = OrnsteinUhlenbeck(window=600, sample_seconds=1.0)
    _feed(planted, _ou_path(0.05, 600, seed=3))
    fit = planted.fit()
    assert fit is not None
    assert 0.025 < fit.theta < 0.1
    assert fit.mu == pytest.approx(math.log(MID), abs=2e-4)

    thetas = []
    for seed in range(20):
        walk = OrnsteinUhlenbeck(window=600, sample_seconds=1.0)
        _feed(walk, _ou_path(0.0, 600, seed=seed))
        walk_fit = walk.fit()
        assert walk_fit is not None
        thetas.append(walk_fit.theta)
    assert np.median(thetas) < fit.theta / 3


def test_the_ou_estimator_waits_for_its_window_and_fills_skipped_buckets():
    """An unchanged book sends nothing; three silent seconds are three buckets
    at the last mid, not none."""
    ou = OrnsteinUhlenbeck(window=5, sample_seconds=1.0)
    ou.update(0, MID)
    ou.update(1 * NS, MID + 1)
    assert ou.fit() is None
    ou.update(5 * NS, MID + 2)
    assert ou.count == 5


def test_the_ou_fair_moves_the_rules_quotes_toward_the_window_mean():
    """Through the rule, on a mid alternating 4 either side of MID - reversion
    as strong as a 1 s sample can show, and inside the quotes so nothing
    fills: the OU arm must centre on MID, the `fair="mid"` control on the mid."""
    mids = [MID + (4.0 if s % 2 else -4.0) for s in range(60)]
    centres = {}
    for fair in ("mid", "ou"):
        engine = _run(Stacked(StackedConfig(**_common(fair=fair, ou_window=40))), _book(mids))
        assert not [o for o in engine.cache.orders() if o.filled_qty > 0]
        bid, ask = _last_pair(engine)
        centres[fair] = (bid + ask) / 2
    assert abs(centres["mid"] - MID) == pytest.approx(4.0, abs=0.5)
    assert abs(centres["ou"] - MID) < 1.0


# ------------------------------------------------------------------ Hawkes


def _poisson(rate, seconds, seed):
    rng = random.Random(seed)
    t, out = 0.0, []
    while True:
        t += rng.expovariate(rate)
        if t >= seconds:
            return out
        out.append(t)


def _bursts(rate, seconds, every, size, seed):
    """The same mean rate as `_poisson(rate, ...)`, delivered in bursts of
    `size` trades 20 ms apart every `every` seconds, jittered."""
    rng = random.Random(seed)
    out = []
    start = 0.0
    while start + every < seconds:
        at = start + rng.uniform(0.0, every - 1.0)
        out += [at + 0.02 * i for i in range(size)]
        start += every
    assert abs(len(out) / seconds - rate) < 0.2 * rate
    return out


def _hawkes(times, beta=1.0):
    h = HawkesIntensity(beta=beta, bin_seconds=5.0, bins=40)
    for t in sorted(times):
        h.update(int(t * NS))
    return h


def test_a_planted_burst_raises_lambda_and_widens_against_a_poisson_tape():
    """Same mean rate, 2 trades a second over 300 s: the clustered tape must
    fit a branching ratio near its cap and read lambda several times its mean
    just after a burst; the Poisson control must fit near zero and widen by
    almost nothing. This is time clustering - `flow_guard` reads imbalance
    and would read both tapes alike, since neither has a side."""
    clustered = _bursts(2.0, 300.0, every=6.0, size=12, seed=1)
    last = clustered[-1]
    poisson = [t for t in _poisson(2.0, 300.0, seed=2) if t < last]

    burst = _hawkes(clustered)
    _, alpha, rate = burst.fit(int(last * NS) + 1)
    assert alpha / burst.beta > 0.4
    ratio, _ = burst.reading(int((last + 0.05) * NS))
    assert ratio > 3.0
    assert widening(ratio, 0.5, 3.0) > 1.9

    calm = _hawkes(poisson)
    _, alpha0, rate0 = calm.fit(int(last * NS) + 1)
    assert alpha0 / calm.beta < 0.3
    calm_ratio, _ = calm.reading(int((last + 0.05) * NS))
    assert widening(calm_ratio, 0.5, 3.0) < 1.5
    assert rate0 == pytest.approx(rate, rel=0.25)


def test_the_excitation_decays_at_beta():
    """With no trade between, `lambda - mu` must fall by e^(-beta t): a
    decay applied once per trade instead of per elapsed time would hold it."""
    times = _bursts(2.0, 300.0, every=6.0, size=12, seed=1)
    for beta in (0.5, 2.0):
        h = _hawkes(times, beta=beta)
        last = times[-1]
        t0, t1 = int((last + 0.1) * NS), int((last + 0.6) * NS)
        mu, _, rate = h.fit(t0)
        first, _ = h.reading(t0)
        second, _ = h.reading(t1)
        excess = (second * rate - mu) / (first * rate - mu)
        assert excess == pytest.approx(math.exp(-beta * 0.5), rel=1e-6)


def test_hawkes_tilt_reads_the_side_the_chain_comes_from():
    h = HawkesIntensity(beta=1.0, bin_seconds=1.0, bins=3)
    for i in range(40):
        h.update(int(i * 0.1 * NS), 1 if i % 4 else -1)
    _, chain = h.reading(int(4.0 * NS))
    assert 0.3 < chain < 0.7


def test_the_widening_is_monotone_capped_and_never_narrows():
    ratios = [0.0, 0.5, 1.0, 1.5, 3.0, 10.0, 1e6]
    widths = [widening(r, 0.5, 3.0) for r in ratios]
    assert widths == sorted(widths)
    assert widths[0] == widths[2] == 1.0
    assert widths[-1] == 3.0


def _tape_ticks(times, seconds):
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.test_kit.stubs.data import TestDataStubs

    inst = TestInstrumentProvider.btcusdt_perp_binance()
    return [
        TestDataStubs.trade_tick(
            inst,
            price=MID,
            size=0.01,
            aggressor_side=AggressorSide.NO_AGGRESSOR,
            trade_id=f"h{i}",
            ts_event=(T0 * NS) + int(t * NS) + 3,
            ts_init=(T0 * NS) + int(t * NS) + 3,
        )
        for i, t in enumerate(times)
        if t < seconds
    ]


def test_the_rule_widens_its_quoted_spread_after_a_burst_and_not_on_poisson():
    """Through the subscription: a burst ending half a second before the last
    quote must leave the quoted spread wider than a Poisson tape at the same
    mean rate does. A subscription that never reached the estimator reads alike."""
    seconds = 120
    times = [t for t in _bursts(2.0, seconds, every=6.0, size=12, seed=5) if t < seconds - 10]
    times += [seconds - 2.5 + 0.02 * i for i in range(12)]
    control = _poisson(len(times) / seconds, seconds, seed=6)
    spreads = {}
    for name, tape in {"burst": times, "poisson": control}.items():
        config = StackedConfig(**_common(flow="hawkes", hawkes_bins=20, hawkes_bin_seconds=4.0))
        data = sorted(_book(_wiggle(seconds)) + _tape_ticks(tape, seconds), key=lambda d: d.ts_init)
        bid, ask = _last_pair(_run(Stacked(config), data))
        spreads[name] = ask - bid
    assert spreads["burst"] > 1.5 * spreads["poisson"]


# ------------------------------------------------------------------ Kelly


def test_kelly_is_zero_without_an_edge_and_grows_with_one():
    """`f*` is zero wherever `b p <= q`, including the prior's own 0.5 and 1.0,
    and rises with p at fixed b and with b at fixed p."""
    assert kelly(0.5, 1.0) == 0.0
    assert kelly(0.25, 3.0) == 0.0
    assert kelly(0.3, 1.0) == 0.0
    assert kelly(0.55, 1.0) == pytest.approx(0.10)
    by_p = [kelly(p, 1.0) for p in (0.5, 0.55, 0.6, 0.7)]
    assert by_p == sorted(by_p)
    assert by_p[0] < by_p[-1]
    by_b = [kelly(0.55, b) for b in (1.0, 1.5, 2.0)]
    assert by_b == sorted(by_b)
    assert by_b[0] < by_b[-1]


def test_kelly_size_is_floored_capped_and_scales_with_f():
    """The floor keeps a probe quoting at no edge - at zero the rule stops
    filling and its p can never recover - and the cap is the inventory bound."""
    floor, cap = Decimal("0.001"), BOUND
    assert kelly_size(0.0, 1e4, 0.0005, MID, floor=floor, cap=cap) == floor
    assert kelly_size(0.01, 1e4, None, MID, floor=floor, cap=cap) == floor
    small = kelly_size(1e-5, 1e4, 0.0005, MID, floor=floor, cap=cap)
    larger = kelly_size(2e-5, 1e4, 0.0005, MID, floor=floor, cap=cap)
    assert floor < small < larger < cap
    assert larger == pytest.approx(2 * small)
    assert kelly_size(1.0, 1e4, 0.0005, MID, floor=floor, cap=cap) == cap


def test_kelly_estimate_starts_at_the_prior_and_moves_only_with_evidence():
    """At no fills p and b are the prior's; ten winning round trips against a
    prior of fifty move p only to 35/60, which is the shrinkage a noisy p needs.
    b is the mean win over the mean loss, shrunk the same way, each net of two fees."""
    est = KellyEstimate(200, 1.0, 0.0002, prior_n=50, prior_p=0.5, prior_b=1.0)
    assert est.estimate() == (0.5, 1.0, None)
    for i in range(10):
        est.on_fill(i * NS, 1, MID)
        est.on_mid(i * NS + NS, MID * 1.001)
    p, b, loss = est.estimate()
    assert p == pytest.approx(35 / 60)
    assert loss is None
    assert b == 1.0
    est.on_fill(20 * NS, 1, MID)
    est.on_mid(20 * NS + NS // 2, MID * 0.9)
    assert len(est.outcomes) == 10, "scored before its markout was due"
    est.on_mid(21 * NS, MID * 0.999)
    p, b, loss = est.estimate()
    assert loss == pytest.approx(0.001 + 0.0004)
    raw = 0.0006 / 0.0014
    assert b == pytest.approx((11 * raw + 50 * 1.0) / 61)


def test_kelly_on_quotes_the_probe_size_at_its_prior():
    """Through the rule: with no scored fills the prior's f* is 0, so every
    order is the floor share of `trade_size`, and the off control quotes `trade_size`."""
    sizes = {}
    for on in (False, True):
        config = StackedConfig(**_common(kelly=on, kelly_floor=0.1))
        engine = _run(Stacked(config), _book(_wiggle(40)))
        sizes[on] = {o.quantity.as_decimal() for o in engine.cache.orders()}
    assert sizes[False] == {SIZE}
    assert sizes[True] == {SIZE / 10}
