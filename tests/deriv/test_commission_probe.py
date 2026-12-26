"""The data client prices one multiplier per quoted underlying, so the cost state has
Deriv's commission rate before any order is sent (`risk.volstate.decision`)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.utils import commission
from till_infinity.venues.deriv.data import DerivDataClient

R75 = InstrumentId.from_str("R_75.DERIV")
RATE = 0.00045  # R_75's, measured (venues/deriv/README.md)


def _client(listed: list[int], refused: bool = False):
    sent: list[dict] = []

    async def send(request: dict, **_) -> dict:
        sent.append(request)
        if "contracts_for" in request:
            rows = [{"contract_type": "MULTUP", "multiplier_range": listed}] if listed else []
            return {"contracts_for": {"available": rows}}
        if refused:
            return {"error": {"code": "ContractBuyValidationError", "message": "no"}}
        paid = round(RATE * request["amount"] * request["multiplier"], 2)
        return {"proposal": {"id": "P", "commission": paid}}

    return SimpleNamespace(
        _ws_client=SimpleNamespace(send=send),
        _config=SimpleNamespace(proposal_stake=10.0, currency="USD"),
        _cache=Cache(),
        _commission_probes={},
        _log=SimpleNamespace(warning=lambda msg: None),
        sent=sent,
    )


def test_the_commission_is_priced_at_the_largest_listed_multiplier_and_cached_as_a_rate():
    """$10 at x500 is $5,000 of R_75 and a $2.25 commission: the cent Deriv rounds to is
    0.2% of it, where x50's $0.23 would read the rate 2% off."""
    client = _client([50, 100, 500, 200])
    asyncio.run(DerivDataClient._learn_commission(client, R75))
    (asked,) = [r for r in client.sent if "proposal" in r]
    assert (asked["contract_type"], asked["amount"], asked["multiplier"]) == ("MULTUP", 10.0, 500)
    assert asked["underlying_symbol"] == "R_75"
    assert commission.rate(client._cache, R75) == pytest.approx(RATE)


@pytest.mark.parametrize(("listed", "refused"), [([], False), ([100], True)])
def test_no_multiplier_or_a_refused_proposal_leaves_the_rate_absent(listed, refused):
    """Absent, never guessed: a rule capping cost on this symbol stays refused."""
    client = _client(listed, refused)
    asyncio.run(DerivDataClient._learn_commission(client, R75))
    assert commission.rate(client._cache, R75) is None
    assert any("proposal" in r for r in client.sent) == bool(listed)


def test_the_probe_is_sent_only_when_the_node_says_a_rule_reads_cost():
    """Off, subscribing quotes sends nothing beyond the ticks; on, one probe per symbol."""
    for wanted, probes in ((False, 0), (True, 1)):
        client = _client([500])
        client._config.commission_probe = wanted
        started = []
        client.create_task = lambda coro, started=started: started.append(coro.close())
        client._learn_commission = lambda iid, c=client: DerivDataClient._learn_commission(c, iid)
        for _ in range(2):
            DerivDataClient._probe_commission(client, R75)
        assert len(started) == probes, wanted


@pytest.mark.parametrize(
    ("setting", "probes"),
    [
        ({}, False),
        ({"TRADING_MAX_COST_SHARE_FOR_LEVEL_AWARE": "0.2"}, True),
        ({"TRADING_COST_FOR_LEVEL_AWARE": "normal"}, True),
        ({"TRADING_STATE_WEIGHTS_FOR_LEVEL_AWARE": "cost=1,k=0.5"}, True),
        ({"TRADING_STATE_WEIGHTS_FOR_LEVEL_AWARE": "vol=1,k=0.5"}, False),
    ],
)
def test_the_node_turns_the_probe_on_only_for_a_cost_reading_rule(monkeypatch, setting, probes):
    """With no cost setting the data client sends no extra request; any of the three cost
    readings turns it on, and a weight on another state does not."""
    from till_infinity.node import live

    for name in (
        "TRADING_MAX_COST_SHARE_FOR_LEVEL_AWARE",
        "TRADING_COST_FOR_LEVEL_AWARE",
        "TRADING_STATE_WEIGHTS_FOR_LEVEL_AWARE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_STRATEGIES", "level_aware")
    monkeypatch.setenv("TRADING_VENUES", "DERIV")
    monkeypatch.setenv("TRADING_SYMBOLS", "R_75")
    for name, value in setting.items():
        monkeypatch.setenv(name, value)
    assert live.settings().data_clients["DERIV"].commission_probe is probes
