"""The session, cost and calendar states beside volatility, trend and regime.

Each is read at the decision in `strategies/_exit.submit_protected`: the session from the
clock, the cost from the instrument's own quotes, the calendar from `ReleaseWatch`'s rows.
A rule chooses with `TRADING_{SESSIONS,COST,CALENDAR}_FOR_<RULE>` and scores with weights.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.risk.statescore import Weights, multiplier, weights_for
from till_infinity.risk.volstate import (
    SESSION_STARTS,
    WARM_QUOTES,
    Spreads,
    State,
    VolatilityState,
    calendars_for,
    clocked_feed,
    costs_for,
    decision,
    key,
    max_cost_share_for,
    session_of,
    sessions_for,
)

NS = 10**9
HOUR = 3600 * NS
#: Monday 2026-12-14 00:00 UTC.
MONDAY = 1_765_670_400 * NS
EURUSD = "EUR/USD.SIM"
SELECTORS = (
    "TRADING_VOL_STATES_FOR_HURST_VPIN",
    "TRADING_TREND_FOR_HURST_VPIN",
    "TRADING_REGIME_FOR_HURST_VPIN",
    "TRADING_SESSIONS_FOR_HURST_VPIN",
    "TRADING_COST_FOR_HURST_VPIN",
    "TRADING_CALENDAR_FOR_HURST_VPIN",
    "TRADING_MAX_COST_SHARE_FOR_HURST_VPIN",
    "TRADING_STATE_WEIGHTS_FOR_HURST_VPIN",
)


@pytest.fixture
def unset(monkeypatch):
    for name in SELECTORS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _quote(instrument: str, bid: float, ask: float, ts_ns: int = 0) -> QuoteTick:
    return QuoteTick(
        InstrumentId.from_str(instrument),
        Price(bid, 5),
        Price(ask, 5),
        Quantity.from_int(1),
        Quantity.from_int(1),
        ts_ns,
        ts_ns,
    )


def _actor(*names: str):
    """The actor's handlers on a stub, folding quotes for each instrument named."""
    from nautilus_trader.cache.cache import Cache

    from till_infinity.risk.releases import Releases

    bars = {f"{name}-15-MINUTE-LAST-EXTERNAL": name for name in names}
    return SimpleNamespace(
        _states={bar: State(900) for bar in bars},
        _spans=dict.fromkeys(bars, 900.0),
        _spreads={name: Spreads() for name in names},
        _releases=Releases(),
        cache=Cache(),
        clock=SimpleNamespace(timestamp_ns=lambda: 10**30),
    )


def _bar(name: str, ts_ns: int):
    from nautilus_trader.model.data import Bar, BarType

    px = Price.from_str("1.00000")
    bar_type = BarType.from_str(f"{name}-15-MINUTE-LAST-EXTERNAL")
    return Bar(bar_type, px, px, px, px, Quantity.from_int(1), ts_ns, ts_ns)


def _fold_quotes(actor, name: str, spread: float, n: int = WARM_QUOTES) -> None:
    for i in range(n):
        VolatilityState.on_quote_tick(actor, _quote(name, 1.0, 1.0 + spread, i * 60 * NS))
    VolatilityState.on_bar(actor, _bar(name, n * 60 * NS))


def _desk(cache, at_ns: int):
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.identifiers import StrategyId, TraderId
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    factory = OrderFactory(
        trader_id=TraderId("T-1"), strategy_id=StrategyId("HurstVpin-X_HVP_3m"), clock=TestClock()
    )
    sent, said = [], []

    def submit_order_list(order_list, position_id=None, **_):
        for order in order_list.orders:
            cache.add_order(order, position_id)
        sent.append(order_list)

    return SimpleNamespace(
        instrument=inst,
        order_factory=factory,
        cache=cache,
        id=factory.strategy_id,
        log=SimpleNamespace(info=said.append),
        clock=SimpleNamespace(timestamp_ns=lambda: at_ns),
        submit_order_list=submit_order_list,
        sent=sent,
        said=said,
    )


def _enter(cache, at_ns: int, stop: float = 0.99):
    """One market buy of 1,000 on EUR/USD at `at_ns` through `submit_protected`."""
    from nautilus_trader.model.enums import OrderSide

    from till_infinity.strategies._exit import submit_protected

    desk = _desk(cache, at_ns)
    qty = desk.instrument.make_qty(1000)
    order = desk.order_factory.market(
        instrument_id=desk.instrument.id, order_side=OrderSide.BUY, quantity=qty
    )
    desk.asked = order
    submit_protected(desk, entry=order, side=1, qty=qty, stop=stop)
    return desk


def _book(spread: float = 0.0001, now: float = 0.0001, releases=()):
    """EUR/USD with a typical `spread`, a current quote `now` wide and the calendar."""
    actor = _actor(EURUSD)
    _fold_quotes(actor, EURUSD, spread)
    actor.cache.add_quote_tick(_quote(EURUSD, 1.0, 1.0 + now))
    VolatilityState.on_releases(actor, {"rows": list(releases)})
    return actor.cache


def _release(at_ns: int, country: str = "US") -> dict:
    return {"time": at_ns / NS, "importance": 2, "country": country}


# ------------------------------------------------------------------- unset


@pytest.mark.parametrize("hour", [3, 22])
def test_with_nothing_set_a_late_wide_entry_beside_a_release_is_sent_as_built(unset, hour):
    """Every new state at its worst reading, and no setting: the order the rule built is
    the order sent, at its own size."""
    at = MONDAY + hour * HOUR
    cache = _book(now=0.0005, releases=[_release(at)])
    desk = _enter(cache, at)
    assert len(desk.sent) == 1
    assert desk.sent[0].orders[0] is desk.asked
    labels = decision(cache, InstrumentId.from_str(EURUSD), at_ns=at, stop=0.99)
    assert labels["cost"] == "wide"
    assert labels["calendar"] == "near", "the worst readings really are present"


# ----------------------------------------------------------------- session


@pytest.mark.parametrize(("name", "start"), SESSION_STARTS)
def test_each_session_starts_on_its_hour_and_the_previous_runs_to_the_nanosecond_before(
    name, start
):
    """The boundary belongs to the session that starts there; a nanosecond earlier is
    the one before (asia's predecessor is the previous day's late)."""
    names = [n for n, _ in SESSION_STARTS]
    at = MONDAY + start * HOUR
    assert session_of(at) == name
    assert session_of(at - 1) == names[names.index(name) - 1]


def test_the_sessions_agree_with_the_conventions_already_in_the_repo():
    """London 7-12 and New York 13-20 UTC, the hours the pivot sessions were measured on,
    and the overlap as `node.evaluate.breakdown` names its hours."""
    from till_infinity.node.evaluate.breakdown import OVERLAP_HOURS

    def hours(name):
        return {h for h in range(24) if session_of(MONDAY + h * HOUR) == name}

    assert hours("london") == set(range(7, 13))
    assert hours("overlap") | hours("new_york") == set(range(13, 21))
    assert hours("overlap") == set(OVERLAP_HOURS)
    assert hours("late") == set(range(21, 24))


@pytest.mark.parametrize(
    ("instrument", "feed"),
    [
        ("EUR/USD.SIM", "eurusd"),
        ("EURUSD.MT5", "eurusd"),
        ("frxEURUSD.DERIV", "eurusd"),
        ("frxXAUUSD.DERIV", "xauusd"),
        ("XAGUSD.MT5", "xagusd"),
        ("R_75.DERIV", None),
        ("Volatility 75 Index.MT5", None),
        ("cryBTCUSD.DERIV", None),
        ("BTCUSD.MT5", None),
        ("US Tech 100.MT5", None),
    ],
)
def test_only_fx_and_metals_have_a_session_and_a_calendar(instrument, feed):
    assert clocked_feed(instrument) == feed


def test_a_session_choice_admits_its_hours_and_refuses_the_rest(unset):
    unset.setenv("TRADING_SESSIONS_FOR_HURST_VPIN", "london,overlap")
    cache = _book()
    assert len(_enter(cache, MONDAY + 8 * HOUR).sent) == 1
    late = _enter(cache, MONDAY + 22 * HOUR)
    assert late.sent == []
    assert "session is late" in late.said[0]


def test_a_synthetic_has_no_session_so_only_a_rule_asking_for_one_refuses_it(unset):
    from nautilus_trader.cache.cache import Cache

    from till_infinity.risk.volstate import declined

    r75 = InstrumentId.from_str("R_75.DERIV")
    at = MONDAY + 8 * HOUR
    assert decision(Cache(), r75, at_ns=at, stop=1.0)["session"] is None
    assert declined(Cache(), r75, 1, "hurst_vpin", at_ns=at) is None
    unset.setenv("TRADING_SESSIONS_FOR_HURST_VPIN", "london")
    assert "session is not known yet" in declined(Cache(), r75, 1, "hurst_vpin", at_ns=at)
    eur = InstrumentId.from_str(EURUSD)
    assert declined(Cache(), eur, 1, "hurst_vpin", at_ns=at) is None, "control: FX is london"


# -------------------------------------------------------------------- cost


def test_each_instruments_typical_spread_is_its_own_never_the_pool():
    """EURUSD quotes 1 pip and GBPUSD 3; a current 2.5 pips is wide for the first and
    normal for the second. A pooled 2-pip typical would read both normal."""
    gbp = "GBP/USD.SIM"
    actor = _actor(EURUSD, gbp)
    _fold_quotes(actor, EURUSD, 0.0001)
    _fold_quotes(actor, gbp, 0.0003)
    for name in (EURUSD, gbp):
        actor.cache.add_quote_tick(_quote(name, 1.0, 1.00025))
    eur, gbpusd = InstrumentId.from_str(EURUSD), InstrumentId.from_str(gbp)
    assert json.loads(actor.cache.get(key(eur)))["spread"] == pytest.approx(0.0001)
    assert decision(actor.cache, eur, at_ns=0, stop=None)["cost"] == "wide"
    assert decision(actor.cache, gbpusd, at_ns=0, stop=None)["cost"] == "normal"


def test_the_typical_spread_waits_for_its_samples_and_takes_one_a_minute():
    """Under `WARM_QUOTES` samples there is no typical; a burst of ticks inside a minute
    is one sample, so the first minutes' many ticks do not warm it early."""
    spreads = Spreads()
    for i in range(WARM_QUOTES * 5):
        spreads.update(1.0, 1.0001, i * NS)
    assert spreads.median is None
    for i in range(WARM_QUOTES):
        spreads.update(1.0, 1.0001, (i + 2) * 60 * NS)
    assert spreads.median == pytest.approx(0.0001), "control: a sample a minute warms it"


def test_a_feed_with_no_book_has_no_cost_state_rather_than_a_free_one(unset):
    """Deriv quotes bid == ask: no typical forms and no current spread is read, so the
    cost is absent - refused only by a rule that asked for it."""
    from till_infinity.risk.volstate import declined

    name = "frxEURUSD.DERIV"
    actor = _actor(name)
    for i in range(WARM_QUOTES * 2):
        VolatilityState.on_quote_tick(actor, _quote(name, 1.0, 1.0, i * 60 * NS))
    VolatilityState.on_bar(actor, _bar(name, 10**15))
    actor.cache.add_quote_tick(_quote(name, 1.0, 1.0))
    iid = InstrumentId.from_str(name)
    assert json.loads(actor.cache.get(key(iid)))["spread"] is None
    labels = decision(actor.cache, iid, at_ns=0, stop=0.99)
    assert labels["cost"] is None
    assert labels["cost_share"] is None
    assert declined(actor.cache, iid, 1, "hurst_vpin", at_ns=0, stop=0.99) is None
    unset.setenv("TRADING_COST_FOR_HURST_VPIN", "normal")
    assert "cost is not known yet" in declined(actor.cache, iid, 1, "hurst_vpin", at_ns=0)
    unset.delenv("TRADING_COST_FOR_HURST_VPIN")
    unset.setenv("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.5")
    why = declined(actor.cache, iid, 1, "hurst_vpin", at_ns=0, stop=0.99)
    assert "round trip over stop is not known" in why


def test_a_cost_choice_refuses_a_wide_spread_and_admits_a_normal_one(unset):
    unset.setenv("TRADING_COST_FOR_HURST_VPIN", "normal")
    at = MONDAY + 10 * HOUR
    assert len(_enter(_book(now=0.00019), at).sent) == 1
    wide = _enter(_book(now=0.0002), at)
    assert wide.sent == []
    assert "cost is wide" in wide.said[0]


def test_the_round_trip_over_the_stop_is_cost_in_r_and_a_cap_refuses_above_it(unset):
    """A 2-pip spread against a stop 100 pips from the mid is 2% of R: a 1% cap refuses
    it, a 5% cap admits it."""
    cache = _book(now=0.0002)
    eur = InstrumentId.from_str(EURUSD)
    mid = 1.0001
    share = decision(cache, eur, at_ns=0, stop=mid - 0.01)["cost_share"]
    assert share == pytest.approx(0.02)
    unset.setenv("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.01")
    capped = _enter(cache, MONDAY + 10 * HOUR, stop=mid - 0.01)
    assert capped.sent == []
    assert "round trip over stop is 2.0%" in capped.said[0]
    unset.setenv("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.05")
    assert len(_enter(cache, MONDAY + 10 * HOUR, stop=mid - 0.01).sent) == 1


# ---------------------------------------------------------------- calendar


@pytest.mark.parametrize(
    ("minutes", "reads"),
    [(-121, "clear"), (-120, "near"), (0, "near"), (240, "near"), (241, "clear")],
)
def test_near_runs_from_two_hours_before_a_release_to_four_after(minutes, reads):
    """The reach of `releases.PROFILE`, at both edges; `minutes` is now minus the print."""
    release = MONDAY + 14 * HOUR
    cache = _book(releases=[_release(release)])
    at = release + minutes * 60 * NS
    assert decision(cache, InstrumentId.from_str(EURUSD), at_ns=at, stop=None)["calendar"] == reads


def test_a_release_reaches_only_the_feeds_whose_currencies_it_moves():
    """A Japanese print is near for USDJPY and clear for EURUSD. A synthetic is absent
    under any print, as is a pair `exposure.LEGS` never mapped (USDSEK: no currency
    reaches it, so clear would be a guess) and everything before a calendar is read."""
    at = MONDAY + 14 * HOUR
    cache = _book(releases=[_release(at, "JP")])
    names = ("USD/JPY.SIM", EURUSD, "R_75.DERIV", "USD/SEK.SIM")
    labels = {
        name: decision(cache, InstrumentId.from_str(name), at_ns=at, stop=None)["calendar"]
        for name in names
    }
    assert labels == dict(zip(names, ("near", "clear", None, None), strict=True))
    from nautilus_trader.cache.cache import Cache

    eur = InstrumentId.from_str(EURUSD)
    assert decision(Cache(), eur, at_ns=at, stop=None)["calendar"] is None


def test_a_calendar_choice_refuses_near_a_release_and_admits_clear_of_one(unset):
    unset.setenv("TRADING_CALENDAR_FOR_HURST_VPIN", "clear")
    at = MONDAY + 14 * HOUR
    near = _enter(_book(releases=[_release(at + 30 * 60 * NS)]), at)
    assert near.sent == []
    assert "calendar is near" in near.said[0]
    assert len(_enter(_book(releases=[_release(at + 6 * HOUR)]), at).sent) == 1


# ------------------------------------------------------------------- score


@pytest.mark.parametrize(
    ("weight", "worse", "baseline"),
    [
        ("session", {"session": "late"}, {"session": "london"}),
        ("cost", {"cost": "wide"}, {"cost": "normal"}),
        ("calendar", {"calendar": "near"}, {"calendar": "clear"}),
    ],
)
def test_the_worse_reading_shrinks_the_size_and_the_baseline_and_absence_do_not(
    weight, worse, baseline
):
    weights = Weights(**{weight: 1.0, "k": 0.5})
    assert multiplier(weights, worse, 1) == 0.5
    assert multiplier(weights, worse, -1) == 0.5, "the sign does not depend on the side"
    assert multiplier(weights, baseline, 1) == 1.0
    assert multiplier(weights, {weight: None}, 1) == 1.0
    assert multiplier(Weights(k=0.5), worse, 1) == 1.0, "a zero weight reads nothing"


def test_a_good_session_does_not_buy_back_a_wide_spread():
    weights = Weights(session=1.0, cost=1.0, k=0.5)
    assert multiplier(weights, {"session": "overlap", "cost": "wide"}, 1) == 0.5


def test_the_state_weights_size_a_late_entry_through_submit_protected(unset):
    unset.setenv("TRADING_STATE_WEIGHTS_FOR_HURST_VPIN", "session=1,k=0.5")
    late = _enter(_book(), MONDAY + 22 * HOUR)
    assert [float(order.quantity) for order in late.sent[0].orders[:2]] == [500, 500]
    london = _enter(_book(), MONDAY + 9 * HOUR)
    assert float(london.sent[0].orders[0].quantity) == 1000


# ------------------------------------------------------------- the settings


def test_a_misspelt_session_cost_or_calendar_or_a_share_out_of_range_stops_the_node():
    with pytest.raises(ValueError, match="newyork"):
        sessions_for("hurst_vpin", {"TRADING_SESSIONS_FOR_HURST_VPIN": "london,newyork"})
    with pytest.raises(ValueError, match="cheap"):
        costs_for("hurst_vpin", {"TRADING_COST_FOR_HURST_VPIN": "cheap"})
    with pytest.raises(ValueError, match="far"):
        calendars_for("hurst_vpin", {"TRADING_CALENDAR_FOR_HURST_VPIN": "far"})
    with pytest.raises(ValueError, match="in \\(0, 1\\]"):
        max_cost_share_for("hurst_vpin", {"TRADING_MAX_COST_SHARE_FOR_HURST_VPIN": "5"})
    with pytest.raises(ValueError, match="sesion"):
        weights_for("hurst_vpin", {"TRADING_STATE_WEIGHTS_FOR_HURST_VPIN": "sesion=1,k=1"})
    got = weights_for("hurst_vpin", {"TRADING_STATE_WEIGHTS_FOR_HURST_VPIN": "calendar=0.5,k=1"})
    assert got == Weights(calendar=0.5, k=1.0)
    assert sessions_for("hurst_vpin", {"TRADING_SESSIONS_FOR_HURST_VPIN": " New_York "}) == {
        "new_york"
    }


@pytest.mark.parametrize(
    ("setting", "value", "quotes", "calendar"),
    [
        ("TRADING_SESSIONS_FOR_HURST_VPIN", "london", False, False),
        ("TRADING_COST_FOR_HURST_VPIN", "normal", True, False),
        ("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.1", True, False),
        ("TRADING_CALENDAR_FOR_HURST_VPIN", "clear", False, True),
        ("TRADING_STATE_WEIGHTS_FOR_HURST_VPIN", "cost=1,calendar=1,k=0.5", True, True),
    ],
)
def test_the_actor_subscribes_quotes_and_the_calendar_only_for_a_rule_reading_them(
    unset, setting, value, quotes, calendar
):
    from till_infinity.node import desks

    unset.delenv("TRADING_RELEASE_BAND", raising=False)
    unset.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    unset.setenv("TRADING_STRATEGIES", "hurst_vpin")
    built = {type(a).__name__ for a in desks.actors("DERIV")}
    assert not built & {"VolatilityState", "ReleaseWatch"}
    unset.setenv(setting, value)
    found = {type(a).__name__: a for a in desks.actors("DERIV")}
    state = found["VolatilityState"]
    assert (state._cfg.quotes, state._cfg.calendar) == (quotes, calendar)
    assert ("ReleaseWatch" in found) is calendar


# ------------------------------------------------------------- commission


def _deriv_book(price: float = 20_000.0):
    """R_75 quoted bid == ask at `price`, as Deriv quotes it: no book, so no spread."""
    actor = _actor("R_75.DERIV")
    actor.cache.add_quote_tick(_quote("R_75.DERIV", price, price))
    return actor.cache


def test_a_commission_rate_is_cost_in_r_where_there_is_no_book(unset):
    """R_75's 0.045% on a stop 100 points below 20,000 is $0.45 on $1,000 against a $5
    move: 9% of R, whatever the stake or multiplier. Absent until a rate is priced, so a
    capped rule is refused before and judged after; a commission sets no `cost` label."""
    from till_infinity.risk.volstate import declined
    from till_infinity.utils import commission

    cache = _deriv_book()
    r75 = InstrumentId.from_str("R_75.DERIV")
    assert decision(cache, r75, at_ns=0, stop=19_900.0)["cost_share"] is None
    unset.setenv("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.10")
    assert "is not known" in declined(cache, r75, 1, "hurst_vpin", at_ns=0, stop=19_900.0)
    commission.note(cache, r75, commission=2.25, size=5_000.0)
    labels = decision(cache, r75, at_ns=0, stop=19_900.0)
    assert labels["cost_share"] == pytest.approx(0.09)
    assert labels["cost"] is None
    assert declined(cache, r75, 1, "hurst_vpin", at_ns=0, stop=19_900.0) is None
    unset.setenv("TRADING_MAX_COST_SHARE_FOR_HURST_VPIN", "0.05")
    assert "is 9.0%" in declined(cache, r75, 1, "hurst_vpin", at_ns=0, stop=19_900.0)


def test_a_rate_priced_on_one_instrument_leaves_a_spread_venues_share_as_it_was(unset):
    """A Deriv rate is keyed by its own instrument: EUR/USD's 2 pips against a 100-pip
    stop still reads 2%, and the same rate noted on EUR/USD itself would add to it."""
    from till_infinity.utils import commission

    cache = _book(now=0.0002)
    eur = InstrumentId.from_str(EURUSD)
    stop = 1.0001 - 0.01
    commission.note(cache, InstrumentId.from_str("R_75.DERIV"), commission=2.25, size=5_000.0)
    assert decision(cache, eur, at_ns=0, stop=stop)["cost_share"] == pytest.approx(0.02)
    commission.note(cache, eur, commission=1.0, size=10_000.0)
    share = decision(cache, eur, at_ns=0, stop=stop)["cost_share"]
    assert share == pytest.approx(0.02 + 1e-4 * 1.0001 / 0.01), "control: its own rate counts"


def test_the_rate_kept_is_from_the_largest_position_priced_and_a_zero_is_no_reading():
    """Deriv rounds a commission to the cent: $0.09 on $200 reads 0.045% within 6%, $2.25
    on $5,000 within 0.2%. A later small proposal must not replace the finer reading, and
    a commission that rounded to $0.00 is not a free contract."""
    from nautilus_trader.cache.cache import Cache

    from till_infinity.utils import commission

    cache, r75 = Cache(), InstrumentId.from_str("R_75.DERIV")
    commission.note(cache, r75, commission=0.0, size=10.0)
    assert commission.rate(cache, r75) is None
    commission.note(cache, r75, commission=2.25, size=5_000.0)
    commission.note(cache, r75, commission=0.10, size=200.0)
    assert commission.rate(cache, r75) == pytest.approx(0.00045)
    commission.note(cache, r75, commission=4.6, size=10_000.0)
    assert commission.rate(cache, r75) == pytest.approx(0.00046), "control: a larger one lands"
