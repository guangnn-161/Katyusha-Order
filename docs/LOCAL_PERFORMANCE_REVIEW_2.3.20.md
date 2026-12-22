# ACE Studio v2.3.20 local performance review

This review concerns local startup, rendering, memory, serialization and SQLite work. It does not claim to reduce BRAIN's response times. Findings are based on the imported v2.3.20 source and local build/startup checks, not a before-and-after performance benchmark.

The first five priorities below are implemented in [v2.3.21](RELEASE_2.3.21.md). Relocating existing user databases remains a separate, explicit migration decision.

## What the upgrade already improves

- Research context no longer saves full dataset and field arrays in localStorage.
- BRAIN field DataFrames use a four-entry LRU by default.
- LLM memoization is bounded by entry count, age and disk size.
- Terminal jobs and logs have bounded in-memory retention; progress writes are coalesced.
- SQLite uses WAL, a small connection pool, bounded page caches and new query indexes.
- Simulation result-cache lookups are batched; fresh runs skip those lookups.
- Several simulation persistence operations now share transactions.

## Best next changes, in priority order

1. **Initialize the database once per backend process.** `init_db()` is called by experiments, catalog, knowledge and operators startup hooks, and again by the job manager. Each call repeats schema inspection, migration checks, index checks and optimization. A single synchronized startup initialization would remove repeated work without removing useful cached data. The smoke logs showed five migration-context initializations during one import.
2. **Render only visible table rows.** My Alphas maps every filtered alpha into a DOM row. Results loads up to 1,000 results and maps all visible matches. Keep selection/filter state, but use windowed rows or database pagination. This should reduce layout and React work as the database grows. Data Explorer already limits field rendering, so preserve that behavior.
3. **Reduce shared-state fan-out and synchronous browser storage.** `ResearchProvider` reads and parses localStorage on every render (`const saved = load()`) although it only needs the initial snapshot once. Use a lazy initial read, split frequently changing state into smaller contexts/selectors, and debounce persistent writes with a final flush on page exit. Avoid serializing generated-expression lists on every keystroke.
4. **Load feature screens on demand.** The app imports all research screens eagerly. The production main JavaScript bundle is approximately 556 kB before gzip; Pixel Blast is another approximately 556 kB lazy chunk. Route-level lazy loading can reduce initial parse/evaluation work. Preserve navigation state explicitly rather than keeping hidden, large tables mounted solely to avoid reloading them.
5. **Provide a low-power animation setting.** Backgrounds already stop when hidden, idle or reduced-motion is enabled. Add a frame-rate/render-resolution cap for active use and avoid repeatedly destroying/recreating WebGL resources after idle periods. For immediate lowest GPU use, select a static background.
6. **Keep writable databases outside synced folders.** This development workspace and desktop installation are under OneDrive. A supported migration of runtime data to a local nonsynced directory would avoid interference from file syncing around SQLite's database/WAL files. Measure disk activity first; do not silently move existing user data.

## Cache policy

Do not remove all caching. Small caches avoid repeated parsing, database reads and allocations. Remove duplicate copies of large research arrays, bound caches by bytes as well as entries where appropriate, and release inactive screen data. Keep authentication caching intact so local performance work does not reintroduce login instability.

The next performance pass should measure cold/warm startup, table typing/scrolling with realistic row counts, idle and animated CPU/GPU use, and peak memory during long research sessions. Record p50/p95 timings and compare the same data and theme before and after each change.

## Release integration checks

The upgraded source builds successfully. A separate copy of the existing desktop database migrated to revision `20260924_09` with unchanged existing-table row counts and `PRAGMA integrity_check = ok`. The executable build recipe now includes Alembic configuration and migration assets so packaged installations can run the same upgrade chain as source installations. Osmosis compatibility revisions remain inert; allocator routes and UI are absent.
