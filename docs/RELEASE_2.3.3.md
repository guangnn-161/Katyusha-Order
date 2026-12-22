# ACE Studio v2.3.3 — Destructive Sign Out & Lock

v2.3.3 makes the global **Sign out & lock** action a real authentication teardown rather than a soft in-memory restart.

## Behavior

Before sign out ACE displays an explicit warning that:

- the saved BRAIN session will be deleted from this computer;
- the workspace will lock immediately;
- a fresh BRAIN login is required before ACE can be used again;
- research data, catalogs, templates, settings and API keys are not deleted.

After confirmation ACE safely requests cancellation of BRAIN-dependent jobs, clears the active in-memory session and pending biometric/login state, deletes `~/secrets/session.pkl`, clears cached session/profile metadata, removes recognized legacy `session.pkl` copies that could otherwise be migrated back at startup, and returns the UI to the locked landing page.

The old `/api/session/restart` endpoint remains a soft diagnostic reset and is no longer used by the sign-out button. The user-facing action calls `/api/session/logout`.

## Documentation

The README documentation hub continues to describe the complete system. Session/logout semantics are documented in:

- `docs/ACE_STUDIO_SECURITY_AND_SESSIONS.md`
- `docs/ACE_STUDIO_USER_GUIDE.md`
- this release note

The Documentation Index links the current and historical release notes so implementation history remains discoverable.
## Sharing hotfix: missing-session safety

The shareable v2.3.3 package also includes a narrowly scoped session hardening backport. A missing, empty, unreadable, corrupt, or concurrently removed `~/secrets/session.pkl` is treated as a normal signed-out state rather than a server error. Startup/status polling never creates or resurrects a BRAIN session, legacy project/cwd session files are not migrated into the canonical secrets directory, and authentication begins only after the user explicitly starts the login flow. Sign out also treats an already-missing session file as success.

