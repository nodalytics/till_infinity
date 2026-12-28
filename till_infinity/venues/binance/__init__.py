"""Binance USDⓈ-M futures, for the non-crypto perpetuals it lists beside the coins.

`underlyingType` sorts them: COMMODITY is the one that matters here - gold, silver,
platinum, palladium, copper, WTI, Brent and natural gas - plus 243 equity perps. There
is no FX major (only `USDBRLUSDT`) and `SPXUSDT` is a **meme coin**, not the index.

**The client is Nautilus's**, so this package holds what is ours: the environment into a
config, the one spelling of a feed name, and on spot the position report off the wallet.

`TRADING_<VENUE>_PRODUCT=spot` makes a venue the spot account instead (`BTCUSDT.BINANCE`,
not `BTCUSDT-PERP.BINANCE`), which the rules trade long only. One venue holds one account,
so `BINANCEFUT` listed beside it is the USD-M one, holding that spot venue's perps.
"""

from __future__ import annotations

from .settings import client_configs, data_config, exec_config
from .symbols import feed_of_symbol

BINANCE = "BINANCE"

__all__ = ["BINANCE", "client_configs", "data_config", "exec_config", "feed_of_symbol"]
