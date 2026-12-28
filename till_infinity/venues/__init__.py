"""Outside integrations, one package each, and the table that names them.

Inside `till_infinity` because that is the distribution that installs, and
laid out inside like a Nautilus adapter crate - `config.py`, `data.py`,
`execution.py`, `factories.py`, `providers.py`, mirroring the `config.rs`,
`data.rs`, `execution.rs`, `factories.rs` their in-tree Rust adapters carry.
Their adapter work is going to Rust, so a rewrite or an upstream contribution
should be a translation rather than a redesign.

Only `mt5/` is a trading venue, and it is the one that carries the whole set.
`news/` places no orders - it publishes custom data types - so it has no
`execution.py` and no `providers.py`, which is the shape the framework's own
data-only adapters have.

**`_registry.py` is the table and `_resolve.py` is the lookup**, split the way
`strategies/_leaves.py` is split from `node/desks.py`: the registry says what
exists, the resolver decides what a given deployment gets. Both are re-exported
here, so a caller writes `from till_infinity import venues` and asks `venues`
rather than knowing which half holds what. A kind absent from the registry
falls through to the naming convention every `nautilus_trader.adapters` package
follows, which is why adding Binance is a value in `TRADING_VENUES`.

Read `_registry.py` before adding a directory here: an integration that is
written, correct and in no table is a feature nobody can turn on, and this
repository is carrying three of them.
"""

from ._registry import BY_KIND, DEFAULT, KINDS, MT5, VENUES, Venue
from ._resolve import (
    ACCOUNT,
    SANDBOX,
    available,
    configs,
    exec_kind,
    factories,
    factories_for,
    feed_of_for,
    for_venue,
    kind,
    perp_venue,
    refusal,
    spec_of_for,
)

__all__ = [
    "ACCOUNT",
    "BY_KIND",
    "DEFAULT",
    "KINDS",
    "MT5",
    "SANDBOX",
    "VENUES",
    "Venue",
    "available",
    "configs",
    "exec_kind",
    "factories",
    "factories_for",
    "feed_of_for",
    "for_venue",
    "kind",
    "perp_venue",
    "refusal",
    "spec_of_for",
]
