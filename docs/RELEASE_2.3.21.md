# ACE Studio v2.3.21 — local workspace performance

## Changes

- Database initialization is serialized and runs once per process/engine. Failed migrations remain retryable; explicit legacy Operator Atlas schema repair can force a fresh initialization.
- Research screens load on demand. Shared terminal styling remains available on direct route entry.
- My Alphas and Results render at most 50 ledger rows per page. Filters operate on the full loaded ledger; My Alphas selections survive page changes and navigation, with separate “Select page” and “Select all matches” actions. Results CSV still includes all filtered loaded results.
- My Alphas unmounts when left. Lightweight preferences, selections and sync job ID survive navigation; its backend sync continues and the screen resumes observing it when reopened.
- Research preferences are read once. Writes are debounced and flushed when the tab hides or the provider unmounts. Legacy dataset/field arrays are not retained in the preference snapshot. Header market context no longer subscribes to expression/field-selection updates.
- The workspace shell is memoized so session-countdown updates do not force unrelated research pages to rerender.
- Settings → Workspace includes Low power (15 fps), Balanced (30 fps), Smooth (up to 60 fps), and Off animation choices. Balanced is the default. Render resolution is bounded; idle/hidden backgrounds stop scheduling frames while retaining their canvas. Pixel Blast now cleans up its animation loop and WebGL resources on unmount.

## Scope

BRAIN request policies, authentication semantics and simulation logic are unchanged. Small bounded caches remain useful and have not been removed. Existing research data has not been relocated; deployments under OneDrive can consider a separately planned migration to a nonsynced data directory.

Osmosis remains excluded. Release signing uses the original maintainer identity in `~/.ace_studio_keys`.

## Validation and measurements

- Main production JavaScript fell from approximately 556 kB to 230 kB before gzip (about 59% smaller); individual research screens and animated backgrounds load separately.
- Startup instrumentation recorded one migration invocation; 100 subsequent `init_db()` calls took approximately 0.16 ms combined on the test machine. This is not an end-to-end startup speed claim.
- Browser checks with a synthetic 125-alpha ledger verified 50-row rendering, selection/page persistence across navigation, filter pagination, theme mount/unmount and saved animation preferences without browser exceptions.
- A deterministic animation-loop test verifies zero scheduled work while paused or disposed and no animation-time jump on resume.
- Backend regression run: 226 passed and one clean-import subprocess exceeded its 30-second timeout under concurrent load. The unchanged timeout test passed on isolated rerun, together with the generated API contract and three startup concurrency/retry tests (5 passed). The production frontend build passed. Live BRAIN simulations and LLM calls are outside these local checks.
- The packaged executable passed health, frontend, login-route, AutoPilot-route and database-migration checks. Its frontend assets match the final build, and its runtime modules contain no Osmosis allocator. Independent manifest/signature verification passed using key `ace-712972e45d64064b`.
- Local Windows archive: `ACE-Studio-v2.3.21-win-x64.zip` (approximately 94 MiB). SHA-256: `6183065c51fa1260ec65954751277facf730c424b926195d30dd413ffd900bdc`.

## Release status

Prepared locally for review. Do not push, tag or publish until the maintainer requests it. Publish the signed Windows archive together with this source revision using the existing release process; never replace the original signing identity.
