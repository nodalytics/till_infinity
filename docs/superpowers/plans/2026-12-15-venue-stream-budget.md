# Venue Stream Budget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The node counts the venue streams its book will open, clips the book to what the
venue declares it can serve, and names what it clipped.

**Architecture:** A venue declares its stream capacity on its registry row. A new
`node/streams.py` counts demand in the unit the venue meters - one per distinct
`(symbol, granularity)` for bars, one per instrument for ticks - and states the reserve
for streams no desk owns. `_wanted` carries a second running cap beside the core one, so
both budgets clip the same desks in the same order through the existing `_dropped` path.

**Tech Stack:** Python 3.13, nautilus_trader 1.231, pytest, ruff.

**Spec:** `docs/stream-budget.md` (committed `dc31baa9`, corrected `28110a89`)

## Scope

The spec covers two independently shippable subsystems. **This plan is the budget only.**
Composition - the composite bar-type spelling, base selection by `gcd`, the audit of eight
rules' `bar_type` comparisons, `_warm`'s limit scaling, the engine-wide
`time_bars_build_with_no_updates=False`, and the calendar's externality - is a second plan
that depends on this one's capability model.

Plan 2 also carries **multi-timeframe rules**: a rule that reads a context frame coarser
than its decision clock should compose it rather than subscribe it, which costs no stream
at all. `zma` is the reference implementation and already does this -
`frame_bar_type(base, interval)` returns the base itself, a composite of it, or `None`
where the frame is finer, and the rule keys its frames by `.standard()`. Generalising it
means lifting that helper somewhere shared and having the other multi-frame rules use it,
which is also how those rules acquire the `@`-stripping knowledge `zma` has and they lack.

Taking the budget first is not only sequencing. The measured book is ~74 of 180 streams,
and the spec's own rule is to merge only while the budget demands it, so **nothing
composes today**. The budget is the guard that is needed now; composition is the lever
needed when the guard starts binding.

## Global Constraints

- At most **five contiguous comment lines** anywhere in `till_infinity/`. Never raise it.
- `ruff check` **and** `ruff format --check` must both pass. Never `ruff format` a
  directory - name the file.
- Stage by path. Never `git add -A`: the checkout is shared with other sessions.
- No `Co-Authored-By` trailer in any commit.
- `risk/` may not import `node/`. `node/` may import `venues/`.
- Deriv capacity is `PER_SOCKET` (45) x `MAX_SOCKETS` (4) = **180**, per connection.
- A venue that declares **0 is unmetered**, not "no streams allowed".
- Tests run with `uv run pytest`; suites needing the API need `--extra dashboard`.

## Review Focus

Five conditions the spec implies that no task's own happy path exercises. Each has its
test named in the task that owns the code.

1. **A venue declaring 0 must clip nothing** - the unmetered path is every venue but
   Deriv, so treating 0 as an empty budget would clip every desk on MT5, the venue that
   trades. Task 3.
2. **A reserve alone exceeding capacity** - more instruments than the venue serves must
   clip desks to zero and still start, not raise or go negative. Task 3.
3. **One metered venue beside an unmetered one** - the core budget carries over between
   venues and the stream budget must not, or the second venue inherits the first's
   spend. Task 4.
4. **A deployed symbol carrying no desks** - the basket subscribes `deployed(venue)`
   regardless, so the reserve must count it even when the clip left it no desks. Task 2.
5. **An empty book** - no desks and no symbols must produce no warning and no division.
   Task 2.

---

### Task 1: A venue declares what it meters

**Files:**
- Modify: `till_infinity/venues/_registry.py` (the `Venue` dataclass, and the deriv row)
- Test: `tests/test_venue_capacity.py` (create)

**Interfaces:**
- Produces: `Venue.streams: int = 0` - simultaneous venue streams this venue serves, 0
  where it does not meter them.

- [ ] **Step 1: Write the failing test**

```python
def test_deriv_declares_its_measured_capacity():
    assert venues.BY_KIND["deriv"].streams == 180


def test_capacity_matches_the_pool_that_enforces_it():
    from till_infinity.venues.deriv.websocket.pool import MAX_SOCKETS, PER_SOCKET

    assert venues.BY_KIND["deriv"].streams == PER_SOCKET * MAX_SOCKETS


def test_every_other_venue_is_unmetered_until_measured():
    assert [v.kind for v in venues.VENUES if v.streams] == ["deriv"]
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/test_venue_capacity.py -v`
Expected: FAIL, `AttributeError: 'Venue' object has no attribute 'streams'`

- [ ] **Step 3: Add the field and Deriv's number**

Add `streams: int = 0` to `Venue` with a comment saying 0 means unmetered and that the
number is the venue's, not this side's guess - `at_capacity` stays the authority. Set
`streams=180` on the deriv row. State the product rather than importing the pool, so the
registry stays free of a venue's websocket internals; the second test is what stops it
drifting.

- [ ] **Step 4: Run to verify it passes**

Run: `uv run pytest tests/test_venue_capacity.py -v`
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add till_infinity/venues/_registry.py tests/test_venue_capacity.py
git commit -m "venues: a venue declares the streams it serves"
```

---

### Task 2: Count the streams a book demands

**Files:**
- Create: `till_infinity/node/streams.py`
- Test: `tests/test_stream_demand.py` (create)

**Interfaces:**
- Consumes: `Venue.streams` from Task 1; `desks.deployed(venue)`, `desks.spec_for`,
  `desks.source` from `node/desks.py`.
- Produces:
  - `pairs(desks: Iterable[tuple[str, str, str]]) -> set[tuple[str, int]]` - the distinct
    `(symbol, seconds)` a desk set subscribes. A desk whose rule reads no bars contributes
    nothing.
  - `reserve(venue: str) -> int` - streams no desk owns.
  - `capacity(venue: str) -> int` - the venue's declared capacity, 0 when unmetered.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_rules_on_one_clock_are_one_stream():
    assert len(streams.pairs([("bands", "frxEURUSD", "3m"), ("zones", "frxEURUSD", "3m")])) == 1


def test_two_clocks_on_one_symbol_are_two_streams():
    assert len(streams.pairs([("bands", "frxEURUSD", "3m"), ("bands", "frxEURUSD", "5m")])) == 2


def test_a_contract_rule_subscribes_no_candles():
    assert streams.pairs([("deriv_binary", "frxEURUSD", "1h")]) == set()


def test_the_reserve_counts_a_deployed_symbol_with_no_desks(monkeypatch):
    # The basket subscribes `deployed(venue)`, not the surviving desks.
    monkeypatch.setattr(desks, "deployed", lambda venue=None: ("frxEURUSD", "R_75"))
    assert streams.reserve("DERIV") >= 2


def test_an_empty_book_demands_nothing(monkeypatch):
    monkeypatch.setattr(desks, "deployed", lambda venue=None: ())
    assert streams.pairs([]) == set() and streams.reserve("DERIV") == 0
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_stream_demand.py -v`
Expected: FAIL, `ModuleNotFoundError: No module named 'till_infinity.node.streams'`

- [ ] **Step 3: Implement the three functions**

`pairs` maps each desk's interval through `desks.spec_for` to seconds and skips a rule
whose leaf declares no bar type, so a contract rule costs no candle stream. `reserve`
returns `len(desks.deployed(venue))` for the tick streams the basket opens, and **0 for
proposals**: `_subscribe_proposals` subscribes only `if not spec.fixed_payout` and
`deriv_binary` selects fixed-payout alone, so those are polls against the trading rate
bucket, not slots. Say that in a comment - a later reader will otherwise re-add them.

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_stream_demand.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add till_infinity/node/streams.py tests/test_stream_demand.py
git commit -m "node: count the venue streams a book demands"
```

---

### Task 3: Clip the book to the venue's capacity

**Files:**
- Modify: `till_infinity/node/desks.py` (`_wanted`, around lines 646-688)
- Test: `tests/test_desks.py` (append)

**Interfaces:**
- Consumes: `streams.pairs`, `streams.reserve`, `streams.capacity` from Task 2.
- Produces: `_wanted(*, venue=None, budget=None, limit=None, streams_left=None)` -
  `streams_left` is the venue's remaining stream capacity, `None` meaning take it from
  the venue's declaration.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_book_over_capacity_is_clipped_to_fit(monkeypatch):
    # 13 symbols x 3 clocks = 39 pairs against a capacity of 20.
    taken, clipped = desks._wanted(venue="DERIV", streams_left=20)
    assert len(streams.pairs(taken)) <= 20
    assert clipped


def test_a_clip_drops_whole_symbols_not_whole_timeframes(monkeypatch):
    taken, _ = desks._wanted(venue="DERIV", streams_left=20)
    assert {i for _, _, i in taken} == set(desks.intervals())


def test_an_unmetered_venue_clips_nothing(monkeypatch):
    # 0 means unmetered, not a budget of zero - every venue but Deriv.
    monkeypatch.setattr(streams, "capacity", lambda venue: 0)
    assert desks._wanted(venue="MT5")[1] == []


def test_a_reserve_over_capacity_clips_to_zero_and_does_not_go_negative(monkeypatch):
    monkeypatch.setattr(streams, "reserve", lambda venue: 500)
    taken, clipped = desks._wanted(venue="DERIV")
    assert taken == [] and clipped


def test_build_and_importable_clip_identically(monkeypatch):
    # `_wanted` is shared so the live node and a backtest cannot name different desks.
    built, dropped = desks.build("DERIV", limit=4.0)
    out, also = desks.importable("DERIV", limit=4.0)
    assert dropped == also and len(built) == len(out)
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_desks.py -k stream -v`
Expected: FAIL, `_wanted() got an unexpected keyword argument 'streams_left'`

- [ ] **Step 3: Add the second cap to `_wanted`'s loop**

Take the reserve before the loop and subtract it from the cap. Inside the existing loop,
add the desk's `(symbol, seconds)` to a running set; the desk costs a stream only when the
pair is new. Stop when **either** budget would be exceeded, returning `taken` and the rest
as `clipped`, so the existing `_dropped` path reports both kinds the same way. Guard the
unmetered case first: a capacity of 0 skips the stream cap entirely. Clamp the remaining
capacity at zero rather than letting a large reserve make it negative.

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_desks.py -v`
Expected: all pass, including the existing parity assertion at `tests/test_desks.py:385`

- [ ] **Step 5: Commit**

```bash
git add till_infinity/node/desks.py tests/test_desks.py
git commit -m "node: clip a book to the streams its venue serves"
```

---

### Task 4: Spend the capacity per venue, and say what went

**Files:**
- Modify: `till_infinity/node/desks.py` (`build`, `build_all`, `importable`)
- Test: `tests/test_desks.py` (append)

**Interfaces:**
- Consumes: `_wanted(..., streams_left=...)` from Task 3.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_stream_budget_does_not_carry_between_venues(monkeypatch):
    # The core ceiling is the machine's and is spent down across venues; a stream
    # capacity is one venue's connection and resets for the next.
    built, dropped = desks.build_all(("DERIV", "MT5"))
    assert not [name for name in dropped if name.startswith("MT5:")]


def test_a_stream_clip_says_it_was_streams(caplog):
    desks.build("DERIV", limit=99.0, streams_left=5)
    assert "streams" in caplog.text.lower()
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_desks.py -k "between_venues or says_it_was" -v`
Expected: FAIL on the unexpected keyword, then on the absent log line

- [ ] **Step 3: Thread the per-venue capacity and warn on a clip**

`build` and `importable` take `streams_left` and pass it through. `build_all` does **not**
accumulate it: each venue's capacity comes from its own row, unlike `left`, which it
spends down. Where a clip happened, log one line at warning level naming the count and
which budget bound, so an operator can tell a core clip from a stream clip without
reading the desk list.

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest tests/ -q` then `uv run ruff check till_infinity tests` and
`uv run ruff format --check till_infinity tests`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add till_infinity/node/desks.py tests/test_desks.py
git commit -m "node: a stream capacity is per venue, and a clip says which budget bound"
```

---

## Notes for the executor

- **Do not run the suite on tis.** It has 2 cores and carries the live desk.
- A desk unit is `(rule, instrument, interval)`; `_wanted` nests interval innermost so a
  clip drops whole symbols. Preserve that - a timeframe missing from every symbol is the
  bug `_wanted`'s own comment says would be found by nobody.
- The warning is the deliverable as much as the arithmetic. A book silently traded down
  to fit is the incident this exists to prevent.
