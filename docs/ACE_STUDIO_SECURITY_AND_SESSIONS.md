# ACE Studio Security, Sessions, and Local Data

## BRAIN session gate

ACE Studio treats the BRAIN session as the workspace authentication boundary.

When no valid session exists:

- the frontend research shell is not mounted;
- the sidebar, Research Store, and screen components do not initialize;
- non-login backend `/api/*` requests return `401 SESSION_REQUIRED`;
- the user sees the landing/sign-in page.

The pre-auth API allowlist contains only the data-free runtime health endpoint plus the endpoints required to discover session state and complete the BRAIN login handshake. `/api/healthz` never inspects or validates BRAIN session state.

## Session persistence

The authenticated BRAIN session is stored locally in the configured ACE secrets area. ACE also stores non-secret session timing/status metadata so the UI can show expiry information without repeatedly performing slow remote validation.

A persisted session file is not equivalent to a permanent login. BRAIN remains authoritative and can expire or invalidate the session.

## Session renewal

ACE begins authentication only after the user explicitly starts the login flow, using saved credentials or explicit email/password input. If BRAIN requires biometrics, ACE surfaces the verification URL and waits for explicit completion. Missing session files never trigger authentication automatically.

Re-authentication can invalidate the currently active BRAIN session, so ACE warns when a background task is running.

## Sign out, lock, and renewal

Settings intentionally does not duplicate account-profile or sign-out controls. Session renewal/exit belongs to the global session/account layer in the header.

**Sign out & lock is a destructive authentication action.** Before it runs, ACE warns that the saved BRAIN session will be removed and that a fresh BRAIN login is required before the workspace can be used again. On confirmation ACE:

1. asks active BRAIN-dependent background jobs to stop safely;
2. clears the in-memory BRAIN session and any half-finished login;
3. deletes the canonical `~/secrets/session.pkl`;
4. deletes ACE's non-secret session-status and cached BRAIN-profile metadata;
5. removes recognized legacy project/cwd `session.pkl` copies defensively; current startup never migrates those files into the canonical secrets directory;
6. returns the frontend to the locked landing page.

Sign out does **not** delete the research database, Data Catalog, hypotheses, templates, settings, AI/API keys, or other research artifacts. Starting ACE after sign out is a normal signed-out startup: `/api/healthz` remains available, research APIs stay locked, and authentication starts only when the user explicitly begins login.

The separate internal session restart path remains a soft diagnostic reset: it clears and reloads the in-memory session from disk and is **not** used by the Sign out & lock button.

## AI provider keys

AI keys are stored locally. The Settings UI exposes only the supported AI/LLM providers. Keys are not embedded in research objects or exported as normal research metadata.

## Local database

ACE uses SQLite for research/catalog state. It contains research metadata such as:

- candidates/trials;
- experiments;
- catalog data;
- Research Memory and Alpha DNA;
- hypotheses/revisions/notebook;
- evolution and portfolio lineage;
- autonomous-run state;
- caches and analytics metadata.

The backup endpoint uses a consistent SQLite backup flow suitable for a live WAL-backed database.

## Clearing data

Settings can clear specific storage groups or reset workspace research data. These actions intentionally do not delete the active BRAIN session or AI keys unless the user performs the corresponding credential/session action.

## Network boundaries

ACE is local-first but not offline. Depending on the workflow it may contact:

- WorldQuant BRAIN;
- the explicitly selected AI provider;
- the signed application update source;
- the optional support collector when the user explicitly sends a report.

The default Transfer Lab does not expose arbitrary benchmark/provider URLs.

## Evidence and privacy discipline

Research metadata stored locally may contain expressions, alpha IDs, hypotheses, and measured results. Users should treat the local ACE data directory and backups as sensitive research material.
