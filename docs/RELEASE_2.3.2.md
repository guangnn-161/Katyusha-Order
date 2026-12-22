# ACE Studio v2.3.2

## Evolution neutralization policy

Evolution Preview and Live Evolution now exclude `NONE` from the neutralization pool at the UI, API market-space resolver, preview settings generator, live settings scheduler, and resumed-run execution guard.

All remaining BRAIN-valid neutralizations for the active instrument/region/delay have equal prior importance. Neutralization is intentionally removed from the TPE optimizer so historical fitness cannot permanently bias the categorical choice. ACE uses deterministic balanced rotation instead:

- **Preview** distributes generated candidates across the eligible neutralizations with counts differing by at most one.
- **Fast Live Evolution** keeps one BRAIN settings group per generation for speed, but rotates the generation neutralization across the full pool.
- **Balanced Live Evolution** uses up to two settings groups and balances the eligible neutralizations across those groups.
- **Deep Live Evolution** assigns neutralizations candidate-by-candidate with balanced exposure.
- **Robustness promotion** continues to test valid cross-configuration evidence without ever scheduling `NONE`.

This policy changes only Evolution settings allocation. It does not change alpha expressions, BRAIN gates, Fitness, Sharpe, universes, decay, or truncation semantics.
