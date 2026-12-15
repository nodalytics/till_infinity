"""A Deriv contract as a Nautilus instrument: what a strategy orders, and what its position is in.

A spec string names one tradeable shape:

    R_75:CALL:5m                  rise, five minutes
    R_75:ONETOUCH:5m:+1.5         touch a barrier 1.5 above entry
    R_75:EXPIRYRANGE:1h:+2:-2     end between two barriers
    R_75:MULTUP:x100              multiplier, no expiry

A fixed-payout contract is a `BinaryOption` priced per unit of payout, so its
price is the proposal's `ask_price / payout` and a won contract settles at 1.
Anything else is a `Cfd` priced per unit of stake, so it opens at 1 and settles
at `sold_for / stake`. Either way a position's P&L is `sold_for - buy_price`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from nautilus_trader.model.enums import AssetClass
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import BinaryOption, Cfd
from nautilus_trader.model.objects import Currency, Price, Quantity

from till_infinity.venues.deriv.common.enums import DerivContractType
from till_infinity.venues.deriv.common.symbol import INSTRUMENT_FIELD

#: Contracts with a fixed payout: won pays `payout`, lost pays nothing.
FIXED_PAYOUT: frozenset[str] = frozenset(
    {
        "CALL", "PUT", "CALLE", "PUTE", "HIGHER", "LOWER", "ONETOUCH", "NOTOUCH",
        "DIGITMATCH", "DIGITDIFF", "DIGITEVEN", "DIGITODD", "DIGITOVER", "DIGITUNDER",
        "EXPIRYRANGE", "EXPIRYMISS", "EXPIRYRANGEE", "EXPIRYMISSE", "RANGE", "UPORDOWN",
        "ASIANU", "ASIAND",
        "RESETCALL", "RESETPUT", "TICKHIGH", "TICKLOW", "RUNHIGH", "RUNLOW",
    },
)  # fmt: skip

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86_400}
PRICE_PRECISION = 4
SIZE_PRECISION = 2


#: The contract that pays exactly when this one does not: owning it is the short of this
#: one, which Deriv offers no other way. A tie (finishing on the barrier) pays neither a
#: CALL nor a PUT, so where ties happen the complement is the "or equal" contract.
COMPLEMENT: dict[str, str] = {
    "CALL": "PUTE", "PUTE": "CALL", "CALLE": "PUT", "PUT": "CALLE",
    "ONETOUCH": "NOTOUCH", "NOTOUCH": "ONETOUCH",
    "EXPIRYRANGE": "EXPIRYMISSE", "EXPIRYMISSE": "EXPIRYRANGE",
    "EXPIRYRANGEE": "EXPIRYMISS", "EXPIRYMISS": "EXPIRYRANGEE",
    "RANGE": "UPORDOWN", "UPORDOWN": "RANGE",
    "HIGHER": "LOWER", "LOWER": "HIGHER",
}  # fmt: skip
#: Where a tie cannot happen in practice the plain opposite stands in: not every symbol
#: lists the "or equal" contracts (gold lists only CALL and PUT).
_TIELESS: dict[str, str] = {"PUTE": "PUT", "CALLE": "CALL", "EXPIRYMISSE": "EXPIRYMISS"}
#: Step indices move a fixed step a second, so a contract can finish on its barrier
#: (4.6% of 5-minute rise/falls); everywhere else the price is effectively continuous.
_TIES = ("stpRNG",)


#: Deriv refuses a barrier on a rise/fall ("Invalid barrier", every market): a barrier
#: contract is HIGHER/LOWER, which pay on the same finish as CALL/PUT against it.
_BARRIERED = {"CALL": "HIGHER", "PUT": "LOWER"}


def _encode(barrier: str) -> str:
    return barrier.replace("-", "m").replace("+", "p").replace(".", "d")


@dataclass(frozen=True, slots=True)
class ContractSpec:
    underlying: str
    contract_type: str
    duration: int | None = None
    duration_unit: str | None = None
    barrier: str | None = None
    barrier2: str | None = None
    multiplier: int | None = None
    growth_rate: float | None = None

    @classmethod
    def parse(cls, text: str) -> ContractSpec:
        """`UNDERLYING:TYPE:TERM[:BARRIER[:BARRIER2]]`; TERM is `5m`, `10t`, `x100` or `g0.02`."""
        parts = [p.strip() for p in text.split(":")]
        if len(parts) < 3:
            raise ValueError(f"Deriv contract spec {text!r} needs UNDERLYING:TYPE:TERM")
        underlying, kind, term, *barriers = parts
        kind = kind.upper()
        DerivContractType(kind)
        if len(barriers) > 2:
            raise ValueError(f"Deriv contract spec {text!r} has more than two barriers")
        fields: dict[str, Any] = {"underlying": underlying, "contract_type": kind}
        if term.startswith("x"):
            fields["multiplier"] = int(term[1:])
        elif term.startswith("g"):
            fields["growth_rate"] = float(term[1:])
        else:
            unit = term[-1].lower()
            if unit not in (*_UNIT_SECONDS, "t"):
                raise ValueError(f"Deriv contract spec {text!r}: unknown duration unit {unit!r}")
            fields["duration"] = int(term[:-1])
            fields["duration_unit"] = unit
        if barriers:
            if kind in ("CALLE", "PUTE"):
                raise ValueError(
                    f"Deriv contract spec {text!r}: Deriv refuses a barrier on {kind}; "
                    "use HIGHER or LOWER"
                )
            kind = _BARRIERED.get(kind, kind)
            fields["contract_type"] = kind
            fields["barrier"] = barriers[0]
        if len(barriers) == 2:
            fields["barrier2"] = barriers[1]
        spec = cls(**fields)
        if spec.fixed_payout and spec.duration is None:
            raise ValueError(f"Deriv contract spec {text!r}: a {kind} needs a duration")
        return spec

    def __str__(self) -> str:
        if self.multiplier is not None:
            term = f"x{self.multiplier}"
        elif self.growth_rate is not None:
            term = f"g{self.growth_rate:g}"
        else:
            term = f"{self.duration}{self.duration_unit}"
        tail = [b for b in (self.barrier, self.barrier2) if b is not None]
        return ":".join([self.underlying, self.contract_type, term, *tail])

    @property
    def fixed_payout(self) -> bool:
        return self.contract_type in FIXED_PAYOUT

    def complement(self) -> ContractSpec | None:
        """The contract to buy to be short this one, or None if it has none here."""
        kind = COMPLEMENT.get(self.contract_type)
        if kind is None:
            return None
        if not self.underlying.startswith(_TIES):
            kind = _TIELESS.get(kind, kind)
        return replace(self, contract_type=kind)

    @property
    def seconds(self) -> int | None:
        """The term in seconds, or None for a tick count or an open-ended contract."""
        if self.duration is None or self.duration_unit not in _UNIT_SECONDS:
            return None
        return self.duration * _UNIT_SECONDS[self.duration_unit]

    def instrument_id(self, venue: Venue) -> InstrumentId:
        name = str(self).replace(":", "-")
        for barrier in (self.barrier, self.barrier2):
            if barrier is not None:
                name = name.replace(f"-{barrier}", f"-B{_encode(barrier)}", 1)
        return InstrumentId(Symbol(name.replace(".", "d")), venue)

    def proposal(self, *, stake: float, currency: str) -> dict[str, Any]:
        """The `proposal` body for this contract at `stake`. Deriv accepts only a stake basis."""
        body: dict[str, Any] = {
            "proposal": 1,
            "amount": round(stake, 2),
            "basis": "stake",
            "contract_type": self.contract_type,
            "currency": currency,
            INSTRUMENT_FIELD: self.underlying,
        }
        for key in (
            "duration",
            "duration_unit",
            "barrier",
            "barrier2",
            "multiplier",
            "growth_rate",
        ):
            value = getattr(self, key)
            if value is not None:
                body[key] = value
        return body

    def template(self, *, stake: float, currency: str) -> dict[str, Any]:
        """The `contract_template` an automation run buys: the proposal without its key."""
        return {
            k: v
            for k, v in self.proposal(stake=stake, currency=currency).items()
            if k != "proposal"
        }

    def info(self) -> dict[str, Any]:
        return {
            "deriv_contract": str(self),
            "underlying": self.underlying,
            "contract_type": self.contract_type,
            "fixed_payout": self.fixed_payout,
            "duration": self.duration,
            "duration_unit": self.duration_unit,
            "seconds": self.seconds,
            "barrier": self.barrier,
            "barrier2": self.barrier2,
            "multiplier": self.multiplier,
            "growth_rate": self.growth_rate,
            "complement": str(c) if (c := self.complement()) else None,
        }


def contract_instrument(
    spec: ContractSpec, venue: Venue, currency: Currency, ts: int
) -> BinaryOption | Cfd:
    """The instrument a strategy orders `spec` on. Quantity is payout units, or stake units."""
    instrument_id = spec.instrument_id(venue)
    increment = Price(10**-PRICE_PRECISION, PRICE_PRECISION)
    size = Quantity(10**-SIZE_PRECISION, SIZE_PRECISION)
    if spec.fixed_payout:
        return BinaryOption(
            instrument_id=instrument_id,
            raw_symbol=instrument_id.symbol,
            outcome="WIN",
            description=str(spec),
            asset_class=AssetClass.ALTERNATIVE,
            currency=currency,
            price_increment=increment,
            price_precision=PRICE_PRECISION,
            size_increment=size,
            size_precision=SIZE_PRECISION,
            activation_ns=0,
            expiration_ns=0,
            max_quantity=None,
            min_quantity=None,
            maker_fee=Decimal(0),
            taker_fee=Decimal(0),
            ts_event=ts,
            ts_init=ts,
            info=spec.info(),
        )
    return Cfd.from_dict(
        {
            "type": "Cfd",
            "id": str(instrument_id),
            "raw_symbol": instrument_id.symbol.value,
            "asset_class": AssetClass.ALTERNATIVE.name,
            "base_currency": None,
            "quote_currency": str(currency),
            "price_precision": PRICE_PRECISION,
            "size_precision": SIZE_PRECISION,
            "price_increment": str(increment),
            "size_increment": str(size),
            "lot_size": str(size),
            "margin_init": "1",
            "margin_maint": "1",
            "maker_fee": "0",
            "taker_fee": "0",
            "ts_event": ts,
            "ts_init": ts,
            "info": spec.info(),
        },
    )


def spec_of(instrument: Any) -> ContractSpec | None:
    """The spec an instrument was built from, or None for an underlying."""
    text = (getattr(instrument, "info", None) or {}).get("deriv_contract")
    return ContractSpec.parse(text) if text else None


def units_and_price(
    spec: ContractSpec, buy_price: float, payout: float | None
) -> tuple[float, float]:
    """A bought contract as `(quantity, price)` in its instrument's units.

    Payout units at `buy_price / payout` for a fixed payout, stake units at 1
    otherwise; quantity times price is `buy_price` either way.
    """
    if spec.fixed_payout:
        if not payout or payout <= 0:
            raise ValueError(f"{spec} bought with no payout")
        return payout, buy_price / payout
    return buy_price, 1.0


def close_price(sold_for: float, units: float) -> float:
    """What `sold_for` is per unit, so `units * price == sold_for`."""
    return sold_for / units if units > 0 else 0.0
