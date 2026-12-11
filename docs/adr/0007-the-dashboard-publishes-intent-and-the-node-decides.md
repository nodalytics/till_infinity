# 0007. The dashboard publishes intent; the node decides

- **Status:** Accepted (2026-12-11), proven end to end, nothing built on it yet
- **Date:** 2026-12-11
- **Depends on:** 0002 (services are self-contained), 0006 (a strategy is one file)

## Context

The dashboard is read-only, and that is enforced three ways: the API imports
no adapter (`test_the_dashboard_imports_no_adapter_and_no_node`), its routes
only read, and the container mounts the desk's data `:ro` - the filesystem
refuses a write whatever the code tries.

Wanting to act from the UI - pause a rule, change a cap, run a backtest -
appears to ask for one of those to be given up. The obvious designs each give
up a different one: a control route in the API breaks the import graph; a
command table in the shared volume needs the mount made writable; an HTTP
listener on the node gives the trading process an inbound socket.

**None of that is necessary.** Nautilus carries messages between processes
already, and the desk is simply not using it.

## Decision

**The dashboard publishes a typed intent onto an external message stream. An
actor inside the node receives it, validates it, and decides.** The API never
holds a reference to anything that can trade; it writes a message and stops.

Four parts, all of them required - this was proven on 2026-12-11 and three
earlier attempts failed silently because one part was missing:

1. `LiveDataEngineConfig(external_clients=[ClientId("CONTROL")])`
2. `MessageBusConfig(database=DatabaseConfig(...), external_streams=["control"])`
3. A `@customdataclass` subclass of `Data` - the stream carries nothing else
4. The actor subscribes with `subscribe_data(DataType(Intent), client_id=CLIENT)`

The wire entry has fields `topic`, `type`, `payload`, `encoding` on a stream
named by `streams_prefix`, and the payload is the serialised type:

    {"action":"pause","rule":"zones","type":"ControlIntent",
     "ts_event":"0","ts_init":"0"}

## Why it failed three times first, which is the part worth keeping

`node.py:327` drops a message whose deserialised type is not registered for
streaming, and it does so with a bare `return` and **no log line**:

```python
if not self.kernel.msgbus.is_streaming_type(type(msg)):
    return  # Type has not been registered for message streaming
```

`add_streaming_type` has exactly one caller in Nautilus - `data/engine.pyx:909`
- and it fires only when a data command's `client_id` is in `external_clients`.
So `msgbus.subscribe(topic=...)` registers nothing: the message arrives,
deserialises, and is discarded. The node logs `Listening to streams: ['control']`
throughout, which reads exactly like a working configuration.

Two smaller traps, both of which cost a run: `customdataclass` cannot resolve
its annotations under `from __future__ import annotations`, and a live node
rejects `DataEngineConfig` with "Try using a `LiveDataEngineConfig`".

## What this does not change

**The `:ro` mount stays.** It is the strongest guarantee the desk has that a
dashboard cannot write to trading data, and it costs nothing to keep.

**Validation stays on the node.** `TRADING_STRATEGIES` is checked by preflight
today, and that gate earned its place on 2026-12-11 when it refused an image
naming two retired rules and left the running desk untouched. An intent that
changes which rules run must pass the same check - applied by the actor, on the
node - or the UI becomes a way to apply a bad configuration live rather than
have it refused.

**`types_filter` makes the boundary configuration rather than convention.** The
node can declare that only the intent type crosses, so a mistake upstream
cannot put something else on the bus.

## Consequences

- **Redis becomes a dependency of the control plane.** `DatabaseConfig.type`
  accepts only `"redis"`, which is the same constraint that blocks a SQL
  `CacheDatabaseFacade`, so one Redis serves both. It is single-threaded and
  idle at this message rate; on a two-core host the cost is memory, not CPU.
- **A backtest route is a job, not a request.** Heavy compute must not run on
  the trading host, so the intent dispatches to the lab and the UI reads the
  result later.
- **Nothing is built on this yet.** The mechanism is proven; the intent type,
  the actor and the route are not written. The proof is
  `research/` in the private repository, and the recipe above is enough to
  rebuild it from nothing.
