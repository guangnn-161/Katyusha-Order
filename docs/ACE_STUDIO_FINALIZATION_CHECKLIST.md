# ACE Studio Research OS — Finalization Checklist

This checklist separates **Research-OS blueprint completion** from release certification that requires a clean supported machine or a live BRAIN account.

## Current position — v2.2.0

The Research-OS blueprint is **code-complete across P0–P10**. The normalized experiment core, Alpha DNA/lineage, memory/cache, coverage/clustering, region/field intelligence, hypothesis/research notebook, diagnostics, replay/branch/resume, adaptive orchestration, portfolio/meta-alpha research, independent market regimes, and bounded autonomous research controller all have shared services, product surfaces, and automated regression coverage.

The remaining items are release-certification gates, not missing blueprint subsystems.

## Internal completion status

### F1 — Build/startup and migration certification — PARTIAL / EXTERNAL
- Source-level frontend relative-import and syntax audits are automated and must remain green.
- Backend startup, schema adoption, legacy migration, and restart semantics have automated regression coverage.
- Missing-session startup is internally certified: `/api/healthz` is public/data-free/session-independent while research APIs remain locked, and both source launchers poll that endpoint.
- A **clean supported-machine** `npm ci && npm run build` remains an external certification gate.
- Clean Linux `./run.sh` startup should be certified on a fresh supported machine after the production frontend build gate passes.
- Clean Windows `run.bat`/launcher startup requires an actual Windows environment and remains an external certification gate.

### F2 — Live BRAIN end-to-end smoke suite — EXTERNAL
A bounded real-account smoke flow still must be run with explicit small budgets:
- session/login;
- Data Catalog regional + global flows;
- Template Studio field/field2 diversification;
- single + multi-simulation;
- Fresh / Prefer cache / Cache only;
- Live Evolution Fast + pause/resume;
- independent regime evidence;
- controller preview + one explicitly authorized closed-loop action;
- Portfolio Lab correlation + combined-PnL backtest.

No smoke test may silently submit production alphas.

### F3 — Research Graph / replay UX — DONE
- Candidate ancestry/descendant graph.
- Evolution generation replay/filtering.
- Portfolio-genome lineage.
- Hypothesis revision/notebook/candidate/run links.
- Search-space coverage/heatmap and measured PnL clustering in the same analysis workspace.

### F4 — Transfer and clustering — DONE
- Evidence-tiered empirical transfer ranking.
- Structural Alpha-DNA clustering.
- Explicit PnL/correlation-aware clustering with no imputation.
- Exact transfer, explicit substitution planning, measured evidence, and catalog-only compatibility remain separate concepts.

### F5 — Autonomous-controller boundaries — DONE
- 3+ field autonomous research is **off by default**.
- Higher-order research requires an explicit evidence gate supported by lower-order multi-field history.
- Exact fields/datasets/region/delay/universe/neutralization are frozen into every autonomous action.
- Controller audit view exposes frozen snapshot, priorities, action basis, budget, simulations/result summary, and immutable audit events.
- Preview / pause / resume / branch / terminate remain supported.

### F6 — Release hardening — SUBSTANTIALLY DONE
Automated coverage now includes:
- fixed-destination provider security and secret handling boundaries;
- consistent SQLite online backup + integrity verification;
- job cancellation/restart/recovery behavior;
- bounded Research Graph search for large synthetic libraries;
- release ZIP hygiene and archive integrity;
- generic trial reproducibility capsules;
- migration/adoption and signed-release security tests.

Remaining release work is clean-machine/manual certification rather than a missing product capability.

## Blueprint completion statement

**P0 through P10 are implemented.** Optional future work—additional benchmark providers, vintage/point-in-time macro feeds, distributed workers, alternative portfolio optimizers, and more sophisticated causal/regime models—is post-final extension work and does not reopen the blueprint.

## Release-candidate gate

ACE Studio can be called **blueprint-complete RC code** when:
1. all automated backend regressions pass;
2. generated OpenAPI/TypeScript contract matches the backend;
3. no local frontend imports are missing and modified TS/TSX parses cleanly;
4. migrations/adoption/restart tests pass;
5. release ZIP contains no runtime DBs, secrets, logs, `.venv`, `node_modules`, bytecode, or caches;
6. Research Graph, transfer/clustering, higher-order gating, controller audit, backup/recovery, and reproducibility surfaces are present.

ACE Studio can be called **fully release-certified** only after the two external gates also pass:
- clean supported-machine frontend install/build + Linux/Windows startup certification;
- bounded live-account BRAIN smoke suite.
