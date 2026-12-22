# ACE Studio v2.3.6 — Session continuity

This release fixes unexpected returns to the landing page during research when a previously verified BRAIN session encounters a temporary probe failure.

- Keep a locally verified session active through transient BRAIN timeouts while its known expiry remains in the future; an explicit unauthorized response still ends it.
- Keep the workspace mounted when a frontend status poll fails temporarily.
- Show session verification before sign-in on startup, with a manual sign-in option if verification remains slow.
- Confirm the local sign-in endpoint accepts POST and returns the biometric challenge state.
- Preserve the established Ed25519 release-signing identity and exclude Osmosis features.

Verification: 201 backend tests passed and the production frontend build completed.
