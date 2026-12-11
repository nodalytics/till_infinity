# Logging

`till_infinity.utils.logging` provides one function:

```python
from till_infinity.utils.logging import get_logger

log = get_logger(__name__)
```

`get_logger()` with no name returns the `till_infinity` logger rather than the
root one, so a consumer can set this project's level without touching its own.

Configuration is the caller's. Nothing in the package configures logging:

- **The desk** runs under Nautilus, which builds its own logger from
  `LoggingConfig` and hands every strategy and actor a `self.log`. `LOG_LEVEL`
  is the variable that reaches it - see `docs/environment.md`.
- **A script or a notebook** configures `logging` however it likes;
  `logging.basicConfig(level=...)` is enough.

## What used to be here

A `setup_logging` that chose between a rich console handler, a JSON-lines file
handler and a plain one, driven by `TILL_LOG_LEVEL`, `TILL_LOG_FILE` and
`TILL_LOG_JSON`. The CLI was its only caller and left; the three variables then
configured nothing while remaining documented, which is worse than absent. The
whole of it is in `quant-research/research/retire/utils/` with the module that
read it.
