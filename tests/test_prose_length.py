"""AGENTS.md's five-line rule for `till_infinity/`, held as a ratchet.

The rule arrived after most of the code, so the existing long blocks are
counted rather than refused: the count may fall and may not rise.
"""

from __future__ import annotations

import ast
import pathlib

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "till_infinity"
LIMIT = 5

#: Blocks longer than `LIMIT` lines on 2026-12-27. Lower these when you cut one.
CEILING = {"comment": 259, "docstring": 650}


def long_blocks(source: str) -> dict[str, int]:
    """How many comment runs and docstrings in `source` exceed `LIMIT` lines."""
    found = {"comment": 0, "docstring": 0}
    run = 0
    for line in [*source.splitlines(), ""]:
        if line.lstrip().startswith("#"):
            run += 1
            continue
        found["comment"] += run > LIMIT
        run = 0
    kinds = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, kinds):
            text = ast.get_docstring(node, clean=False)
            found["docstring"] += text is not None and len(text.strip().splitlines()) > LIMIT
    return found


def test_the_count_passes_five_lines_and_catches_six():
    """The control: a counter that flagged everything, or nothing, would pass the ratchet."""
    five = "\n".join(["# line"] * 5) + '\ndef f():\n    """1\n2\n3\n4\n5"""\n'
    six = "\n".join(["# line"] * 6) + '\ndef f():\n    """1\n2\n3\n4\n5\n6"""\n'
    assert long_blocks(five) == {"comment": 0, "docstring": 0}
    assert long_blocks(six) == {"comment": 1, "docstring": 1}


def test_no_new_comment_or_docstring_runs_past_five_lines():
    """A long block is not read and is still trusted; state the constraint and link the evidence."""
    total = {"comment": 0, "docstring": 0}
    for path in sorted(PACKAGE.rglob("*.py")):
        for kind, count in long_blocks(path.read_text()).items():
            total[kind] += count
    grew = {kind: (total[kind], CEILING[kind]) for kind in total if total[kind] > CEILING[kind]}
    assert not grew, (
        f"(found, ceiling) {grew}: a new block runs past {LIMIT} lines - cut it to the "
        "live constraint and move the measurement to quant-research (AGENTS.md)."
    )
