# ACE Studio Enhanced — implementation and verification report

This tree implements the architecture from `ACE_STUDIO_DEEP_AUDIT_AND_BLUEPRINT.md` as a shared experimental-intelligence system rather than a collection of isolated research tools.

## Experimental intelligence kernel

Implemented normalized experiments, hypotheses, candidates, lineage, canonical configurations, trials, metrics/evidence, proposal events, features, model runs, audit events, persistent jobs/events, evaluation leases and privacy-preserving BRAIN-call telemetry. Candidate/config/trial identities use stable canonical fingerprints and exact cache identity includes semantic simulation settings.

Long-running work has persistent job records, events, checkpoints, heartbeats and restart interruption detection. Exact evaluations are globally reusable and cross-job SQLite leases coalesce concurrent duplicate work.

## Search and optimization

Implemented typed AST mutation/crossover, exact structural-family fingerprints, deterministic enumeration, typed grammar generation, NSGA-II, NSGA-III-style reference niching, MAP-Elites, age-layered populations, island migration, adaptive mutation/search allocation, TPE, uncertainty-aware ensemble surrogate acquisition, Thompson sampling, conservative Q-learning support, beam search, hill climbing, simulated annealing, tabu search, Monte Carlo tree search, case-based retrieval, hierarchical transfer priors and successive-halving/racing primitives.

Evolution and SuperAlpha use the shared search/evidence kernel. Alpha Lab uses a proposal portfolio rather than relying only on an LLM: LLM, grammar, deterministic enumeration, typed templates, historical neighbors, QD novelty and surrogate-guided acquisition can be attributed and compared.

## Evidence and robustness

Implemented executable evidence acquisition for baseline, paired-parent ablation, settings sensitivity, temporal holdout, D0/D1 transfer, cross-region transfer, correlation and PnL/statistical evidence. Cache hits do not consume fresh-call budget. Evidence prerequisites are explicit: unavailable statistical evidence remains unavailable instead of being fabricated from scalar metrics.

Statistical utilities include block bootstrap intervals, probabilistic/deflated Sharpe concepts and CSCV/PBO support when the required time-series/panel data exists. Multiple-testing exposure uses AST structural families rather than raw-string/digit heuristics.

## Research memory and product integration

Research and Strategy produce explicit experiment designs with baseline, treatment, ablations, controls, falsification, promotion and stopping criteria. PDF research is stored with page/chunk provenance and local retrieval. Catalog/Knowledge expose semantic field lookup, context-conditioned field/co-field evidence, multi-edge research graph relationships and transfer priors.

Prompt and template revisions are attributable to proposals, normalized trials and downstream robustness evidence. Template Studio has typed slot IR and empirical/TPE-guided binding support. My Alphas and the Research-OS ledger provide submitted-alpha history, concentration/entropy/effective-choice diagnostics, and local catalog blind spots. Operator Atlas includes matched-family effects and pair interactions. Results exposes canonical candidate dossiers/evidence debt. Command Center can execute a budgeted next-best-evidence plan. Portfolio Lab is restored as a distinct diversification layer.

## Trust, privacy and release engineering

Release signing uses the established maintainer-owned Ed25519 pair in `~/.ace_studio_keys`. The build verifies that pair against the pinned public record and refuses alternate identities. Releases carry key IDs and sequences; verification supports sequence floors, downgrade/replay rejection, manifest/file-hash verification, safe extraction and rollback snapshots.

The source packager builds a clean staging tree and rejects private keys, bearer-token files, databases, sessions, logs, WAL/SHM files, bytecode caches and runtime research state. The support flow is preview-first and locally redacted; the distributed client carries no shared support bearer token.

## API/frontend architecture

FastAPI routes have deterministic unique request-model names. `tools/generate_api_types.py` generates TypeScript contracts directly from OpenAPI without adding a Node codegen dependency. Long-running frontend work uses the shared job/event architecture with SSE-first support and polling fallback where needed.

The final source package excludes `node_modules`. A production frontend build therefore requires a complete `npm ci` on a network-enabled machine before `npm run build`. In the audit/implementation environment the pre-existing `node_modules` tree was incomplete (empty `@types/*` directories), so a successful production Vite build could not be honestly certified there.

## Offline clean-install behavior

Validation no longer requires a populated local research database or an authenticated BRAIN session merely to parse/check common FastExpr syntax. ACE includes a conservative bundled offline REGULAR-operator signature seed for clean-install bootstrapping, tests and repair prompts. Authenticated Operator Atlas synchronization supersedes that fallback.

## Verification performed

- Repository-root pytest configuration works without manual `PYTHONPATH`.
- DeprecationWarning and ResourceWarning are errors in the suite.
- 47 backend/architecture/security tests pass in the working tree.
- The exact same 47 tests pass from a fresh extraction of the generated source ZIP with no local research database.
- Tests cover migrations, job restart recovery, typed IR invariants, canonical fingerprints, optimizer determinism/diversity, evaluation leases, prompt/template attribution, LLM repair contracts, BRAIN-call privacy/redaction, updater signing/revocation/tamper/path traversal, OpenAPI uniqueness and generated TypeScript contract freshness.
- The source ZIP is produced through the secure staging scanner and contains no top-level runtime database/log/token/private-key/session state.

## Maintainer actions before a signed frozen public release

1. Verify `~/.ace_studio_keys/ace_ed25519.key` and `ace_ed25519.pub` are present and match the public trust record.
2. On a network-enabled build machine run `cd frontend && npm ci && npm run build`.
3. Run `pytest -q` and `python tools/generate_api_types.py`; rerun tests to prove contracts are fresh.
4. Build with `python package.py build --version <version> --sequence <monotonic-sequence>`.
5. Verify the final binary ZIP with `python package.py verify <zip>` and record its SHA-256.

Never distribute the user-folder private signing seed or local research/runtime state.

## v2.0.78 — account-wide category catalog crawl

Data Catalog now includes **Fetch all regions by category**. The workflow is deliberately two-phase:

1. ACE discovers datasets once for every account-valid instrument / region / delay / universe scope.
2. It builds the union of data categories that actually exist anywhere in the account, then schedules datafield downloads in a deterministic `category -> region -> instrument -> delay -> universe -> dataset` order.

The preflight view reports account regions, valid scopes, locally known categories, known dataset/context pairs and the minimum currently-known request count. It warns that the exact total is only known after discovery and that large accounts may take a long time. Runs are persistent/resumable, completed scopes are skipped under the default `missing` policy, failures can be retried, and newly discovered datasets are reconciled into the same run without duplicating completed work. Both normal and account-wide catalog jobs use the BRAIN session guard.



## v2.0.79 — Insights runtime hotfix

- Fixed `analytics.service.experiment_intelligence()` failing at runtime because `Counter` was used without being imported.
- Added clean-database regression coverage for both the analytics function and the actual Insights overview endpoint path.
- This hotfix is based on v2.0.78 and retains the account-wide category catalog crawl.

## v2.0.80 — selectable global catalog categories

The account-wide Data Catalog crawler now supports three explicit fetch modes: **Everything**, **Selected categories**, and **Discover categories only**. Selected mode accepts one or multiple categories and applies them across every account-valid region, delay and universe where those categories exist. Discovery-only mode populates the local dataset/category map without downloading datafields, allowing a new user to discover the available category set before committing to a potentially large field crawl. All three paths retain resumability, missing/stale refresh semantics, deterministic category ordering, session protection, and skip-completed behavior.
