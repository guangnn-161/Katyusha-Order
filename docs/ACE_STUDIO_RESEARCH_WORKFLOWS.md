# ACE Studio Research Workflows

This document explains the recommended end-to-end workflows. ACE Studio allows many entry points, but the following sequences preserve the strongest research provenance and make the UI easier to understand.

## Workflow A — Data to first simulated alpha

1. Open **Data Catalog** and synchronize the target region/delay/universe if needed.
2. Open **Data Explorer**.
3. Select datasets, then select fields.
4. Use the **Selected Research Data** launcher.
5. Choose **Alpha Lab** when you want hypothesis-first generation, or **Template Studio** when you already know the expression structure.
6. Validate candidate expressions.
7. Send valid expressions to **Simulation**.
8. Review normalized evidence under **Results & Analytics**.
9. Save the useful hypothesis/revision or notebook decision.

## Workflow B — Controlled Template Studio research

1. Select fields in Data Explorer.
2. Open Template Studio.
3. Pick a recipe or write a custom placeholder structure.
4. For two-field templates, choose the second-field source and pairing strategy.
5. Keep diversified pairing enabled unless you explicitly need Cartesian ordering.
6. Select transformation variants.
7. Preview and validate.
8. Inspect rejected expressions before increasing complexity.
9. Send valid expansions to Simulation.
10. Save the template if the structure is worth reusing.

## Workflow C — Live Evolution

1. Start from one or more validated seed expressions.
2. Open Evolution Lab and choose **Live Evolution**.
3. Use **Fast** first for broad search, **Balanced** for deeper settings diversity, or **Deep** only when a smaller promising family deserves more search cost.
4. Choose a diversity policy:
   - Performance — strongest measured evidence;
   - Balanced — evidence plus structural diversity;
   - Novelty — stronger exploration pressure.
5. Start the run and watch BRAIN batch telemetry.
6. If interrupted, resume from checkpoint rather than recreating the generation.
7. Open **Research Graph → Evolution Replay** to inspect how families changed.
8. Branch an interesting historical generation instead of rerunning the whole search.

## Workflow D — Diagnose an alpha

1. Select the alpha in Results.
2. Read the baseline BRAIN evidence first.
3. Run **Parameter Sensitivity** when you need to know whether the result exists on a stable local plateau.
4. Run temporal stability to inspect year-by-year alpha behavior.
5. Use the Failure Analyzer to separate:
   - explicit BRAIN gate failures;
   - turnover/concentration failures;
   - runtime/API failures;
   - missing robustness evidence.
6. Open Expression Debugger when the formula structure itself is unclear.
7. Treat optional subexpression simulations as standalone evidence about the subexpression, not as visibility into hidden BRAIN intermediate values.

## Workflow E — Cross-region / D0-D1 transfer

1. Open Transfer Lab.
2. Choose **Cross-region** or **D0 / D1 robustness**.
3. Select at least two valid contexts.
4. Fetch and compare shared datasets.
5. Select shared datasets.
6. Fetch common exact fields.
7. Select the verified common fields.
8. Send the persistent study to Strategy Lab, Alpha Lab, Template Studio, Evolution Lab, or Simulation.

ACE never silently substitutes a missing field in a transfer study.

## Workflow F — Portfolio research

1. Open Portfolio Lab.
2. Confirm the alpha universe.
3. Choose one task:
   - Build portfolio;
   - Portfolio Evolution;
   - Submission checks;
   - Meta-alpha.
4. For Build Portfolio:
   - inspect the Pareto frontier;
   - set hard constraints;
   - build the diversified set;
   - inspect combined-PnL evidence when available.
5. For Submission Checks:
   - production correlation answers whether an individual alpha clears the submission threshold;
   - mutual correlation answers whether your own candidate set is diversified.
6. Open genome lineage in Research Graph when you need to explain how Portfolio Evolution reached a set.

## Workflow G — Autonomous closed-loop research

1. Open Command Center.
2. Choose region, delay, fresh-call budget, and research priorities.
3. Preview the frozen plan before spending calls.
4. Use **Evidence only** if you want no autonomous hypothesis creation.
5. Use **Authorized closed loop** only when you explicitly want ACE to create speculative hypotheses from catalog gaps.
6. Inspect the action basis and exact fields/datasets/market context.
7. Start the run.
8. Pause safely when needed; Resume continues the same frozen plan.
9. Branch when you want a new optimizer run from the current action index.
10. Review notebook/audit events after completion.

## Workflow H — Understand what ACE has already explored

1. Open Research Graph.
2. Choose **Research Coverage**.
3. Inspect measured trials, candidates, structural families, and field coverage.
4. Low-occupancy areas are underexplored, not automatically promising.
5. Switch to **PnL Clusters** only when you want to spend explicit PnL calls for empirical behavioral clustering.

## Evidence discipline used in every workflow

ACE separates:

- speculation from measurement;
- runtime failure from research failure;
- missing evidence from zero;
- structural novelty from predictive quality;
- individual-alpha Sharpe from true combined-portfolio PnL Sharpe;
- transfer compatibility from measured transfer success;
- candidate correlation from production-correlation submission checks.
