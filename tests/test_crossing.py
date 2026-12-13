"""Which crossing mode a rule asked for, and whether it exists.

`facts/crossing.MODES` is four named readings of one zone, and `side_of`
answers for one of them. These tests are about the naming rather than the
arithmetic: a rule that asks for a mode that does not exist must be told so,
and a rule's own default must be one of them.

Separate from `test_zone_tally.py` because that module imports the retired
rule and this one must keep collecting without it.
"""
# ------------------------------------------------------- the mode a rule names


def test_a_mode_that_does_not_exist_is_refused_by_name():
    """**The message used to say the opposite of the mistake.**

    `side_of`'s unmatched-mode `raise` read "is in MODES and has no branch
    here" for *any* mode, so a caller passing one that does not exist was told
    it did. And the check sat after the branches, which read `zone.top` first,
    so the failure surfaced as an `AttributeError` about an attribute instead.
    """
    import pytest

    from till_infinity.facts.crossing import side_of

    class _Bare:
        """Nothing on it, so a check that reads the zone first cannot pass."""

    with pytest.raises(ValueError, match="is not a crossing mode"):
        side_of(_Bare(), "touch", was=False, now=True, close=1.0, seen=False)


def test_the_zones_rule_defaults_to_a_real_mode():
    """**`mode="touch"` is not a mode, and that was the shipped default.**

    So the rule raised on the first zone that fired and could only run with an
    explicit `mode` passed. `reject` is what the rule this ports shipped -
    `strategies_old/zones.py` had `DEFAULT_MODE = "reject"`.
    """
    from decimal import Decimal

    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.identifiers import InstrumentId

    from till_infinity.facts.crossing import EVERY, MODES
    from till_infinity.strategies.zones import ZonesConfig

    config = ZonesConfig(
        instrument_id=InstrumentId.from_str("EUR/USD.SIM"),
        bar_type=BarType.from_str("EUR/USD.SIM-15-MINUTE-LAST-EXTERNAL"),
        trade_size=Decimal("1"),
    )
    assert config.mode in (*MODES, EVERY), f"{config.mode!r} is not a crossing mode"
    assert config.mode == "reject", "the reversal arm the ported rule shipped"
