"""The context the cache cannot work out, carried on the order that caused it.

`node/persistence.CachePersister` mirrors orders and positions into SQL, so the
record is the persisted cache rather than a row a rule writes. What the cache
cannot supply is *why* - the money at risk, the stop in volatility units, which
level was crossed - and these tests are about that half reaching the store in a
form a query can read.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from till_infinity.strategies._record import decision, risk_money


class _Cfg:
    def __init__(self, **kw):
        self.instrument_id = kw.pop("instrument_id", None)
        for k, v in kw.items():
            setattr(self, k, v)


class _Rule:
    def __init__(self, cfg):
        self.config = cfg


def _rule(**kw):
    from nautilus_trader.model.identifiers import InstrumentId

    kw.setdefault("instrument_id", InstrumentId.from_str("EURUSD.SIM"))
    return _Rule(_Cfg(**kw))


# ------------------------------------------------------------------ the shape


def test_every_tag_is_a_key_value_pair():
    """**`json_each` is why.** The store writes the list as a JSON array, so a
    `key=value` string makes any one tag a column in a query. A prose string
    would have persisted the same facts and answered no questions."""
    tags = decision(_rule(risk=0.0), rule="zones", side=1, stop_distance=0.0025)
    assert tags, "an entry with no tags records nothing about why it exists"
    for tag in tags:
        assert "=" in tag, tag
        key, _, value = tag.partition("=")
        assert key, tag
        assert value, tag


def test_the_rule_and_side_are_always_there():
    tags = decision(_rule(risk=0.0), rule="bands", side=-1, stop_distance=0.004)
    assert "rule=bands" in tags
    assert "side=-1" in tags, "the sign is explicit so a query need not parse it"


def test_nothing_is_recorded_as_none():
    """A tag that is present and empty reads as a measurement of zero, so an
    absent field is absent rather than written out."""
    tags = decision(
        _rule(risk=0.0),
        rule="zones",
        side=1,
        stop_distance=0.001,
        mode=None,
        reason=None,
        level=None,
        stop_vol=None,
    )
    joined = " ".join(tags)
    assert "None" not in joined
    assert "mode=" not in joined
    assert "level=" not in joined


def test_a_float_is_short_enough_to_read():
    """`risk_money` is the denominator of every R this desk reports, so
    `12.340000000000001` in a tag would be noise that survives into a
    report."""
    tags = decision(_rule(risk=0.0), rule="zones", side=1, stop_distance=0.1 + 0.2)
    stop = next(t for t in tags if t.startswith("stop_price="))
    assert stop == "stop_price=0.3", stop


# ----------------------------------------------------------- the risk number


def test_a_flat_sized_rule_records_no_risk_money():
    """**Honest rather than zero-filled.** With `risk=0` the rule sizes off
    `trade_size` and there is no risk budget; a number here would invent
    one."""
    tags = decision(
        _rule(risk=0.0, trade_size=Decimal("0.1")), rule="zones", side=1, stop_distance=0.002
    )
    assert not [t for t in tags if t.startswith("risk_money=")]
    assert risk_money(_rule(risk=0.0)) == 0.0


def test_the_recorded_risk_is_the_sized_risk(monkeypatch):
    """**The one number computed in two places.** `quantity_for` does not
    return it, so this reads `allocated` and `equity_of` from `_sizing` rather
    than restating the arithmetic - and this test is what pins that they agree.
    """
    from till_infinity.strategies import _record, _sizing

    monkeypatch.setattr(_record, "equity_of", lambda *_a, **_k: 10_000.0)
    rule = _rule(risk=0.01, allocation=0.5)
    assert risk_money(rule) == pytest.approx(_sizing.allocated(10_000.0, 0.5) * 0.01)
    assert risk_money(rule) == pytest.approx(50.0)


def test_the_recorded_risk_carries_the_cash_ceiling_too(monkeypatch):
    """**The half of the formula the agreement test never reached.**

    `risk/sizing.py` takes `min(budget, max_risk_money)`, so a record keeping the
    uncapped figure makes `Trade.r` divide by a risk the trade never carried. The
    ratio is the error: a 50 ceiling on a 100 budget read every R at half size,
    and `TRADING_MAX_RISK_MONEY` defaults to 0 only because nobody had set one.
    """
    from till_infinity.strategies import _record

    monkeypatch.setattr(_record, "equity_of", lambda *_a, **_k: 10_000.0)
    uncapped = _rule(risk=0.01, allocation=1.0)
    assert risk_money(uncapped) == pytest.approx(100.0)

    capped = _rule(risk=0.01, allocation=1.0, max_risk_money=50.0)
    assert risk_money(capped) == pytest.approx(50.0), "the ceiling sizing applied"

    # A ceiling above the budget does not raise it: sizing takes the minimum.
    loose = _rule(risk=0.01, allocation=1.0, max_risk_money=500.0)
    assert risk_money(loose) == pytest.approx(100.0)


def test_the_entry_style_rides_along_when_the_rule_has_one():
    """Three styles per rule used to be three classes, so the style was in the
    `strategy_id`. One class with a config field means it has to be said."""
    tags = decision(_rule(risk=0.0, entry="resting"), rule="zones", side=1, stop_distance=0.002)
    assert "entry=resting" in tags


# --------------------------------------------------- it survives the store


def test_the_tags_round_trip_through_the_store(tmp_path):
    """**The whole point.** A tag that the store drops is a tag that does not
    exist, so this writes an order through `SqlCacheStore` and reads the risk
    back out of the column."""
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.identifiers import StrategyId, TraderId
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    from till_infinity.node.persistence import SqlCacheStore

    inst = TestInstrumentProvider.default_fx_ccy("EUR/USD")
    f = OrderFactory(trader_id=TraderId("T-1"), strategy_id=StrategyId("S-1"), clock=TestClock())
    order = f.market(
        instrument_id=inst.id,
        order_side=OrderSide.BUY,
        quantity=inst.make_qty(1000),
        tags=["rule=zones", "risk_money=50", "side=+1"],
    )
    store = SqlCacheStore(str(tmp_path / "desk.db"))
    try:
        store.add_order(order)
        rows = store.db.execute("SELECT tags FROM orders").fetchall()
        assert len(rows) == 1
        held = json.loads(rows[0][0])
        assert "risk_money=50" in held, held
        # The query shape this exists for.
        found = store.db.execute(
            "SELECT j.value FROM orders, json_each(orders.tags) AS j "
            "WHERE j.value LIKE 'risk_money=%'"
        ).fetchone()
        assert found[0] == "risk_money=50"
    finally:
        store.close()
