"""
Deriv adapter for Nautilus Trader — forex, synthetics, crypto, commodities,
indices and Deriv's proprietary contract-types (options, multipliers,
turbos, accumulators, lookbacks, …).

The adapter is built on Nautilus's ``nautilus_pyo3`` HTTP / WebSocket
primitives (same as the CCXT, Betfair, Kalshi adapters), so rate limiting,
reconnection, and telemetry share the engine's machinery.
"""

from till_infinity.venues.deriv.common.constants import DERIV, DERIV_CLIENT_ID, DERIV_VENUE
from till_infinity.venues.deriv.common.enums import (
    DerivContractCategory,
    DerivContractType,
    DerivDurationUnit,
)
from till_infinity.venues.deriv.config import (
    DerivDataClientConfig,
    DerivExecClientConfig,
    DerivInstrumentProviderConfig,
)
from till_infinity.venues.deriv.contract_probe import probe_notouch_params, probe_vanilla_barrier
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.execution import DerivExecutionClient
from till_infinity.venues.deriv.factories import (
    DerivLiveDataClientFactory,
    DerivLiveExecClientFactory,
    dispose_cached_clients,
)
from till_infinity.venues.deriv.http.client import DerivHttpClient
from till_infinity.venues.deriv.instrument_synth import (
    binary_option_id_for,
    cfd_id_for_contract,
    is_binary_contract_type,
    is_continuous_pnl_contract_type,
    synth_binary_option_for,
    synth_cfd_for_contract,
)
from till_infinity.venues.deriv.oauth import (
    build_oauth_url,
    exchange_oauth_code,
    generate_pkce_pair,
)
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

__all__ = [
    "DERIV",
    "DERIV_CLIENT_ID",
    "DERIV_VENUE",
    "DerivContractCategory",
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
    "DerivWebSocketClient",
    "binary_option_id_for",
    "broker_name",
    "build_oauth_url",
    "cfd_id_for_contract",
    "client_configs",
    "data_config",
    "dispose_cached_clients",
    "exchange_oauth_code",
    "exec_config",
    "feed_of_symbol",
    "generate_pkce_pair",
    "is_binary_contract_type",
    "is_continuous_pnl_contract_type",
    "probe_notouch_params",
    "probe_vanilla_barrier",
    "synth_binary_option_for",
    "synth_cfd_for_contract",
]

from .settings import client_configs, data_config, exec_config
from .symbols import broker_name, feed_of_symbol
