"""The basket prices the book it was handed, or it judges nothing.

`BasketExit._last_price` reads `cache.quote_tick`, and a cache holds a quote
only for an instrument something subscribed. On a Deriv node nothing did: the
bar rules take bars, the contract rule takes its contracts' proposals and the
underlyings' trade ticks, and `risk/screening.py` reads quotes without asking
for them on purpose. Every position read unpriced for seven hours and the
basket stop could not have fired - the shape `basket.py` names in its own
docstring, a rule that is configured, correct and inert.
"""

from __future__ import annotations

from types import SimpleNamespace

from till_infinity.risk.basket import BasketConfig, BasketExit


def _started(instruments: tuple[str, ...]) -> list[str]:
    """`on_start` on a stub, returning the instruments it subscribed.

    The pattern `tests/test_screening.py` uses: `Actor.subscribe_quote_ticks`
    needs a registered actor with a message bus behind it, and the question
    here is only which instruments it is called with.
    """
    subscribed: list[str] = []
    stub = SimpleNamespace(
        _cfg=SimpleNamespace(instruments=instruments, every_seconds=10),
        subscribe_quote_ticks=lambda instrument_id: subscribed.append(str(instrument_id)),
        clock=SimpleNamespace(set_timer=lambda **kwargs: None),
        log=SimpleNamespace(info=lambda message: None),
        _look=lambda event=None: None,
    )
    stub._interval = lambda: BasketExit._interval(stub)
    BasketExit.on_start(stub)
    return subscribed


def test_the_basket_subscribes_quotes_for_the_book_it_judges():
    assert _started(("R_75.DERIV", "frxEURUSD.DERIV")) == ["R_75.DERIV", "frxEURUSD.DERIV"]


def test_a_basket_given_no_instruments_subscribes_nothing():
    """The backtest path, which has no quote feed to subscribe: bars drive it
    and `every_seconds` still arms the look. Silent rather than refused, so a
    caller that does not know the book is not a node that will not start."""
    assert _started(()) == []


def test_the_book_is_configured_rather_than_read():
    """`risk` is a leaf layer - it may not import `node`, which is where the
    deployed book is known - so the instruments arrive the way the twenty-two
    limits do, projected by whoever builds the actor."""
    from till_infinity.node.config import Settings

    envelope = Settings.from_env().envelope()
    config = BasketConfig(venue="DERIV", envelope=envelope, instruments=("R_75.DERIV",))
    assert config.instruments == ("R_75.DERIV",)
    assert BasketConfig(venue="DERIV", envelope=envelope).instruments == ()


def test_the_node_hands_the_basket_the_deployed_book(monkeypatch):
    """The same list `_wanted` builds desks from, so the basket cannot be
    watching a book the node does not carry. `deployed` and not `symbols`:
    a rule that asks for its own instruments, as `deriv_binary` does, puts
    positions on them too."""
    from till_infinity.node import desks

    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "bands")
    monkeypatch.setenv("TRADING_VENUES", "DERIV")
    baskets = [actor for actor in desks.actors("DERIV") if type(actor).__name__ == "BasketExit"]
    assert baskets, "the node built no basket"
    assert baskets[0]._cfg.instruments == ("R_75.DERIV", "frxEURUSD.DERIV")
