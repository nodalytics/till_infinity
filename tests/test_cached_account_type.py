"""A cached account of another type than the venue now reports is rebuilt, not fatal.

Redis keeps the Bybit account across restarts. Spot alone makes it CASH, spot with
linear makes it MARGIN, and `Account.apply` refuses a state of the other type - so the
first restart after the product changed failed the venue's connect and stopped every
Bybit desk. Each test seeds a Redis through one node and restarts on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import time
import uuid
from types import SimpleNamespace

import pytest
from nautilus_trader.accounting.factory import AccountFactory
from nautilus_trader.common.config import pyo3_config_json
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import AccountId, ClientId, Venue
from nautilus_trader.model.objects import AccountBalance, Money

from till_infinity.node import accounts, live
from till_infinity.strategies import _spot

BYBIT = AccountId("BYBIT-UNIFIED")
DROP = accounts.drop_stale


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _server():
    """`host:port` of a Redis: a private `redis-server`, else CI's service container,
    where each test keeps to its own trader id's keys. Never skipped on CI."""
    if shutil.which("redis-server") is None:
        shared = os.environ.get("TILL_TEST_REDIS_URL", "")
        if not shared:
            if os.environ.get("CI"):
                pytest.fail("no redis-server and no TILL_TEST_REDIS_URL on CI")
            pytest.skip("needs redis-server or TILL_TEST_REDIS_URL")
        yield shared.removeprefix("redis://").rstrip("/")
        return
    port = _free_port()
    proc = subprocess.Popen(
        ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(50):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    try:
        yield f"127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture
def redis(monkeypatch):
    """A Redis reached the way the live node reaches its own, under a fresh trader id."""
    with _server() as where:
        monkeypatch.setenv("TRADING_CACHE_REDIS", where)
        monkeypatch.delenv("TRADING_CACHE_REDIS_PASSWORD", raising=False)
        for name, value in {
            "TRADER_ID": f"ACCT-{uuid.uuid4().hex[:8]}",
            "TRADING_VENUES": "BYBIT",
            "TRADING_SYMBOLS_BYBIT": "BTCUSDT-SPOT",
            "TRADING_STRATEGIES": "room",
        }.items():
            monkeypatch.setenv(name, value)
        yield


class _Venue:
    """Bybit's wallet read, as `_update_account_state` asks for it at connect."""

    def __init__(self, client) -> None:
        self.client = client

    async def request_account_state(self, **_):
        balance = AccountBalance(Money(100, USDT), Money(0, USDT), Money(100, USDT))
        state = AccountState(
            BYBIT, self.client.account_type, None, True, [balance], [], {}, UUID4(), 0, 0
        )
        return type("Reply", (), {"to_dict": lambda _: AccountState.to_dict(state)})()


def _restart(monkeypatch, products: str, persist: bool = False):
    """Build the production node on the Redis, connect its account; return what it dropped,
    the account the venue's state left in the cache, and the free USDT a spot desk sizes from."""
    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", products)
    monkeypatch.setenv("TRADING_CACHE_ACCOUNT_EVENTS", "1" if persist else "0")
    dropped: list = []

    def spy(*args):
        dropped.extend(DROP(*args))
        return dropped

    monkeypatch.setattr(accounts, "drop_stale", spy)
    # Bybit's CASH client registers its issuer process-wide at construction; prod builds once.
    AccountFactory.deregister_cash_borrowing("BYBIT")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = live.build()
    try:
        client = node.kernel.exec_engine._clients[ClientId("BYBIT")]
        client._http_client = _Venue(client)

        async def configured() -> None:
            return None

        client._apply_account_configuration = configured
        loop.run_until_complete(client._update_account_state())
        sizer = SimpleNamespace(portfolio=node.portfolio)
        return dropped, node.cache.account(BYBIT), _spot.free(sizer, Venue("BYBIT"), USDT)
    finally:
        node.dispose()
        loop.close()


def _stored() -> list[str]:
    backing = nautilus_pyo3.RedisCacheDatabase(
        trader_id=nautilus_pyo3.TraderId(os.environ["TRADER_ID"]),
        instance_id=nautilus_pyo3.UUID4(),
        config_json=pyo3_config_json(live._cache()),
    )
    try:
        return [k.rsplit(":", 1)[1] for k in backing.keys("accounts*")]
    finally:
        backing.close()


def test_a_cash_account_cached_from_spot_becomes_margin_with_linear(redis, monkeypatch):
    """The prod failure: spot-only days left CASH in Redis, and spot,linear reports
    MARGIN. Without the drop, `_update_account_state` raises the account-type ValueError."""
    _, seeded, _ = _restart(monkeypatch, "spot", persist=True)
    assert seeded.type == AccountType.CASH
    assert _stored() == [BYBIT.value]

    dropped, account, free = _restart(monkeypatch, "spot,linear")
    assert dropped == [(BYBIT, AccountType.CASH, AccountType.MARGIN)]
    assert account.type == AccountType.MARGIN
    assert _stored() == []
    assert free == 100.0, "an NFI spot desk sizes from the rebuilt account's free USDT"


def test_a_margin_account_cached_from_linear_becomes_cash_on_spot_alone(redis, monkeypatch):
    """The reverse switch, carry taken off again: MARGIN cached, CASH reported."""
    _restart(monkeypatch, "spot,linear", persist=True)
    dropped, account, _ = _restart(monkeypatch, "spot")
    assert dropped == [(BYBIT, AccountType.MARGIN, AccountType.CASH)]
    assert account.type == AccountType.CASH


def test_a_cached_account_of_the_reported_type_is_kept(redis, monkeypatch):
    """The control: the same product restarts on its own cached account, which is neither
    dropped nor deleted from Redis, and the venue's state applies to it."""
    _restart(monkeypatch, "spot", persist=True)
    dropped, account, _ = _restart(monkeypatch, "spot")
    assert dropped == []
    assert account.type == AccountType.CASH
    assert _stored() == [BYBIT.value]
