"""The account's kill switch: stop entries, then flatten, on a drawdown from equity's own peak.
Equity is the balances read once at the anchor, plus realised and floating P&L from positions
since, in USD, over every venue the node trades: a transfer moves neither, and no wallet is
read again after the anchor. Reset by hand only: `touch .data/account-reset` lifts it and
restarts the peak from the next readings; `touch .data/account-anchor` also re-reads the balances.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.enums import PriceType
from nautilus_trader.model.events import PositionClosed
from nautilus_trader.model.identifiers import InstrumentId, Venue
from nautilus_trader.model.instruments import CurrencyPair

from ..utils import env as shared_env
from ..utils import topics
from ..utils.record import note
from .basket import ask_close
from .caps import ENDPOINT, opening
from .room.halt import FLATTEN, STOP_ENTRIES

#: Where the switch is kept between restarts, in the store `DayGuard` uses.
STATE_KEY = "risk.account"
#: Counted at par with the dollar. Any other currency needs a priced `<coin>/<one of these>`.
DOLLARS = frozenset({"USD", "USDT", "USDC", "FDUSD"})
RANK = {"": 0, STOP_ENTRIES: 1, FLATTEN: 2}
#: Close keys remembered, so a close event seen twice is counted once.
KEPT_CLOSES = 1_000
#: Consecutive readings past a threshold before it trips, so one bad print cannot flatten.
CONFIRM = 2
#: A quote wider than this share of its mid is not a price: Bybit quotes any changed level.
MAX_SPREAD = 0.02
#: Quote currencies whose instruments also have their trades subscribed: the crypto venues.
STABLES = frozenset({"USDT", "USDC", "FDUSD"})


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
    anchored_at: int = 0
    realised: float = 0.0
    #: Open position id -> its realised P&L at the anchor, already inside `capital`.
    base: dict[str, float] = field(default_factory=dict)
    peak: float = 0.0
    stage: str = ""
    reading: str = ""
    closes: list[str] = field(default_factory=list)
    #: The latest close time among keys dropped from `closes`: a close at or before it may
    #: already be counted, so it is never folded again, whatever restarts in between.
    floor: int = 0
    #: Not kept: consecutive readings past each threshold, and the last reading.
    past: dict[str, int] = field(default_factory=dict)
    last: float | None = None

    def equity(self, open_pnl: float) -> float:
        return self.capital + self.realised + open_pnl

    def check(self, equity: float) -> str:
        """The stage this reading newly trips, or ""; a stage never falls back by itself. The
        peak rises only to a level two consecutive readings both reached."""
        if self.peak <= 0.0:
            if self.last is not None:
                self.peak = min(equity, self.last)
            self.last = equity
            return ""
        if self.last is not None:
            self.peak = max(self.peak, min(equity, self.last))
        self.last = equity
        lim = self.limits
        for stage, depth in ((FLATTEN, lim.flatten), (STOP_ENTRIES, lim.stop)):
            past = depth and equity <= self.peak * (1.0 - depth)
            self.past[stage] = self.past.get(stage, 0) + 1 if past else 0
        want = next((s for s in (FLATTEN, STOP_ENTRIES) if self.past[s] >= CONFIRM), "")
        if RANK[want] <= RANK[self.stage]:
            return ""
        self.stage = want
        self.reading = (
            f"equity {equity:.2f} is {1.0 - equity / self.peak:.2%} below its peak {self.peak:.2f}"
        )
        return want

    def hold(self, reading: str) -> bool:
        """Stop entries for a reason that is not a drawdown; False if already stopped."""
        if RANK[self.stage] >= RANK[STOP_ENTRIES]:
            return False
        self.stage, self.reading = STOP_ENTRIES, reading
        return True

    def close(self, key: str, position_id: str, pnl: float) -> bool:
        """Fold one closed position's realised P&L in, once per `key`."""
        if key in self.closes or _ts(key) <= self.floor:
            return False
        self.realised += pnl - self.base.pop(position_id, 0.0)
        kept = [*self.closes, key]
        for dropped in kept[:-KEPT_CLOSES]:
            self.floor = max(self.floor, _ts(dropped))
        self.closes = kept[-KEPT_CLOSES:]
        return True

    def anchor(self, capital: float, base: dict[str, float], at: int) -> None:
        """Equity starts again from these balances; the peak is set by the next reading."""
        self.capital, self.realised, self.base, self.peak = capital, 0.0, dict(base), 0.0
        self.anchored_at, self.last, self.past, self.floor = at, None, {}, 0

    def resume(self) -> str:
        """The hand reset: the trip lifts, and the peak restarts at the lower of the next two
        readings, as after an anchor. Returns the stage lifted."""
        lifted, self.stage, self.reading, self.peak = self.stage, "", "", 0.0
        self.last, self.past = None, {}
        return lifted

    def state(self) -> bytes:
        keep = ["capital", "anchored_at", "realised", "base", "peak", "stage", "reading"]
        keep += ["closes", "floor"]
        return json.dumps({k: getattr(self, k) for k in keep}).encode()

    def restore(self, raw: bytes | None) -> None:
        if not raw:
            return
        kept = json.loads(raw)
        self.capital = float(kept.get("capital") or 0.0)
        self.anchored_at = int(kept.get("anchored_at") or 0)
        self.realised = float(kept.get("realised") or 0.0)
        self.base = {str(k): float(v) for k, v in (kept.get("base") or {}).items()}
        self.peak = float(kept.get("peak") or 0.0)
        self.stage = str(kept.get("stage") or "")
        self.reading = str(kept.get("reading") or "")
        self.closes = [str(k) for k in kept.get("closes") or ()]
        self.floor = int(kept.get("floor") or 0)


def _ts(key: str) -> int:
    """The close time a `key_of` key carries."""
    return int(key.rpartition("@")[2] or 0)


def account_mark(cache: Any, instrument_id: Any) -> tuple[Any, int] | None:
    """The freshest of the last trade, the mid of a quote no wider than `MAX_SPREAD`, and the
    newest bar's close, with its `ts_event`; None if there is none."""
    found: list[tuple[Any, int]] = []
    trade = cache.trade_tick(instrument_id)
    if trade is not None:
        found.append((trade.price, int(trade.ts_event)))
    quote = cache.quote_tick(instrument_id)
    if quote is not None:
        bid, ask = float(quote.bid_price), float(quote.ask_price)
        if bid > 0.0 and ask >= bid and (ask - bid) <= MAX_SPREAD * 0.5 * (ask + bid):
            found.append((quote.extract_price(PriceType.MID), int(quote.ts_event)))
    bars = [cache.bar(t) for t in cache.bar_types(instrument_id=instrument_id)]
    bars = [b for b in bars if b is not None]
    if bars:
        newest = max(bars, key=lambda b: b.ts_event)
        found.append((newest.close, int(newest.ts_event)))
    return max(found, key=lambda m: m[1]) if found else None


def key_of(position_id: object, ts_closed: int) -> str:
    """One close, whether it arrives as an event or is found in the cache after a restart."""
    return f"{position_id}@{ts_closed}"


class AccountConfig(ActorConfig, frozen=True):
    """The venues whose accounts make the capital; the positions read are every open one."""

    venues: tuple[str, ...]
    limits: AccountLimits
    every_seconds: int = 10
    reset_flag: str = ".data/account-reset"
    anchor_flag: str = ".data/account-anchor"
    #: A position the flatten asked to close and still open is asked again after this long.
    reask_seconds: float = 600.0
    #: Positions unpriced this long, worth more than `unpriced_share` of capital at cost,
    #: stop entries until a hand reset: the switch cannot see that much of the account.
    fault_hold_s: float = 900.0
    unpriced_share: float = 0.02
    #: A venue with no account this long after start is left out of the capital.
    arm_grace_s: float = 300.0
    #: An error that persists is said again this often.
    nag_s: float = 600.0


class AccountGuard(Actor):
    """Read the account's equity on a timer, and trip, flatten and reset the `Switch`."""

    def __init__(self, config: AccountConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self.switch = Switch(config.limits)
        #: Trips, refusals, faults, close requests and resets, by name.
        self.counts: dict[str, int] = {}
        #: The positions the last reading could not price; empty while healthy.
        self.fault = ""
        #: Venues that had not reported an account when the switch armed without them.
        self.missing: tuple[str, ...] = ()
        self._store: Any = None
        #: Why the stored state could not be read; entries stay stopped while it is set.
        self._unread = ""
        self._asked: dict[str, int] = {}
        self._quoted: set[str] = set()
        self._marks: dict[str, float] = {}
        self._pairs: dict[str, list[Any]] = {}
        self._pairs_at = 0
        self._fault_since = 0
        self._started = 0
        self._said = ""
        self._nagged: dict[str, int] = {}
        self._anchor_skipped: list[str] = []
        #: The last fresh USD rate per currency, for sizing what can no longer be priced.
        self._last_rate: dict[str, float] = {}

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
        self._fold_closed()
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

    def _nag(self, key: str, line: str, now: int) -> None:
        """An error that persists, said when it starts and again every `nag_s`."""
        if now - self._nagged.get(key, -(10**30)) >= self.cfg.nag_s * 1e9:
            self._nagged[key] = now
            self.log.error(line)

    def on_position(self, event: object) -> None:
        self._held()
        if isinstance(event, PositionClosed):
            self._marks.pop(str(event.position_id), None)
            if self._fold(event.position_id, event.realized_pnl, int(event.ts_closed)):
                self._save()

    def _fold(self, position_id: object, pnl_money: Any, ts_closed: int) -> bool:
        anchored = self.switch.anchored_at
        if not self.switch.capital or self._unread or not anchored or ts_closed < anchored:
            return False
        pnl, _ = self._usd(pnl_money, self.clock.timestamp_ns())
        if pnl is None:
            self.log.error(
                f"account switch: {position_id} closed in {pnl_money}, which has no USD "
                f"price; its P&L is not counted"
            )
            pnl = 0.0
        return self.switch.close(key_of(position_id, ts_closed), str(position_id), pnl)

    def _fold_closed(self) -> None:
        """Closes the node missed while it was down: reconciliation emits them before this
        actor subscribes. Keyed as the events are, so none is counted twice."""
        folded = [
            self._fold(p.id, p.realized_pnl, int(p.ts_closed))
            for p in self.cache.positions_closed()
            if p.ts_closed
        ]
        if any(folded):
            self.log.warning(f"account switch: {sum(folded)} close(s) found since the last run")
            self._save()

    def _held(self) -> None:
        """Quotes, and trades on the crypto venues, for every open position's instrument."""
        held = {str(p.instrument_id) for p in self.cache.positions_open()}
        for name in sorted(held - self._quoted):
            self._quoted.add(name)
            instrument_id = InstrumentId.from_str(name)
            self.subscribe_quote_ticks(instrument_id)
            if self._crypto(instrument_id):
                self.subscribe_trade_ticks(instrument_id)
        for name in sorted(self._quoted - held):
            self._quoted.discard(name)
            instrument_id = InstrumentId.from_str(name)
            self.unsubscribe_quote_ticks(instrument_id)
            if self._crypto(instrument_id):
                self.unsubscribe_trade_ticks(instrument_id)

    def _crypto(self, instrument_id: Any) -> bool:
        quote = getattr(self.cache.instrument(instrument_id), "quote_currency", None)
        return quote is not None and quote.code in STABLES

    def look(self, event: object = None) -> None:  # noqa: ARG002
        """Judge the account, then act on a flatten in force, whatever this reading was."""
        now = self.clock.timestamp_ns()
        self._judge(now)
        if self.switch.stage == FLATTEN:
            self._flatten(now)

    def _judge(self, now: int) -> None:
        if self._unread and not self._reread(now):
            return
        if not self.switch.capital:
            why = self._anchor(now, strict=False)
            if why:
                self._count("fault")
                self._nag("arm", f"account switch not armed: {why}", now)
                return
            self._save()
        if self.missing:
            self._nag(
                "missing",
                f"account switch: no account for {', '.join(self.missing)}; "
                "its balance is not in the capital",
                now,
            )
        if Path(self.cfg.anchor_flag).exists():
            self._reset(now, Path(self.cfg.anchor_flag), anchor=True)
        elif Path(self.cfg.reset_flag).exists():
            self._reset(now, Path(self.cfg.reset_flag), anchor=False)
        open_pnl, unpriced, exposure = self._open_pnl(now)
        self._faulted(now, unpriced, exposure)
        peak = self.switch.peak
        stage = self.switch.check(self.switch.equity(open_pnl))
        if stage:
            self._trip(stage)
        if stage or self.switch.peak != peak:
            self._save()

    def _reread(self, now: int) -> bool:
        """While the state is unreadable: a hand reset starts afresh, else read it again."""
        if Path(self.cfg.anchor_flag).exists() or Path(self.cfg.reset_flag).exists():
            self.log.warning("account switch: reset by hand over unreadable state; re-anchoring")
            self._unread, self.switch = "", Switch(self.cfg.limits)
            try:
                Path(self.cfg.reset_flag).touch()
            except OSError as exc:
                self.log.error(f"account switch: could not mark the reset: {exc}")
            return True
        try:
            raw = self._store.load(STATE_KEY)
            fresh = Switch(self.cfg.limits)
            fresh.restore(raw)
        except Exception as exc:
            self._nag("unread", f"account switch: state unreadable, entries stopped: {exc}", now)
            return False
        self.switch, self._unread = fresh, ""
        self.log.warning("account switch: its state was read back")
        self._unanchored()
        self._fold_closed()
        return True

    def _faulted(self, now: int, unpriced: list[str], exposure: float) -> None:
        if not unpriced:
            if self.fault:
                self.fault, self._said, self._fault_since = "", "", 0
                self.log.info("account switch: every position is priced again")
            return
        self.fault = "; ".join(unpriced)
        self._fault_since = self._fault_since or now
        self._count("fault")
        self._once(f"account switch: valuing without a fresh price: {self.fault}")
        held_for = (now - self._fault_since) / 1e9
        share = exposure / self.switch.capital
        if held_for >= self.cfg.fault_hold_s and share > self.cfg.unpriced_share:
            why = f"{share:.1%} of capital unpriced for {held_for:.0f}s: {self.fault}"
            if self.switch.hold(why):
                self._count("fault_hold")
                self._announce(STOP_ENTRIES, f"account switch stop entries: {why}")
                self._save()

    def _trip(self, stage: str) -> None:
        self._count(stage.replace(" ", "_"))
        self._announce(stage, f"account switch {stage}: {self.switch.reading}")

    def _announce(self, stage: str, why: str) -> None:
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

    def _reset(self, now: int, flag: Path, anchor: bool) -> None:
        if anchor:
            why = self._anchor(now, strict=now - self._started > self.cfg.limits.stale_s * 1e9)
            if why:
                self._nag("anchor", f"account switch: anchor refused, {why}; restart", now)
                return
        open_pnl, unpriced, _ = self._open_pnl(now)
        equity = self.switch.equity(open_pnl)
        lifted = self.switch.resume()
        try:
            flag.unlink(missing_ok=True)
            Path(self.cfg.reset_flag).unlink(missing_ok=True)
        except OSError as exc:
            self.log.error(f"account switch: could not remove {flag}: {exc}")
        self._asked.clear()
        self._fault_since = 0
        self._count("reset")
        self._said = ""
        self.log.warning(
            f"account switch: reset by hand, lifted {lifted or 'nothing'} at equity "
            f"{equity:.2f}; the next two readings set the peak"
            + (f"; unpriced: {'; '.join(unpriced)}" if unpriced else "")
        )
        self._save()

    def _anchor(self, now: int, strict: bool) -> str:
        """Read capital from the venues' balances; why it cannot, or "". `strict` is a hand
        re-anchor, which needs every reading fresh; at start one taken at connect will do."""
        limit = int(self.cfg.limits.stale_s * 1e9)
        accounts, missing = [], []
        for venue in self.cfg.venues:
            account = self.portfolio.account(Venue(venue))
            if account is None:
                missing.append(venue)
                continue
            at = int(getattr(account.last_event, "ts_event", 0) or 0)
            if now - at > limit and (strict or at < self._started - limit):
                return f"{venue}'s account was read {(now - at) / 1e9:.0f}s ago"
            accounts.append((venue, account))
        waited = now - self._started >= self.cfg.arm_grace_s * 1e9
        if missing and (strict or not waited or not accounts):
            return f"no account for {', '.join(missing)} yet"
        capital, held, skipped, base = 0.0, set(), [], {}
        for position in self.cache.positions_open():
            realised, _ = self._usd(position.realized_pnl, now)
            base[str(position.id)] = realised or 0.0
            instrument = self.cache.instrument(position.instrument_id)
            if not isinstance(instrument, CurrencyPair):
                continue
            held.add((position.instrument_id.venue.value, instrument.base_currency.code))
            value = self._rate(instrument.quote_currency.code, now)
            if value is None:
                skipped.append(f"cost of {position.id} in {instrument.quote_currency.code}")
                continue
            capital += float(position.quantity) * float(position.avg_px_open) * value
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
        self.switch.anchor(capital, base, now)
        self._anchor_skipped = skipped
        self._marks.clear()
        self.missing = tuple(missing)
        self.log.warning(
            f"account switch: anchored at {capital:.2f} USD"
            + (f"; not counted, no USD price: {', '.join(skipped)}" if skipped else "")
        )
        if missing:
            self._nag("missing", f"account switch armed without {', '.join(missing)}", now)
        return ""

    def _open_pnl(self, now: int) -> tuple[float, list[str], float]:
        """Realised and floating P&L of the open positions since the anchor; the positions
        with no fresh price, each valued at its last fresh mark or else at cost; and their
        notional at cost in USD."""
        total, unpriced, exposure = 0.0, [], 0.0
        limit = self.cfg.limits.stale_s * 1e9
        for position in self.cache.positions_open():
            pid = str(position.id)
            base = self.switch.base.get(pid, 0.0)
            mark = account_mark(self.cache, position.instrument_id)
            if mark is not None and now - mark[1] <= limit:
                floating, _ = self._usd(position.unrealized_pnl(mark[0]), now)
                realised, _ = self._usd(position.realized_pnl, now)
                if floating is not None and realised is not None:
                    self._marks[pid] = floating + realised - base
                    total += self._marks[pid]
                    continue
            if pid in self._marks:
                total += self._marks[pid]
                unpriced.append(f"{position.instrument_id} at its last mark")
            else:
                realised, _ = self._usd(position.realized_pnl, now)
                total += (realised or 0.0) - base
                unpriced.append(f"{position.instrument_id} at cost")
            cost = float(position.quantity) * float(position.avg_px_open)
            instrument = self.cache.instrument(position.instrument_id)
            quote = getattr(instrument, "quote_currency", None)
            code = quote.code if quote is not None else ""
            rate = self._rate(code, now) if code else None
            rate = rate if rate is not None else self._last_rate.get(code)
            if rate is None:
                unpriced.append(f"{position.instrument_id} has no USD rate for {code or '?'}")
                exposure = math.inf
            else:
                exposure += cost * rate
        return total, unpriced, exposure

    def _usd(self, money: Any, now: int) -> tuple[float | None, str]:
        if money is None:
            return 0.0, ""
        rate = self._rate(money.currency.code, now)
        if rate is None:
            return None, f"no fresh USD price for {money.currency.code}"
        return float(money.as_double()) * rate, ""

    def _rate(self, code: str, now: int) -> float | None:
        """USD per unit of `code`: 1 for a dollar, else the freshest `<code>/<dollar>` price.
        The pairs are found once and again every `nag_s`, not on every look."""
        if code in DOLLARS:
            return 1.0
        if not self._pairs_at or now - self._pairs_at >= self.cfg.nag_s * 1e9:
            self._pairs, self._pairs_at = {}, now
            for instrument in self.cache.instruments():
                base = getattr(instrument, "base_currency", None)
                quote = getattr(instrument, "quote_currency", None)
                if base is not None and quote is not None and quote.code in DOLLARS:
                    self._pairs.setdefault(base.code, []).append(instrument.id)
        marks = [account_mark(self.cache, i) for i in self._pairs.get(code, ())]
        fresh = [m for m in marks if m is not None and now - m[1] <= self.cfg.limits.stale_s * 1e9]
        if not fresh:
            return None
        self._last_rate[code] = float(max(fresh, key=lambda m: m[1])[0])
        return self._last_rate[code]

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
        if self._store is None or self._unread:
            return
        try:
            self._store.add(STATE_KEY, self.switch.state(), kind="risk")
        except Exception as exc:
            self.log.error(f"account switch: could not persist its state: {exc}")

    def _restore(self) -> None:
        """An unreadable state stops entries and is never saved over until read or reset."""
        if self._store is None:
            return
        try:
            self.switch.restore(self._store.load(STATE_KEY))
        except Exception as exc:
            self._unread = str(exc) or type(exc).__name__
            self.switch = Switch(self.cfg.limits)
            self.switch.hold(f"its stored state could not be read: {self._unread}")
            self._count("unread")
            self.log.error(f"account switch: state unreadable, entries stopped: {self._unread}")
            return
        self._unanchored()

    def _unanchored(self) -> None:
        """A kept state with capital and no anchor time cannot bound a back-fill of closes."""
        if self.switch.capital and not self.switch.anchored_at:
            why = "its state has no anchor time; touch the anchor flag to re-anchor"
            self.switch.hold(why)
            self.log.error(f"account switch: {why}; closes are not back-filled, entries stopped")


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
            opens = opening(self.cache, orders, command.position_id, self.hedging)
        except Exception as exc:
            return f"{why} (could not tell whether it opens: {exc})"
        return why if opens else ""
