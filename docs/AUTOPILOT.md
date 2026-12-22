# AutoPilot research protocol

Both editions use the same deterministic AutoPilot engine. Choose an exact catalog scope,
datasets/fields, a candidate count and single/multiple fields per expression. Single means one
distinct field in each expression, while the run explores the selected field pool.

1. Typed Atlas, grammar, enumeration, template, historical and subtree-crossover generators propose candidates.
   Regional/delay/universe outcome priors influence the mix with an exploration floor. Actual
   contracts, proposals, rejections, seed and configuration settings are frozen in SQLite.
2. Initial candidates receive reproducibly shuffled universe/neutralization settings. Parsing and validation
   reject duplicate ASTs, invalid signatures, keywords and datatype combinations before simulation.
3. Promising negative candidates (Sharpe <= -1, absolute Fitness >= .8) receive separate negated
   simulations within the budget. Negative metrics are never flipped into positive evidence.
4. Positive candidates advance through quality slots and a diversity reserve. All promoted
   candidates receive a different context when available. Weak populations need not fill a quota.
5. Finalists receive the selected BRAIN test period (default one year; configurable zero to six),
   PnL/yearly retrieval and optional fresh submission checks. Test-period results are displayed
   separately and do not feed back into promotion. Missing BRAIN test metrics remain unavailable.
6. Results distinguish baseline-only from settings-tested evidence, with a complexity/score Pareto
   flag inside each evidence tier. Missing correlations receive an uncertainty penalty, never zero.

## Budgets and recovery

The default logical configuration cap is twice the candidate count. The advanced controls can
set another cap, no smaller than the baseline count plus one when finalist validation is requested. Network retries, evidence requests and
submission checks are additional API requests; this is not an HTTP-request quota. A reserved
batch counts against the cap before submission. Completed batches are checkpointed. An interrupted
batch resumes through the simulation engine's exact-result cache and evaluation leases; an
external request whose result was never received cannot be guaranteed exactly-once delivery.

Stop safely and use Saved experiments → Resume after stopping, session renewal or backend restart.
Resume uses frozen proposals and settings, skipping completed batches. Failed configurations
remain recorded as failed. The right-side ledger exposes all proposals and
validation reasons. Results and ledger pages are bounded in the UI. The database, rather than
localStorage, holds research output.

Export the experiment bundle for settings, field/operator snapshots, lineage, evidence and seed.
It contains private research: share intentionally. `python tools/replay_autopilot.py bundle.json`
recomputes the saved ranking without BRAIN or an LLM. Re-running live simulations can differ as
BRAIN data changes. Use the same code/library versions for numerical reproducibility.

## AI and portfolio review

AI finalist commentary is optional and explicit. It reviews every finalist in bounded batches,
records prompt/provider/model and validates ID coverage. AI cannot override scores, constraints,
submit alphas or apply allocation points. An incomplete review leaves quantitative work saved
for retry; AI can make mistakes.

Only the source edition with Osmosis offers local portfolio-overlap review. It compares saved
daily PnL with eligible submitted alphas in the same region/delay, requiring 120 overlapping
observations. Missing histories stay unknown; no fresh BRAIN requests or point writes occur.
Research candidates are not automatically submitted or eligible for allocation. Review overlap,
then use the allocator's separate eligibility/evidence workflow.

Historical candidate selection and settings exploration can overfit. Settings robustness is not
temporal validation, BRAIN IS/test retention does not prove OS performance, and a local ranking
is not submission approval. Review actual BRAIN checks and history in Results & Analytics.


## Randomized settings and observable evidence
New runs assign a seeded shuffled deck of account-valid universe/neutralization pairs per expression. Each deck covers every pair before reuse. Promoted expressions receive a different pair. Negations and temporal tests retain their parent/reference context so sign and period comparisons remain interpretable. Earlier saved runs retain their frozen assignments. Scores across different settings are exploratory, not controlled head-to-head comparisons.

The six proposal arms include Atlas operators, typed grammar, enumeration, templates, historical neighbors and typed subtree crossover. All proposals still pass the shared validator; arbitrary combinations are not automatically valid.

AutoPilot has independently scrolling tools and candidate panes, with paginated access to every proposal, rejection and completed evaluation. Saved experiments are selected and resumed at the top. Temporary polling failures no longer discard the active job.

Simulation evidence requests have explicit connection/read timeouts and a per-alpha deadline. Long Retry-After responses defer evidence without issuing an early retry. Completed numeric metrics are retained when later optional evidence fails. Deferred evidence is marked in the result reasons; inspect and refresh it in Results later. This does not remove BRAIN limits or guarantee an API response. An interrupted in-flight simulation that never returned an alpha ID may still require reconciliation; completed local configurations are reused.

Empty Operator Atlas reads now seed the bundled regular syntax locally. They do not repeatedly probe authentication or fetch operator definitions while generating candidates. Use Rebuild from Account in Operator Atlas for account-specific definitions.

Every Start AutoPilot click generates a fresh seed and records it with the experiment. Resume preserves the original seed, assignments and test period. The protocol disclosure shows the last start seed; replay uses the exported bundle. The ledger labels full-period and test-period trials separately. A selected test period does not guarantee usable returned evidence: failures and missing test metrics are shown explicitly.

Local database reads release their connection before parsing checkpoint JSON. History and result polling use reduced projections, and polling cycles do not overlap.
