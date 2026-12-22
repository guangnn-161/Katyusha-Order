# ACE Studio 2.4.0 — database contention fix and version correction

2.4.0 carries every fix from 2.3.21–2.3.25 and restores forward version ordering.
It supersedes the unpublished 2.3.7 renumbering. No code was reverted.

## Local database contention fix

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
SQLite still permits only one writer at a time.

## Upgrading

2.4.0 is numerically newer than 2.3.25, so every existing install (2.3.6 and 2.3.21–2.3.25)
receives it through the normal signed updater. It is signed with the original maintainer key
(`ace-712972e45d64064b`).

The public Windows build excludes Osmosis. The separately shared full source ZIP includes it.
