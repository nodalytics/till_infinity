"""Deriv for NautilusTrader: market data, and fixed-payout and multiplier contracts as instruments.

Nautilus ships no Deriv adapter. This one speaks Deriv's options API: public
market data needs no credentials, and trading opens a socket with a one-time
URL issued over REST. See `README.md` for the order model.
"""

from till_infinity.venues.deriv.common.constants import DERIV, DERIV_CLIENT_ID, DERIV_VENUE
from till_infinity.venues.deriv.common.enums import DerivContractType, DerivDurationUnit
from till_infinity.venues.deriv.config import (
    DerivDataClientConfig,
    DerivExecClientConfig,
    DerivInstrumentProviderConfig,
)
from till_infinity.venues.deriv.contract_probe import probe_notouch_params, probe_vanilla_barrier
from till_infinity.venues.deriv.contracts import ContractSpec, contract_instrument
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.execution import DerivExecutionClient
from till_infinity.venues.deriv.factories import (
    DerivLiveDataClientFactory,
    DerivLiveExecClientFactory,
)
from till_infinity.venues.deriv.http.client import DerivHttpClient
from till_infinity.venues.deriv.http.partners import DerivPartners
from till_infinity.venues.deriv.http.payment_agents import DerivPaymentAgents
from till_infinity.venues.deriv.http.wallets import DerivWallets
from till_infinity.venues.deriv.oauth import (
    build_oauth_url,
    exchange_oauth_code,
    generate_pkce_pair,
)
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.settings import client_configs, data_config, exec_config
from till_infinity.venues.deriv.symbols import broker_name, feed_of_symbol
from till_infinity.venues.deriv.websocket.automation import DerivAutomation
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

__all__ = [
    "DERIV",
    "DERIV_CLIENT_ID",
    "DERIV_VENUE",
    "ContractSpec",
    "DerivAutomation",
    "DerivContractType",
    "DerivDataClient",
    "DerivDataClientConfig",
    "DerivDurationUnit",
    "DerivExecClientConfig",
    "DerivExecutionClient",
    "DerivHttpClient",
    "DerivInstrumentProvider",
    "DerivInstrumentProviderConfig",
    "DerivLiveDataClientFactory",
    "DerivLiveExecClientFactory",
    "DerivPartners",
    "DerivPaymentAgents",
    "DerivWallets",
    "DerivWebSocketClient",
    "broker_name",
    "build_oauth_url",
    "client_configs",
    "contract_instrument",
    "data_config",
    "exchange_oauth_code",
    "exec_config",
    "feed_of_symbol",
    "generate_pkce_pair",
    "probe_notouch_params",
    "probe_vanilla_barrier",
]
