# ACE Studio v2.3.8

v2.3.8 extends the v2.3.7 Osmosis release with portfolio-size intelligence, faster incremental cataloging, and sharper Simulation/Evolution workspaces.

## Osmosis allocation

- Every usable active REGULAR alpha in an eligible region/delay scope is evaluated before funding decisions are made.
- Ten alphas is a minimum constraint, not a target.
- Portfolio-size policy is explicit: **Auto**, **Fixed**, or **Range**.
- Auto can fund any number from the minimum through the complete eligible universe when the combined portfolio remains near the best 2Y Sharpe frontier.
- Rejected candidates remain visible with zero points and a reason.
- The primary allocator remains SciPy SLSQP maximization of combined Sharpe from the latest two years of daily PnL.
- Historical Quality and optional LLM Quality remain separate methods.
- Correlation is a priced risk cost rather than a veto; exceptional robustness/quality may justify correlated capital while a residual correlation penalty always remains.

## Data Catalog

- Regional and account-wide methods now have independent **D1 / D0 / Both** selectors.
- Sync strategy is separate from execution speed: **Incremental**, **Verify & Fill**, or **Full Refresh**.
- Incremental skips complete local dataset/field work and fetches only missing resources.
- Verify & Fill refreshes the cheap dataset index, then fills only missing fields.
- Identical remote catalog requests that overlap in time are coalesced into one HTTP request.
- Local field reuse is conservative: equivalence is used only when the exact target field set already exists and matches a completed donor fingerprint; ACE never assumes two universes are interchangeable.
- Regional planning shows known remote work before starting.
- Universe controls use a responsive content-driven grid and can no longer overflow or sit behind the run bar.
- There is one Resume control; by default it targets the newest resumable job compatible with the currently active regional/global method, region and delay selection, while the dropdown still exposes older resumable jobs.

## Evolution Lab

- Live Evolution concurrency defaults to **3** and can be increased by the user up to 8.
- The backend enforces a minimum concurrency of 3 for Live Evolution requests.
- The `Live Evolution running` state is driven only by canonical backend job states (`running`/`cancelling`). A stale persisted job ID is cleared instead of being presented as active.
- Live diagnostics, progress, research-space intelligence, and run history live in a toggleable fixed right-side sheet.
- The main right workbench is reserved for evolved-alpha results and persisted replay results.

## Simulation

- Reworked into a sharper two-pane execution workbench with a dedicated command bar.
- Configuration, resource policy, gates and run controls are visually separated from results/follow-up studies.
- Results use a stable, scrollable professional pane with sticky headings and stronger execution-state visibility.

## Settings

- Theme selection has been removed from Settings. Theme remains available only from the global header.
- Settings remains a minimal control surface for tags, updates, AI providers/models/keys, and product information.

## Compatibility

- ALL-region simulations continue to use BRAIN alpha type `REGION_AGNOSTIC`; ordinary regions continue to use `REGULAR`.
- Existing v2.3.7 databases and research state remain compatible.
