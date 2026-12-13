"""OKX, for its swaps. Crypto only - it lists no metals, FX or index perpetuals."""

from __future__ import annotations

from .settings import client_configs, data_config, exec_config
from .symbols import feed_of_symbol

OKX = "OKX"

__all__ = ["OKX", "client_configs", "data_config", "exec_config", "feed_of_symbol"]
