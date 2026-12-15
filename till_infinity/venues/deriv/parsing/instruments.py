"""
Parse Deriv ``active_symbols`` response -> Nautilus Instrument objects.

Deriv market types:
  forex       -> CurrencyPair
  synthetic   -> Cfd (Volatility indices, Crash/Boom, Step, Range Break)
  crypto      -> CurrencyPair
  commodity   -> Cfd
  indices     -> Cfd
  stocks      -> Equity
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal

from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import Cfd, CurrencyPair
from nautilus_trader.model.objects import Currency, Price, Quantity

logger = logging.getLogger(__name__)


#: Every Deriv instrument's size precision: a quantity is a stake, in cents.
SIZE_PRECISION = 2
#: An underlying is ordered in its own units and traded as a multiplier, so its step is
#: fine: 0.01 units of R_75 at 44,000 would be a $440 position, 1e-6 is $0.04.
UNDERLYING_SIZE_PRECISION = 6
#: Deriv takes a multiplier's stake out of the balance it streams, and that balance is
#: the account state; a Nautilus margin on top would count the stake twice.
NO_MARGIN = Decimal(0)


def _make_cfd(
    instrument_id: InstrumentId,
    raw_symbol: Symbol,
    base_ccy: Currency | None,
    quote_ccy: Currency,
    price_prec: int,
    size_prec: int,
    price_inc: Price,
    size_inc: Quantity,
    lot_size: Quantity,
    margin_init: Decimal,
    margin_maint: Decimal,
    ts_now: int,
    asset_class: str = "FX",
    info: dict[str, bool] | None = None,
) -> Cfd:
    """Create a Cfd instrument using from_dict for Cython compatibility."""
    return Cfd.from_dict(
        {
            "type": "Cfd",
            "id": str(instrument_id),
            "raw_symbol": str(raw_symbol),
            "asset_class": asset_class,
            # None for an index or a metal: a made-up code such as "V75" registers in Python
            # but not in Nautilus's Rust side, and start-up reconciliation converts every
            # instrument it adjusts fills for, so the node crashed on each start.
            "base_currency": str(base_ccy) if base_ccy is not None else None,
            "quote_currency": str(quote_ccy),
            "price_precision": price_prec,
            "size_precision": size_prec,
            "price_increment": str(price_inc),
            "size_increment": str(size_inc),
            "lot_size": str(lot_size),
            # Sizing refuses an instrument with no minimum; the smallest order is one step.
            "min_quantity": str(size_inc),
            "max_quantity": None,
            "margin_init": str(margin_init),
            "margin_maint": str(margin_maint),
            "maker_fee": "0",
            "taker_fee": "0",
            "ts_event": ts_now,
            "ts_init": ts_now,
            "info": dict(info or {}),
        }
    )


# Deriv symbol -> (base, quote) overrides for synthetics
_SYNTHETIC_PAIRS: dict[str, tuple[str, str]] = {
    # Volatility indices (2s tick)
    "R_10": ("V10", "USD"),
    "R_25": ("V25", "USD"),
    "R_50": ("V50", "USD"),
    "R_75": ("V75", "USD"),
    "R_100": ("V100", "USD"),
    # Volatility indices (1s tick)
    "1HZ10V": ("V10_1s", "USD"),
    "1HZ15V": ("V15_1s", "USD"),
    "1HZ25V": ("V25_1s", "USD"),
    "1HZ30V": ("V30_1s", "USD"),
    "1HZ50V": ("V50_1s", "USD"),
    "1HZ75V": ("V75_1s", "USD"),
    "1HZ90V": ("V90_1s", "USD"),
    "1HZ100V": ("V100_1s", "USD"),
    # Crash indices
    "CRASH50": ("CRASH50", "USD"),
    "CRASH150N": ("CRASH150", "USD"),
    "CRASH300N": ("CRASH300", "USD"),
    "CRASH500": ("CRASH500", "USD"),
    "CRASH600": ("CRASH600", "USD"),
    "CRASH900": ("CRASH900", "USD"),
    "CRASH1000": ("CRASH1000", "USD"),
    # Boom indices
    "BOOM50": ("BOOM50", "USD"),
    "BOOM150N": ("BOOM150", "USD"),
    "BOOM300N": ("BOOM300", "USD"),
    "BOOM500": ("BOOM500", "USD"),
    "BOOM600": ("BOOM600", "USD"),
    "BOOM900": ("BOOM900", "USD"),
    "BOOM1000": ("BOOM1000", "USD"),
    # Step indices (step size increases with number suffix)
    "stpRNG": ("STEP100", "USD"),
    "stpRNG2": ("STEP200", "USD"),
    "stpRNG3": ("STEP300", "USD"),
    "stpRNG4": ("STEP400", "USD"),
    "stpRNG5": ("STEP500", "USD"),
    # Range Break indices (correct API symbols — RB100/RB200, not RDBULL/RDBEAR)
    "RB100": ("RB100", "USD"),
    "RB200": ("RB200", "USD"),
    # Jump indices
    "JD10": ("JUMP10", "USD"),
    "JD25": ("JUMP25", "USD"),
    "JD50": ("JUMP50", "USD"),
    "JD75": ("JUMP75", "USD"),
    "JD100": ("JUMP100", "USD"),
    # Basket indices (forex/commodity — real market data)
    "WLDAUD": ("WLDAUD", "USD"),
    "WLDEUR": ("WLDEUR", "USD"),
    "WLDGBP": ("WLDGBP", "USD"),
    "WLDUSD": ("WLDUSD", "USD"),
    "WLDXAU": ("WLDXAU", "USD"),
}


def _safe_currency(code: str) -> Currency:
    """Get or create a Currency from a code string."""
    try:
        return Currency.from_str(code)
    except Exception:
        return Currency(
            code=code,
            precision=2,
            iso4217=0,
            name=code,
            currency_type=2,  # CRYPTO
        )


def _pip_precision(pip_size: float) -> int:
    """Derive decimal precision from pip size."""
    if pip_size <= 0:
        return 2
    s = f"{pip_size:.12f}".rstrip("0")
    if "." not in s:
        return 0
    return len(s.split(".")[1])


def parse_deriv_symbol(
    symbol_info: dict,
    venue: Venue,
) -> CurrencyPair | Cfd | None:
    """
    Parse a single entry from the Deriv ``active_symbols`` response.

    Parameters
    ----------
    symbol_info : dict
        A single element from the ``active_symbols`` list.
        Keys: symbol, display_name, market, submarket, pip, spot,
              spot_age, quoted_currency_symbol, ...
    venue : Venue
        The Nautilus Venue to assign.

    Returns
    -------
    CurrencyPair | Cfd | None
        None if the symbol cannot be parsed.
    """
    try:
        deriv_symbol: str = symbol_info.get("underlying_symbol") or symbol_info.get("symbol", "")
        market: str = symbol_info.get("market", "")
        display_name: str = symbol_info.get("underlying_symbol_name") or symbol_info.get(
            "display_name", deriv_symbol
        )
        quote_code: str = symbol_info.get("quoted_currency_symbol") or "USD"
        pip_size: float = float(symbol_info.get("pip_size") or symbol_info.get("pip", 0.01))
        # **Read and carried, not acted on here.** The venue calling an instrument
        # suspended is how a dead route comes to look exactly like a quiet rule, so
        # both flags travel on the instrument for a caller that can refuse with a
        # reason. Discovering it at the moment of firing is the expensive order.
        tradability: dict[str, bool] = {
            "is_trading_suspended": bool(symbol_info.get("is_trading_suspended", False)),
            "exchange_is_open": bool(symbol_info.get("exchange_is_open", True)),
        }

        if not deriv_symbol:
            return None

        # Build Nautilus symbol
        symbol = Symbol(deriv_symbol)
        instrument_id = InstrumentId(symbol, venue)

        price_prec = _pip_precision(pip_size)
        price_inc = Price(pip_size, price_prec)

        size_prec = UNDERLYING_SIZE_PRECISION
        size_inc = Quantity(10**-size_prec, size_prec)

        quote_ccy = _safe_currency(quote_code)
        ts_now = time.time_ns()

        # Forex pairs
        if market == "forex":
            # Extract base/quote from display_name (e.g. "EUR/USD")
            if "/" in display_name:
                parts = display_name.split("/")
                base_code = parts[0].strip()
                quote_code = parts[1].strip()
            else:
                # frxEURUSD -> EUR, USD
                base_code = deriv_symbol.replace("frx", "")[:3]
                quote_code = deriv_symbol.replace("frx", "")[3:6] or "USD"

            base_ccy = _safe_currency(base_code)
            quote_ccy = _safe_currency(quote_code)

            return CurrencyPair(
                instrument_id=instrument_id,
                raw_symbol=symbol,
                base_currency=base_ccy,
                quote_currency=quote_ccy,
                price_precision=price_prec,
                size_precision=size_prec,
                price_increment=price_inc,
                size_increment=size_inc,
                lot_size=size_inc,
                max_quantity=None,
                min_quantity=size_inc,
                max_notional=None,
                min_notional=None,
                max_price=None,
                min_price=price_inc,
                margin_init=NO_MARGIN,
                margin_maint=NO_MARGIN,
                maker_fee=Decimal("0"),
                taker_fee=Decimal("0"),
                ts_event=ts_now,
                ts_init=ts_now,
                info=tradability,
            )

        if market == "cryptocurrency":
            # e.g. cryBTCUSD -> BTC, USD
            if "/" in display_name:
                parts = display_name.split("/")
                base_code = parts[0].strip()
                quote_code = parts[1].strip()
            else:
                base_code = deriv_symbol.replace("cry", "")[:3]
                quote_code = deriv_symbol.replace("cry", "")[3:6] or "USD"

            base_ccy = _safe_currency(base_code)
            quote_ccy = _safe_currency(quote_code)

            return CurrencyPair(
                instrument_id=instrument_id,
                raw_symbol=symbol,
                base_currency=base_ccy,
                quote_currency=quote_ccy,
                price_precision=price_prec,
                size_precision=size_prec,
                price_increment=price_inc,
                size_increment=size_inc,
                lot_size=size_inc,
                max_quantity=None,
                min_quantity=size_inc,
                max_notional=None,
                min_notional=None,
                max_price=None,
                min_price=price_inc,
                margin_init=NO_MARGIN,
                margin_maint=NO_MARGIN,
                maker_fee=Decimal("0"),
                taker_fee=Decimal("0"),
                ts_event=ts_now,
                ts_init=ts_now,
                info=tradability,
            )

        # Synthetics, commodities, indices -> CFD, quoted in USD with no base currency.
        synth = _SYNTHETIC_PAIRS.get(deriv_symbol)
        quote_code = synth[1] if synth else "USD"

        quote_ccy = _safe_currency(quote_code)

        return _make_cfd(
            instrument_id=instrument_id,
            raw_symbol=symbol,
            base_ccy=None,
            quote_ccy=quote_ccy,
            price_prec=price_prec,
            size_prec=size_prec,
            price_inc=price_inc,
            size_inc=size_inc,
            lot_size=size_inc,
            margin_init=NO_MARGIN,
            margin_maint=NO_MARGIN,
            ts_now=ts_now,
            asset_class="INDEX",
            info=tradability,
        )

    except Exception as exc:
        logger.warning(f"Could not parse Deriv symbol {symbol_info}: {exc}")
        return None
