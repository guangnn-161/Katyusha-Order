# ACE Studio 2.3.25 — local database contention fix

Catalog and AutoPilot could fail with `QueuePool limit of size 3 overflow 1 reached`.
Four busy database connections prevented unrelated readers from checking progress.
This error concerns the local SQLite database, not BRAIN request quotas or credentials.

- Use short-lived SQLite connections, released at session close, instead of the shared
  four-slot pool. WAL and the existing bounded writer-lock timeout remain enabled.
- Default page cache is 2 MiB per active connection; idle connections retain no cache.
  ACE_SQLITE_CACHE_KIB remains supported. Old pool-size/overflow overrides no longer apply.
- Serialize AutoPilot checkpoints before checkout and parse them after releasing the connection.
- Fetch only request metadata for history and only the final result for result polling.
- Wait for a polling cycle to finish before scheduling the next cycle.
- Add context indexes for Catalog completeness lookups during database initialization.

Existing databases and checkpoints remain compatible. Restart the backend after upgrading.
This prevents shared-pool exhaustion; SQLite still permits only one writer at a time.
A slow disk, external database writer or exceptionally large transaction can still delay writes.

Regression coverage keeps four connections occupied (including an open writer) and verifies
an independent WAL reader responds, and asserts checkpoint JSON work holds no connection.
The published Windows build excludes Osmosis. The separate full source preview includes it.
