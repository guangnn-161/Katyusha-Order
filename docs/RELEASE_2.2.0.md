# ACE Studio v2.2.0 — Full Research OS Release

`v2.2.0` promotes the blueprint-complete release candidate line to the first full source release.

## What changed after RC3

- **Session-independent startup health.** `run.sh` and `run.bat` now wait on `/api/healthz`, a public data-free endpoint that never inspects or validates BRAIN session state. A missing `session.pkl` is a normal signed-out condition; ACE starts and presents the landing page. Authentication begins only after the user explicitly starts the login flow.
- **Research APIs remain locked.** The health endpoint does not weaken the workspace gate; all research/data APIs still require an active BRAIN session.
- **System Overview redesign.** Raw evidence kinds such as `baseline` are translated into human tasks. Baseline/reference evidence is explicitly explained as a zero-fresh-call promotion of an existing completed trial, not a market benchmark. Autonomous controls live in a separate tab.
- **Settings redesign.** User-profile/session controls and the Settings-level sign-out action are removed. Settings is now a fixed-height three-section workspace: Workspace, AI & Models, and Data & Maintenance. The page itself does not scroll on desktop; long lists scroll inside their cards.
- **Canonical ACE mark.** The landing-page `LogoMark` is now the same mark used by the sidebar wordmark, collapsed sidebar and favicon.
- **Launcher parity.** Linux/macOS and Windows source launchers use the same session-independent health contract.

## Authentication behavior

Starting ACE Studio must never trigger an interactive BRAIN login. When no session exists, FastAPI starts normally and the frontend displays the locked landing page. Only the explicit login endpoints can begin authentication.

## Evidence terminology

Internally ACE stores an evidence kind named `baseline`. In product UI this is shown as **reference evidence**: an already-completed normalized trial selected as the reference for later ablation, sensitivity and transfer comparisons. It does not spend a new BRAIN request.
