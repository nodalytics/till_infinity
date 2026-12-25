"""An order on an underlying, through a real node, traded as a Deriv multiplier.

The rules' own entry path (`strategies/_exit.submit_protected`) is used unchanged; the
fake Deriv prices multipliers the way the real one was measured to on 2026-12-14
(`venues/deriv/README.md`): a commission of 0.045% of the position on R_75, the stop-out at the
whole stake, and stop-loss and take-profit amounts that include the commission.
"""

from __future__ import annotations

import asyncio

import pytest
from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.events import (
    OrderDenied,
    OrderFilled,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.strategies._exit import submit_protected
from till_infinity.utils import commission

from .fake_server import FakeDeriv, until
from .test_node_e2e import T0, UNDERLYING, Recorder, _drive

SPOT = 20_000.0  # what the order is priced at
ENTRY = 20_010.0  # the tick after purchase, where Deriv fills it
UNITS = 0.05  # $1,000 of R_75 at the spot
RATE = 0.00045  # R_75's commission, measured
LISTED = [50, 100, 200, 300, 500]


def multipliers(server: FakeDeriv) -> None:
    contracts = server._replies["proposal"]
    candles = server._replies["ticks_history"]

    def history(request: dict) -> dict:
        if request.get("style") == "ticks":
            # Deriv answers a tick history as msg_type "history", not "ticks_history".
            return {"msg_type": "history", "history": {"prices": [SPOT], "times": [T0]}}
        return candles(request) if callable(candles) else candles

    def proposal(request: dict) -> dict:
        if request.get("contract_type") not in ("MULTUP", "MULTDOWN"):
            return contracts(request) if callable(contracts) else contracts
        stake, m = request["amount"], request["multiplier"]
        c = round(RATE * stake * m, 2)
        limits = {
            "stake": {"min": "1.00", "max": "1000.00"},
            "stop_loss": {"min": f"{c + 0.01:.2f}", "max": f"{stake:.2f}"},
            "take_profit": {"min": "0.10", "max": "500.00"},
        }
        reply = {
            "proposal": {"id": f"P-{m}", "spot": SPOT, "commission": c, "validation_params": limits}
        }
        if request.get("subscribe"):
            reply["subscription"] = {"id": f"S-{m}"}
        return reply

    available = [{"contract_type": t, "multiplier_range": LISTED} for t in ("MULTUP", "MULTDOWN")]
    server.on("contracts_for", {"contracts_for": {"available": available}})
    server.on("ticks_history", history)
    server.on("proposal", proposal)
    server.on("buy", {"buy": {"contract_id": 555, "buy_price": 5.0, "transaction_id": 1}})
    server.on(
        "proposal_open_contract",
        {
            "proposal_open_contract": {"contract_id": 555, "is_sold": 0, "entry_spot": str(ENTRY)},
            "subscription": {"id": "poc"},
        },
    )
    server.on(
        "ticks",
        {
            "tick": {"symbol": "R_75", "quote": 20_050.0, "epoch": T0},
            "subscription": {"id": "ticks"},
        },
    )
    server.on("contract_update", {"contract_update": {}})


async def _ready(probe) -> None:
    """The instrument loaded, the account reported and the strategy running: Nautilus
    hands a strategy its events only once it runs, so an order sent sooner is handled
    but never heard back about."""
    await until(lambda: probe.cache.instrument(UNDERLYING) is not None, timeout=15.0)
    await until(lambda: probe.portfolio.account(UNDERLYING.venue) is not None, timeout=15.0)
    await until(lambda: probe.is_running, timeout=15.0)


def _multiplier_proposals(server: FakeDeriv) -> list[dict]:
    """The execution client's multiplier proposals; the data client's subscribe."""
    return [
        r
        for r in server.requests("proposal")
        if r.get("contract_type") in ("MULTUP", "MULTDOWN") and not r.get("subscribe")
    ]


def _protected_buy(probe, *, stop: float, target: float | None, units: float = UNITS):
    probe.instrument = probe.cache.instrument(UNDERLYING)
    qty = probe.instrument.make_qty(units)
    entry = probe.order_factory.market(UNDERLYING, OrderSide.BUY, qty)
    protect = submit_protected(probe, entry=entry, side=1, qty=qty, stop=stop, target=target)
    return entry, protect


def test_a_protected_buy_opens_the_largest_multiplier_that_holds_its_stop() -> None:
    """$1,000 of R_75 with a 0.4% stop is a $4 move plus the $0.45 commission: a $4.45
    stop loss. x500 ($2 stake) and x300 ($3.33) stop out before it; x200 ($5) is the
    largest that holds it, so it is bought. The target's $5 move less the commission is
    $4.55. The fill is at Deriv's entry tick, with the commission on it, and every
    proposal priced leaves R_75's commission rate in the cache for the cost state."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        entry, _ = _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        asked = _multiplier_proposals(server)
        assert [r["multiplier"] for r in asked] == [500, 300, 200, 200]
        bought = asked[-1]
        assert (bought["contract_type"], bought["amount"]) == ("MULTUP", 5.0)
        assert bought["limit_order"] == {"stop_loss": 4.45, "take_profit": 4.55}
        (fill,) = [e for e in probe.seen(OrderFilled) if e.client_order_id == entry.client_order_id]
        assert float(fill.last_px) == ENTRY
        assert float(fill.last_qty) == UNITS
        assert float(fill.commission) == pytest.approx(0.45)
        assert probe.seen(PositionOpened)[0].position_id.value.startswith("P-")
        assert commission.rate(probe.cache, UNDERLYING) == pytest.approx(RATE)

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_a_stop_trailed_into_profit_is_held_here_and_a_tick_through_it_sells() -> None:
    """Deriv's stop loss is a loss of at least $0.10, so a stop at 20,020 on an entry at
    20,010 cannot be held there: it is cleared at Deriv and watched on ticks here. A tick
    at 20,050 (the first, the control) leaves it; one at 20,015 sells. Deriv pays $5.50
    on the $5 stake, and the position's P&L is that $0.50, commission included."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        _, protect = _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        stop = probe.cache.order(protect.client_order_id)
        await until(lambda: stop.status == OrderStatus.ACCEPTED, timeout=5.0)
        probe.modify_order(stop, trigger_price=Price(20_020.0, 4))
        await until(lambda: float(stop.trigger_price) == 20_020.0, timeout=5.0)
        assert server.requests("contract_update")[-1]["limit_order"]["stop_loss"] is None
        await until(lambda: bool(server.requests("ticks")), timeout=5.0)
        assert server.requests("sell") == []

        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 5.5}})
        await server.push(
            {
                "msg_type": "tick",
                "tick": {"symbol": "R_75", "quote": 20_015.0, "epoch": T0 + 2},
                "subscription": {"id": "ticks"},
            }
        )
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert [r["sell"] for r in server.requests("sell")] == [555]
        assert stop.status == OrderStatus.FILLED
        assert [c["reason"] for c in probe.closed] == ["stop_loss"]
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(0.50, abs=0.01)

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_a_short_is_a_multdown_and_a_reduce_only_buy_closes_it_at_derivs_pnl() -> None:
    """With no stop the largest multiplier fits: x500, a $2 stake. Deriv pays $1 back, so
    the position loses $1, the $0.45 commission included, as Deriv's balance does."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        qty = Quantity(UNITS, 6)
        probe.submit_order(
            probe.order_factory.market(UNDERLYING, OrderSide.SELL, qty),
            position_id=PositionId("P-2"),
        )
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        bought = _multiplier_proposals(server)[-1]
        assert (bought["contract_type"], bought["multiplier"], bought["amount"]) == (
            "MULTDOWN",
            500,
            2.0,
        )
        assert "limit_order" not in bought

        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 1.0}})
        exit_ = probe.order_factory.market(UNDERLYING, OrderSide.BUY, qty, reduce_only=True)
        probe.submit_order(exit_, position_id=PositionId("P-2"))
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert [r["sell"] for r in server.requests("sell")] == [555]
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(-1.0, abs=0.01)

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_a_stop_past_every_stop_out_is_moved_inside_the_smallest_multiplier() -> None:
    """A resting entry is denied before anything is sent. A 5% stop is a $50.45 loss that
    every listed multiplier stops out before; rather than refuse it, the smallest
    multiplier is bought and the stop moved inside its stop-out, and the node's stop
    leg is told the new trigger, so the two agree."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        probe.instrument = probe.cache.instrument(UNDERLYING)
        qty = probe.instrument.make_qty(UNITS)
        resting = probe.order_factory.limit(
            UNDERLYING, OrderSide.BUY, qty, price=Price(19_990.0, 4)
        )
        probe.submit_order(resting)
        await until(lambda: bool(probe.seen(OrderDenied)), timeout=5.0)
        assert "no resting entry" in probe.seen(OrderDenied)[0].reason

        entry = probe.order_factory.market(UNDERLYING, OrderSide.BUY, qty)
        submit_protected(probe, entry=entry, side=1, qty=qty, stop=19_000.0)
        await until(lambda: bool(server.requests("buy")), timeout=10.0)
        assert [r.get("multiplier") for r in server.requests("proposal") if "limit_order" in r][
            -1
        ] == 50
        stop = next(o for o in probe.cache.orders() if o.order_type.name == "STOP_MARKET")
        await until(lambda: float(stop.trigger_price) > 19_000.0, timeout=5.0)
        assert float(stop.trigger_price) < 20_000.0

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_a_position_of_a_few_thousandths_of_a_unit_is_held_and_closed() -> None:
    """Found on the demo account: a $200 R_75 position is 0.004532 units, and its legs were
    reported at a cent's precision, as 0, which Nautilus refuses; the contract was bought
    and never tracked. At $90 every multiplier from x100 up needs a stake under Deriv's
    $1 minimum, so x50 ($1.81) is chosen, and the position opens, holds its stop and
    closes."""

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        _, protect = _protected_buy(probe, stop=19_920.0, target=None, units=0.004532)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        assert _multiplier_proposals(server)[-1]["multiplier"] == 50
        stop = probe.cache.order(protect.client_order_id)
        await until(lambda: stop.status == OrderStatus.ACCEPTED, timeout=5.0)
        assert float(stop.quantity) == 0.004532

        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 1.7}})
        (held,) = probe.cache.positions_open()
        probe.submit_order(
            probe.order_factory.market(UNDERLYING, OrderSide.SELL, held.quantity, reduce_only=True),
            position_id=held.id,
        )
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert [r["sell"] for r in server.requests("sell")] == [555]

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_standing_down_for_a_restart_leaves_the_position_and_its_stop_at_deriv() -> None:
    """A deploy stops every rule. `stand_down` sells nothing and leaves the stop leg
    resting, so Deriv keeps holding the stop loss while the node restarts. The control is
    what the rules did before, `close_all_positions`, which sold the contract on every
    deploy (`cancel_all_orders` is a no-op on this venue)."""
    from till_infinity.strategies._exit import stand_down

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        _, protect = _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        stop = probe.cache.order(protect.client_order_id)
        await until(lambda: stop.status == OrderStatus.ACCEPTED, timeout=5.0)

        assert stand_down(probe, UNDERLYING) == 0
        await asyncio.sleep(1.5)
        assert server.requests("sell") == []
        assert server.requests("contract_update") == []
        assert stop.status == OrderStatus.ACCEPTED
        assert probe.cache.positions_open()

        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 5.0}})
        probe.close_all_positions(UNDERLYING)
        await until(lambda: bool(server.requests("sell")), timeout=5.0)
        assert [r["sell"] for r in server.requests("sell")] == [555]

    _drive(body, strategy=Recorder(buy=False), setup=multipliers)


def test_a_cross_is_staked_in_usd_through_eurusds_price() -> None:
    """1,000 EURAUD is 1,000 euros: $1,075.60 at EURUSD 1.0756, whatever AUD trades at. The
    client asks Deriv for EURUSD's price and stakes that size over the multiplier; staking
    on EURAUD's own price would put AUD 1,655.80 up as if it were dollars."""
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.venues.deriv.multiplier import stake_for

    eurusd, euraud = 1.0756, 1.6558
    cross = InstrumentId.from_str("frxEURAUD.DERIV")

    def crosses(server: FakeDeriv) -> None:
        multipliers(server)
        listed = server._replies["active_symbols"]["active_symbols"]
        for name in ("frxEURAUD", "frxEURUSD"):
            listed.append(
                {"underlying_symbol": name, "market": "forex", "pip_size": 0.00001,
                 "exchange_is_open": 1, "is_trading_suspended": 0},
            )  # fmt: skip
        prices = {"frxEURAUD": euraud, "frxEURUSD": eurusd}
        before = server._replies["ticks_history"]

        def history(request: dict) -> dict:
            if request.get("style") == "ticks" and request["ticks_history"] in prices:
                price = prices[request["ticks_history"]]
                return {"msg_type": "history", "history": {"prices": [price], "times": [T0]}}
            return before(request)

        server.on("ticks_history", history)
        held = {"contract_id": 555, "is_sold": 0, "entry_spot": str(euraud)}
        server.on(
            "proposal_open_contract",
            {"proposal_open_contract": held, "subscription": {"id": "poc"}},
        )

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        await until(lambda: probe.cache.instrument(cross) is not None, timeout=10.0)
        probe.instrument = probe.cache.instrument(cross)
        qty = probe.instrument.make_qty(1_000)
        entry = probe.order_factory.market(cross, OrderSide.BUY, qty)
        submit_protected(probe, entry=entry, side=1, qty=qty, stop=euraud * 0.996)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        asked = [
            r["ticks_history"]
            for r in server.requests("ticks_history")
            if r.get("style") == "ticks"
        ]
        assert "frxEURUSD" in asked
        bought = _multiplier_proposals(server)[-1]
        assert bought["underlying_symbol"] == "frxEURAUD"
        assert bought["amount"] == stake_for(1_000 * eurusd, bought["multiplier"])

    _drive(body, strategy=Recorder(buy=False), setup=crosses)


def _position_check(listed: bool, state: dict | None = None):
    """Open a protected buy, let Deriv list the contract or not and answer a lookup of it
    with `state`, and run the engine's position check every second, as `tis` runs it every
    minute. No frame is pushed: the check sees the change before the stream does."""
    seen: dict = {}

    def setup(server: FakeDeriv) -> None:
        multipliers(server)
        server.on("profit_table", {"profit_table": {"transactions": []}})

    async def body(node, probe, server, issued) -> None:
        await _ready(probe)
        _protected_buy(probe, stop=19_920.0, target=20_100.0)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        held = {"contract_id": 555, "contract_type": "MULTUP", "underlying_symbol": "R_75"}
        server.on("portfolio", {"portfolio": {"contracts": [held] if listed else []}})
        if state is not None and "error" in state:
            server.on("proposal_open_contract", state)
        elif state is not None:
            lookup = {"contract_id": 555, **_BOUGHT, **state}
            server.on("proposal_open_contract", {"proposal_open_contract": lookup})
        orders = {o.client_order_id for o in probe.cache.orders()}
        await asyncio.sleep(4.0)
        seen["net"] = float(probe.portfolio.net_position(UNDERLYING))
        seen["invented"] = {o.client_order_id for o in probe.cache.orders()} - orders
        seen["pnl"] = [float(p.realized_pnl) for p in probe.cache.positions_closed()]

    engine = {
        "reconciliation": True,
        "position_check_interval_secs": 1.0,
        "position_check_threshold_ms": 500,
        # Production waits 10 s after start before its first check.
        "reconciliation_startup_delay_secs": 0.0,
    }
    _drive(body, strategy=Recorder(buy=False), setup=setup, engine=engine)
    return seen


_BOUGHT = {"contract_type": "MULTUP", "multiplier": 200, "buy_price": "5.00",
           "entry_spot": str(ENTRY), "commission": "0.45"}  # fmt: skip


def test_the_engines_position_check_keeps_a_multiplier_deriv_still_holds() -> None:
    """Found on the live node: the engine checks positions against the venue every minute,
    the venue reported no multiplier positions, so it invented a fill opening an opposite
    EXTERNAL position, booking the rule flat while Deriv still held the contract. Reported,
    the position stands and nothing is invented."""
    kept = _position_check(listed=True)
    assert kept == {"net": UNITS, "invented": set(), "pnl": []}


def test_a_contract_deriv_closed_before_the_stream_said_so_settles_at_derivs_price() -> None:
    """Found on tis: Deriv stopped a JD75 multiplier out, the minute's check ran before
    the close reached the stream, and the engine offset the rule's long with an invented
    EXTERNAL short at its entry price. The stop then closed the long and the short stayed,
    flagged every minute for days. The check now settles the contract at Deriv's $4.20 on
    the $5 stake, on the rule's own position, and invents nothing."""
    gone = _position_check(listed=False, state={"is_sold": 1, "sell_price": "4.20"})
    assert gone == {"net": 0.0, "invented": set(), "pnl": [pytest.approx(-0.80, abs=0.01)]}


def test_a_contract_missing_from_portfolio_that_deriv_still_holds_stays_open() -> None:
    """The control: `portfolio` leaves the contract out while a lookup says it is open.
    The position is reported as held, so nothing closes it and nothing is invented."""
    kept = _position_check(listed=False, state={"is_sold": 0, "is_expired": 0})
    assert kept == {"net": UNITS, "invented": set(), "pnl": []}


def test_a_contract_missing_from_portfolio_that_cannot_be_read_stays_open() -> None:
    """Neither listed nor readable is unknown, not closed: reported flat, the engine would
    invent the offset this check exists to prevent. The next minute asks again."""
    error = {"code": "InternalServerError", "message": "Sorry, an error occurred."}
    kept = _position_check(listed=False, state={"error": error})
    assert kept == {"net": UNITS, "invented": set(), "pnl": []}
