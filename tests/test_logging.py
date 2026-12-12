"""The one logging guarantee left: a named logger, and a project default.

The configuration this file used to test - level resolution, a JSON formatter,
a rotating file handler, `force=` semantics - went with `setup_logging`, which
had no caller in the package. What remains is the contract seventeen modules
depend on.
"""

from __future__ import annotations

import logging

from till_infinity.utils.logging import get_logger


def test_a_module_gets_its_own_logger():
    assert get_logger("till_infinity.node.live").name == "till_infinity.node.live"


def test_no_name_is_the_project_and_not_the_root():
    """**The one default worth having.** Returning the root logger would mean a
    consumer silencing this project silences its own logging too."""
    assert get_logger().name == "till_infinity"
    assert get_logger() is not logging.getLogger()


def test_the_same_name_is_the_same_logger():
    """`logging` interns them, and callers rely on configuring one by name."""
    assert get_logger("till_infinity.risk") is get_logger("till_infinity.risk")
