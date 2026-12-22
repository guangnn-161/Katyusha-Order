# ACE Studio v2.3.7

v2.3.7 is built directly from the v2.3.6 source line and restores Osmosis as an explicit, auditable allocation workspace while tightening simulation/context safety and simplifying the research UI.

## Osmosis allocation

- **Main method — 2Y PnL · Max Combined Sharpe:** downloads/caches the last two years of submitted-alpha daily PnL and uses `scipy.optimize.minimize(..., method="SLSQP")` to maximize the combined portfolio Sharpe under long-only, minimum-holding, concentration and exact-100,000-point constraints.
- **Historical Quality:** a separate non-LLM allocator using core metrics, year-by-year consistency, robustness, efficiency and PnL diversification.
- **LLM Quality Analyst:** an explicitly optional method that adds semantic/economic review to the quantitative evidence. The LLM does not perform the integer point arithmetic.
- Only active submitted **REGULAR** alphas are candidates; decommissioned/inactive/unsubmitted records are excluded.
- Scope is region × delay. A scope must have at least 10 usable active regular alphas; every valid plan funds at least 10 and totals exactly 100,000 points.
- Correlation is treated as a risk cost rather than an automatic veto. Exceptional quality/robustness may earn bounded correlation relief, but measured correlation risk is never removed entirely.
- Apply is explicit: ACE revalidates type/status/scope against BRAIN, snapshots existing points, writes the plan, reads it back, and attempts rollback on failure.

## Simulation type safety

- Simulations whose region is `ALL` are submitted as BRAIN alpha type **`REGION_AGNOSTIC`**.
- Other regions continue to use `REGULAR` for regular FastExpr simulations.
- The rule is enforced centrally in the simulation service so manual runs, queues, reruns and dependent workflows use the same behavior.

## My Alphas

- My Alphas remains mounted after its first visit, preserving loaded rows and UI state while navigating elsewhere.
- Reruns are locked to the alpha's own region. If original settings are unavailable, ACE may substitute only settings that BRAIN exposes for that same region; it never borrows settings from another region.
- The shared/cross-region rerun-settings selector was removed.
- “Send IDs to Portfolio” was removed; **Copy IDs** remains available for any selected set.
- The durable submitted-alpha ledger remains SQLite-backed and is refreshed only by explicit fetch/refresh actions.

## Data Catalog and Data Explorer

- Removed the large speed strip. Safe / Adaptive / Fast controls now live compactly in the catalog header.
- One **Resume** control lives at the top right. It defaults to the most recent interrupted run and a dropdown allows choosing a different run.
- Regional/global method panels are taller and no longer hide their action controls behind clipped overflow.
- Dataset rows now expose `fields ready` / `fields missing` for the active context, with filters and one-click selection for either group.

## Settings and visual system

- Settings is now a flat, minimalist corporate control surface rather than a grid of cards.
- The Data Management section was removed from Settings UI; Workspace, AI & Models, and About remain.
- Primary controls/panels use tighter geometry and reduced radii throughout the site.

## Schema compatibility

Some v2.3.6 databases were previously stamped with experimental Osmosis revision `20260920_07` even after the feature source had been removed. v2.3.7 restores that revision as a compatibility marker and upgrades to `20260922_08`, replacing only obsolete Osmosis-owned tables while preserving alpha, catalog and research data.
