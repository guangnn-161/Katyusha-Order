# ACE Studio v2.3.0 — My Alphas and complete category bootstrapping

## Data Catalog

Selected-category global syncs now perform a complete dataset discovery in every missing account-valid context before category-filtered field downloads are planned. This fixes the half-catalog state where the requested category's fields were downloaded but Data Explorer still refused the region because no complete dataset catalog had been established.

The rule is now:

1. discover and persist the complete dataset index for each missing context;
2. mark that dataset discovery as a complete context catalog;
3. download fields only for the requested category/categories;
4. preserve resumability and missing/stale refresh policies.

## My Alphas

Research Footprint is replaced in the product navigation by **My Alphas**. The underlying historical snapshot table remains the shared local ledger so old footprint data is immediately visible without refetching.

`Fetch / refresh all submitted alphas` queries the full available submitted-alpha history. ACE recursively splits date windows whenever a BRAIN result range is too large for safe offset pagination, removing the old practical 1,000-alpha truncation risk.

My Alphas supports region/delay/universe/status filtering, multi-selection, direct Evolution handoff, Portfolio Lab ID handoff, copy actions, and two Simulation rerun modes.

### Simulation reruns

- **Shared settings**: all selected expressions use one editable Simulation context.
- **Original settings**: selected alphas are grouped by their stored original instrument, region, delay, universe, neutralization, decay and truncation settings and loaded into the Simulation Batch Queue.
- My Alphas reruns preset `test_period=P2Y0M0D` (two years).

## System Overview

Account activity metrics move out of the alpha-ledger screen and into System Overview. My Alphas remains alpha-focused.

## Resource Policy terminology

Resource Policy is execution geometry only:

- Custom: manual caps;
- Economy: conservative geometry;
- Balanced: normal bounded throughput;
- Aggressive: higher bounded parallelism/retries;
- Adaptive orchestration: geometry may change inside the selected caps based on operational evidence.

It never changes expressions, market settings, gates, Sharpe or Fitness.
