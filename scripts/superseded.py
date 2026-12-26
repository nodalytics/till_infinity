"""Whether a newer push to main will deploy what this run would: prints `true` or `false`.

Reads the paths changed between this run's commit and main's head, one per line on
stdin, and the deploy workflow's own `paths-ignore`. Any changed path outside that list
means a newer run was triggered for it and deploys this commit's changes with its own,
so this run need not restart the desk. Only ignored paths since - or none - and it must.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yml"


def ignored_patterns(text: str) -> list[str]:
    """The `paths-ignore` entries under `on.push`, read as text: the runner has no yaml."""
    block = re.search(r"^\s*paths-ignore:\s*\n((?:\s*(?:#.*|-\s*.+)\n)+)", text, re.M)
    if block is None:
        return []
    return [
        m.group(1).strip().strip("\"'")
        for m in re.finditer(r"^\s*-\s*(.+?)\s*$", block.group(1), re.M)
    ]


def _regex(pattern: str) -> re.Pattern[str]:
    """GitHub's path glob: `**` crosses `/`, `*` and `?` do not."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def runs_code(paths: list[str], patterns: list[str]) -> bool:
    """A path no pattern ignores: a push of it starts a deploy of its own."""
    compiled = [_regex(p) for p in patterns]
    return any(not any(r.match(path) for r in compiled) for path in paths if path)


def main() -> int:
    paths = [line.strip() for line in sys.stdin]
    print("true" if runs_code(paths, ignored_patterns(WORKFLOW.read_text())) else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
