# ACE Studio v2.2.0-rc.3

Hotfix release for the session-gated landing page introduced in rc.2.

## Fixed

- Fixed the Vite dependency-scan failure caused by `LoginGate.tsx` importing a non-existent named `Logo` export.
- `LoginGate.tsx` now uses the canonical `LogoMark` component.
- `Logo.tsx` also exports a backward-compatible `Logo` alias so legacy/new auth surfaces cannot fail on the old symbol.

No research algorithms, persistence semantics, BRAIN request behavior, or API routes changed in this hotfix.
