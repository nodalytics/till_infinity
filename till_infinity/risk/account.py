"""The account's kill switch: stop entries, then flatten, on a drawdown from equity's own peak.
Equity is the balances read once at the anchor, plus realised and floating P&L from positions
since, in USD, over every venue the node trades: a transfer moves neither, and no wallet is
read again after the anchor. Reset by hand only: `touch .data/account-reset` lifts it and
restarts the peak at current equity; `echo anchor > .data/account-reset` also re-reads balances.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.events import PositionClosed
from nautilus_trader.model.identifiers import InstrumentId, Venue
from nautilus_trader.model.instruments import CurrencyPair

from ..utils import env as shared_env
from ..utils import topics
from ..utils.record import note
from .basket import ask_close, last_mark
from .caps import ENDPOINT, opens
from .room.halt import FLATTEN, STOP_ENTRIES

#: Where the switch is kept between restarts, in the store `DayGuard` uses.
STATE_KEY = "risk.account"
#: Counted at par with the dollar. Any other currency needs a priced `<coin>/<one of these>`.
DOLLARS = frozenset({"USD", "USDT", "USDC", "FDUSD"})
RANK = {"": 0, STOP_ENTRIES: 1, FLATTEN: 2}
#: Close keys remembered, so a close event seen twice is counted once.
KEPT_CLOSES = 1_000


def _float(name: str, default: float) -> float:
    raw = shared_env.env(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name}={raw}: not a number") from None


@dataclass(frozen=True, slots=True)
class AccountLimits:
    """Drawdowns are fractions of the peak; 0 is off. Refused at start if out of order."""

    stop: float = 0.0
    flatten: float = 0.0
    #: A price or an account reading older than this is a fault, never a trip.
    stale_s: float = 300.0

    def __post_init__(self) -> None:
        for name, value in (
            ("TRADING_ACCOUNT_STOP_DRAWDOWN", self.stop),
            ("TRADING_ACCOUNT_FLATTEN_DRAWDOWN", self.flatten),
        ):
            if not 0.0 <= value < 1.0:
                raise ValueError(f"{name}={value:g}: a fraction of the peak in [0, 1)")
        if self.stop and self.flatten and self.flatten <= self.stop:
            raise ValueError(
                f"TRADING_ACCOUNT_FLATTEN_DRAWDOWN={self.flatten:g} must be deeper than "
                f"TRADING_ACCOUNT_STOP_DRAWDOWN={self.stop:g}"
            )
        if self.stale_s <= 0.0:
            raise ValueError(f"stale_s={self.stale_s:g}: must be positive")

    @property
    def on(self) -> bool:
        return self.stop > 0.0 or self.flatten > 0.0


def limits() -> AccountLimits:
    """Read once at build; a bad value raises, so the node refuses to start on it."""
    return AccountLimits(
        stop=_float("TRADING_ACCOUNT_STOP_DRAWDOWN", 0.0),
        flatten=_float("TRADING_ACCOUNT_FLATTEN_DRAWDOWN", 0.0),
    )


@dataclass(slots=True)
class Switch:
    """The switch's arithmetic and state, in USD. `capital` 0 is not yet anchored."""

    limits: AccountLimits
    capital: float = 0.0
    realised: float = 0.0
    #: Open position id -> its realised P&L at the anchor, already inside `capital`.
    base: dict[str, float] = field(default_factory=dict)
    peak: float = 0.0
    stage: str = ""
    reading: str = ""
    closes: list[str] = field(default_factory=list)

    def equity(self, open_pnl: float) -> float:
        return self.capital + self.realised + open_pnl

    def check(self, equity: float) -> str:
        """The stage this reading newly trips, or ""; a stage never falls back by itself."""
        self.peak = max(self.peak, equity)
        if self.peak <= 0.0:
            return ""
        lim = self.limits
        want = ""
        if lim.flatten and equity <= self.peak * (1.0 - lim.flatten):
            want = FLATTEN
        elif lim.stop and equity <= self.peak * (1.0 - lim.stop):
            want = STOP_ENTRIES
        if RANK[want] <= RANK[self.stage]:
            return ""
        self.stage = want
        self.reading = (
            f"equity {equity:.2f} is {1.0 - equity / self.peak:.2%} below its peak {self.peak:.2f}"
        )
        return want

    def close(self, key: str, position_id: str, pnl: float) -> bool:
        """Fold one closed position's realised P&L in, once per `key`."""
        if key in self.closes:
            return False
        self.realised += pnl - self.base.pop(position_id, 0.0)
        self.closes = [*self.closes, key][-KEPT_CLOSES:]
        return True

    def anchor(self, capital: float, base: dict[str, float]) -> None:
        """Equity starts again from these balances; the peak is set by the next reading."""
        self.capital, self.realised, self.base, self.peak = capital, 0.0, dict(base), 0.0

    def resume(self, equity: float) -> str:
        """The hand reset: the trip lifts and the peak restarts at `equity`; the stage lifted."""
        lifted, self.stage, self.reading, self.peak = self.stage, "", "", equity
        return lifted

    def state(self) -> bytes:
        keep = ("capital", "realised", "base", "peak", "stage", "reading", "closes")
        return json.dumps({k: getattr(self, k) for k in keep}).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.capital = float(kept.get("capital") or 0.0)
        self.realised = float(kept.get("realised") or 0.0)
        self.base = {str(k): float(v) for k, v in (kept.get("base") or {}).items()}
        self.peak = float(kept.get("peak") or 0.0)
        self.stage = str(kept.get("stage") or "")
        self.reading = str(kept.get("reading") or "")
        self.closes = [str(k) for k in kept.get("closes") or ()]


class AccountConfig(ActorConfig, frozen=True):
    """The venues whose accounts make the capital; the positions read are every open one."""

    venues: tuple[str, ...]
    limits: AccountLimits
    every_seconds: int = 10
    reset_flag: str = ".data/account-reset"
    #: A position the flatten asked to close and still open is asked again after this long.
    reask_seconds: float = 600.0


class AccountGuard(Actor):
    """Read the account's equity on a timer, and trip, flatten and reset the `Switch`."""

    def __init__(self, config: AccountConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self.switch = Switch(config.limits)
        #: Trips, refusals, faults, close requests and resets, by name.
        self.counts: dict[str, int] = {}
        #: Why the last reading was not used; empty while healthy.
        self.fault = ""
        self._store: Any = None
        self._asked: dict[str, int] = {}
        self._quoted: set[str] = set()
        self._started = 0
        self._said = ""

    def bind(self, risk_engine: Any, store: Any = None) -> None:  # noqa: ARG002
        """The store the state is kept in; `AccountGate` holds the engine."""
        self._store = store

    @property
    def persisted(self) -> bool:
        return self._store is not None

    def on_start(self) -> None:
        self._started = self.clock.timestamp_ns()
        self._restore()
        self.msgbus.subscribe(topic="events.position.*", handler=self.on_position)
        self._held()
        lim = self.cfg.limits
        self.log.info(
            f"account switch: stop entries at {lim.stop:.1%}, flatten at {lim.flatten:.1%} "
            f"below the peak, over {', '.join(self.cfg.venues)}"
        )
        if self.switch.stage:
            self.log.error(
                f"account switch: carried trip, {self.switch.stage}: {self.switch.reading}"
            )
        self.clock.set_timer(
            name="account", interval=timedelta(seconds=self.cfg.every_seconds), callback=self.look
        )

    def _count(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n

    def _once(self, line: str, error: bool = False) -> None:
        """Say a fault when it starts or changes, not on every look."""
        if line != self._said:
            self._said = line
            (self.log.error if error else self.log.warning)(line)

    def on_position(self, event: object) -> None:
        self._held()
        if not isinstance(event, PositionClosed) or not self.switch.capital:
            return
        pnl, _ = self._usd(event.realized_pnl, self.clock.timestamp_ns())
        if pnl is None:
            self.log.error(
                f"account switch: {event.position_id} closed in {event.realized_pnl}, "
                f"which has no USD price; its P&L is not counted"
            )
            pnl = 0.0
        key = f"{event.position_id}@{event.ts_event}"
        if self.switch.close(key, str(event.position_id), pnl):
            self._save()

    def _held(self) -> None:
        """Quotes for every open position's instrument, so its floating P&L is fresh."""
        held = {str(p.instrument_id) for p in self.cache.positions_open()}
        for name in sorted(held - self._quoted):
            self._quoted.add(name)
            self.subscribe_quote_ticks(InstrumentId.from_str(name))
        for name in sorted(self._quoted - held):
            self._quoted.discard(name)
            self.unsubscribe_quote_ticks(InstrumentId.from_str(name))

    def look(self, event: object = None) -> None:  # noqa: ARG002
        """Judge the account, then act on a flatten in force, whatever this reading was."""
        now = self.clock.timestamp_ns()
        self._judge(now)
        if self.switch.stage == FLATTEN:
            self._flatten(now)

    def _judge(self, now: int) -> None:
        if not self.switch.capital:
            why = self._anchor(now, strict=False)
            if why:
                self.fault = f"not armed: {why}"
                self._count("fault")
                self._once(f"account switch {self.fault}", error=True)
                return
            self._save()
        if Path(self.cfg.reset_flag).exists():
            self._reset(now)
        open_pnl, faults = self._open_pnl(now)
        if faults:
            self.fault = "; ".join(faults)
            self._count("fault")
            self._once(f"account switch: fault reading, not judged: {self.fault}")
            return
        if self.fault:
            self.fault = ""
            self._said = ""
            self.log.info("account switch: readings are fresh again")
        peak = self.switch.peak
        stage = self.switch.check(self.switch.equity(open_pnl))
        if stage:
            self._trip(stage)
        if stage or self.switch.peak != peak:
            self._save()

    def _trip(self, stage: str) -> None:
        self._count(stage.replace(" ", "_"))
        why = f"account switch {stage}: {self.switch.reading}"
        self.log.error(why)
        note(
            self,
            kind="book",
            title=f"account switch: {stage}",
            rationale=why,
            context={"rule": "account", "stage": stage, "peak": round(self.switch.peak, 2)},
        )
        topics.publish(
            self,
            topics.ALERTS,
            topics.alert(
                shape="account.switch",
                title=f"Account switch: {stage}",
                body=why,
                source="risk",
                level="critical",
            ),
        )

    def _flatten(self, now: int) -> None:
        """Ask the sweeper to close every open position, once, and again after `reask_seconds`."""
        wait = int(self.cfg.reask_seconds * 1e9)
        for position in self.cache.positions_open():
            pid = str(position.id)
            if pid in self._asked and now - self._asked[pid] < wait:
                continue
            self._asked[pid] = now
            self._count("close_asked")
            ask_close(self, position, f"account switch: {self.switch.reading}", gate="account")

    def _reset(self, now: int) -> None:
        flag = Path(self.cfg.reset_flag)
        try:
            wanted = flag.read_text().strip().lower()
        except OSError as exc:
            self._once(f"account switch: cannot read {flag}: {exc}", error=True)
            return
        _, faults = self._open_pnl(now)
        if faults:
            self._once(f"account switch: reset waits for a fresh reading: {'; '.join(faults)}")
            return
        if wanted == "anchor":
            why = self._anchor(now, strict=now - self._started > self.cfg.limits.stale_s * 1e9)
            if why:
                self._once(f"account switch: anchor refused, {why}; restart to re-read", error=True)
                return
        open_pnl, _ = self._open_pnl(now)
        lifted = self.switch.resume(self.switch.equity(open_pnl))
        flag.unlink(missing_ok=True)
        self._asked.clear()
        self._count("reset")
        self._said = ""
        self.log.warning(
            f"account switch: reset by hand, lifted {lifted or 'nothing'}; "
            f"the peak restarts at {self.switch.peak:.2f}"
        )
        self._save()

    def _anchor(self, now: int, strict: bool) -> str:
        """Read capital from the venues' balances; why it cannot, or "". `strict` is a hand
        re-anchor, which needs every reading fresh; at start one taken at connect will do."""
        limit = int(self.cfg.limits.stale_s * 1e9)
        accounts = []
        for venue in self.cfg.venues:
            account = self.portfolio.account(Venue(venue))
            if account is None:
                return f"no account for {venue} yet"
            at = int(getattr(account.last_event, "ts_event", 0) or 0)
            if now - at > limit and (strict or at < self._started - limit):
                return f"{venue}'s account was read {(now - at) / 1e9:.0f}s ago"
            accounts.append((venue, account))
        capital, held, skipped, base = 0.0, set(), [], {}
        for position in self.cache.positions_open():
            realised, _ = self._usd(position.realized_pnl, now)
            base[str(position.id)] = realised or 0.0
            instrument = self.cache.instrument(position.instrument_id)
            if not isinstance(instrument, CurrencyPair):
                continue
            held.add((position.instrument_id.venue.value, instrument.base_currency.code))
            cost = float(position.quantity) * float(position.avg_px_open)
            value = self._rate(instrument.quote_currency.code, now)
            capital += cost * value if value is not None else 0.0
        for venue, account in accounts:
            for currency, money in (account.balances_total() or {}).items():
                if (venue, currency.code) in held:
                    continue
                value = self._rate(currency.code, now)
                if value is None:
                    skipped.append(f"{money} on {venue}")
                    continue
                capital += float(money.as_double()) * value
        if capital <= 0.0:
            return "the balances sum to nothing in USD"
        self.switch.anchor(capital, base)
        self.log.warning(
            f"account switch: anchored at {capital:.2f} USD"
            + (f"; not counted, no USD price: {', '.join(skipped)}" if skipped else "")
        )
        return ""

    def _open_pnl(self, now: int) -> tuple[float, list[str]]:
        """Realised and floating P&L of the open positions since the anchor, and the faults."""
        total, faults = 0.0, []
        limit = self.cfg.limits.stale_s * 1e9
        for position in self.cache.positions_open():
            mark = last_mark(self.cache, position.instrument_id)
            if mark is None:
                faults.append(f"{position.instrument_id} has no price")
                continue
            price, at = mark
            if now - at > limit:
                faults.append(f"{position.instrument_id} priced {(now - at) / 1e9:.0f}s ago")
                continue
            floating, f_fault = self._usd(position.unrealized_pnl(price), now)
            realised, r_fault = self._usd(position.realized_pnl, now)
            if floating is None or realised is None:
                faults.append(f"{position.instrument_id}: {f_fault or r_fault}")
                continue
            total += floating + realised - self.switch.base.get(str(position.id), 0.0)
        return total, faults

    def _usd(self, money: Any, now: int) -> tuple[float | None, str]:
        if money is None:
            return 0.0, ""
        rate = self._rate(money.currency.code, now)
        if rate is None:
            return None, f"no fresh USD price for {money.currency.code}"
        return float(money.as_double()) * rate, ""

    def _rate(self, code: str, now: int) -> float | None:
        """USD per unit of `code`: 1 for a dollar, else the freshest `<code>/<dollar>` price."""
        if code in DOLLARS:
            return 1.0
        best: tuple[float, int] | None = None
        for instrument in self.cache.instruments():
            base = getattr(instrument, "base_currency", None)
            quote = getattr(instrument, "quote_currency", None)
            if base is None or quote is None or base.code != code or quote.code not in DOLLARS:
                continue
            mark = last_mark(self.cache, instrument.id)
            if mark is not None and (best is None or mark[1] > best[1]):
                best = (float(mark[0]), mark[1])  # type: ignore[arg-type]
        if best is None or now - best[1] > self.cfg.limits.stale_s * 1e9:
            return None
        return best[0]

    def refused(self, command: Any, why: str) -> None:
        """Count and record an entry the gate refused, as `_record.refusal` does for a rule."""
        self._count("refused")
        rule = str(command.strategy_id).split("-", 1)[0]
        self.log.warning(f"account switch refused an entry from {command.strategy_id}: {why}")
        note(
            self,
            kind="refusal",
            title=f"{rule} declined",
            rationale=why,
            context={"rule": rule, "why": why, "gate": "account"},
        )

    def _save(self) -> None:
        if self._store is None:
            return
        try:
            self._store.add(STATE_KEY, self.switch.state(), kind="risk")
        except Exception as exc:
            self.log.error(f"account switch: could not persist its state: {exc}")

    def _restore(self) -> None:
        if self._store is None:
            return
        try:
            self.switch.restore(self._store.load(STATE_KEY))
        except Exception as exc:
            self.log.error(f"account switch: could not read its state back: {exc}")


class AccountGate:
    """In front of the `RiskEngine` endpoint: while the switch is tripped, an order that would
    open is denied there, and one that only reduces passes. `REDUCING` is not enough: the
    engine admits an order on an instrument held flat in that state."""

    def __init__(self, guard: AccountGuard, cache: Any, hedging: frozenset[str] = frozenset()):
        self.guard, self.cache, self.hedging = guard, cache, hedging
        self._engine: Any = None
        self._inner: Any = None

    def install(self, msgbus: Any, risk_engine: Any, inner: Any = None) -> None:
        """Take the endpoint from `inner`, the handler now on it, and pass to it."""
        self._inner = inner if inner is not None else risk_engine.execute
        msgbus.deregister(ENDPOINT, self._inner)
        msgbus.register(ENDPOINT, self)
        self._engine = risk_engine

    def __call__(self, command: Any) -> None:
        why = self.refusal(command)
        if why:
            self._engine._deny_command(command, why)
            self.guard.refused(command, why)
            return
        self._inner(command)

    def refusal(self, command: Any) -> str:
        """Why this command may not go, or "". Tripped and unreadable is refused."""
        switch = self.guard.switch
        if not switch.stage:
            return ""
        if isinstance(command, SubmitOrder):
            orders = [command.order]
        elif isinstance(command, SubmitOrderList):
            orders = list(command.order_list.orders)
        else:
            return ""
        why = f"account switch, {switch.stage}: {switch.reading}"
        try:
            opening = any(opens(self.cache, o, command.position_id, self.hedging) for o in orders)
        except Exception as exc:
            return f"{why} (could not tell whether it opens: {exc})"
        return why if opening else ""
