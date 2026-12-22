# ACE Studio v2.3.20

v2.3.20 is a database-first performance and reliability release. It reduces local overhead around BRAIN work without changing research semantics or pretending remote BRAIN latency can be eliminated.

## Faster simulation start and persistence

- Fresh simulations no longer scan the exact-result cache before submitting new BRAIN work.
- `prefer_cache` and `cache_only` compute all semantic fingerprints once and query cached trials in bounded `IN (...)` batches instead of opening one database session/query per configuration.
- Cache hits write one aggregate audit event per reuse batch instead of one durable audit transaction per result.
- The read-side `sim_results` ledger is inserted in one transaction per completed stats batch.
- Normalized candidate/configuration/trial/metric/audit persistence is atomic in one transaction per trial rather than a sequence of independent commits.
- Operator/field usage counters use SQLite upsert operations rather than read-then-write queries.

## SQLite is the durable source of truth

- WAL remains enabled so readers and the bounded writer can overlap.
- The SQLAlchemy pool is deliberately small (default 3 connections + 1 overflow) because large SQLite pools add page-cache memory and write contention without parallelizing SQLite writes.
- Each pooled connection uses a bounded default SQLite page cache (8 MiB, configurable with `ACE_SQLITE_CACHE_KIB`).
- `busy_timeout` remains 30 seconds for reliability under temporary lock contention.
- WAL autocheckpointing and a journal-size limit bound long-running WAL growth.
- `PRAGMA optimize` runs after migration/schema work so the query planner can refresh statistics efficiently.
- New composite indexes match hot simulation, trial, My Alphas, catalog, and durable-job query shapes.

## Less memory/cache growth

- BRAIN data-field DataFrame caching is a tiny bounded LRU (default four entries) instead of an unbounded process-lifetime dictionary.
- The LLM response cache has a TTL, bounded entry count, and a smaller disk-size limit.
- The in-memory background-job registry keeps a bounded terminal working set while SQLite retains durable job history.
- Job logs are bounded and SQLite progress snapshots/events are coalesced; the UI still receives in-memory progress immediately.

## Faster read-side dashboards

- Overview operator intelligence reads durable aggregate usage rows rather than materializing every simulation result.
- Result-family intelligence analyzes a bounded recent sample while separately reporting the true total result count.
- Field availability filters are pushed into SQLite instead of loading the entire availability table and filtering in Python.

## Legacy database reliability

Migration `20260924_09` adds performance indexes and repairs known compatibility columns. Startup also performs a narrow idempotent compatibility check for historical databases whose migration stamp advanced without actually receiving legacy `sim_results` fields such as `test_period`. It never drops or retypes user data.

## Cache policy semantics

ACE now makes the intended distinction explicit:

- **Fresh** — no exact-cache lookup; submit new BRAIN work as quickly as validation allows.
- **Prefer cache** — bulk exact-cache lookup first, then submit only misses.
- **Cache only** — local/offline exact-cache lookup and no BRAIN session requirement.

Caches are accelerators only. SQLite remains the durable source of truth.

## Windows release integration

- The executable includes Alembic configuration and migration assets, so existing installations receive the database upgrades when launching the packaged app.
- The original maintainer signing identity under `~/.ace_studio_keys` is retained.
- No Osmosis allocator routes, service or UI are included. Empty compatibility migrations preserve the revision chain for existing databases.
- A copy of the previous desktop database upgraded successfully to `20260924_09`, with unchanged existing-table row counts and a clean SQLite integrity check.
- See [the local performance review](LOCAL_PERFORMANCE_REVIEW_2.3.20.md) for the next recommended optimizations.
- Validation: 224 backend tests passed, frontend production build passed, and the packaged executable served the frontend and upgraded its isolated database to `20260924_09`. Live BRAIN simulations and LLM generation were not exercised by these checks.
