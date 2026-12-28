"""Fills and closes reaching `alerts`, which nothing published them to.

`Settings` has carried `notify`, `notify_fills` and `notify_closes` since before
this desk was ported - "a fill is rare and always worth seeing" - and no component
read any of them. On 2026-12-14 a desk filled 28 orders, sent one notification in
five hours, and reported `1 sent, 0 dropped`: the filters were eating nothing,
because nothing was arriving.
"""

from __future__ import annotations

import pytest

from till_infinity.node.trade_alerts import SHAPE, TradeAlerts, TradeAlertsConfig, _negative


def _actor(fills: bool = True, closes: bool = True) -> TradeAlerts:
    return TradeAlerts(TradeAlertsConfig(fills=fills, closes=closes, component_id="T"))


def _fill(order_id: str = "O-1", qty: float = 2.0, px: float = 1.07) -> object:
    cls = type("OrderFilled", (), {})
    e = cls()
    e.instrument_id = "frxEURUSD.DERIV"
    e.client_order_id = order_id
    e.last_qty = qty
    e.last_px = px
    e.order_side = type("S", (), {"name": "BUY"})()
    return e


def _close(pnl, position: str = "P-1") -> object:
    cls = type("PositionClosed", (), {})
    e = cls()
    e.instrument_id = "R_75.DERIV"
    e.position_id = position
    e.realized_pnl = pnl
    e.avg_px_open = 100.0
    e.avg_px_close = 99.0
    return e


def _published(actor: TradeAlerts, monkeypatch) -> list[dict]:
    got: list[dict] = []
    monkeypatch.setattr(
        "till_infinity.node.trade_alerts.publish",
        lambda _self, topic, payload: got.append({"topic": topic, **payload}),
    )
    return got


def test_a_fill_becomes_an_alert_on_the_topic_the_notifier_listens_on(monkeypatch):
    """**The whole gap.** `alerts` is the one topic `Announcer` subscribes to and
    its only publisher was the heartbeat, so every fill went unannounced."""
    actor = _actor()
    got = _published(actor, monkeypatch)
    actor._on_order(_fill())

    assert len(got) == 1
    assert got[0]["topic"] == "alerts"
    assert "filled buy" in got[0]["title"]
    assert got[0]["fields"]["shape"] == SHAPE, "shape inside fields, where the filter reads it"


def test_two_fills_on_one_instrument_are_two_alerts(monkeypatch):
    """`Filter.key` dedups on (shape, instrument, venue, event|ref). Without a
    distinct `ref` the second fill inside the 900s cooldown is dropped as a
    repeat, which is the failure this desk has had twice elsewhere."""
    actor = _actor()
    got = _published(actor, monkeypatch)
    actor._on_order(_fill(order_id="O-1"))
    actor._on_order(_fill(order_id="O-2"))

    refs = {a["fields"].get("ref") for a in got}
    assert refs == {"O-1", "O-2"}, "each fill carries its own order id"


def test_a_losing_close_is_raised_above_a_winning_one(monkeypatch):
    """`NOTIFY_MIN_INTERVAL` is a level floor, so a loss has to outrank a win or
    a reader who narrows to warnings hears only silence on the days that matter."""
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.objects import Money

    actor = _actor()
    got = _published(actor, monkeypatch)
    actor._on_position(_close(Money(-12.5, USD)))
    actor._on_position(_close(Money(3.0, USD), position="P-2"))

    assert got[0]["level"] == "warning"
    assert got[1]["level"] == "info"


@pytest.mark.parametrize("event", [None, "nonsense", 7, object()])
def test_a_payload_it_cannot_read_does_not_stop_the_desk(event, monkeypatch):
    """**A Nautilus handler logs and then re-raises**, and these sit on the
    engine's own order and position topics. One throw here stops a trading desk
    over a message about a trade that has already happened."""
    actor = _actor()
    _published(actor, monkeypatch)
    actor._on_order(event)
    actor._on_position(event)


def test_only_the_two_event_types_are_announced(monkeypatch):
    """Both topics are wildcards - `events.order.*` carries submitted, accepted,
    rejected and more - so everything but the two is ignored rather than
    announced as an empty line."""
    actor = _actor()
    got = _published(actor, monkeypatch)
    for name in ("OrderSubmitted", "OrderAccepted", "OrderRejected", "PositionOpened"):
        e = type(name, (), {})()
        actor._on_order(e)
        actor._on_position(e)
    assert got == []


def test_the_flags_decide_which_topics_are_subscribed():
    """Each message is gated separately because the volumes differ, which is what
    `config.py` says of them: a fill is rare, a decline drowns a channel."""
    from till_infinity.node.trade_alerts import topics_for

    both = TradeAlertsConfig(fills=True, closes=True, component_id="T")
    assert set(topics_for(both)) == {"events.order.*", "events.position.*"}
    assert topics_for(TradeAlertsConfig(fills=False, closes=True, component_id="T")) == (
        "events.position.*",
    )
    assert topics_for(TradeAlertsConfig(fills=True, closes=False, component_id="T")) == (
        "events.order.*",
    )
    # Both off and the node does not register it at all, which `live.py` decides.
    assert topics_for(TradeAlertsConfig(fills=False, closes=False, component_id="T")) == ()


def test_negative_reads_every_money_shape_nautilus_hands_it():
    """`realized_pnl` is a `Money`, but a restored or reconciled event can carry
    a string or nothing, and a wrong read here mislabels a loss as a win."""
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.objects import Money

    assert _negative(Money(-0.01, USD))
    assert not _negative(Money(0.0, USD))
    assert _negative(-1)
    assert not _negative(None)
    assert not _negative("nonsense")


def test_a_market_makers_fills_are_quiet_and_its_closes_are_not(monkeypatch):
    """`inventory_skew` filled several times a minute and every fill spent the alert
    channel's hourly cap, so a `room` or NFI close behind it was dropped. A quiet maker's
    fills are counted and not published; another rule's fill (control) and the maker's
    own close still are."""
    actor = TradeAlerts(
        TradeAlertsConfig(quiet_fills=("InventorySkew", "GridMm"), component_id="T")
    )
    got = _published(actor, monkeypatch)
    maker = _fill("O-1")
    maker.strategy_id = "InventorySkew-CHIPUSDT_SPOT_INV_BYBIT"
    other = _fill("O-2")
    other.strategy_id = "Room-HOLOUSDT_ROM_BINANCE"
    prefix_only = _fill("O-3")
    prefix_only.strategy_id = "InventorySkewer-X_BYBIT"
    actor._on_order(maker)
    actor._on_order(other)
    actor._on_order(prefix_only)
    actor._on_position(_close(-1.0))
    assert [g["title"].split()[0] for g in got] == ["filled", "filled", "closed"]
    assert all("O-1" not in str(g) for g in got)
    assert actor._quiet == 1


def test_every_market_maker_is_quiet_in_the_node_and_no_other_rule_is():
    """The node derives the list from the `mm` package, so a maker added later is quiet
    from its first fill; `room` and NFI (control) are never on it."""
    from till_infinity.node.trade_alerts import makers

    quiet = set(makers())
    assert {"InventorySkew", "GridMm"} <= quiet
    assert not quiet & {"Room", "NfiV2", "NfiV3", "NfiV6", "Carry"}
