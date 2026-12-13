"""Risk at the level it applies: the account, not one strategy.

Top level rather than inside `strategies/` because an exposure budget is about
the account, and a second strategy package could not share one from inside the
first. `RiskEngine` is not pluggable, so this package decides pre-trade.
"""

# Nothing is imported eagerly: flattening would give every function two import
# paths, and two spellings of one name is how a reader stops being able to tell
# which `Sizing` is meant. Callers import the submodule they want.

__all__: list[str] = []
