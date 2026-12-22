# ACE Studio Research OS Blueprint

**Blueprint generation:** 2026-09-19  
**Base release:** v2.0.91  
**Target:** evolve ACE Studio from a collection of alpha-research tools into a persistent, evidence-driven quantitative research operating system.

**Blueprint completion status (v2.2.0): P0–P10 CODE-COMPLETE.** Every phase deliverable and internal exit gate has an implemented shared service, product surface, and regression coverage. Clean-machine frontend production build and live-account BRAIN smoke testing remain external release-certification gates, not missing blueprint capabilities.

This document is an **acceptance specification**, not a wishlist. Every phase has prerequisites, architectural boundaries, deliverables, tests, and an exit gate. Later phases must consume the shared experiment kernel instead of bypassing it with feature-specific databases or ad-hoc identities.

---

## 0. Non-negotiable system invariants

1. **One research identity system.** Candidate, configuration, trial, family, hypothesis, portfolio, and model identities must be canonical and reproducible.
2. **Evidence before adaptation.** A search algorithm may propose; only measured evidence may update research memory or optimizer state.
3. **No duplicate BRAIN work by accident.** Exact equivalent work must be coalesced and optionally cache-reused under an explicit policy.
4. **Region-aware market context.** Universe, neutralization, fields, and transfer behavior are constrained by active instrument + region + delay.
5. **Typed expressions.** Mutation/crossover/operator application must respect data/operator compatibility where metadata exists.
6. **Lineage is immutable provenance.** Every generated candidate must be traceable to its parent(s), strategy, operation, experiment, and settings context.
7. **Jobs are resumable.** Long research jobs expose progress and persist enough state to recover safely.
8. **Exploration and exploitation are separate concepts.** Fitness alone may not erase structurally novel candidates.
9. **Robustness is decomposed evidence.** Do not hide instability behind a single opaque score.
10. **Reproducibility is release-level.** ACE version, random seed, research policy, market space, candidate identity, configuration, and relevant model version are persisted.
11. **The UI never becomes the sole enforcement boundary.** Market validity, deduplication, cache identity, and safety constraints are enforced in backend services.
12. **Every phase has regression tests.** A feature is not considered implemented merely because its UI exists.
13. **The workspace is session-gated.** No research UI or protected research API is available until a BRAIN session is confirmed valid; session loss returns the user to the locked landing surface.
14. **Dense UI follows task ownership.** Long data/graph/portfolio/catalog content scrolls inside the component that owns it; optional intelligence cannot displace the primary workflow.

---

## 1. Current foundation audit (v2.0.91)

Legend: **DONE** = usable shared primitive exists; **PARTIAL** = foundation exists but product behavior is incomplete; **MISSING** = must be built.

| Capability | Status | Existing foundation / gap |
|---|---|---|
| Canonical candidate fingerprint | DONE | `experiment_core.identity.candidate_fingerprint` |
| Canonical configuration fingerprint | DONE | `configuration_fingerprint` |
| Exact trial fingerprint/cache key | DONE | candidate + semantic simulation configuration |
| Exact simulation cache | PARTIAL | backend cache exists; policy/UI/coverage analytics need expansion |
| Typed expression IR | PARTIAL | typed crossover/mutation and basic type inference exist |
| Structural family fingerprint | PARTIAL | AST family abstraction exists; needs richer Alpha DNA |
| Candidate lineage ledger | PARTIAL | persistent edges exist; traversal/replay/graph UI missing |
| Evidence ledger | DONE | normalized Evidence records exist |
| Audit/provenance ledger | DONE | immutable audit events + legacy mirror |
| Proposal strategy abstraction | PARTIAL | many strategies exist; common portfolio-level contract still incomplete |
| Persistent jobs/checkpoints | PARTIAL | JobRun/JobEvent/checkpoints exist; optimizer-resume coverage incomplete |
| Region-aware Evolution market space | PARTIAL | universe/neutralization validation implemented; richer region priors missing |
| Robustness engine | PARTIAL | several evidence actions exist; matrix/regime product missing |
| Research planner | PARTIAL | next-best-action controller exists; memory/coverage inputs must expand |
| Novelty search | MISSING | no shared novelty primitive wired into selection |
| Experiment memory | MISSING | evidence exists but no persistent motif/failure summary service |
| Hypothesis Studio | MISSING | saved hypothesis concepts exist but no full idea→implementation loop |
| Research graph UI | MISSING | lineage stored but not navigable as a graph |
| Portfolio evolution | MISSING | individual candidate evolution only |
| Search-space coverage | MISSING | no canonical coverage telemetry across families/fields/operators |

---

# Phase roadmap

## P0 — Trust, release integrity, and blueprint governance

### Objective
Make the blueprint executable and keep every release verifiable.

### Prerequisites
None.

### Deliverables
- This blueprint is version-controlled in `docs/`.
- Keep `ace_studio_original_manifest.json` (when present in the working lineage) as the immutable source inventory reference.
- Every release verification report records version, archive hash, test results, import audit, and known certification gaps.
- Blueprint status must be updated when a phase moves from MISSING → PARTIAL → DONE.

### Exit gate
- ZIP integrity passes.
- No runtime DB, credentials, logs, caches, `.venv`, or `node_modules` shipped.
- Backend regression suite passes.
- Frontend local-import audit passes.

---

## P1 — Alpha DNA, identity, lineage graph, and operator type system

### Features covered
1 Research Graph / Alpha Lineage; 2 Alpha DNA / Structural Fingerprinting; 12 Operator Compatibility Engine; 23 Duplicate Simulation Prevention; foundation for 18 Search-Space Coverage and 29 Alpha Clustering.

### Objective
Give ACE a canonical structural understanding of an alpha beyond raw text.

### Deliverables
- `alpha-dna-v1` feature record for every normalized candidate.
- DNA includes canonical expression, structural family, ordered operators, operator families, fields, groups, numeric literals/windows, AST depth/node count, arity/topology statistics, and a normalized feature vector.
- Lineage traversal API supports ancestors, descendants, or both with bounded depth.
- Family-peer lookup uses structural family identity rather than string similarity.
- Operator signatures evolve from prefix heuristics toward catalog-backed argument/return types.
- Duplicate candidate/trial work is rejected/coalesced before BRAIN submission.

### Exit gate
- Equivalent field/window substitutions share a structural family but retain distinct exact candidate identities.
- Different operator topology produces different family DNA.
- Lineage graph can reconstruct a multi-generation ancestry chain without relying on Evolution-specific tables.
- No incompatible VECTOR/MATRIX/GROUP mutation is emitted when operator metadata is available.

**Implementation status:** **DONE in v2.2.0-rc.1** — Alpha DNA v1 + lineage query primitives are live; Operator Atlas snapshots now carry conservative argument/return type contracts and typed operator substitution compares them, not just arity.

---

## P2 — Experiment Memory, exact cache, failure memory, and reproducibility

### Features covered
5 Experiment Memory; 22 Smart Simulation Cache; 23 Duplicate Simulation Prevention; 35 Full Reproducibility.

### Objective
Make ACE learn from work it has already performed and stop rediscovering identical dead ends.

### Deliverables
- Research-memory service aggregates structural families, operators, fields, market contexts, explicit pass/fail gates, error classes, cache usage, and metric distributions.
- Exact cache lookup is policy-controlled: `fresh`, `prefer_cache`, `cache_only`.
- Failed trials retain normalized error classes and retryability.
- Reproducibility capsule per experiment stores ACE version, seed, market space, optimizer versions, proposal strategy state fingerprints, dataset/catalog snapshot references, and simulation configuration.
- “Reproduce run” reconstructs a compatible experiment request without mutating the original record.

### Exit gate
- Same candidate + same semantic configuration generates the same trial fingerprint.
- UI can distinguish fresh simulations from reused results.
- Memory never treats an unmeasured proposal as a successful/failed trial.
- Historical failed motifs can be queried by region and family.

**Implementation status:** **DONE in v2.2.0-rc.1** — Research Memory is now region/delay-aware and exposes explicit structural failure motifs without treating runtime/API failures as performance evidence. Generation and Evolution can use Observe, Adaptive, or Avoid-failed memory policies. Simulation exposes explicit Fresh, Prefer cache, and Cache only policies; Cache only is fully offline and never opens a BRAIN session or performs a live option lookup. Reproducible mid-generation Evolution checkpoints remain active from v2.0.93.

---

## P3 — Novelty, diversity, clustering, and search-space coverage

### Features covered
3 Novelty Search; 4 Dynamic Diversity Engine; 18 Search-Space Coverage; 29 Alpha Clustering.

### Objective
Prevent premature convergence and quantify which parts of the research space ACE has actually explored.

### Deliverables
- Shared vector-distance and k-nearest novelty functions over Alpha DNA.
- Batch diversity report: exact duplicates, family concentration, field reuse, operator reuse, entropy/concentration, and nearest-neighbor distances.
- Greedy max-min diverse selector usable by Generation and Evolution.
- Dynamic novelty pressure based on family concentration and measured coverage debt.
- Clustering supports structural DNA and, where available, PnL/correlation features.
- Coverage cube dimensions: region × dataset × field × operator family × structural family × market settings.

### Exit gate
- A population containing many string variants of one structure is detected as concentrated.
- Novelty selection is deterministic under a fixed seed/tie policy.
- Evolution can preserve novel candidates without pretending novelty is predictive performance.

**Implementation status:** **DONE in v2.2.0-rc.1** — shared Alpha-DNA novelty/diversity primitives remain wired into Alpha Lab and Live Evolution. Measured-trial search-space coverage now reports region/dataset/field/operator-family/structural-family/market-setting occupancy and catalog field coverage debt. Deterministic Alpha-DNA k-center clustering is available for expressions and measured history. Explicit user-triggered PnL/correlation-aware clustering is now available in Research Graph, and the bounded controller actively consumes measured field/coverage debt when allocating research actions.

---

## P4 — Region Intelligence, Field Intelligence, dataset relationships, and transfer research

### Features covered
6 Region Intelligence; 15 Dataset Relationship Explorer; 16 Field Intelligence; 33 Transfer Research.

### Objective
Treat market context and data availability as first-class research knowledge.

### Deliverables
- Region profile: valid universes, neutralizations, delays, field/dataset availability, coverage distributions, and measured historical evidence by family.
- Field profile: type, dataset, coverage, history, sparsity/update nature when available, operator compatibility, experiment count, gate outcomes, family diversity.
- Dataset relationship graph: co-availability and empirically observed cross-dataset pairings; never invent semantic relations absent metadata/evidence.
- Transfer planner adapts candidate structure to target region using valid target fields/settings and records every substitution.

### Exit gate
- Evolution cannot select market settings outside the active region space.
- Transfer research reports unavailable inputs explicitly instead of silently substituting unrelated fields.

**Implementation status:** **DONE in v2.2.0-rc.1** — Region Intelligence now merges account-valid market options, synchronized catalog availability, measured Alpha-DNA family evidence, and field coverage debt without turning historical outcomes into market rules. Field Intelligence exposes per-context availability, coverage/history metadata, measured gate outcomes, operator usage, and family diversity. Dataset Relationship Explorer reports only real co-availability and measured cross-dataset co-use. Transfer planning preserves exact inputs when possible, exposes missing fields, offers constrained same-dataset/same-type suggestions, and applies substitutions only when explicitly supplied and validated. Empirical transfer ranking now separates exact measured expression evidence, same-field structural-family evidence, broader family evidence, catalog-only compatibility, and incompatibility; Transfer Lab exposes that ranking without spending new BRAIN calls.

---

## P5 — Hypothesis Engine and Research Notebook

### Features covered
13 Automatic Hypothesis Generator; 14 Hypothesis Studio; 34 Research Notebook.

### Objective
Move generation from random syntax toward idea → implementation → experiment → evidence → revision.

### Deliverables
- Hypothesis entity links statement, rationale, source fields/datasets, assumptions, falsification criteria, generated candidate families, evidence, and notes.
- Hypothesis Studio translates user hypotheses into multiple typed implementation families.
- Automatic hypothesis suggestions are grounded in field metadata and clearly separated from evidence-backed findings.
- Notebook timeline links hypotheses, experiments, candidates, runs, screenshots/notes, and decisions.

### Exit gate
- A generated implementation always links back to its hypothesis revision.
- The system never rewrites speculative rationale as empirical fact.

**Implementation status:** **DONE in v2.2.0-rc.1** — saved hypotheses now receive immutable revisions with source fields/datasets, assumptions, falsification criteria, typed implementation families, descriptive measured-evidence snapshots, and automatic notebook timeline entries. Metadata-grounded hypothesis suggestions are deterministic and explicitly labeled speculative. Alpha Lab exposes Hypothesis Studio for suggestion, revision, implementation-family inspection, and linked notes. Evidence-to-revision decision support is now explicit and user-authorized, and notebook entries support link/screenshot/file references while retaining hypothesis/revision/experiment/candidate/run provenance.

---

## P6 — Diagnostics: sensitivity, robustness, regimes, failures, expression debugger

### Features covered
7 Parameter Sensitivity Lab; 8 Robustness Matrix; 9 Regime Analysis; 10 Alpha Failure Analyzer; 11 Expression Debugger.

### Objective
Explain *why* an alpha works or fails and whether its result is stable.

### Deliverables
- Sensitivity sweeps for decay, truncation, neutralization, universe, lookback and supported settings.
- Robustness matrix stores decomposed evidence rather than only an aggregate.
- Regime evaluation only when regime labels can be derived from explicit data; record methodology/version.
- Failure analyzer separates gate failures, concentration, turnover, coverage, instability, redundancy/correlation, API/runtime failures.
- Expression debugger exposes AST stages and intermediate diagnostics where BRAIN/data access permits them.

### Exit gate
- A “robust” conclusion is never based on a single neighboring parameter.
- Missing evidence is shown as missing, not scored as zero.

**Implementation status:** **DONE in v2.2.0-rc.1** — independent Market Regime Intelligence supports versioned manual benchmark/context imports plus an official FRED provider adapter. FRED benchmark and optional liquidity/volatility/credit/macro series are aligned backward-only to benchmark dates, with provider/revision/staleness provenance retained. Macro/credit stress uses causal prior-history normalization and never alpha PnL. Benchmark trend, realized-volatility, drawdown/crisis, and optional liquidity-stress states are classified with causal rolling history before any alpha PnL is aligned. Candidate diagnostics can measure conditional alpha PnL by those independent regimes, while the original within-alpha yearly stability analysis remains explicitly separate. The source fingerprint, methodology version, parameters, date range, and classification counts are persisted. Parameter Sensitivity Lab remains budgeted and local (decay × truncation plus one-factor universe, neutralization and AST lookback perturbations), a decomposed robustness matrix, explicit gate/runtime/derived failure analysis, year-by-year temporal stability analysis, and a typed Expression Debugger with optional standalone subexpression simulations. ACE deliberately refuses to infer bull/bear or volatility market regimes from alpha PnL alone; independent market-regime classification is unavailable for any region that does not have a configured active benchmark/regime source. A single opaque robustness score is intentionally not produced.

---

## P7 — Evolution replay, branching, checkpoint/resume, and research graph UI

### Features covered
1 Research Graph UI completion; 19 Evolution Replay; 20 Evolution Branching; 21 Checkpoint / Resume.

### Objective
Make long searches understandable, forkable, and recoverable.

### Deliverables
- Every generation persists population, proposal strategy attribution, settings group, evaluation state, survivor reason, model state fingerprints, and RNG state where serializable.
- Replay renders generation transitions and lineage.
- Branch creates a new experiment referencing immutable parent checkpoint.
- Resume restores optimizer/search state without re-simulating completed exact trials.
- Crash recovery marks in-flight external work distinctly from completed/queued work.

### Exit gate
- Restarting ACE during a checkpointed run can resume without changing completed evidence.
- Branching never mutates the parent run.

**Implementation status:** **DONE in v2.2.0-rc.1** — Live Evolution retains exact mid-generation checkpoint/resume. Persisted runs now expose generation replay with survivors, mutation/strategy attribution, lineage edges, and diversity summaries. Any branchable historical generation can seed a new immutable child run; the parent run remains unchanged and branch provenance is stored in the child protocol. Research Graph now renders candidate ancestry, Evolution generation membership/lineage, portfolio-genome lineage, hypothesis revisions, notebook links and bounded generation filtering; Evolution and Portfolio Lab link directly into it.

---

## P8 — Adaptive simulation orchestration and resource-aware research

### Features covered
24 Adaptive Batching; 25 Simulation Failure Recovery; 26 Live Worker Dashboard; 27 Resource-Aware Search.

### Objective
Maximize useful BRAIN throughput while keeping failures observable and recoverable.

### Deliverables
- Adaptive batch size/concurrency based on latency, error rate, throttling and BRAIN limits.
- Per-item failure isolation and retry policy by normalized error class.
- Worker dashboard: queued/running/completed/failed/retried, current batches, latency, throughput.
- Pre-run cost estimate in number of unique trial configurations, not fake wall-clock promises.
- Economy/Balanced/Aggressive resource profiles remain policy settings, not separate code paths.

### Exit gate
- A partial batch failure does not rerun successful items.
- Progress counters are monotonic and derive from unique trials.

**Implementation status:** **DONE in v2.2.0-rc.1** — Simulation now uses one shared resource-policy layer with Custom, Economy, Balanced, and Aggressive profiles. Adaptive orchestration works in waves and can cautiously grow/shrink batch size and concurrency inside the selected caps using measured latency, terminal failure rate, and throttling signals. Transient per-item failures are retried in isolation so successful siblings are never resubmitted. Job progress exposes workers, in-flight/queued/terminal configurations, retry/recovery counts, effective geometry, batch latency, throughput, throttling, and wave count; Simulation renders these as a live worker dashboard. Pre-run estimates report unique semantic configurations, initial batches/waves, and cache reuse without inventing a wall-clock ETA. Evolution receives the same orchestration telemetry through its nested BRAIN progress. Cross-run autonomous capacity learning is now active: historical throughput, throttling, batch size and concurrency produce a conservative region/delay-scoped Economy/Balanced prior. Distributed/multi-machine workers remain an optional post-final extension rather than a blueprint requirement.

---

## P9 — Pareto intelligence, portfolios, ensembles, and meta-alpha research

### Features covered
28 Pareto Frontier Explorer; 30 Automatic Ensemble/Portfolio Builder; 31 Portfolio Evolution; 32 Meta-Alpha Research.

### Objective
Optimize research usefulness at portfolio level rather than treating highest individual Fitness as the only destination.

### Deliverables
- Pareto explorer across measured metrics and robustness/novelty dimensions without collapsing everything into one hidden score.
- Portfolio builder uses correlation, regime complementarity, structural/data diversity and robustness constraints.
- Portfolio genome has canonical identity and lineage.
- Portfolio Evolution proposes sets/weights/configurations and records objective vector.
- Meta-alpha implementations are typed and explicit about source alpha dependencies.

### Exit gate
- Portfolio selection cannot use future/unavailable trial evidence.
- Every included alpha has a reproducible trial/configuration reference.

**Implementation status:** **DONE in v2.2.0-rc.1** — Portfolio Lab exposes a measured Pareto frontier over dimensions common to the compared alphas, with missing evidence never imputed. Automatic construction and Portfolio Evolution require normalized trial/configuration provenance, use aligned BRAIN alpha-PnL correlation, Alpha-DNA structural diversity, catalog-grounded dataset diversity, explicit robustness-evidence completeness/debt, and optional hard constraints on robustness evidence and minimum unique datasets. Portfolio genomes retain canonical lineage and explicit objective vectors; feasibility is separate from Pareto preference. The selected feasible genome now receives a **true combined-PnL backtest** computed from the weighted sum of aligned BRAIN daily PnL increments, so portfolio PnL-implied Sharpe/drawdown are measured from a combined series rather than averaged individual metrics. Meta-alpha proposals preserve immutable source dependencies and still require normal simulation. Independent benchmark-defined market-regime complementarity is now available when portfolio members have measured evidence from the same region/source methodology: the Pareto vector can include descriptive regime-profile dissimilarity without calling it portfolio return. Missing regime evidence remains missing and is not imputed. Portfolio-genome lineage is now navigable in Research Graph.

---

## P10 — Autonomous research controller and continuous learning

### Features covered
Cross-cutting completion of all features.

### Objective
Close the loop while preserving user control and auditability.

### Deliverables
- Planner allocates budget from evidence debt, coverage debt, novelty debt, failure memory and explicit user priorities.
- Strategy allocator learns proposal yield with uncertainty and minimum exploration floors.
- Scheduler can launch bounded research plans, checkpoint them, and stop on user budgets/gates.
- Continuous-learning models are versioned and never silently overwrite historical decisions.
- Every autonomous action emits an audit event explaining the measured basis for the action.

### Exit gate
- Same seed + same frozen evidence snapshot + same model versions reproduces proposal allocation decisions where algorithms are deterministic.
- User can inspect, pause, branch, constrain, or terminate every autonomous run.

**Implementation status:** **DONE in v2.2.0-rc.1** — The persistent bounded controller supports explicit **Evidence only** and **Authorized closed loop** modes. Closed-loop research now covers both single fields and exact multi-field/cross-dataset pairs. Pair actions are grounded in synchronized Dataset Relationship evidence, require every exact field to coexist in the same valid instrument/region/delay/universe, freeze the exact field/dataset/market context into the plan, and refuse silent field or universe substitution. Hypothesis Studio now materializes genuine two-field contrast, joint-state, relative-change and co-extreme families; the autonomous selector can require that every candidate actually uses both fields. Pair scheduling uses diversification waves so fields are not repeatedly reused while unused alternatives remain. Long-horizon controller learning is decomposed into single-field, same-dataset multi-field and cross-dataset research yield, while a separate capacity model learns conservative BRAIN orchestration from historical autonomous throughput/throttling and can promote future closed-loop actions from Economy to Balanced only after enough healthy observations. Runtime/API failures remain operational telemetry and never become negative alpha evidence. Preview still exposes the frozen action order and learned resource profile; pause/resume continues the same plan, with branching/termination preserved. The frozen controller snapshot now records the active independent benchmark source and only schedules market-regime evidence when that source is actually available for a candidate's region. Regime-conditioned research memory now aggregates active-source conditional evidence by Alpha-DNA family, exact field and dataset. The controller may apply only a weak positive planning bonus toward undermeasured regimes when at least two measured supporting candidates exist; unknown or negative-history entities are never automatically rejected. Evidence-gated 3+ field research is now implemented and disabled by default until lower-order regional pair evidence meets the gate. Higher-order implementation families are required to use every frozen field, and Command Center exposes a complete bounded-action audit view with source fields/datasets, market context, planning basis, fresh-call spend and measured outcome.

---

# Feature-to-phase map

| # | Feature | Phase |
|---:|---|---|
| 1 | Research Graph / Alpha Lineage | P1 + P7 |
| 2 | Alpha DNA / Structural Fingerprinting | P1 |
| 3 | Novelty Search | P3 |
| 4 | Dynamic Diversity Engine | P3 |
| 5 | Experiment Memory | P2 |
| 6 | Region Intelligence | P4 |
| 7 | Parameter Sensitivity Lab | P6 |
| 8 | Robustness Matrix | P6 |
| 9 | Regime Analysis | P6 |
| 10 | Alpha Failure Analyzer | P6 |
| 11 | Expression Debugger | P6 |
| 12 | Operator Compatibility Engine | P1 |
| 13 | Automatic Hypothesis Generator | P5 |
| 14 | Hypothesis Studio | P5 |
| 15 | Dataset Relationship Explorer | P4 |
| 16 | Field Intelligence | P4 |
| 17 | Research Heatmap | P3 + P4 |
| 18 | Search-Space Coverage | P3 |
| 19 | Evolution Replay | P7 |
| 20 | Evolution Branching | P7 |
| 21 | Checkpoint / Resume | P7 |
| 22 | Smart Simulation Cache | P2 |
| 23 | Duplicate Simulation Prevention | P1 + P2 |
| 24 | Adaptive Batching | P8 |
| 25 | Simulation Failure Recovery | P8 |
| 26 | Live Worker Dashboard | P8 |
| 27 | Resource-Aware Search | P8 |
| 28 | Pareto Frontier Explorer | P9 |
| 29 | Alpha Clustering | P3 |
| 30 | Automatic Ensemble / Portfolio Builder | P9 |
| 31 | Portfolio Evolution | P9 |
| 32 | Meta-Alpha Research | P9 |
| 33 | Transfer Research | P4 |
| 34 | Research Notebook | P5 |
| 35 | Full Reproducibility | P2 + all phases |

---

# Shared contracts all phases must use

## Candidate identity
`candidate_fp = SHA256(grammar + canonical_expression)`

## Structural family identity
AST topology with field identities abstracted consistently and literal values abstracted by role.

## Trial identity
`trial_fp = SHA256(candidate_fp + configuration_fp)` where configuration contains only semantic evaluation inputs.

## Provenance edge
`parent_fp(s) -> child_fp` + experiment + strategy + operation + payload + timestamp.

## Evidence
Evidence must carry subject, kind, context fingerprint, status, value, assumptions, uncertainty, and optional source trial.

## Research memory
Memory is derived from immutable candidates/trials/evidence/proposals. It is not an untraceable mutable “belief” blob.

## Optimizer state
Every optimizer declares `name`, `version`, `seed`, `budget`, `spent`, serializable state/checkpoint policy, and proposal provenance.

---

# Definition of done for every implementation phase

A phase is complete only when all relevant items pass:

1. Backend unit/regression tests.
2. Fresh SQLite schema/migration test.
3. No cross-region invalid market configuration path.
4. Determinism tests for seeded algorithms where applicable.
5. Duplicate/cache tests where BRAIN work can be triggered.
6. API contract regeneration.
7. Frontend local-import audit.
8. Frontend production build when dependencies/network are available; otherwise limitation is explicit.
9. Release-tree scan excludes runtime/secrets/caches.
10. ZIP integrity and SHA-256 verification.
11. Blueprint phase/status updated.
12. No existing workflow is silently removed or behaviorally weakened without an explicit selectable policy.

---

# Immediate implementation sequence

The next code sequence is intentionally foundational:

1. **P1-A Alpha DNA v1** — canonical structural payload + vector persisted in `CandidateFeature`.
2. **P1-B Lineage graph API** — bounded ancestry/descendant traversal independent of Evolution tables.
3. **P2-A Research Memory v1** — read-only aggregation of normalized historical evidence.
4. **P3-A Diversity primitives** — structural novelty distance, concentration diagnostics, and future max-min selection primitive.
5. **P1-C Operator signatures v2** — enrich typed compatibility from operator catalog metadata.
6. **P3-B Evolution integration** — add novelty/diversity as an explicit selectable objective/preservation policy, not as a hidden replacement for fitness.
7. **P7-A Durable Evolution checkpoints** — serialize/recover optimizer state and generation boundaries.

This ordering prevents later UI features from creating separate identity, cache, lineage, and memory implementations.


## Implementation ledger — v2.0.98

- **P2:** Research Memory v2 remains region/delay-scoped and exact cache modes remain explicit and offline-safe.
- **P3:** Measured search-space coverage and deterministic Alpha-DNA clustering remain active.
- **P4:** Region/Field Intelligence, evidence-grounded dataset relationships, and explicit-substitution transfer planning remain active.
- **P5:** Hypothesis Studio is now revisioned and evidence-aware: immutable hypothesis revisions, metadata-grounded speculative suggestions, typed implementation families, descriptive trial evidence, and linked Research Notebook entries are live in Alpha Lab.
- **P6:** Parameter Sensitivity Lab, decomposed robustness matrix, Alpha Failure Analyzer, temporal stability/regime evidence, and typed Expression Debugger are now live in Results. Sensitivity uses a local decay×truncation grid plus one-factor universe/neutralization/lookback perturbations under an explicit fresh-call budget. True market-regime labels remain unavailable until an independent benchmark/regime feed exists.
- **P7:** Evolution Replay, immutable branching, typed operator contracts, Alpha-DNA diversity policies, and exact mid-generation resume remain active.
- **P8:** Adaptive simulation orchestration is live with bounded resource profiles, latency/failure/throttle-driven geometry changes, targeted transient-failure retries, unique-config cost estimates, and live worker/throughput telemetry. Successful items are never rerun merely because a sibling failed.
- **Still pending:** automated empirical transfer ranking, PnL/correlation clustering, active coverage-debt scheduling, full Research Graph visualization, independent market-regime feed/classification, deeper node-value diagnostics where BRAIN permits them, historical cross-run capacity learning, portfolio evolution, meta-alpha research, and autonomous controller.


## Implementation ledger — v2.1.2

- **P10 closed loop:** Command Center exposes explicit **Evidence only** and **Authorized closed loop** modes. Closed-loop coverage actions require a real synchronized field and region-scoped catalog context; they create speculative metadata-grounded hypotheses, immutable revisions, typed family candidates, bounded simulations, refreshed evidence, notebook entries, and audit events.
- **Adaptive hypothesis-family learning:** `level`, `change`, `persistence`, `peer_relative`, and `interaction` implementation families use an outcome-aware Thompson prior. The allocator is recomputed after measured simulations and each before/after state is versioned in `model_runs`.
- **Long-horizon controller learning:** prior autonomous action histories contribute a weak reproducible yield prior to future frozen snapshots. Runtime/API failures are counted operationally and never treated as failed alpha evidence.
- **Authorization boundary:** evidence-only mode never turns catalog coverage debt into autonomous hypotheses. Closed-loop mode is opt-in, budget-bounded, region-scoped, previewable, pausable, resumable, branchable, and terminable.
- **Multi-field/cross-dataset closed loop:** exact field pairs are selected from real underexplored catalog fields and Dataset Relationship co-availability. Every pair must share one valid market context, and generated candidates are filtered so both fields are actually used. Pair scheduling avoids field reuse until a diversification wave is exhausted.
- **Research-mode learning:** historical yield is decomposed into single-field, same-dataset multi-field, and cross-dataset priors rather than pooling every hypothesis action together.
- **Capacity learning:** autonomous simulation telemetry now produces a conservative region/delay-scoped resource prior. Insufficient or throttled history stays on Economy; sufficiently healthy history can promote to Balanced. This changes only execution geometry, never gates or alpha evidence.
- **Still pending:** benchmark-defined market-regime classification and richer higher-order (>2 field) autonomous hypothesis design once pair-level evidence justifies expansion.


## Implementation ledger — v2.1.3

- **Independent Market Regime Intelligence:** Transfer Lab can import and activate a versioned benchmark CSV per region. The source must contain dates plus a price/level or return series; optional liquidity-stress values are supported.
- **Causal classification:** market trend uses trailing benchmark return, volatility uses rolling realized-volatility thresholds derived only from prior benchmark history, crisis requires benchmark drawdown plus high volatility, and liquidity stress is classified only when an independent liquidity series is supplied. Alpha PnL never enters market-state classification.
- **Candidate regime evidence:** Results can acquire `market_regime_analysis`, aligning BRAIN daily alpha PnL only after independent labels exist. Temporal alpha-year bands remain a separate evidence type.
- **Portfolio integration:** independently measured regime profiles can add `market_regime_complementarity` to the Pareto objective vector when at least three common measured regime cells exist. It is a descriptive profile-dissimilarity objective, not a synthetic portfolio Sharpe.
- **Evolution/controller integration:** Live Evolution records the active regime source but does not silently trigger extra PnL calls; the Research Controller adds regime evidence debt only when a valid active source exists for the candidate's market.
- **Schema:** Alembic advances to `20260919_06` with immutable regime-series provenance and classified daily points.
- **Still pending:** automatic provider connectors for trusted benchmark feeds, richer macro/liquidity state inputs, regime-aware Evolution selection after sufficient per-candidate regime evidence, and higher-order (>2 field) autonomous hypothesis design.


## Implementation ledger — v2.1.4

- **Regime-aware Evolution preservation:** Live Evolution adds explicit `off`, `observe`, `balanced`, and `complementary` regime policies. Balanced/complementary modes may preserve parents whose previously measured independent-benchmark profiles are complementary; no hidden PnL/regime calls are triggered during Evolution, and missing evidence remains unknown rather than a negative score.
- **Separate regime pressure:** regime preservation has its own pressure control and metadata. Ordinary BRAIN fitness/Pareto objectives and Alpha-DNA novelty remain separate from regime evidence.
- **Active-source safety:** stored regime evidence is reused only when its immutable source fingerprint matches the currently active region benchmark/methodology. Switching benchmarks cannot silently reuse stale conditional-performance profiles.
- **Regime evidence coverage:** the controller snapshot now measures candidate-level and regime-cell evidence coverage against the active independent source, including undermeasured regime labels.
- **Autonomous regime allocation:** `market_regime_analysis` evidence actions receive an explicit, user-weighted priority bonus only when genuine region-scoped regime evidence debt exists. A new `regime` priority is exposed in Command Center.
- **No circular classification:** market labels still come exclusively from the independent benchmark source. Evolution/controller logic consumes stored evidence after classification and never uses alpha PnL to define the regime itself.
- **Still pending:** provider connectors for benchmark feeds, macro/liquidity feature fusion beyond the optional imported liquidity series, and higher-order (>2 field) autonomous hypothesis design after sufficient pair-level evidence accumulates.


## Implementation ledger — v2.1.5

- **Provider adapters:** independent regime sources now have an extensible provider layer. The first live adapter is the official FRED API; the API key is stored in the same local secrets store as other ACE keys and is never persisted in research records. Manual CSV remains fully supported.
- **Causal provider alignment:** auxiliary FRED liquidity/volatility/credit/macro observations are merged backward-only with an explicit staleness tolerance. No future auxiliary observation can label an earlier benchmark date.
- **Macro/credit feature fusion:** regime methodology advances to `independent-benchmark-v2`. Optional volatility-proxy, credit-spread and macro-stress inputs are causally normalized from prior history and can add a `macro_stress` state; liquidity remains separately observable. Historical provider revisions are recorded as a limitation.
- **Regime-conditioned research memory:** active-source market-regime evidence is summarized by structural family, field and dataset. The controller uses this only as a weak positive-only prior when closing genuine undermeasured regime evidence gaps; missing entities receive no penalty and current BRAIN evidence remains authoritative.
- **Finalization tracking:** `docs/ACE_STUDIO_FINALIZATION_CHECKLIST.md` now separates blueprint-complete code from release certification. Research Graph/replay, empirical transfer, PnL/correlation clustering, higher-order autonomy gating and controller audit are complete; only clean-machine frontend/startup certification and the bounded live-account BRAIN smoke suite remain external gates.


## Implementation ledger — v2.2.0

- **Research Graph / replay completion:** a shared provenance read model and UI now traverse canonical candidate lineage, Evolution generations, portfolio genomes, hypotheses/revisions, experiments and notebook links. Generation filtering provides bounded visual replay and direct deep links from Evolution, Portfolio Lab and Hypothesis Studio.
- **Search-space heatmap + measured clustering:** Research Graph shows measured coverage cells and underexplored fields; PnL/correlation-aware clustering explicitly acquires PnL only when the user starts it and excludes missing histories rather than imputing them.
- **Empirical transfer ranking:** Transfer Lab ranks compatible targets by exact-expression evidence, same-field structural-family evidence, broader family evidence, catalog-only compatibility, then incompatibility. Historical metrics are descriptive and no new BRAIN calls are hidden in ranking.
- **Hypothesis revision closure:** descriptive evidence-to-decision support can create user-authorized continue/refine/retire/inconclusive revisions without silently rewriting the thesis. Notebook records support bounded external link/screenshot/file references.
- **Higher-order autonomy gate:** 3+ field autonomous research is off by default and requires enough usable lower-order multi-field actions plus a minimum learned posterior in the same region/delay. Every higher-order family must use all frozen fields in one validated market context.
- **Controller audit:** every frozen autonomous plan can be rendered as a bounded audit trace with exact actions, fields/datasets, market context, score basis, budget use, outcomes and immutable autonomy audit events.
- **Generic reproducibility capsule:** any normalized trial can expose its exact candidate/configuration/trial fingerprints, expression, configuration, metrics, result, Alpha DNA, experiment context and a compatible fresh reproduction request without mutating the original trial.
- **Backup hardening:** database download uses SQLite's online backup API and integrity-checks the snapshot so WAL state is not lost by a raw file copy.
- **Release-candidate hardening:** bounded graph search is regression-tested against a large synthetic candidate library, provider destination policy is fixed/allowlisted, and release hygiene remains part of the archive gate.

### Blueprint closure

P0, P1, P2, P3, P4, P5, P6, P7, P8, P9 and P10 are **DONE** for the Research-OS blueprint. Items such as distributed workers, additional benchmark providers and point-in-time macro-vintage feeds are explicitly post-final extensions and do not reopen the blueprint.
