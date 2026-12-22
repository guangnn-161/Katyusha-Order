# ACE Studio Feature Reference

This is the compact reference for the complete ACE Studio system.

## Core platform

### Session gate

The frontend does not mount the research workspace without a BRAIN session. The backend also denies non-login `/api/*` requests with `401 SESSION_REQUIRED` when no session exists.

Public pre-auth endpoints are limited to:

- session status;
- login-status check;
- login begin;
- login complete.

### Local Research Store

The shared frontend research store carries active market context, selected datasets/fields, pending expressions, transfer studies, and flow state between screens.

### SQLite research ledger

Persistent normalized entities include candidates, trials, experiments, Alpha DNA, lineage, hypotheses/revisions, notebook entries, portfolio runs/genomes, autonomous controller state, catalog data, cache data, and other research metadata.

## Research data

### Data Catalog

Resumable region/category metadata synchronization with internal panel scrolling, speed profiles, dataset/field status, and local catalog persistence.

### Data Explorer

Dataset/field filtering, sampling, comparison, semantic retrieval, field intelligence, reusable field collections, and direct workflow launch into Strategy/Template/Alpha Lab.

### Region Intelligence

Descriptive market-context profile built from valid BRAIN options, synchronized catalog coverage, and measured local research evidence.

### Field Intelligence

Availability, metadata, measured trial history, explicit gate outcomes, operator usage, structural-family breadth, and research coverage for an exact field/context.

### Dataset Relationship Explorer

Reports synchronized co-availability and measured co-use. It does not invent semantic relationships simply because dataset names sound related.

## Research design

### Strategy Lab

Mechanism/operator guidance derived from selected data and available evidence.

### Hypothesis Studio

Revisioned hypotheses with source fields/datasets, assumptions, mechanism, falsification rule, implementation families, context, and linked notebook evidence.

### Research Notebook

Persistent timeline for hypothesis revisions, observations, decisions, next tests, and linked research objects.

### Template Studio

Editable recipe library, custom placeholder templates, operator autocomplete, typed validation, field-binding diversification, vector reducer fan-out, transformation sweeps, saved-template revisions, binding optimization, and simulation/evolution handoff.

## Candidate identity and memory

### Alpha DNA

Structural representation separate from exact candidate identity. Includes operator identities/families, fields, groups, windows, AST topology, and diversity features.

### Research Memory

Historical descriptive memory of measured structural families, fields, datasets, explicit gate outcomes, failures, cache usage, and region/context behavior.

### Structural deduplication / novelty

Shared novelty and diversity primitives prevent a candidate population from collapsing into many nearly identical expressions.

## Simulation system

### Canonical fingerprints

ACE fingerprints the normalized expression plus complete simulation configuration. This powers reproducibility, deduplication, caching, and exact trial identity.

### Cache modes

- Fresh
- Prefer cache
- Cache only

Cache only makes no live BRAIN calls.

### Adaptive orchestration

Resource profiles, bounded concurrency, dynamic wave geometry, worker telemetry, throughput measurement, throttle awareness, and item-targeted retry.

### Failure recovery

Partial multi-simulation failure retries only the failed configuration when the error is transient. Successful siblings are never resubmitted.

## Evolution

### Candidate search

Typed mutation/crossover plus beam/hill/annealing/tabu/MCTS and evidence-aware proposal strategies.

### Live Evolution

Generation-by-generation BRAIN measurement with Fast/Balanced/Deep profiles, TPE/surrogate settings guidance, Alpha-DNA diversity policies, checkpoint/resume, branching, and replay.

### Evolution checkpoint

Stores pending generation candidates/settings, completed settings groups, partial results, RNG state and strategy state so mid-generation resume does not redo completed work.

## Diagnostics

### Parameter Sensitivity Lab

Budgeted local neighborhood evaluation across decay/truncation and one-factor universe/neutralization/lookback changes.

### Robustness evidence matrix

Keeps robustness dimensions separate rather than producing an opaque single score.

### Alpha Failure Analyzer

Separates explicit BRAIN gate failure, turnover/concentration/coverage/redundancy issues, runtime/API failures, sensitivity instability, and evidence gaps.

### Temporal stability

Year-by-year alpha behavior. This is not automatically labeled as bull/bear market behavior.

### Expression Debugger

Typed AST inspection and optional standalone subexpression simulations.

### Independent regime infrastructure

The backend retains versioned independent-regime research infrastructure for previously created studies and advanced API use, but provider/benchmark configuration is intentionally not surfaced in the default Transfer Lab UI.

## Research Graph

Task-oriented provenance UI with:

- candidate lineage;
- hypothesis/revision/notebook links;
- Evolution replay;
- portfolio-genome lineage;
- measured research-space coverage;
- explicit PnL/correlation clustering.

## Transfer Lab

Persistent cross-region and D0/D1 exact-availability studies. Shared fields are verified by exact identifier in every saved context and can become the active shared research scope.

## Portfolio Lab

### Pareto frontier

Uses only objective dimensions with measured evidence for all compared alphas.

### Diversified builder

Combines normalized provenance, aligned PnL correlation, structural diversity, dataset diversity, robustness evidence, and hard feasibility constraints.

### Portfolio Evolution

Multi-objective genome search over alpha membership and weights. Every unique genome is archived for lineage replay.

### True combined-PnL backtest

When aligned daily PnL exists, ACE constructs the weighted combined PnL path and derives PnL-implied Sharpe/drawdown from that measured path.

### Meta-alpha proposals

Rank blend / rank spread proposals with immutable source dependencies. Proposals are explicitly unsimulated until normal simulation occurs.

### Submission gate

Production correlation is evaluated per alpha. Candidate mutual correlation is a separate diversification aid.

## Autonomous Research Controller

Persistent bounded planner with:

- frozen evidence snapshot;
- deterministic action plan;
- explicit priority weights;
- learned proposal-strategy allocation;
- fresh-call budget;
- pause/resume;
- branching;
- termination;
- per-action audit trail.

Authorized closed loop can create speculative metadata-grounded hypotheses, generate typed candidates, simulate evidence, update notebook/history, and reallocate strategy budget.

Multi-field/cross-dataset actions require exact co-availability. Higher-order 3+ field actions are evidence-gated and disabled by default.

## Settings / platform operations

- theme selection;
- AI provider/model selection;
- locally stored AI API keys;
- simulation tags;
- signed app update check/apply;
- local DB backup;
- storage-group cleanup;
- database maintenance;
- weak-result pruning;
- workspace research reset.

Settings does not duplicate user-profile or sign-out controls. Session authentication/renewal is handled by the global session layer and landing/renewal surfaces.

## Runtime health and session lock

`/api/healthz` is a data-free liveness endpoint used by source launchers and service supervisors. It never inspects BRAIN session state, so ACE starts normally with no `session.pkl`. All research/data APIs remain protected and return `SESSION_REQUIRED` until the user explicitly authenticates.
