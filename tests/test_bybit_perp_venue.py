"""Bybit perpetuals for the market makers: leverage is set once per perpetual before its first
order, and the account's margin mode moves only when a linear venue asks for it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nautilus_trader.core.nautilus_pyo3 import BybitMarginMode, BybitProductType
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.venues.bybit import settings
from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient


def _client() -> SimpleNamespace:
    calls: list[tuple[str, int]] = []

    async def set_leverage(symbol: str, leverage: int) -> None:
        calls.append((symbol, leverage))

    return SimpleNamespace(
        _name=lambda: "BYBIT",
        _leveraged=set(),
        set_leverage=set_leverage,
        _log=SimpleNamespace(warning=lambda msg: None),
        calls=calls,
    )


def _send(client: SimpleNamespace, *symbols: str) -> None:
    for symbol in symbols:
        iid = InstrumentId.from_str(f"{symbol}.BYBIT")
        asyncio.run(SpotClosingBybitExecutionClient._levered(client, iid))


@pytest.mark.parametrize(("said", "expected"), [(None, 1), ("3", 3), ("zero", 1), ("0", 1)])
def test_a_perpetual_gets_its_leverage_once_before_its_first_order(said, expected, monkeypatch):
    """Two orders on one perpetual set its leverage once, at `TRADING_BYBIT_LEVERAGE` or 1;
    a spot pair on the same client - the control - is never touched, since spot has none."""
    monkeypatch.delenv("TRADING_BYBIT_LEVERAGE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_BYBIT_LEVERAGE", said)
    client = _client()
    _send(client, "CHIPUSDT-LINEAR", "CHIPUSDT-LINEAR", "CHIPUSDT-SPOT")
    assert client.calls == [("CHIPUSDT-LINEAR", expected)]


@pytest.mark.parametrize(
    ("product", "said", "expected"),
    [
        ("linear", "isolated", BybitMarginMode.ISOLATED_MARGIN),
        ("linear", None, None),
        ("linear", "nonsense", None),
        ("spot", "isolated", None),
    ],
)
def test_the_margin_mode_moves_only_when_a_linear_venue_asks(product, said, expected, monkeypatch):
    """The mode is account-wide, so unset leaves it alone, and a spot venue never sends it
    even when set - the account it would move is the one the spot desks trade."""
    monkeypatch.setenv("TRADING_BYBIT_PRODUCT", product)
    monkeypatch.delenv("TRADING_BYBIT_MARGIN_MODE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_BYBIT_MARGIN_MODE", said)
    assert settings.exec_config("BYBIT").margin_mode == expected


def _reader(product: BybitProductType) -> SimpleNamespace:
    asked: list[dict] = []
    client = SimpleNamespace(_product_types=[product], asked=asked)
    client._get = lambda path, params: asked.append(params) or {"list": []}
    for name in ("_reads_back", "_category", "_raw", "_rows", "_query"):
        setattr(client, name, getattr(SpotClosingBybitExecutionClient, name).__get__(client))
    return client


@pytest.mark.parametrize(
    ("product", "category", "symbol"),
    [
        (BybitProductType.LINEAR, "linear", "CHIPUSDT-LINEAR"),
        (BybitProductType.SPOT, "spot", "CHIPUSDT-SPOT"),
    ],
)
def test_a_linear_client_reads_its_orders_back_as_linear(product, category, symbol):
    """Nautilus 1.231 fails the `smpGroup` parse on linear as on spot: a filled perp order was
    reported rejected. So a linear client reads back too, asking Bybit's `linear` category for
    the raw symbol. Spot - the control - still asks `spot`."""
    client = _reader(product)
    assert client._reads_back()
    raw = client._raw(InstrumentId.from_str(f"{symbol}.BYBIT"))
    asyncio.run(client._rows("/v5/order/realtime", {"symbol": raw}))
    assert client.asked == [{"category": category, "limit": "50", "symbol": "CHIPUSDT"}]


def test_a_client_of_two_products_reads_each_order_back_in_its_own_category():
    """Spot and linear on one client, as `carry` runs: each instrument's read-back asks its
    own category, and a listing with no instrument asks both, linear by its settle coin. The
    control is a one-product client, which keys every row to its one category."""
    client = _reader(BybitProductType.SPOT)
    client._product_types = [BybitProductType.SPOT, BybitProductType.LINEAR]
    assert client._reads_back()
    spot, perp = (InstrumentId.from_str(f"CHIPUSDT-{p}.BYBIT") for p in ("SPOT", "LINEAR"))
    assert client._query(spot) == {"category": "spot", "symbol": "CHIPUSDT"}
    assert client._query(perp) == {"category": "linear", "symbol": "CHIPUSDT"}
    client._cache = SimpleNamespace(order=lambda _: None, orders=list)
    client._clock = SimpleNamespace(timestamp_ns=lambda: 0)
    client._log = SimpleNamespace(warning=lambda msg: None, error=lambda msg: None)
    command = SimpleNamespace(instrument_id=None, open_only=True)
    asyncio.run(SpotClosingBybitExecutionClient.generate_order_status_reports(client, command))
    assert client.asked == [
        {"category": "spot", "limit": "50"},
        {"category": "linear", "limit": "50", "settleCoin": "USDT"},
    ]
    one = _reader(BybitProductType.LINEAR)
    assert one._query(spot)["category"] == "linear"


@pytest.mark.parametrize(
    ("product", "extra"),
    [(BybitProductType.LINEAR, {"settleCoin": "USDT"}), (BybitProductType.SPOT, {})],
)
def test_reconciliation_lists_every_linear_order_by_its_settle_coin(product, extra):
    """Bybit refuses a linear order listing with neither a symbol nor a settle coin (10001),
    which left a restarted perp desk blind to its resting orders. Spot - the control - lists
    every order with neither."""
    client = _reader(product)
    client._cache = SimpleNamespace(order=lambda _: None, orders=list)
    client._clock = SimpleNamespace(timestamp_ns=lambda: 0)
    client._log = SimpleNamespace(warning=lambda msg: None, error=lambda msg: None)
    command = SimpleNamespace(instrument_id=None, open_only=True)
    asyncio.run(SpotClosingBybitExecutionClient.generate_order_status_reports(client, command))
    assert client.asked == [{"category": client._category(), "limit": "50"} | extra]


@pytest.mark.parametrize(
    ("product", "code", "read_back"),
    [
        (BybitProductType.LINEAR, 110001, True),
        (BybitProductType.LINEAR, 170213, False),
        (BybitProductType.SPOT, 170213, True),
        (BybitProductType.SPOT, 110001, False),
    ],
)
def test_a_cancel_refused_as_no_such_order_is_read_back_by_its_own_category_code(
    product, code, read_back
):
    """Linear says 110001 where spot says 170213 for an order that no longer exists. Each is
    read back - the order is found gone and reported cancelled - only on its own category;
    the other category's code is any other refusal and stands."""
    from unittest.mock import patch

    from nautilus_trader.model.identifiers import ClientOrderId, StrategyId
    from test_bybit_spot import PUMP, _open_orders, _orders_client

    from till_infinity.venues.bybit import execution as bybit_execution

    client = _orders_client(_open_orders("ours"), [], [])
    client._product_types = [product]
    client.cancelled, client.rejected = [], []
    client.generate_order_canceled = lambda *a: client.cancelled.append(a[2])
    client.create_task = asyncio.run

    async def read(query):
        return []

    client._read = read
    client._cancel_gone = lambda *a: SpotClosingBybitExecutionClient._cancel_gone(client, *a)
    with patch.object(
        bybit_execution.BybitExecutionClient,
        "generate_order_cancel_rejected",
        lambda self, *a: client.rejected.append(a),
    ):
        SpotClosingBybitExecutionClient.generate_order_cancel_rejected(
            client, StrategyId("GridMm-PUMP"), PUMP.id, ClientOrderId("ours"), None,
            f"Bybit error {code}: Order does not exist.", 0,
        )  # fmt: skip
    assert (client.cancelled == [ClientOrderId("ours")]) == read_back
    assert (len(client.rejected) == 1) == (not read_back)


def _submitting(confirmed: bool) -> tuple:
    """A client built without __init__, whose leverage call succeeds or fails, recording what
    is sent on and what is denied."""
    sent, denied, calls = [], [], []
    client = SpotClosingBybitExecutionClient.__new__(SpotClosingBybitExecutionClient)

    async def set_leverage(symbol: str, lev: int) -> None:
        calls.append((symbol, lev))
        await asyncio.sleep(0)  # a real call yields, which is when a second submit arrives
        if not confirmed:
            raise RuntimeError("10001 params error")

    client.set_leverage = set_leverage
    client.generate_order_denied = lambda *a: denied.append(a[2])
    client._now = lambda: 0
    client._name = lambda: "BYBIT"
    return client, sent, denied, calls


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "refused"])
def test_no_opening_order_goes_before_the_leverage_is_confirmed(confirmed, monkeypatch):
    """Refused, the leverage is not marked done: an opening order is denied and the next one
    asks again, while a reduce-only close still goes. Confirmed - the control - both go and
    the leverage is asked once."""
    from nautilus_trader.adapters.bybit.execution import BybitExecutionClient

    client, sent, denied, calls = _submitting(confirmed)

    async def parent(self, command) -> None:
        sent.append(command.order.client_order_id)

    monkeypatch.setattr(BybitExecutionClient, "_submit_order", parent)
    iid = InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT")
    orders = [
        SimpleNamespace(
            instrument_id=iid, is_reduce_only=ro, client_order_id=cid, strategy_id="S",
            tags=[], is_closed=True,
        )
        for cid, ro in (("open1", False), ("close", True), ("open2", False))
    ]  # fmt: skip
    for order in orders:
        command = SimpleNamespace(order=order, params=None)
        asyncio.run(SpotClosingBybitExecutionClient._submit_order(client, command))
    if confirmed:
        assert sent == ["open1", "close", "open2"]
        assert denied == []
        assert len(calls) == 1
    else:
        assert sent == ["close"]
        assert denied == ["open1", "open2"]
        assert len(calls) == 2, "each opening order asks again; the close never asks"


def test_concurrent_first_orders_ask_for_the_leverage_once():
    """Two submits on one perpetual at once wait on one attempt, not two."""
    client, _, _, calls = _submitting(True)
    iid = InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT")

    async def both():
        return await asyncio.gather(client._levered(iid), client._levered(iid))

    assert asyncio.run(both()) == [True, True]
    assert len(calls) == 1


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "refused"])
def test_a_bracket_waits_for_the_leverage_as_a_single_order_does(confirmed, monkeypatch):
    """A bracket goes through `_submit_order_list`, past the single-order gate. Refused, the
    entry and both of its reduce-only legs are denied and nothing is sent; confirmed - the
    control - the list is sent whole."""
    from nautilus_trader.adapters.bybit.execution import BybitExecutionClient

    client, sent, denied, _ = _submitting(confirmed)

    async def parent(self, command) -> None:
        sent.extend(o.client_order_id for o in command.order_list.orders)

    monkeypatch.setattr(BybitExecutionClient, "_submit_order_list", parent)
    iid = InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT")
    legs = [
        SimpleNamespace(instrument_id=iid, is_reduce_only=ro, client_order_id=cid, strategy_id="S")
        for cid, ro in (("entry", False), ("stop", True), ("target", True))
    ]
    command = SimpleNamespace(order_list=SimpleNamespace(orders=legs), params=None)
    asyncio.run(SpotClosingBybitExecutionClient._submit_order_list(client, command))
    if confirmed:
        assert sent == ["entry", "stop", "target"]
        assert denied == []
    else:
        assert sent == []
        assert denied == ["entry", "stop", "target"]


def _margined(mode: str | None) -> tuple:
    """`_submitting`'s client whose account reads `mode`, or fails to be read at None."""
    client, sent, denied, calls = _submitting(True)
    kept: dict = {}

    def get(path: str, params: dict) -> dict:
        if mode is None:
            raise RuntimeError("10003 invalid api key")
        return {"marginMode": mode}

    client._get = get
    client._keep_margin = lambda found: kept.__setitem__("mode", found)
    client._read_margin_mode = lambda: SpotClosingBybitExecutionClient._read_margin_mode(client)
    client._margin_refusal = lambda o: SpotClosingBybitExecutionClient._margin_refusal(client, o)
    return client, sent, denied, calls, kept


@pytest.mark.parametrize(
    ("mode", "goes"),
    [("ISOLATED_MARGIN", True), ("REGULAR_MARGIN", False), (None, False)],
    ids=["isolated", "cross", "unread"],
)
def test_an_entry_naming_isolated_margin_goes_only_on_an_isolated_account(mode, goes, monkeypatch):
    """A room short is tagged `margin=isolated`: on a cross account, or one whose mode cannot be
    read, it is denied before its leverage is touched. Isolated - the control - it goes, and
    the mode read is left in the cache for the rule's own rest."""
    from nautilus_trader.adapters.bybit.execution import BybitExecutionClient

    client, sent, denied, calls, kept = _margined(mode)

    async def parent(self, command) -> None:
        sent.append(command.order.client_order_id)

    monkeypatch.setattr(BybitExecutionClient, "_submit_order", parent)
    order = SimpleNamespace(
        instrument_id=InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT"), is_reduce_only=False,
        client_order_id="short1", strategy_id="S", tags=["leverage=2", "margin=isolated"],
        is_closed=True,
    )  # fmt: skip
    asyncio.run(
        SpotClosingBybitExecutionClient._submit_order(
            client, SimpleNamespace(order=order, params=None)
        )
    )
    assert (sent == ["short1"]) is goes
    assert (denied == ["short1"]) is not goes
    assert (calls == [("CHIPUSDT-LINEAR", 2)]) is goes
    assert kept.get("mode") == mode


def test_a_stale_cached_level_is_reset_and_the_right_one_is_not(monkeypatch):
    """A perp left at 5x by an earlier entry is set to the 2x `TRADING_BYBIT_LEVERAGE` before an
    untagged opening order; one already at 2x - the control - is not asked again."""
    monkeypatch.setenv("TRADING_BYBIT_LEVERAGE", "2")
    iid = InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT")
    for held, expected in ((5, [("CHIPUSDT-LINEAR", 2)]), (2, [])):
        client = _client()
        client._leveraged, client._leverage_locks = {"CHIPUSDT-LINEAR"}, {}
        client._levels = {"CHIPUSDT-LINEAR": held}
        assert asyncio.run(SpotClosingBybitExecutionClient._levered(client, iid))
        assert client.calls == expected


def test_an_exit_never_changes_an_open_position_s_leverage(monkeypatch):
    """A reduce-only close on a perp held at 5x goes without a leverage call, whatever the
    default; the opening order beside it, the control, is set first."""
    from nautilus_trader.adapters.bybit.execution import BybitExecutionClient

    monkeypatch.setenv("TRADING_BYBIT_LEVERAGE", "2")
    client, sent, _, calls = _submitting(True)
    client._levels = {"CHIPUSDT-LINEAR": 5}
    client._leveraged, client._leverage_locks = {"CHIPUSDT-LINEAR"}, {}

    async def parent(self, command) -> None:
        sent.append(command.order.client_order_id)

    monkeypatch.setattr(BybitExecutionClient, "_submit_order", parent)
    iid = InstrumentId.from_str("CHIPUSDT-LINEAR.BYBIT")
    for cid, ro in (("close", True), ("open", False)):
        order = SimpleNamespace(
            instrument_id=iid, is_reduce_only=ro, client_order_id=cid, strategy_id="S",
            tags=[], is_closed=True,
        )  # fmt: skip
        asyncio.run(
            SpotClosingBybitExecutionClient._submit_order(
                client, SimpleNamespace(order=order, params=None)
            )
        )
        assert calls == ([] if ro else [("CHIPUSDT-LINEAR", 2)])
    assert sent == ["close", "open"]


def _setter(product_types: list, retcode: int = 0) -> tuple[SimpleNamespace, list, list]:
    """A client whose POSTs are recorded and answered `retcode`, and whose reads are counted."""
    posted: list[tuple] = []
    reads: list[int] = []
    logged: list[str] = []

    def signed(method: str, path: str, params: dict) -> dict:
        posted.append((method, path, params))
        return {"retCode": retcode, "retMsg": "OK" if not retcode else "refused", "result": {}}

    async def read() -> str:
        reads.append(1)
        return "ISOLATED_MARGIN"

    log = SimpleNamespace(warning=logged.append, error=logged.append)
    client = SimpleNamespace(
        _product_types=product_types, _signed=signed, _read_margin_mode=read, _log=log,
        _name=lambda: "BYBIT",
    )  # fmt: skip
    return client, posted, reads


@pytest.mark.parametrize(
    ("said", "found", "products", "sent"),
    [
        ("isolated", "REGULAR_MARGIN", [BybitProductType.SPOT, BybitProductType.LINEAR], True),
        ("isolated", "ISOLATED_MARGIN", [BybitProductType.SPOT, BybitProductType.LINEAR], False),
        (None, "REGULAR_MARGIN", [BybitProductType.SPOT, BybitProductType.LINEAR], False),
        ("isolated", None, [BybitProductType.LINEAR], False),
        ("isolated", "REGULAR_MARGIN", [BybitProductType.SPOT], False),
    ],
    ids=["cross-to-isolated", "already-isolated", "unset", "unread", "spot-only"],
)
def test_the_account_is_set_to_the_named_margin_mode_once_at_connect(
    said, found, products, sent, monkeypatch
):
    """Room's perps rest on a cross account. With `TRADING_BYBIT_MARGIN_MODE=isolated` on a venue
    serving linear, the client asks Bybit once and reads the mode back. The controls ask nothing:
    already isolated, unset, unread, or a spot-only venue with no perps to margin."""
    monkeypatch.delenv("TRADING_BYBIT_MARGIN_MODE", raising=False)
    if said is not None:
        monkeypatch.setenv("TRADING_BYBIT_MARGIN_MODE", said)
    client, posted, reads = _setter(products)
    asyncio.run(SpotClosingBybitExecutionClient._ensure_margin(client, found))
    expected = [("POST", "/v5/account/set-margin-mode", {"setMarginMode": "ISOLATED_MARGIN"})]
    assert posted == (expected if sent else [])
    assert reads == ([1] if sent else [])


def test_a_refused_margin_change_leaves_the_mode_unread_again(monkeypatch):
    """Bybit refusing the change - open cross positions, say - is logged; nothing is re-read,
    so room keeps reading cross and its perp side keeps resting."""
    monkeypatch.setenv("TRADING_BYBIT_MARGIN_MODE", "isolated")
    client, posted, reads = _setter([BybitProductType.LINEAR], retcode=3400045)
    asyncio.run(SpotClosingBybitExecutionClient._ensure_margin(client, "REGULAR_MARGIN"))
    assert len(posted) == 1
    assert reads == []
