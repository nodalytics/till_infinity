# Books: a collection of edges with a risk profile of its own

**Opened 2026-12-09**, on the operator's instruction, across several messages:

> *"for strategies can we have 1 strategy per file and a shared or commons or
> utils file or folder for holding reusables: till_infinity/strategies"*
>
> *"it will also help us group strategies per risk profiles, e.g say we want to
> combine different strategies/edges to form a book(collection of strategies)
> and we can have multiple books"*
>
> *"we might not even need the strategies folder in root anymore, maybe inside
> a book, which includes risk+edges(strategies)"*
>
> *"for the risk we can use the execution algorithm interface from nautilus
> trader"*
>
> *"can we put this somewhere else like node: till_infinity/domain"*
>
> *"also somethings in strategies folder can be moved to a separate module(s)
> in node folder"*

Status: **design only. Nothing is built, nothing is moved.** This document was
written against the working tree of 2026-12-09, which carries a large
uncommitted refactor; every count and line number below is of that tree and
some of it may be mid-move. Where a reading is uncertain it says so.

## The why, in the operator's terms

The desk already runs a portfolio and does not have a word for one. Seven rules
are registered in `till_infinity/strategies/leaves.py:111`, each one measured
on its own, and the deploy picks a subset of them with a comma-separated
environment variable:

    TRADING_STRATEGIES=smc-bos-causal,zones

That is a *list*, not a portfolio. Nothing in the code names the set, nothing
attaches a risk budget to the set, and nothing can say "run these four at this
aggression and those three at that one". `AGENTS.md`'s own standing
instruction - *"The book is a portfolio, not one edge. Judge a rule marginally
and measure its correlation"* - is a rule about an object the code does not
have.

A **book** is that object: a named set of (rule, entry) leaves plus the risk
numbers they trade under. Two books means two aggressions, or two instrument
universes, or a proven set beside a probationary one, running in one node and
each judged on its own.

The restructure the operator asks for falls out of that: if a book is a thing,
then a rule should be one file you can list in a book, the machinery every rule
shares should be somewhere that is obviously not a rule, and the pieces of
`strategies/` that are not strategies at all should stop living there.

## The word "book" is already taken four times

This has to be settled before any directory is named, because the repo has
already paid for it once: `till_infinity/utils/codec.py:34` records that the
package "finds `Ensemble` in two modules, **`Book` in three**, and `Reading`
and ..." - a name collision that broke serialisation lookup.

| where | what "book" means there |
| --- | --- |
| `strategies/book.py:140` (`Book`, `Seen`) | the price levels seen so far, per instrument |
| `strategies/sizes.py:142` (`book_of`) | the open positions, as `(feed, sign)` pairs |
| `strategies/basket.py:1` | the whole open position set, judged as one P&L |
| `risk/guard.py` (`Guard.basket`) | the same, as a stop on floating total |
| this document | a named set of edges plus its risk profile |

There is also a second collision in flight: `strategies/exits.py` exports
`Plan` (a stop-and-target geometry) and `risk/plans.py:73` exports `Plan` (a
named risk bundle), and `strategies/__init__.py:130` re-exports the first.

**Decision asked of the operator, not assumed here.** The fifth meaning needs
its own word or it will collide with all four. Candidates, in the order this
document prefers them:

1. **`mandate`** - a named set of edges and the limits they trade under. No
   existing use in the repo; reads correctly in a log line
   (`mandate=core refused: exposure`).
2. **`sleeve`** - the industry word for exactly this. Also unused here.
3. **`book`** with the four incumbents renamed. Honest but it is four renames
   in live code to win one word, and `basket.py`'s and `guard.basket`'s use is
   load-bearing prose in two long docstrings.

The rest of this document writes **`book`**, because that is the word the
operator used and a design that silently renamed the request would be harder
to review. Treat every occurrence as "the fifth meaning, final name pending".

## Goals

1. **A book is a first-class, named object** with a rule set and a risk
   profile, and a deploy names books rather than rules.
2. **One rule per file.** `origins.py` is the only file holding two today
   (`displacement-zones` and `smc-zones`, lines 487-515).
3. **The shared machinery is visibly shared**, in its own place, so it is
   obvious which 9,619 lines every rule depends on and which 4,119 lines are
   the rules themselves.
4. **The things in `strategies/` that are not strategies leave.** Five of them
   are Nautilus `Actor`s the node assembles, not strategies.
5. **Per-book risk is enforced somewhere a new code path cannot miss**, and
   when it refuses it produces a journalled `Refusal` naming the gate.
6. **Every `strategy_id` on the live account is byte-identical before and
   after.** This is the hard one; see Constraints.
7. **Each step is independently verifiable** and shippable on its own.

## Non-goals

- Changing what any rule decides. No rule's logic is touched.
- Changing the entry or exit mechanisms. `entries.py` and `exits.py` move at
  most as whole files.
- Adding a rule, retiring a rule, or re-measuring one.
- Making a book a separate process or a separate Nautilus node. One kernel,
  one cache, one portfolio is what makes exposure answerable at all
  (`node/live.py:140`, `node/desks.py:222`).
- Per-book instrument lists in the first pass. Books select rules first; the
  symbol axis can follow.
- Touching `research/`. It holds 507 references to `till_infinity.strategies`
  and is excluded from the lint gate (`pyproject.toml:144`); it is allowed to
  go stale and must not be swept into this.

## Anti-goals - what makes this a failure even if it works

- **A rule implemented twice.** If two books each hold their own copy of
  `volimpulse.py`, the thing that measured an edge and the thing that trades it
  have been split, which is the one failure `AGENTS.md` opens with and the
  single argument for every structural choice in `node/desks.py:857`
  (`importable` exists so a backtest and the live node cannot name different
  desks).
- **A `strategy_id` that changes.** `node/desks._tag:608` spends seventy lines
  on this: Nautilus matches an external order back to a strategy by
  `strategy_id`, and a renamed desk orphans every order the previous run left
  open. A restructure that renames a class to fit a directory has cost real
  money the first time the node restarts.
- **A book-risk gate that is configured, correct and inert.** The repo has a
  catalogue of these. `risk/plans.py:34` records one in its own docstring:
  `TRADING_RISK_PLAN` is read, printed at start-up and applied by nothing. A
  book cap that no code path consults is strictly worse than none, because it
  reads like a limit.
- **A book that cannot be attributed.** If a position cannot be mapped back to
  the book that opened it, per-book exposure, per-book P&L and per-book
  promotion are all unanswerable, and the cap is arithmetic on the wrong set.
- **A migration commit that moves and edits.** A file move plus a docstring
  reflow in one commit is a diff nobody can review, and the docstrings here
  carry the measurements (`leaves.py:112-132` is a refutation with numbers).
  Moves are pure moves.
- **Churn priced as progress.** There are 649 references to
  `till_infinity.strategies` in the repo (12 inside `till_infinity/`, 134 in
  `tests/`, 507 in `research/`, 2 in `web/`, 1 in `docs/`). A tree that reads
  better and trades the same is worth something; a tree that reads better and
  cost a deploy incident is not.

## Constraints

**This is a live trading desk.** `strategies/__init__.py:7` - *"The only part
of this project that can lose money."* A deploy changes what trades on the next
bar, and the arming gate is `node/live._arm`, which puts Nautilus's
`RiskEngine` in `HALTED` unless `TRADING_LIVE=1`. Anything this design puts
*above* the risk engine runs before that gate.

**Half the desks can never trade on some feeds.** 106 of 192 desks said so at
start-up on a recorded deploy, and `node/desks._wanted:549` clips the set to a
machine budget (`PER_CORE = 8`, raised only by measurement). A book whose rules
are all clipped is a book that silently does nothing, and
`node/desks.build:491` returns the dropped names *precisely* so the caller can
say it out loud - *"a set silently smaller than the one asked for is the shape
of bug this desk has paid for repeatedly"*. Per-book building must return
per-book drops.

**Instruments are held once, node-wide.** `strategies/desk._already_held:1099`
refuses an instrument held by *anyone*: *"Across every strategy, not just this
one... this sees the whole book."* So **two books cannot both hold the same
instrument at the same time** as the code stands. First-taker-wins across
books. Either the first books partition the instrument universe, or that gate
becomes book-scoped - and `_one_bet:1166` records that the measured job of the
adjacent gate is to refuse **6 of 90** positions, so a version that refuses
more is a broader rule than the one that was asked for. Do not widen it
casually.

**`strategy_id` is `ClassName-tag`.** `nautilus_trader/trading/strategy.pyx:149`
- `StrategyId(f"{component_id}-{config.order_id_tag}")` - where `component_id`
is the class name. The tag is
`{symbol}_{E|R|A}{crc32(rule)%997:03d}[_interval][_venue]`
(`node/desks._tag:683`). Two consequences:

- **Moving a module does not change `strategy_id`.** Only the class name and
  the tag do. This is what makes the whole restructure survivable: file moves
  are free, class renames are not. `node/desks.strategy_name:838` reads the
  class name off `strategy_path.rsplit(":", 1)[-1]`, so the module half of the
  path is used for import only, and it is rebuilt per run
  (`node/desks.importable:857`) rather than persisted.
- **The book is not in the tag, and must not be added to it unconditionally.**
  `_tag` spells out what that costs: appending the venue unconditionally "would
  be tidier and would change every existing desk's `strategy_id` once - which
  is precisely what the paragraph above says must not happen". The interval
  suffix is the pattern to copy: `None` for the base case, the name otherwise,
  keyed on the thing itself and not on how many of them there are.

**The import direction is enforced by a test, not by prose.**
`tests/test_service_boundaries.py:123`:

    node       -> everything below it
    strategies -> adapters, risk, statespace, indicators
    risk       -> domain only; it must not know about a strategy
    adapters   -> nothing above them
    indicators -> utils only

`services()` at line 204 discovers layers by looking for a directory under
`till_infinity/` with an `__init__.py`, so **a new top-level package is
automatically in scope** and starts with `allowed = INFRASTRUCTURE` = `{utils,
domain}` only.

**`risk/` may not import `strategies/`, and that rule is scar tissue.**
`test_risk_imports_no_layer_above_it:518` resolves every import under `risk/`
with an AST walk, relative and absolute, because the regex form missed `import
till_infinity.strategies`. The docstring records `guard.py` being placed in
`risk/` on 2026-10-31 and sent back the same day for needing
`strategies.config.Settings`. **Anything a book's risk needs must be reachable
from `risk/` without importing `strategies/`.** This is the single sharpest
constraint on where a book manifest can live, and it decides the
recommendation below.

**Comments stay minimal.** `AGENTS.md:50` - production defaults to *no*
comment, and writes one only for a unit or convention a caller cannot see, a
precondition the types do not carry, something deliberate that looks like a
bug, or a measured limit with the number. The long docstrings in
`strategies/*.py` qualify under the last two and **travel unchanged**; this
design adds no new prose to moved code. New code gets a one-line docstring and
nothing else unless it is recording a measurement.

**Every added gate needs a control.** `AGENTS.md:82` - *"Every added gate needs
a control showing it lets something through. Otherwise 'it refuses 40%' is
indistinguishable from 'it refuses everything'."* Each per-book limit below
owes two tests: one that it refuses, one that it admits.

## What is in `strategies/` today

32 files, 16,519 lines. Four kinds, and the fourth is the interesting one.

### The rules - 6 files, 4,119 lines, 7 rules

| file | lines | rule(s) | leaves |
| --- | --- | --- | --- |
| `structure.py` | 842 | `smc-bos-causal` | `StructureEdge` |
| `bands.py` | 774 | `bands` | Edge, Resting, Arrival |
| `identity.py` | 475 | `identity-arb` | `IdentityEdge` |
| `zones.py` | 619 | `zones` | Edge, Resting, Arrival |
| `origins.py` | 515 | `displacement-zones` **and** `smc-zones` | 6 leaves |
| `volimpulse.py` | 894 | `vol-impulse` | `VolImpulseEdge` |

`origins.py` is the one file with two rules, and the split is cheap:
`SmcZones(Origins)` is five lines (`origins.py:499-503`) over a shared
`Origins` base, `Zone`, `Tuning`, `OriginProfile` and `StructureProfile`. The
registry comment at `leaves.py:144-161` explains why both exist - *"an order
block, a displacement origin and a supply/demand zone are the same candle under
three names"* - so they are two nominators of one zone, and separating the
files must not separate that note from either half.

### The shared machinery - 18 files, 9,619 lines

| file | lines | what |
| --- | --- | --- |
| `config.py` | 1788 | `Settings`, ~169 fields, read from `TRADING_*` |
| `exits.py` | 1533 | `Exits`, `ExitMechanism`, `VenueExit`, `ManagedExit`, `Protection`, `Plan` |
| `desk.py` | 1523 | `DeskConfig`, `Desk` - the gate sequence |
| `profile.py` | 1032 | `Profile` - a rule's numbers and the helpers on them |
| `entries.py` | 567 | the three entry mechanisms and their configs |
| `context.py` | 522 | `Context` - what the rest of the system knows |
| `sizes.py` | 477 | `size()`, `book_of`, `rule_of`, `books_by_rule`, `spec_of` |
| `manage.py` | 318 | moving a stop after the trade is on |
| `warming.py` | 261 | `WarmFromHistory` - 6 in-package importers |
| `leaves.py` | 258 | the registry: `ENTRIES`, `EXITS`, `LEAVES`, `RULES`, `leaf()` |
| `turning.py` | 251 | the turn model's exit, ridden alongside |
| `timeframes.py` | 234 | `Frames` - several clocks, look-ahead refused |
| `spreads.py` | 158 | what a round trip usually costs, per hour |
| `sessions.py` | 155 | when an instrument actually trades |
| `valuation.py` | 155 | asking an analyst what a thing is worth |
| `book.py` | 140 | the levels seen so far, per instrument |
| `crossing.py` | 137 | which way a zone reads on one bar |
| `floors.py` | 110 | pushing a target out until it pays for its risk |

### The actors - 5 files, 1,837 lines, and none of them is a strategy

Each is a Nautilus `Actor`, and **every one is constructed by `node/`**:

| file | lines | actor | built at |
| --- | --- | --- | --- |
| `diagnostics.py` | 998 | `Diagnostics` | `node/live.py:667` |
| `screening.py` | 329 | `VolatileScreen` | `node/desks.py:782` |
| `basket.py` | 204 | `BasketExit` | `node/desks.py:78`, 759 |
| `calendar.py` | 189 | `SessionCalendar` | `node/desks.py:800` |
| `releasing.py` | 117 | `ReleaseWatch` | `node/desks.py:832`, 952 |

This is the operator's sixth message, and the code already agrees with it.
`node/desks.actors:759` says so out loud: *"`BasketExit` is here rather than
among the strategies because its whole subject is other strategies'
positions."* And `node/` already holds two actors of its own -
`node/status.Heartbeat:157` and `node/ladder.LadderActor:175` - so moving these
five into `node/` follows a precedent inside the same package rather than
inventing a home.

### Neither a rule nor shared machinery

`counterfactual.py` (379) records what the desk *refused*, read by
`desk.py:77`. `report.py` (362) scores closed trades from the journal, read in
3 places. These are measurement, not decision, and they are live.

And four modules are imported **only by `strategies/__init__.py`** and by
nothing else under `till_infinity/`:

| file | lines | only importer |
| --- | --- | --- |
| `context.py` | 522 | `__init__.py:123` |
| `turning.py` | 251 | `__init__.py:139` |
| `valuation.py` | 155 | `__init__.py:140` |
| `book.py` | 140 | `__init__.py:102` |

`exits.py:1450` confirms one of them from the other side: *"the `Book` of
levels is not threaded to a strategy"*. And the gate chain those feed is in the
same state: **`Guard.allows` has no caller in `till_infinity/`** - 11 call
sites, all in 4 test files - and `Guard` is constructed in exactly one place,
`basket.py:67`, which calls only `guard.basket(...)`.

**This matters to the design and not only to the tidiness.** A per-book risk
gate attached to `Guard.allows` would be attached to something the live desk
does not call. Whether those four modules are kept, wired up or retired to
`research/retire/` is **a separate decision for the operator**, taken on its
own evidence. A restructure that quietly carries them into a `books/` tree
would be asserting they are live.

## Approaches

### A. `books/<name>/` holds its own edges and risk; root `strategies/` dissolves

This is the operator's third message read literally.

    till_infinity/books/core/{structure.py,zones.py,risk.py}
    till_infinity/books/fast/{volimpulse.py,bands.py,risk.py}

**What it buys.** A book is a directory you can read end to end. Adding one is
a copy; deleting one is `rm -r`. Risk sits beside the edges it governs.

**What it costs, and the first one is fatal.**

- **A rule in two books has to be duplicated or imported across books.** The
  operator's second message is explicit that books *combine* edges, so sharing
  is the normal case, not the exception. Duplication is the opening anti-goal.
  A cross-book import makes `books/fast` depend on `books/core`, which is the
  coupling `test_no_service_gains_a_new_cross_service_import:230` exists to
  catch, and which `test_service_boundaries.py:174` would have to record as a
  debt.
- **Two copies of a leaf class collide or fork.** Same class name in two books:
  Nautilus refuses the second registration (`leaves._with_exit:219` - *"two
  classes of one name would be two `strategy_id` namespaces for one desk, and
  Nautilus would refuse the second registration rather than merge them"*).
  Different names: two `strategy_id` namespaces for one idea, and
  `sizes.rule_of:161` - which recovers a rule from a class name - starts
  answering two rules for one edge. Everything built on that join breaks
  quietly: `books_by_rule`, `scaling.by_agreement`, the ladder's episode count,
  `diagnostics.py`.
- **9,619 lines of shared machinery have nowhere to go.** `desk.py`,
  `exits.py`, `entries.py`, `config.py`, `profile.py` are not a book's
  property. They end up in a `books/common/` that is the old `strategies/` with
  a new name, so the dissolution is nominal.
- **`risk.py` per book cannot live there.** A module under `books/` would be
  above `strategies/` in the layer graph, and `risk/` may not import it - so
  the risk package could never read a book's limits. That is the
  `guard.py`-sent-back failure, pre-arranged.

**Verdict: reject.** It is the shape that makes duplication the path of least
resistance, and duplication is the one thing this repo's whole architecture is
arranged against.

### B. Shared `strategies/` library; thin `books/` manifests reference rules by name

`strategies/` stays as the single implementation of every rule. A book is a
manifest: a name, a set of `(rule, entry)` pairs, and risk numbers.

    BOOKS = {
        "core": Book(
            rules=("smc-bos-causal", "zones"),
            entries=("edge",),
            plan="conservative",
        ),
        ...
    }

**What it buys.** No duplication, ever - there is one `zones.py` and both books
point at it. The registry stays one table. `strategy_id` is untouched. A book
is cheap enough that a probationary book beside a live one is a two-line diff.
The boundary tests need one `LAYERS` row.

**What it costs.** A book is a *selection*, not an isolate: it does not enforce
anything at the engine level, so every per-book limit is arithmetic we do
ourselves over a filtered position set. It also does not satisfy the operator's
third message at all - `strategies/` stays in root, and the book does not
contain the edges, it names them.

**Verdict: the right core, an incomplete answer.** It gets the composition
right and delivers nothing the operator asked for in messages 1, 3 and 6.

### C. Recommended - B's composition, plus the directory work, plus the actors out

Three independent changes that happen to fit:

1. **A book is data, and it lives below everything**, in
   `till_infinity/domain/books.py`. Names and numbers, no behaviour: a book
   name, its `(rule, entry)` set, and either a `plans.Plan` name or an
   `Envelope` override. This is the operator's fifth message taken literally in
   its useful reading, and it is the only placement that works: `domain` is in
   `INFRASTRUCTURE` (`tests/test_service_boundaries.py:79`), so `risk/`,
   `strategies/` and `node/` may all read it and **no layer is crossed.** A
   `books/` package above `strategies/` would be invisible to `risk/` forever.
2. **`strategies/` keeps the implementations and gets two subdirectories** -
   `strategies/rules/` (one rule per file) and `strategies/common/` (the shared
   machinery). The operator's first message, satisfied without duplication.
3. **The five actors move to `node/`**, beside `node/status.py` and
   `node/ladder.py`. The operator's sixth message, with zero `LAYERS` change
   because `node` already imports `strategies`, `risk`, `indicators` and
   `journal`.

**What it buys** that B does not: the tree reads as what it is, `strategies/`
contains only strategies, and the book's risk numbers are reachable from
`risk/` without an illegal import.

**What it costs.** It is a large mechanical diff - roughly 146 import sites
inside `till_infinity/` and `tests/` to repoint, plus 1 README line and the
`per-file-ignores` paths in `pyproject.toml:181` (guarded by
`test_every_lint_exemption_points_at_files_that_exist`). None of it changes
behaviour, all of it is checkable by the suite, and steps 2 and 3 are each
independently shippable - which is why the migration order below puts the
import churn *last*, after the book itself is real and proven.

**Where this says no to the operator.** Message 3 - *"we might not even need
the strategies folder in root anymore"* - is declined, with the reason: the
9,368 lines of shared machinery are not any book's property, and a book that
owned a copy of them would be a second desk. Message 5 read as *"move
`till_infinity/domain/` under `node/`"* is also declined; see the next section.

## Why `domain/` itself does not move under `node/`

The operator's fifth message has two readings. The useful one - put the book
object in `domain/` - is the recommendation above. The literal one - relocate
`till_infinity/domain/` to `till_infinity/node/domain/` - breaks three tests,
and the third is substantive rather than bookkeeping:

1. `test_every_infrastructure_entry_is_real:583` fails: `INFRASTRUCTURE` names
   `domain` and there would be no `till_infinity/domain/`.
2. `test_risk_imports_no_layer_above_it:518` fails: `risk/exposure.py`,
   `risk/guard.py`, `risk/sizing.py` and `risk/quantiles.py` all import
   `..domain`, which would become `till_infinity.node.domain` - the risk
   package reaching above itself, in the exact form that test was written to
   catch.
3. `test_a_layer_only_imports_what_is_below_it[adapters]:500` fails:
   `adapters/mt5/execution.py:1034` and `:1059` import `...domain.magic`. With
   `domain` under `node`, **a venue adapter would depend on the node** - *"an
   adapter that imports a strategy has made the venue depend on what trades on
   it, which is how a second venue becomes impossible."*

`domain/` is below everything on purpose, and that is what makes it the right
home for a book manifest. `domain/__init__.py:19` also notes that three of its
four modules are transitional under Nautilus and shrink toward nothing - so the
answer to "`domain/` feels like the wrong place for this" is that it shrinks,
not that it moves.

## A concrete target tree

Every file that is in `till_infinity/strategies/` today appears exactly once.

    till_infinity/
      domain/
        books.py            NEW  Book, BOOKS, book_of_leaf() - names and numbers only
        models.py                unchanged
        magic.py  costs.py  swap.py  rollover.py  barriers.py  tails.py
      risk/
        envelope.py              unchanged - the 22-number seam a book overrides
        plans.py                 unchanged - the named bundles a book can cite
        exposure.py  guard.py  scaling.py  sizing.py  forecast.py
        quantiles.py  releases.py
        booked.py           NEW  per-book exposure over a filtered position set
      strategies/
        __init__.py              the package facade, repointed
        leaves.py                the registry - unchanged shape, book-aware lookup
        rules/
          __init__.py       NEW
          structure.py           from strategies/structure.py       (smc-bos-causal)
          bands.py               from strategies/bands.py           (bands)
          identity.py            from strategies/identity.py        (identity-arb)
          zones.py               from strategies/zones.py           (zones)
          origins.py             from strategies/origins.py         (displacement-zones)
          smczones.py       NEW  split out of origins.py            (smc-zones)
          volimpulse.py          from strategies/volimpulse.py      (vol-impulse)
        common/
          __init__.py       NEW
          desk.py                from strategies/desk.py
          entries.py             from strategies/entries.py
          exits.py               from strategies/exits.py
          config.py              from strategies/config.py
          profile.py             from strategies/profile.py
          sizes.py               from strategies/sizes.py
          manage.py              from strategies/manage.py
          warming.py             from strategies/warming.py
          timeframes.py          from strategies/timeframes.py
          crossing.py            from strategies/crossing.py
          floors.py              from strategies/floors.py
          sessions.py            from strategies/sessions.py
          spreads.py             from strategies/spreads.py
          counterfactual.py      from strategies/counterfactual.py
          report.py              from strategies/report.py
      node/
        desks.py                 builds books, not a bare rule list
        live.py  backtest.py  ladder.py  status.py  promotion.py  ...
        basket.py                from strategies/basket.py       (BasketExit)
        diagnostics.py           from strategies/diagnostics.py  (Diagnostics)
        screening.py             from strategies/screening.py    (VolatileScreen)
        calendar.py              from strategies/calendar.py     (SessionCalendar)
        releasing.py             from strategies/releasing.py    (ReleaseWatch)

**Four files are deliberately absent from the tree above**, and the absence is
the design: `context.py`, `turning.py`, `valuation.py` and `book.py` (1,068
lines) are imported only by `strategies/__init__.py` and read by nothing else
under `till_infinity/`. Placing them would assert they are live. They stay
exactly where they are until the operator decides keep / wire up / retire, and
that decision is not part of this restructure.

Two naming notes on the tree. `strategies/common/` is the operator's *"shared
or commons or utils file or folder"*; `utils` is already taken by
`till_infinity/utils/`, so `common` avoids a second meaning of a word that
already has one. And `rules/` rather than `edges/` because `RULES`,
`TRADING_STRATEGIES` and `(rule, entry)` are the vocabulary the registry, the
environment and the operator already use (`node/desks.py:28` - *"A deploy
should not have to learn a new vocabulary at the same time as a new engine"*).

## How risk attaches to a book

### The seam already exists

`risk/envelope.Envelope:55` is a frozen dataclass of **the twenty-two numbers**
the gates and the readout read, with **no defaults by design**
(`risk/envelope.py:17`) so a number cannot come to live in two places. It is
built by `Settings.envelope()` at `strategies/config.py:1462` and handed down
as an argument.

That is what a book overrides. A book is:

    name + {(rule, entry), ...} + (a plans.Plan name or an Envelope override)

`risk/plans.py:163` already holds three named bundles whose *"differences are
ratios, not opinions"* - each keeps the same relationship between per-trade
risk and the daily stop. A book citing a plan name is therefore a book choosing
an aggression, which is exactly the operator's *"group strategies per risk
profiles"*. The gap `plans.py:34` records in its own docstring -
`TRADING_RISK_PLAN` read and applied by nothing - is work this design has to
do, not work it can assume.

### Where the three kinds of limit go

| limit | where it attaches | why there |
| --- | --- | --- |
| lots from a risk budget, and the ten reduction scalers | `strategies/desk._sized:651` -> `sizes.size(...)`, with a new `book=` alongside the existing `rule=` and `by_rule=` | the only path to a size, holds the `Intent` with its stop distance, and can return a `Refusal(gate=...)` that reaches the journal |
| per-book exposure, crowding, agreement | a new `risk/booked.py` over `exposure.measure` / `agreement`, called from the same place | `risk/exposure.py:18` weights every position by **the money it has at risk**, which is a number only the intent's stop gives |
| a hard cap a new code path cannot miss | `max_notional_per_order` via `node/promotion.Allocation.limits:525` | applied where every order passes, not wherever we remembered to multiply |

The third row has a real limitation, stated plainly: `max_notional_per_order`
is a **per-instrument, node-wide** mapping on the risk engine
(`node/promotion.py:528`). It can express a per-book cap only while books do not
share an instrument - which, given `_already_held`, they cannot anyway in the
first pass. Beyond that it cannot express "this book may hold 2% of equity at
risk in total", and nothing in the engine can.

`risk/__init__.py` already settled why: on 1.231.0 the `RiskEngine`'s *entire*
public surface is `set_max_notional_per_order`, `set_trading_state` and
`reset`, and every actual check is private with no registration hook. **Risk is
not pluggable.** That is unchanged by books.

### Attributing a position to a book

Per-book anything requires mapping an open position back to its book, and the
only identifier the engine carries on every order, fill and position is
`strategy_id`.

`sizes.rule_of:161` already does the analogous job: it splits `strategy_id` on
the first hyphen to get the class name, then looks the class up in
`LEAVES`. The same trick extends to books, with a precise condition:

> **A position is attributable to a book iff the book partition is a function
> of `(rule, entry, symbol, interval)`** - because all four are recoverable
> from `strategy_id`: `rule` and `entry` from the class name via `LEAVES`,
> `symbol` and `interval` from the tag (`node/desks._tag:683`).

So two books may share a rule, provided they do not share a full
`(rule, entry, symbol, interval)` tuple. The manifest holds the forward map and
`domain/books.book_of_leaf()` inverts it. **No tag change, no `strategy_id`
change, nothing orphaned.**

If two books ever must run the same tuple - which `_already_held` makes
pointless today, since only one of them could hold the instrument - then the
book enters the tag, and it must do so on `_tag`'s own asymmetry: `None` for the
default book and the name otherwise, so the deploy that exists today keeps
byte-identical tags. Anything else renames every live desk once.

### The verdict on `ExecAlgorithm`

Read in the installed package at
`.venv/lib/python3.13/site-packages/nautilus_trader/execution/algorithm.pyx`
(1,596 lines, 1.231.0). Nothing in `till_infinity/` or `tests/` references
`ExecAlgorithm` today.

**What it actually is.** `cdef class ExecAlgorithm(Actor)` (line 88) - an
Actor, not a Strategy. `register()` at line 150 is handed a **read-only**
`PortfolioFacade` and a **read-only** `CacheFacade`, and registers one endpoint,
`f"{self.id}.execute"`. `Trader.add_exec_algorithm`
(`nautilus_trader/trading/trader.py:460`) refuses a duplicate id. It is
configurable on both paths: `exec_algorithms` is a field of
`NautilusKernelConfig` (`nautilus_trader/system/config.py:120`), so both
`TradingNodeConfig` and `BacktestEngineConfig` take it.

**How an order reaches it.** `Strategy.submit_order`
(`nautilus_trader/trading/strategy.pyx:890-896`) routes the `SubmitOrder`
command to **either** the emulator, **or** the algo when
`order.exec_algorithm_id is not None`, **or** the risk engine. So the algo is
*upstream of the `RiskEngine`*, interposed on one order, and only when the order
itself carries its id. The algo's own `submit_order` (line 1137) then calls
`_send_risk_command`, so nothing it forwards bypasses the risk engine.

**What it can genuinely do.** More than its name suggests:
`spawn_market` / `spawn_limit` / `spawn_market_to_limit` (lines 853-1136) slice
a primary order into children, optionally reducing the primary;
`modify_order_in_place` (line 1368) mutates an `INITIALIZED` or `RELEASED`
order's quantity before it is sent - **so it can apply a reduction-only
multiplier**; `modify_order` and `cancel_order` (lines 1244, 1476) act on live
orders. And as an Actor it has the whole portfolio and cache to read. Taken
together that is a real temptation, and it is worth saying so rather than
dismissing the operator's suggestion.

**It is still the wrong seat for portfolio-level risk, for five concrete
reasons.**

1. **It is opt-in on the order, so it can go quiet.** `exec_algorithm_id` is a
   field the strategy sets when constructing the order. A desk that forgets it
   gets no book risk at all, silently - and *"a guard that goes quiet when its
   subject moves is worse than no guard, because it reports success"*
   (`tests/test_service_boundaries.py:40`). `desk._sized` cannot be forgotten:
   it is the only way an `Intent` acquires a volume.
2. **It has no refusal.** There is no `deny` anywhere in `algorithm.pyx`
   (compare `Strategy._deny_order`). To decline, the algo must either not call
   `submit_order` - leaving an `INITIALIZED` order in the cache forever, with
   nothing journalled - or `cancel_order` a primary the venue has never seen:
   `INITIALIZED` is in `LOCAL_ACTIVE_ORDER_STATUSES`
   (`nautilus_trader/model/orders/base.pyx:87`), so that path skips the
   pending-cancel event and sends a `CancelOrder` for an order with no
   `venue_order_id`. Neither produces the `Refusal(gate=...)` row that
   `desk._refuse:816`, the journal, `diagnostics.py` and `report.py` are all
   built on. **A book cap that cannot say "declined: book-exposure" is a cap
   whose work is invisible**, and an invisible cap is this repo's most
   expensive recurring bug.
3. **It sees an order, not an intent.** Book risk is money-at-risk, and
   `risk/exposure.py:18` is explicit that lots and notional are the wrong units
   - *"Every position here contributes the money it has at risk."* That needs
   the stop distance, which lives on the `Intent` and is spread across a
   bracket's three orders, not on any one of them. Re-deriving it inside the
   algo would put one risk number in two places, which ADR 0004 forbids by
   name.
4. **An Actor's order powers are tied to a primary order, so it cannot act on a
   book.** This is already solved here, differently and better:
   `strategies/basket.py:161` - *"An Actor has no order factory and should not
   have one: it would be submitting under its own identity, and the position's
   `strategy_id` would then no longer name what opened and closed it."* So
   `BasketExit` publishes a close request on `topics.COMMANDS` and the owning
   `ExitMechanism` acts on it, filtered by `strategy_id`. For book-level
   *action*, an `ExecAlgorithm` has no advantage over the plain Actor the desk
   already runs - and it cannot flatten a book at all without an order in hand.
5. **It runs on the wrong side of the arming gate.** `node/live._arm` halts the
   `RiskEngine`, and `strategies/__init__.py:28` names the property that buys:
   the gate sits *"below the strategies and above the client, so nothing a
   decision, an exit or a managed stop does can route around it."* An
   `ExecAlgorithm` sits **above** the risk engine, so book risk placed there
   would be the one component running before the arming gate.

**What `ExecAlgorithm` is right for here, and it is one thing:** slicing a
single order's execution. Working a size into a thin quote, or expressing a
partial take as spawned reduce-only children. That is literally the class's
job - the shipped example is
`nautilus_trader/examples/algorithms/twap.py`. Note that the desk has no DOM
and `real_volume` reads 0, so there is nothing to time a slice against today;
the use is available, not yet evidenced. If a book ever needs it, it attaches
per instrument and has nothing to do with the book's risk profile.

**So: no.** Per-book sizing and exposure go in `desk._sized` -> `sizes.size` ->
a new `risk/booked.py`, where the intent still carries its stop, the gate cannot
be skipped, and a refusal has a name.

## Migration order

### Step 0 - the book exists and changes nothing

Add `till_infinity/domain/books.py` with a frozen `Book` dataclass and a
`BOOKS` registry containing **exactly one** book, `default`, whose rule and
entry sets are what `TRADING_STRATEGIES` and `TRADING_ENTRIES` resolve to
today. Add `TRADING_BOOKS` to `node/desks.py` as a *narrowing* of
`TRADING_STRATEGIES`, read the same way `rules_for:141` narrows per clock
(*"a clock cannot enable a rule the node is not running, only narrow one"*) and
raising on an unknown name for the same recorded reason - three deploys that
were built, tagged, health-checked and ran none of the code they claimed.

No file moves. No class renames. No risk change.

**Why this first.** It is independently verifiable by the one test that makes
every later step safe, and it is the control `AGENTS.md:82` demands:

- **The identity test.** `desks.build()` and `desks.importable()` with
  `TRADING_BOOKS=default` produce the same desks, in the same order, with
  **byte-identical `order_id_tag`s and `strategy_id`s** as with `TRADING_BOOKS`
  unset. This is the gate that proves books are additive, and it is the one
  that would catch a tag change before a deploy does.
- **The control.** A second book naming a subset builds strictly fewer desks,
  and the names it drops are returned rather than logged - the property
  `desks.build:491` already guarantees for the machine ceiling.
- **The refusal.** `TRADING_BOOKS=nonesuch` raises, naming the known books.
- **The `.env.example` join.** `tests/test_entrypoints.py:610` and `:638`
  already assert that every rule and `(rule, entry)` pair named in
  `.env.example` exists in `RULES` and `LEAVES`. Books need the same test, or
  a book name can rot in a shipped config indefinitely - which is the exact
  failure that test records, 27 container restarts.

**Boundary tests:** none change. `domain` is already in `INFRASTRUCTURE`
(line 79), and `node` may already read it.

### Step 1 - per-book risk, on the path that cannot be skipped

Give `Book` an envelope source: a `plans.Plan` name, or named `Envelope` field
overrides. Thread `book=` into `sizes.size:377` beside the existing `rule=` and
`by_rule=`. Add `risk/booked.py` computing per-book exposure from a
book-filtered position set, using `domain.books.book_of_leaf()` to attribute a
`strategy_id`.

While doing it, close the gap `risk/plans.py:34` records: a plan that is read
and applied by nothing is the anti-goal in the live tree already, and a book
citing a plan name must actually get that plan's numbers.

**Verification.** Two tests per limit, as the house rule requires: one showing
the book cap refuses, one showing it admits. Plus the invariant that the
`default` book's sizing is **unchanged to the cent** - the `Envelope` has no
defaults, so a book that overrides nothing must project exactly
`Settings.envelope()`.

**Boundary tests:** none change. `risk/booked.py` imports `domain` and `risk`
only, which is precisely what `test_risk_imports_no_layer_above_it:518` allows
- and the reason the manifest went in `domain/` rather than a `books/` package.

### Step 2 - the actors move to `node/`

Move `basket.py`, `diagnostics.py`, `screening.py`, `calendar.py`,
`releasing.py` into `node/`. Pure moves: no class renamed, no docstring
touched. Repoint the 10 absolute imports in `node/desks.py` and
`node/live.py:667`, the one `basket.py:202` self-import, and the 5 test files
that name those module paths.

**Verification.** Actor `component_id`s are derived from class names
(`node/desks.py:759` - `f"BasketExit-{venue}"`), so they are unchanged.
`actor_path` in `importable_actors:922` is rebuilt per run and not persisted.
The suite is the check.

**Boundary tests:** none change - `node` already imports everything below it.
`DEBTS["strategies"]` is `frozenset({"journal"})` (line 174) and
`test_a_paid_debt_is_deleted:263` fails if that debt becomes stale, so **check
whether `journal` is still imported from `strategies/` after the move** -
`diagnostics.py` is the likeliest holder of it. If it is not, delete the entry;
the list can only shrink.

### Step 3 - one rule per file

Split `origins.py` into `origins.py` (`Origins`, `OriginsEdge/Resting/Arrival`,
plus `Zone`, `Tuning`, `OriginProfile`, `StructureProfile`) and `smczones.py`
(`SmcZones` and its three leaves, importing the base). Class names unchanged,
so `LEAVES` keys and every `strategy_id` are unchanged. The registry comment at
`leaves.py:144-161` explaining why both rules exist must be split with them, not
left pointing at one half.

**Verification.** `tests/test_origin_zones.py` passes untouched; `RULES` is the
same 7 names in the same order (it is `tuple(dict.fromkeys(...))` over
`LEAVES`, so order follows the table).

### Step 4 - the directory split

Create `strategies/rules/` and `strategies/common/`, move every file, repoint
~146 import sites in `till_infinity/` and `tests/`, update `pyproject.toml:181`
per-file-ignores paths and the one README line at `README.md:190`.

**Why last.** It is the largest diff and buys the least: steps 0-3 deliver the
book, its risk and the actor move, and this one delivers readability. Done last
it lands on a tree where the book already works, so a failure is unambiguously
about an import path.

**Do not** add re-exports to soften it. `strategies/__init__.py:38` -
*"a name re-exported from two packages is a name whose owner nobody can tell."*
One clean move, one commit, no compatibility shims.

**Boundary tests:** `imports_of:209` counts a relative import *only at the
depth that reaches `till_infinity` itself*, so a file moving from
`strategies/x.py` to `strategies/common/x.py` changes `from ..risk import y`
into `from ...risk import y`, and the dot count must change with the depth or
the import silently stops being counted as a cross-layer reach. That is the one
subtle hazard in this step: **a boundary scan that stops seeing an import reads
exactly like a boundary that is clean.** Assert the count of cross-layer
imports before and after, not just that the tests pass.

## What is left to the implementer

- **The fifth meaning's name.** `book`, `mandate` or `sleeve`, and whether the
  four incumbents get renamed. Operator's call; everything else is mechanical
  once it is chosen.
- **What the first two books actually are.** This design builds the mechanism;
  which edges group with which, and at what aggression, is a measurement
  question and belongs to the discovery line in `AGENTS.md:277`, not here.
  Note `AGENTS.md`'s 2026-12-01 instruction: a rule is judged *marginally*,
  by what it adds to the book - which is an argument for books and also the
  method for populating one.
- **Whether `_already_held` becomes book-scoped.** Stated as a constraint
  above, not resolved. It is a behaviour change on a live desk and the adjacent
  gate's measured job is to refuse 6 of 90 positions. Until it is resolved, the
  first books should partition the instrument universe.
- **The four unread modules.** `context.py`, `turning.py`, `valuation.py`,
  `book.py` - 1,068 lines imported only by the package facade - and with them
  `Guard.allows`, which no production code calls. Keep, wire up, or retire to
  `research/retire/`. A separate decision on separate evidence.
- **Per-book instrument lists.** Deliberately out of scope. If books are to
  select symbols as well as rules, `node/desks.symbols_for:260` is the seam and
  the per-clock narrowing in `rules_for:141` is the pattern.
- **Whether a book gets its own `BasketExit`.** `basket.py:67` builds one
  `Guard` from `Settings.from_env().envelope()`. A per-book basket stop means
  one actor per book with that book's envelope, and `component_id` would need
  the book in it - which is safe for an actor in a way it is not for a
  strategy, since nothing indexes an open order by `component_id`. Unverified:
  whether Nautilus persists actor state keyed on `component_id` in a Redis
  cache. Check before relying on it.
- **Backtest parity.** `node/backtest.run_config:252` takes `actors=` and
  `strategies=`; `node/desks.importable:857` builds the strategy side. Books
  must flow through both or the thing that measures and the thing that trades
  diverge - which is what that function exists to prevent. A test that one
  book's `build()` and `importable()` name the same desks already has a
  precedent in the suite.

## Where this document is unsure

- **The uncommitted refactor.** Counts, line numbers and "imported only by"
  claims are of the 2026-12-09 working tree. `DeskConfig.rule`'s comment says
  it is *"Read by nothing"* (`desk.py:86`) while `desk._sized:679` passes
  `rule=self._cfg.rule` into `sizes.size` - so that comment is stale, or the
  tree is mid-move. Re-check before quoting it.
- **`Guard.allows` having no production caller.** Established by grep over
  `till_infinity/`, `tests/` and `web/`. If the uncommitted work wires it up,
  the warning in "Neither" above changes from "dead" to "about to be live", and
  per-book gates may belong there after all.
- **Redis-backed actor state.** Not investigated. `node/live._cache:179`
  documents the position/order side thoroughly and says nothing about actors.
- **Whether `ruff format` reaches Python blocks in markdown here.**
  `AGENTS.md:13` warns that it does; `pyproject.toml:138` declares no
  `extend-include` for `*.md`. This file therefore uses indented blocks rather
  than fenced `python` ones, to keep a docs-only commit off that gate either
  way.

## Operator decisions, 2026-12-09

Both questions this document raised were put to the operator and answered
**yes**:

1. **The first books partition the instrument universe.** `desk._already_held`
   refuses an instrument held by anyone node-wide, so two books cannot both
   hold one instrument today. Partitioning is accepted as the starting
   constraint rather than something to lift first. A position therefore stays
   attributable to a book exactly while the partition is a function of
   `(rule, entry, symbol, interval)` - all four recoverable from
   `strategy_id` without reading `_tag`.

2. **Book risk is not to be hung on `Guard.allows`.** `Guard.allows` has no
   production caller, and the 1,068 lines in `strategies/` reachable only
   through the package facade (`context.py`, `turning.py`, `valuation.py`,
   `book.py`) are confirmed as dead rather than dormant. A book gate placed
   there would be a gate on dead code. The seat for book risk stays
   `desk._sized` -> `sizes.size` with a new `book=`, plus a new
   `risk/booked.py`.

Neither answer changes the recommended approach or the first migration step:
`domain/books.py` holding one book, `default`, equal to today's resolved
`TRADING_STRATEGIES`/`TRADING_ENTRIES`, gated by an identity test on
`order_id_tag` and `strategy_id`.

## Step 0 as built, 2026-12-09

Done and verified. Files touched:

| file | what |
| --- | --- |
| `till_infinity/domain/books.py` | new. `Book`, `DEFAULT`, `BOOKS`, `named()`, `running()` |
| `till_infinity/node/desks.py` | `books()`, `_booked()`; `rules()` and `entries()` narrowed |
| `till_infinity/strategies/config.py` | `_booked()`; `Settings.strategies` narrowed the same way |
| `till_infinity/domain/__init__.py` | the package table gains a `books` row |
| `.env.example` | `TRADING_BOOKS=`, empty, in its alphabetical block |
| `tests/test_desks.py` | seven tests; `TRADING_BOOKS` added to the `_env` fixture |
| `tests/test_entrypoints.py` | the `.env.example` book join |

**The identity gate passes on the shipped configuration**, not only on a
test's. With `.env.example`'s own `TRADING_SYMBOLS=EURUSD,GBPUSD`,
`TRADING_INTERVALS=1m,5m` and `TRADING_STRATEGIES=smc-bos-causal`, setting
`TRADING_BOOKS=default` builds the same 4 desks with byte-identical
`order_id_tag`s, byte-identical `strategy_id`s, identical importable configs
and identical clip lists. Full suite 2,628 passed, 8 skipped. No boundary test
changed, as predicted.

### One deviation, and why

The step as written scoped the narrowing to `node/desks.py`. Building it
surfaced a second reader of the same environment variable:
`strategies/config.py` resolves `Settings.strategies`, which `Diagnostics`
hands to `judge` to check a magic-number slot and a heard producer **per
rule**. Narrowing only the desks would therefore have made a booked deploy
report a missing producer for a rule it had deliberately dropped - an alarm
firing for something nobody is running, which is how real alarms stop being
read.

So the resolution lives in `domain.books.named()` and
`domain.books.running()`, and both callers use it rather than deriving it
twice. That placement is the same reason `domain` was chosen in the first
place, and the duplication it avoids is a failure already on record here: a
`TRADING_SYMBOLS` split derived two ways disagreed on exactly the names
containing a space. `test_a_book_narrows_what_reports_as_well_as_what_trades`
pins the agreement.

A pre-existing divergence was found and **left alone**: `config._names` splits
on commas only while `desks._names` splits on commas or spaces, so
`TRADING_STRATEGIES=bands zones` resolves to two names for the desks and one
for `Settings`. It is documented in both functions already, `.env.example`
names a single rule so no deployment meets it, and it is not this step's.

### Not built, deliberately

`book_of_leaf()` is named by step 1 and was **not** added. A function read and
applied by nothing is the anti-goal this document argues against, and the live
tree has the lesson twice: `Guard.allows` has no production caller, and four
news adapters were built and are read by nothing. It arrives with the caller
that needs it.

## Step 1 as built, 2026-12-09

Done and verified. Full suite **2,649 passed, 8 skipped** (2,628 before, so the
21 new tests are the whole difference), `ruff check` and `ruff format --check`
clean on every touched file, and **no boundary test changed** - `risk/booked.py`
imports `domain` and `risk` only, which is what
`test_risk_imports_no_layer_above_it` allows and the reason the manifest went
into `domain/` rather than a `books/` package.

| file | what |
| --- | --- |
| `till_infinity/domain/books.py` | `BOOKABLE`; `Book.plan`, `Book.limits`, `Book.limit()`, `Book.__post_init__`; `_partitions()`, `partition()`, `book_of_leaf()` |
| `till_infinity/risk/booked.py` | new. `Limits`, `limits_of()`, `breach()`, `bookable()`, the two gate names |
| `till_infinity/strategies/sizes.py` | `leaf_of()`, `by_book()`; `size(booked=, in_book=)` |
| `till_infinity/strategies/desk.py` | `DeskConfig.book`; `_sized` passes the book's limits and its own positions |
| `till_infinity/node/desks.py` | `build()` and `importable()` set `book=` from `book_of_leaf` |
| `till_infinity/risk/__init__.py`, `till_infinity/risk/plans.py` | the `apply_plan`-has-no-caller gap is closed; both records corrected |
| `tests/test_booked.py` | new, 21 tests |

### The three decisions that were not in the step as written

**1. A book's plan beats the environment, which inverts `plans.py`'s rule.**
`risk/plans.py` says a plan is a floor and any `TRADING_*` that is actually set
wins over it. That is right for a *deployment*, where the environment is the
operator being more specific than a named bundle. A book is more specific
still: it is a subset of the deployment, named precisely so that it can differ
from it. Had the environment won here, a deployment that set
`TRADING_RISK_FRACTION` at all would make **every** book's plan inert while
start-up went on printing it - this repository's signature failure rather than
a cautious default. The order is `limits` -> `plan` -> the deployment.

**2. Two of the four fields fall through to the deployment and two do not.**
`risk_fraction` and `max_risk_money` are *inputs to an arithmetic* -
`sizing.lots` cannot run without them - so a book silent about them gets the
deployment's. `max_positions` and `max_leg_positions` are *caps*, and a cap
defaulting to the node-wide value is a cap that by construction can never be
the binding one, since `Guard` already refuses on `max_positions` across
everything. Silent means **off**, and off is visible as a zero.

**3. `BOOKABLE` is four fields, and the list is short on purpose.** A book may
set `risk_fraction`, `max_risk_money`, `max_positions` and
`max_leg_positions`, and nothing else. `Book.__post_init__` raises on any other
name, at **import**, because a book is module-level data - so a typo fails in
the suite rather than on a deploy. A fifth field arrives with the code that
reads it;  `test_every_bookable_field_is_resolved_into_a_number` joins the
names `domain` publishes against the fields `Limits` actually resolves, in both
directions, and `booked.bookable()` reads them off `Limits` rather than off
`BOOKABLE` so the join is not a list compared with itself.

### The deviation that matters: this is not money at risk

The step says per-book exposure goes "over `exposure.measure` / `agreement`".
It does not, and it cannot today.

`exposure.measure` takes `risk_of[ticket]` - money at risk per position - and
`risk/exposure.py:18` is right that this is the only sound unit. The only
authority for that number is the `Intent` the opening desk sized the trade
against, and `ExitMechanism._held` keeps it **per strategy**. One desk cannot
supply it for a position another desk opened, and a book spanning desks is the
entire point of a book.

The tempting repair is a process-wide `position_id -> risk_money` register,
written where `exits._decided` already writes the journal row. It is the wrong
one, and specifically: it would read **empty after a restart** while the
Redis-backed cache still held every position, so a book's exposure would
measure zero and its cap would admit freely at exactly the moment the node had
come back. `restore-drops-deque-maxlen` is the note that this desk's restart
path really does lose in-memory bounds, and *"a guard that goes quiet when its
subject moves is worse than no guard, because it reports success."*

So the two caps are in the units the **cache alone** can answer, and are
therefore restart-proof:

| cap | gate | what it counts |
| --- | --- | --- |
| `max_positions` | `book-positions` | how many positions this book holds, from `sizes.by_book` over `cache.positions_open()` |
| `max_leg_positions` | `book-leg` | the worst currency leg of this book, net, via `exposure.leg_vector` - the 2026-11-10 failure of eight positions all long USD, as a limit |

Both are checked **before** `sizing.lots`, so a refusal names the book's cap
rather than reporting a size for a trade the cap had already declined, and
both are checked against the book's holdings **plus the trade under
consideration** - `exposure.would_be`'s pattern - so a cap cannot admit its own
breach and then fire one trade late.

A money-weighted per-book cap waits on a register of money at risk that
survives a restart. That is a decision on its own evidence, and it is now the
one thing standing between this and the design's row 2 as written.

**`max_leg_positions` is a count and not a share**, deliberately. A share
degenerates: each position contributes `+1` to one leg and `-1` to another, so
one position is always 100% one-way and any cap below 1.0 would refuse a
book's first trade. A count has no degenerate case and reads directly - "this
book may be three deep on the dollar."

### What a book's limits are not

**They are not environment variables.** `TRADING_BOOKS` names which books run;
what a book *is* - its leaves, its plan, its caps - is code in
`domain/books.py`. A book is a reviewable object with a name, and the
alternative is `TRADING_BOOK_CORE_MAX_POSITIONS`, which is both a combinatorial
explosion and a limit nobody can diff. `.env.example` is unchanged by this
step.

### Carried forward

- **The money-at-risk register**, above. Until it exists, a book cannot cap
  what it has at risk, only how many positions it holds and how one-way they
  are.
- **`_already_held` is still node-wide**, so the operator's partition decision
  of 2026-12-09 still binds: the first books must partition the instrument
  universe. `_partitions` raises when two running books claim one leaf, which
  is the narrower condition attribution actually needs, and its docstring
  records the key it widens to - `(rule, entry, symbol, interval)` - once books
  select symbols.
- **No book but `default` exists.** The mechanism is built and tested; which
  edges group with which, and at what aggression, is the measurement question
  `AGENTS.md:277` owns. `test_booked.py` registers its books with
  `monkeypatch.setitem`, so the shipped registry stays one entry long until
  somebody names a real one.
- **Step 1 did not touch `node/promotion.Allocation.limits`** - the third row
  of "where the three kinds of limit go". `max_notional_per_order` is a
  per-instrument, node-wide mapping, so while books partition the instrument
  universe it can express a per-book cap, and while they do not it cannot. It
  is deliberately left until a book exists to attach it to.
