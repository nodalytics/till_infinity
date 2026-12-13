"""
Synthesize Nautilus instruments per filled Deriv contract.

Deriv has two distinct contract pricing models:

  * **Binary** — bounded payout (CALL/PUT/HIGHER/LOWER/ONETOUCH/NOTOUCH,
    digits, EXPIRY*, RANGE/UPORDOWN, ASIAN*, TICK*, RUN*, RESET*). PnL is
    capped at ±stake, settles on a discrete win/lose at expiration.
  * **Continuous-PnL** — multipliers, turbos, vanillas, accumulators,
    lookbacks. PnL is unbounded (or far wider than stake) and pricing
    moves with the underlying continuously.

This module covers the binary subset only. Continuous-PnL contracts stay
on the underlying-as-instrument model — they need a different instrument
class (probably ``Cfd`` or a future ``Future``) and a different reconcile
flow that's out of scope here.

Strategies opt in via ``DerivExecClientConfig.emit_per_contract_instruments``.
When enabled, every binary contract bought through ``_submit_order`` gets
its own ``BinaryOption`` registered in the cache, and the ``OrderFilled``
event references the synthesized instrument rather than the underlying —
so Nautilus's risk engine and position tracker see one position per
contract instance with the right max-loss/max-gain bounds.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AssetClass
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import BinaryOption, Cfd
from nautilus_trader.model.objects import Currency, Price, Quantity

from till_infinity.venues.deriv.common.constants import DERIV_VENUE
from till_infinity.venues.deriv.common.enums import DerivContractType

# ---------------------------------------------------------------------------
# Binary contract type set
# ---------------------------------------------------------------------------

# Bounded-payout contracts that map cleanly onto Nautilus's BinaryOption.
# Keep this in sync with parse_binary_option's expectations — a contract
# type added here must produce a meaningful outcome at expiration.
_BINARY_CONTRACT_TYPES: frozenset[DerivContractType] = frozenset(
    {
        DerivContractType.CALL,
        DerivContractType.PUT,
        DerivContractType.CALLE,
        DerivContractType.PUTE,
        DerivContractType.HIGHER,
        DerivContractType.LOWER,
        DerivContractType.ONETOUCH,
        DerivContractType.NOTOUCH,
        DerivContractType.DIGITMATCH,
        DerivContractType.DIGITDIFF,
        DerivContractType.DIGITEVEN,
        DerivContractType.DIGITODD,
        DerivContractType.DIGITOVER,
        DerivContractType.DIGITUNDER,
        DerivContractType.EXPIRYRANGE,
        DerivContractType.EXPIRYMISS,
        DerivContractType.RANGE,
        DerivContractType.UPORDOWN,
        DerivContractType.ASIANU,
        DerivContractType.ASIAND,
        DerivContractType.RESETCALL,
        DerivContractType.RESETPUT,
        DerivContractType.TICKHIGH,
        DerivContractType.TICKLOW,
        DerivContractType.RUNHIGH,
        DerivContractType.RUNLOW,
    },
)


def is_binary_contract_type(contract_type: str | DerivContractType) -> bool:
    """
    True iff the contract type produces a binary win/lose outcome with
    payout bounded at ±stake. False for multipliers, turbos, vanillas,
    accumulators, lookbacks.
    """
    if isinstance(contract_type, str):
        try:
            contract_type = DerivContractType(contract_type)
        except ValueError:
            return False
    return contract_type in _BINARY_CONTRACT_TYPES


# ---------------------------------------------------------------------------
# InstrumentId factory
# ---------------------------------------------------------------------------


def binary_option_id_for(
    contract_id: int | str,
    contract_type: str | DerivContractType,
    underlying: str,
) -> InstrumentId:
    """
    Build a stable ``InstrumentId`` for a synthesized BinaryOption.

    Format: ``{UNDERLYING}-{CONTRACT_TYPE}-{CONTRACT_ID}.DERIV``

    The contract id alone would be unique, but encoding underlying +
    contract type makes the id self-describing — useful when reading
    ``cache.positions_open()`` or audit logs.
    """
    if isinstance(contract_type, DerivContractType):
        contract_type = contract_type.value
    raw = f"{underlying}-{contract_type}-{contract_id}"
    return InstrumentId(Symbol(raw), DERIV_VENUE)


# ---------------------------------------------------------------------------
# BinaryOption synthesis
# ---------------------------------------------------------------------------


def synth_binary_option_for(
    *,
    buy: dict[str, Any],
    proposal: dict[str, Any] | None = None,
    underlying: str,
    contract_type: str | DerivContractType,
    currency: Currency = USD,
    ts_init: int,
) -> BinaryOption:
    """
    Build a Nautilus ``BinaryOption`` from a Deriv buy response (and the
    preceding proposal, when available).

    Parameters
    ----------
    buy
        The ``buy`` payload from a successful ``{"buy": ...}`` response —
        keys: ``contract_id``, ``buy_price``, ``payout``, ``start_time``,
        ``date_expiry``, ``shortcode``, ``transaction_id``.
    proposal
        Optional proposal payload — used to recover ``barrier``,
        ``barrier2``, and human-readable description fields not always
        echoed in the buy response.
    underlying
        Deriv underlying symbol (``"R_10"``, ``"frxEURUSD"`` …).
    contract_type
        Deriv contract type code or enum.
    currency
        Settlement currency. Defaults to USD; override for non-USD demo
        accounts.
    ts_init
        Nautilus init timestamp (ns, monotonic clock).
    """
    if isinstance(contract_type, DerivContractType):
        contract_type_str = contract_type.value
    else:
        contract_type_str = contract_type

    contract_id = buy["contract_id"]
    instrument_id = binary_option_id_for(contract_id, contract_type_str, underlying)
    raw_symbol = Symbol(f"{underlying}-{contract_type_str}-{contract_id}")

    proposal = proposal or {}
    activation_ns = int(buy.get("start_time", proposal.get("start_time", 0))) * 1_000_000_000
    expiration_ns = int(buy.get("date_expiry", proposal.get("date_expiry", 0))) * 1_000_000_000

    # Binary contracts price 0.00-1.00 in normalized space; Deriv quotes them
    # in stake/payout dollars but the pricing semantics are still binary.
    # Use 2-decimal precision — matches Kalshi's binary instruments.
    price_increment = Price(0.01, precision=2)
    size_increment = Quantity.from_int(1)

    info: dict[str, Any] = {
        "underlying": underlying,
        "contract_type": contract_type_str,
        "contract_id": contract_id,
        "buy_price": buy.get("buy_price"),
        "payout": buy.get("payout") or proposal.get("payout"),
        "shortcode": buy.get("shortcode"),
        "transaction_id": buy.get("transaction_id"),
    }
    for key in (
        "barrier",
        "barrier2",
        "multiplier",
        "selected_tick",
        "duration",
        "duration_unit",
        "growth_rate",
    ):
        if proposal.get(key) is not None:
            info[key] = proposal[key]

    description = (
        buy.get("longcode")
        or proposal.get("longcode")
        or f"{underlying} {contract_type_str} contract {contract_id}"
    )

    return BinaryOption(
        instrument_id=instrument_id,
        raw_symbol=raw_symbol,
        outcome="WIN",  # binary: 1.0 at expiry if condition holds, else 0.0
        description=description,
        asset_class=AssetClass.ALTERNATIVE,
        currency=currency,
        price_increment=price_increment,
        price_precision=2,
        size_increment=size_increment,
        size_precision=0,
        activation_ns=activation_ns,
        expiration_ns=expiration_ns,
        max_quantity=None,
        min_quantity=Quantity.from_int(1),
        maker_fee=None,
        taker_fee=None,
        ts_event=ts_init,
        ts_init=ts_init,
        info=info,
    )


# ---------------------------------------------------------------------------
# Continuous-PnL contract type set + Cfd synthesis
# ---------------------------------------------------------------------------

# Contracts whose payout is unbounded (relative to stake) and whose price
# tracks the underlying continuously. Modelled as a Cfd because that's
# what Nautilus uses for leveraged positions.
_CONTINUOUS_PNL_CONTRACT_TYPES: frozenset[DerivContractType] = frozenset(
    {
        DerivContractType.MULTUP,
        DerivContractType.MULTDOWN,
        DerivContractType.TURBOSLONG,
        DerivContractType.TURBOSSHORT,
        DerivContractType.VANILLALONGCALL,
        DerivContractType.VANILLALONGPUT,
        DerivContractType.ACCU,
        DerivContractType.LBHIGHLOW,
        DerivContractType.LBFLOATCALL,
        DerivContractType.LBFLOATPUT,
    },
)


def is_continuous_pnl_contract_type(contract_type: str | DerivContractType) -> bool:
    """
    True iff the contract type has continuous, unbounded PnL — multipliers,
    turbos, vanillas, accumulators, lookbacks. Routed through ``Cfd`` when
    per-contract synthesis is enabled.
    """
    if isinstance(contract_type, str):
        try:
            contract_type = DerivContractType(contract_type)
        except ValueError:
            return False
    return contract_type in _CONTINUOUS_PNL_CONTRACT_TYPES


def cfd_id_for_contract(
    contract_id: int | str,
    contract_type: str | DerivContractType,
    underlying: str,
) -> InstrumentId:
    """
    Build a stable ``InstrumentId`` for a synthesized continuous-PnL Cfd.
    Same format as binary ids — encodes underlying + contract type so the
    id is self-describing in cache dumps.
    """
    if isinstance(contract_type, DerivContractType):
        contract_type = contract_type.value
    raw = f"{underlying}-{contract_type}-{contract_id}"
    return InstrumentId(Symbol(raw), DERIV_VENUE)


def _margin_for_contract(
    contract_type_str: str,
    proposal: dict[str, Any],
    buy: dict[str, Any],
) -> tuple[Decimal, Decimal]:
    """
    Approximate (margin_init, margin_maint) for a Deriv continuous-PnL
    contract. Deriv settles in cash and doesn't expose a margin schedule
    via the API, so we use stake-equivalent margin for accumulators /
    vanillas / lookbacks and 1/multiplier for leveraged products.

    These values feed Nautilus's risk engine for max-loss reporting; they
    don't affect actual settlement (Deriv handles that server-side).
    """
    if contract_type_str in ("MULTUP", "MULTDOWN"):
        mult = proposal.get("multiplier") or buy.get("multiplier") or 100
        try:
            init = Decimal(1) / Decimal(int(mult))
        except (TypeError, ZeroDivisionError):
            init = Decimal("0.01")
        return init, init / Decimal(2)
    if contract_type_str in ("TURBOSLONG", "TURBOSSHORT"):
        # Turbos book at stake — the "barrier distance" implies leverage but
        # the upfront commitment is the stake itself.
        return Decimal("1.0"), Decimal("0.5")
    # VANILLA*, ACCU, LB* — full-stake margin (premium-style).
    return Decimal("1.0"), Decimal("1.0")


def synth_cfd_for_contract(
    *,
    buy: dict[str, Any],
    proposal: dict[str, Any] | None = None,
    underlying: str,
    contract_type: str | DerivContractType,
    currency: Currency = USD,
    underlying_price_increment: Price | None = None,
    ts_init: int,
) -> Cfd:
    """
    Build a Nautilus ``Cfd`` from a Deriv buy + proposal payload.

    Continuous-PnL contracts price in absolute dollars — bid_price from
    ``proposal_open_contract`` is the current sell value. This Cfd's price
    space is in the same unit, so mark-price updates can be published
    verbatim without the 0-1 normalization used for binaries.

    Parameters
    ----------
    buy
        ``buy`` payload from a successful buy response.
    proposal
        Optional proposal payload — used to read multiplier, growth_rate,
        barrier, etc.
    underlying
        Deriv symbol code.
    contract_type
        One of the continuous-PnL ``DerivContractType`` values.
    currency
        Settlement currency.
    underlying_price_increment
        Optional override for ``price_increment``. Defaults to a 4-decimal
        dollar tick (``0.0001``) — fine for most synthetics; override with
        the underlying instrument's increment for forex/crypto.
    ts_init
        Nautilus init timestamp (ns).
    """
    if isinstance(contract_type, DerivContractType):
        contract_type_str = contract_type.value
    else:
        contract_type_str = contract_type

    contract_id = buy["contract_id"]
    instrument_id = cfd_id_for_contract(contract_id, contract_type_str, underlying)
    raw_symbol = Symbol(f"{underlying}-{contract_type_str}-{contract_id}")

    proposal = proposal or {}
    activation_ns = int(buy.get("start_time", proposal.get("start_time", 0))) * 1_000_000_000
    expiration_ns = (
        int(
            buy.get("date_expiry", proposal.get("date_expiry", 0)) or 0,
        )
        * 1_000_000_000
    )

    price_increment = underlying_price_increment or Price(0.0001, precision=4)
    size_increment = Quantity.from_int(1)
    lot_size = Quantity.from_int(1)
    margin_init, margin_maint = _margin_for_contract(
        contract_type_str,
        proposal,
        buy,
    )

    info: dict[str, Any] = {
        "underlying": underlying,
        "contract_type": contract_type_str,
        "contract_id": contract_id,
        "buy_price": buy.get("buy_price"),
        "payout": buy.get("payout") or proposal.get("payout"),
        "shortcode": buy.get("shortcode"),
        "transaction_id": buy.get("transaction_id"),
    }
    for key in (
        "multiplier",
        "growth_rate",
        "barrier",
        "barrier2",
        "selected_tick",
        "duration",
        "duration_unit",
        "payout_per_point",
        "stop_loss",
        "take_profit",
        "cancellation",
    ):
        if proposal.get(key) is not None:
            info[key] = proposal[key]

    description = (
        buy.get("longcode")
        or proposal.get("longcode")
        or f"{underlying} {contract_type_str} contract {contract_id}"
    )

    # **`Cfd` carries no activation, expiry or description field**, so the venue's
    # own go in `info` rather than being computed and dropped: a dated turbo does
    # expire, and nothing below the venue can ask Deriv again once the contract
    # is in the cache.
    info["description"] = description
    info["activation_ns"] = activation_ns
    info["expiration_ns"] = expiration_ns

    base_ccy = Currency.from_str(underlying[:3]) if len(underlying) >= 3 else currency

    return Cfd.from_dict(
        {
            "type": "Cfd",
            "id": str(instrument_id),
            "raw_symbol": str(raw_symbol),
            "asset_class": AssetClass.ALTERNATIVE.name,
            "base_currency": str(base_ccy),
            "quote_currency": str(currency),
            "price_precision": price_increment.precision,
            "size_precision": 0,
            "price_increment": str(price_increment),
            "size_increment": str(size_increment),
            "lot_size": str(lot_size),
            "margin_init": str(margin_init),
            "margin_maint": str(margin_maint),
            "maker_fee": "0",
            "taker_fee": "0",
            "ts_event": ts_init,
            "ts_init": ts_init,
            "info": info,
        }
    )


__all__ = [
    "binary_option_id_for",
    "cfd_id_for_contract",
    "is_binary_contract_type",
    "is_continuous_pnl_contract_type",
    "synth_binary_option_for",
    "synth_cfd_for_contract",
]
