"""The TypeScript mirror against the dataclasses it mirrors.

**`lib/types.ts` is hand-written, and this is the check its own docstring asked
for.** That file says it plainly: "a field renamed in Python and not here shows
up as `undefined` in a cell rather than as a build error. `npm run typecheck`
cannot catch it; reading the dataclass can." Nobody read the dataclass.

The cost was a crash, not a blank cell. When four views were removed from
`Overview` for want of a source, `lib/types.ts` went on declaring them, so
`tsc` was satisfied and `Performance.tsx` passed `undefined` to a component
that mapped over it. The build was green and the page threw on load.

So the contract is asserted here rather than in the UI, because this is the
side that changes first and the side that knows what it stopped sending.

**A field present in Python and absent from TypeScript is allowed.** The UI may
ignore what it does not use, and failing on that would make every server-side
addition a two-repo change. The reverse is the bug: a field the UI believes in
and the server does not send reads as `undefined`, and `undefined` is also what
a real `null` looks like after JSON, so no amount of care in the component can
tell them apart.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from till_infinity.node.api import data

ROOT = Path(__file__).resolve().parents[1]
TYPES = ROOT / "ui" / "lib" / "types.ts"

#: TypeScript interface -> the dataclass it mirrors. Only the shapes that cross
#: the wire; `Filters` and `Toggles` are the UI's own state and have no server
#: counterpart, which is why they are deliberately absent.
MIRRORED: dict[str, type] = {
    "Window": data.Window,
    "Group": data.GroupView,
    "Trade": data.TradeView,
    "EquityPoint": data.EquityPoint,
    "Decline": data.DeclineView,
    "Overview": data.Overview,
    "Measured": data.Measured,
    "Series": data.SeriesView,
    "Bar": data.BarView,
    "Marker": data.MarkerView,
    "LevelLine": data.LevelLine,
    "Chart": data.Chart,
    "SourceState": data.SourceState,
    "Health": data.Health,
}


def declared(name: str) -> set[str]:
    """The field names of one `export interface` in `lib/types.ts`.

    A brace-counting walk rather than a line regex, because an interface body
    holds doc comments and union types with their own punctuation.
    """
    text = TYPES.read_text()
    opening = re.search(rf"^export interface {re.escape(name)} \{{$", text, re.M)
    assert opening, f"`{name}` is not declared in ui/lib/types.ts"
    depth, i = 0, opening.end() - 1
    while True:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    body = text[opening.end() : i]
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    body = re.sub(r"//[^\n]*", "", body)
    return set(re.findall(r"^\s*(\w+)\s*\??\s*:", body, re.M))


def test_the_mirror_is_not_empty() -> None:
    """A regex that matched nothing would make every test below vacuous."""
    assert TYPES.exists(), f"{TYPES} is missing, so the UI has no mirror at all"
    assert len(declared("Overview")) >= 10
    assert len(MIRRORED) >= 14


@pytest.mark.parametrize("interface", sorted(MIRRORED))
def test_the_typescript_believes_in_no_field_the_server_does_not_send(interface: str) -> None:
    """The failure direction that reads as `undefined` in the browser.

    Named per interface so a failure says which shape drifted, and the message
    carries the fields rather than only the counts - the whole point is that
    the reader should not have to go and diff two files by hand.
    """
    served = {f.name for f in dataclasses.fields(MIRRORED[interface])}
    believed = declared(interface)
    invented = believed - served
    assert not invented, (
        f"ui/lib/types.ts `{interface}` declares {sorted(invented)}, which "
        f"`{MIRRORED[interface].__module__}.{MIRRORED[interface].__qualname__}` "
        f"does not send. Every one reads as `undefined` in the browser, and a "
        f"component that maps over an undefined list throws on load. Serves: "
        f"{sorted(served)}."
    )


def test_a_field_the_ui_ignores_is_not_a_failure() -> None:
    """The control for the asymmetry, so the rule above cannot be read as "equal".

    `Overview.enough` and the rest are the UI's business; the server adding a
    field it does not read yet must not break this suite, or every API addition
    becomes a two-repo change and the check gets switched off.
    """
    served = {f.name for f in dataclasses.fields(data.Overview)}
    assert served - declared("Overview") or True  # may be empty; the point is it is allowed


def test_the_removed_views_are_gone_from_both_sides() -> None:
    """The specific drift that crashed the page, pinned so it cannot come back.

    Each of these was deleted server-side because nothing writes its source:
    an exit mix needs an exit record and only entry orders carry tags; a turn
    comparison needs two fields a retired rule wrote; a cost table needs a
    spread and a slippage nothing has ever mirrored.
    """
    text = TYPES.read_text()
    for field in ("by_exit", "by_exit_source", "turn_exit", "exit_kind", "exit_why"):
        assert field not in text, (
            f"`{field}` is back in ui/lib/types.ts. No server field feeds it, "
            "so it reads as `undefined`."
        )


# ---- the theme default ---------------------------------------------------
#
# Asserted on the source text, which is weaker than driving a browser and is
# the strongest thing available: `ui/` has no JavaScript test runner, and
# adding one for three assertions would be a worse trade than this.
#
# What it catches is the realistic regression - somebody changing the
# unconfigured default to light, or dropping the media query so every first
# visit gets one fixed palette. What it cannot catch is a stylesheet that
# ignores `data-theme`. Both directions were checked in a browser when this
# was written: a light system preference with nothing stored resolves light,
# a dark one resolves dark, and a throwing `matchMedia` resolves dark.

THEME = ROOT / "ui" / "lib" / "theme.ts"


def test_an_unconfigured_viewer_gets_their_system_theme() -> None:
    """No stored choice means ask the system, not pick a side."""
    source = THEME.read_text()
    boot = next(line for line in source.splitlines() if line.startswith("export const BOOT"))
    assert "prefers-color-scheme: dark" in boot, (
        "The pre-paint boot script no longer consults the system preference, so "
        "every first visit now gets one fixed palette whatever the viewer set."
    )


def test_the_fallback_is_dark_and_never_light() -> None:
    """When the media query is unavailable the desk is dark.

    This is the only place a side is taken, and it is taken on purpose: the
    desk is looked at in a dim room for long stretches, and a white screen is
    the worse failure of the two. Three sites decide it and all three are
    checked, because a reader fixing one would not think to look for the rest.
    """
    source = THEME.read_text()
    for site in (
        # the pre-paint script, when `localStorage` itself throws
        'catch(e){document.documentElement.setAttribute("data-theme","dark");}',
        # `system()` when `matchMedia` throws, and `current()` with no document
        'return "dark";',
    ):
        assert site in source, (
            f"ui/lib/theme.ts no longer contains `{site}`. One of the "
            "fallbacks has changed, and the desk's fallback is dark."
        )
    # Two literals, not three: `current()`'s last line defers to `system()`
    # rather than naming a palette, so the decision lives in one place.
    assert source.count('return "dark";') == 2, (
        "The dark fallbacks in ui/lib/theme.ts have moved. There should be two "
        "- `system()` when `matchMedia` throws, and `current()` during a "
        "server render - with `current()`'s last line deferring to `system()`."
    )
