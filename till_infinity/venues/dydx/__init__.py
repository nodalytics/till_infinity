"""dYdX v4, for its perpetuals. Crypto only."""

from __future__ import annotations

from .settings import client_configs, data_config, exec_config
from .symbols import feed_of_symbol

DYDX = "DYDX"

__all__ = ["DYDX", "client_configs", "data_config", "exec_config", "feed_of_symbol"]
