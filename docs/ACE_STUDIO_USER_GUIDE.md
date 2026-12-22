# ACE Studio User Guide

ACE Studio is a local-first research operating system for WorldQuant BRAIN alpha research. It organizes the work that normally happens across separate notebooks, scripts, browser tabs, spreadsheets, and ad-hoc notes into one reproducible research workspace.

ACE does **not** replace BRAIN's own validation or submission decisions. It helps you discover data, form hypotheses, build FastExpr candidates, simulate evidence, diagnose failure, preserve lineage, and construct diversified research sets.

## 1. Starting ACE Studio

### Session-gated landing page

When no valid BRAIN session exists, the research application is not mounted at all. You see the ACE Studio landing page instead of the sidebar, Data Explorer, Results, or any local research workspace.

The only API calls allowed before authentication are the session-status and login handshake endpoints. After a BRAIN session becomes valid, ACE mounts the research store, navigation, and screens.

If biometrics are required:

1. Click **Sign in to BRAIN**.
2. Complete the BRAIN biometric step in the browser page ACE opens.
3. Return to ACE Studio and click **Finish biometrics**.
4. The workspace opens only after the session is confirmed.

Session renewal and account actions live in the global session controls, not in Settings. A missing `session.pkl` is a normal signed-out state: ACE still starts and shows the landing page.

The header action **Sign out & lock** warns before continuing, then permanently deletes the saved BRAIN `session.pkl` and returns ACE to the landing page. The next research session requires a fresh BRAIN login. Local research/catalog data and saved non-session settings are preserved.

## 2. Global workspace

The application shell contains:

- the sidebar navigation;
- the active research context in the header;
- the global background-job tray;
- appearance/theme selection;
- BRAIN account/profile access;
- a fixed workspace area where individual screens own their own scrolling.

ACE tries to avoid page-level scrolling on dense research screens. Tables, catalog panels, ledgers, graphs, and long inspectors should scroll inside their own bounded workspaces.

## 3. Data Catalog

Use **Data Catalog** when a market context has not yet been synchronized locally.

The page supports two primary workflows:

- **Catalog by Region** — synchronize the selected market context and then fetch fields for selected datasets.
- **Global Category Catalog** — crawl supported categories across market contexts for broad local discovery.

The shared speed selector sits above both panels. Each catalog panel has its own internal scrollbar so long dataset/category lists do not push critical controls below the viewport.

Use Data Catalog to build the local metadata base. Use Data Explorer to work with that synchronized data.

## 4. Data Explorer

Data Explorer is the main data-selection workspace.

### Choose context

The context row defines:

- instrument;
- region;
- delay;
- universe.

ACE shows whether the selected market has synchronized catalog data.

### Select datasets

Filter by category, coverage, value score, text, or random/sample controls. Selecting datasets mounts their locally synchronized fields.

### Select fields

The field table supports:

- data-type filtering;
- field-prefix filtering;
- date-coverage filtering;
- alpha-usage ranges;
- virgin-field filtering;
- sampling;
- per-dataset sampling;
- stratified sampling;
- side-by-side field comparison.

### What happens after fields are selected?

ACE now exposes a dedicated **Selected Research Data** launcher. It tells you how many fields/datasets are active and gives three clear next paths:

1. **Alpha Lab** — form hypotheses and generate typed candidates.
2. **Template Studio** — build or reuse a controlled expression recipe over the selected fields.
3. **Strategy Lab** — inspect mechanisms, operators, and semantic research guidance.

This selection remains in the shared Research Store when you move between those screens.

### Semantic field intelligence

Semantic search is optional and collapsed by default. Open **Find fields by economic concept** when you want to retrieve fields using an economic description rather than catalog filters.

Field Intelligence is also compact and collapsible. It shows metadata and measured historical associations for the last inspected field without consuming a permanent block of the page.

Historical pass rates and trial counts are descriptive evidence, not causal field-quality scores.

## 5. Strategy Lab

Strategy Lab interprets selected field meaning and maps it into possible research mechanisms, operator families, and candidate directions.

Use it when you understand the data source but are unsure how to transform it into a hypothesis.

The intended flow is:

**selected field → economic mechanism → suitable operator families → Alpha Lab / Template Studio**

## 6. Template Studio

Template Studio is the controlled expression-composition workspace.

### Step 1 — choose a starting structure

The page includes editable research recipes such as:

- momentum rank;
- relative level;
- short reversal;
- two-field spread;
- pair regression.

Recipes are starting structures, not recommendations or guaranteed alphas.

### Step 2 — define structure

Write one or more FastExpr templates using placeholders such as:

- `{field}`
- `{field2}`

Operator autocomplete supports fuzzy matching. Type an operator fragment and use arrow keys plus Enter/Tab to insert it.

### Step 3 — bind data

Choose single-field or multi-field mode. Multi-field templates support several field-pairing strategies:

- diversified random;
- balanced rotation;
- cross-dataset first;
- exhaustive random;
- ordered Cartesian traversal.

Diversified strategies avoid repeatedly reusing the same field while enough unused fields remain.

`Max combinations` caps field bindings rather than vector-reducer fan-out.

### Step 4 — expand variants

The typed transformation sweep can generate controlled variants such as:

- original;
- sign inversion;
- rank;
- z-score;
- scale;
- level;
- change;
- acceleration;
- dispersion;
- persistence;
- reversal;
- industry-relative variants.

Every expansion is checked for operator/type validity before it becomes simulation-ready.

### Step 5 — review output

Validated expressions appear separately from rejected expansions. Send valid expressions to Simulation or use them as Evolution seeds.

Saved templates retain revision/evidence history and can be reused with optimized field bindings.

## 7. Alpha Lab

Alpha Lab is the hypothesis-led generation workspace.

It combines:

- selected fields;
- Hypothesis Studio;
- revisioned hypotheses;
- typed implementation families;
- candidate generation;
- proposal diversity policies;
- Research Memory;
- saved notebook evidence.

Automatic suggestions based only on metadata remain labeled as speculative. A saved hypothesis is not treated as an empirical result.

## 8. Simulation

Simulation is the main BRAIN execution workbench.

Capabilities include:

- validated expression queue;
- explicit simulation settings;
- fresh/prefer-cache/cache-only policy;
- adaptive orchestration profiles;
- multi-simulation batching;
- targeted transient retry;
- worker/batch telemetry;
- queue cost inspection;
- result normalization and caching;
- My Alphas reruns with a dedicated **2-year test period**, using either one shared setting context or per-alpha original-setting groups.

### Resource policy

Resource policy controls only how ACE allocates BRAIN work. It does **not** change alpha expressions, market settings, gates, Sharpe or Fitness.

- **Custom** — use the manual concurrency and multi-batch controls as caps;
- **Economy** — lower concurrency/smaller batches with conservative retries;
- **Balanced** — the normal bounded throughput policy;
- **Aggressive** — higher bounded parallelism and a larger transient-retry budget;
- **Adaptive orchestration** — cautiously increases or decreases geometry inside the selected policy using measured latency, throttling and terminal failures.

A cached result is reused only when the normalized expression plus complete configuration fingerprint matches.

`Cache only` performs no live BRAIN calls.

## 9. Evolution Lab

Evolution Lab has two distinct modes:

- **Preview / candidate generation** — local search over expression space;
- **Live Evolution** — BRAIN-measured generation-by-generation research.

Live Evolution supports:

- performance, balanced, and novelty policies;
- Alpha-DNA structural diversity;
- typed operator compatibility;
- TPE/surrogate-guided settings;
- multiple search strategies;
- checkpoint/resume within a generation;
- branching from historical generations;
- replay in Research Graph;
- optional independent-regime preservation when prior regime evidence exists.

Missing regime evidence is treated as unknown, never as poor performance.

## 10. Results & Analytics

Results centralizes normalized simulation outcomes and candidate diagnostics.

Research Diagnostics can acquire explicit evidence such as:

- parameter sensitivity;
- temporal stability;
- failure analysis;
- expression/debugger structure;
- robustness evidence dimensions;
- optional independent market-regime analysis when such a source exists.

ACE distinguishes runtime/API failure from alpha failure. Missing evidence remains missing instead of being converted to zero.

## 11. Research Graph

Research Graph is the provenance and replay workspace. It is intentionally task-oriented rather than one giant network.

Use the top tabs for:

- **Lineage** — candidate ancestry, hypothesis/notebook links, and portfolio lineage;
- **Evolution Replay** — inspect a specific generation;
- **Research Coverage** — see what datasets, fields, operator families, and Alpha-DNA families have actually been measured;
- **PnL Clusters** — explicitly fetch measured PnL and cluster alphas using correlation plus structural distance.

Choose a research object first. The central graph then shows only that object's canonical lineage.

## 12. Portfolio Lab

Portfolio Lab is organized into explicit workflows rather than a single control wall.

### Select the alpha universe

Metric-passing alpha IDs are prefilled when available. Every portfolio tool works from the same explicit alpha list.

### Build portfolio

Inspect a Pareto frontier, set hard feasibility constraints, and build a diversified set using measured evidence and aligned PnL correlation.

### Portfolio Evolution

Evolve member sets and weights. Every unique genome retains lineage, generation, parent genome, mutation operation, and objective vector.

### Submission checks

Two concepts are separated:

- production correlation — the per-alpha submission gate;
- mutual candidate correlation — diversification guidance only.

BRAIN submission remains one alpha at a time.

### Meta-alpha

Create an explicit rank blend or rank spread proposal while preserving all source dependencies. Meta-alpha proposals remain unsimulated until they pass ordinary simulation.

## 13. My Alphas

My Alphas is the unified local ledger for submitted BRAIN alphas. It is not quarter-scoped. **Fetch / refresh all submitted alphas** walks the full available account history and automatically splits large creation-date windows so accounts with more than BRAIN's practical offset limit are not truncated.

Use the market filters to isolate a region, delay, universe or submitted status. Select any visible family and then:

- **Rerun in Simulation · 2-year test** — send the selected expressions to Simulation with the test period preset to two years;
- choose **One shared region/settings context** when you want all selected alphas compared under one setting set;
- choose **Each alpha's original settings** to group them by their stored original market/simulation settings and load those groups into Simulation's Batch Queue;
- send expressions to Evolution;
- send BRAIN alpha IDs to Portfolio Lab;
- copy the selected IDs.

Account-wide activity metrics are intentionally not mixed into My Alphas. They appear on System Overview.

## 14. Operator Atlas

Operator Atlas is the searchable operator-reference system. ACE's typed expression layer uses live operator metadata to derive conservative compatibility contracts for generation and Evolution.

## 15. Transfer Lab

Transfer Lab focuses on its core purpose:

- compare exact dataset availability across regions;
- compare D0/D1 availability when both delays exist;
- identify exact common fields;
- preserve the transfer study as a persistent context;
- launch the verified shared-field set into Strategy Lab, Alpha Lab, Template Studio, Evolution Lab, or Simulation.

Provider/benchmark configuration is intentionally not part of the default Transfer Lab UI.

## 16. System Overview / autonomous research

System Overview now separates **Research overview** from **Autonomous controller** so advanced controls do not obscure normal research status. The overview shows catalog breadth, normalized candidates, measured trials, useful gate-passing results, the research funnel, recommended missing evidence, measured allocation, and quick paths into the next workspace.

ACE stores an internal evidence kind named `baseline`. In the UI this is shown as **reference evidence**: an already-completed trial promoted to the comparison reference for later ablation, sensitivity and transfer checks. It is not a market benchmark and costs no new BRAIN call.

The Autonomous controller tab can preview and execute bounded research plans.

Modes:

- **Evidence only** — schedule explicit missing evidence without creating new hypotheses.
- **Authorized closed loop** — opt-in hypothesis creation, typed generation, simulation, evidence update, and strategy reallocation within an explicit fresh-call budget.

Every autonomous run has a frozen snapshot, deterministic plan, budget accounting, pause/resume, branching, termination, and an audit trail.

Multi-field and cross-dataset automation is context-safe. Higher-order 3+ field research remains evidence-gated and off by default until lower-order evidence justifies it.

## 17. Settings

Settings is a fixed-height, tabbed workspace rather than a scrolling page. The three sections are:

- **Workspace** — appearance, simulation tags, and release/update status;
- **AI & Models** — optional AI provider/model selection and locally stored API keys;
- **Data & Maintenance** — database backup, storage inventory, optimization, weak-result pruning, and research reset.

User profile, BRAIN account identity, and sign-out/lock controls are intentionally not duplicated inside Settings. Authentication remains a workspace-level concern. Long theme/storage lists scroll inside their own cards so the Settings page itself stays fixed on desktop.
