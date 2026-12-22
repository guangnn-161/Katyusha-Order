# ACE Studio v2.2.0-rc.1 — Research OS Blueprint-Complete Release Candidate

## Status

`v2.2.0-rc.1` is the first ACE Studio build in which the Research-OS blueprint (P0–P10) is **code-complete**. This is a release candidate, not a claim that external live-environment certification has already happened.

Two external gates remain before a fully release-certified tag:
1. a clean supported-machine frontend install/build plus Linux and Windows startup certification;
2. a bounded live-account BRAIN smoke suite.

## Final blueprint closure delivered in this RC

### Research Graph and replay
- Shared provenance graph for candidates, immutable lineage, Evolution generations, portfolio genomes, hypotheses/revisions, experiments and notebook links.
- Search and deep links from Evolution Lab, Portfolio Lab and Hypothesis Studio.
- Generation filtering/replay controls and a node inspector.
- Search-space coverage/heatmap and explicit measured PnL/correlation clustering in the same analysis workspace.

### Empirical transfer and clustering
- Transfer ranking distinguishes exact-expression evidence, same-fields/family evidence, broader structural evidence, catalog-only compatibility and incompatibility.
- Ranking is descriptive and makes no hidden BRAIN call.
- PnL/correlation clustering is explicitly user-triggered, supports signed or absolute correlation semantics, blends measured correlation with Alpha-DNA distance, and excludes missing histories rather than imputing them.

### Hypothesis and notebook closure
- Evidence-to-decision support for continue/refine/retire/inconclusive outcomes.
- New immutable revisions preserve the complete prior hypothesis state; ACE does not silently rewrite a thesis from descriptive evidence.
- Notebook entries can store bounded reference-only links, screenshot references and file references.

### Evidence-gated higher-order autonomy
- 3+ field research is off by default.
- It becomes executable only after enough usable lower-order multi-field evidence exists in the same region/delay and the learned posterior clears the configured gate.
- Higher-order formulas must genuinely contain every frozen field.
- Shared market context and exact fields/datasets/universe/neutralization are immutable action provenance; no silent field or universe substitution is allowed.

### Controller audit and reproducibility
- Human-readable controller audit trace shows frozen snapshot, priorities, strategy allocation, exact actions, fields/datasets, market context, fresh budget usage, results and immutable autonomy audit events.
- Any normalized trial now has a generic reproducibility capsule containing its exact candidate/configuration/trial fingerprints, expression, configuration, metrics, Alpha DNA, experiment context and a compatible fresh reproduction request.

### Release hardening
- SQLite backup uses the online backup API rather than a raw live-file copy and validates the snapshot with `PRAGMA integrity_check`.
- Large-library Research Graph search is bounded and regression-tested.
- External provider destinations remain fixed/allowlisted; the FRED adapter has no arbitrary user-controlled destination URL.
- Archive hygiene rejects runtime databases, secrets, logs, environments, installed dependencies and caches.

## Database and migration

No new schema migration is required in this RC. Alembic remains at:

`20260919_06`

The release keeps the existing startup adoption/migration/recovery behavior. Back up the current ACE database before replacing an older build.

## Upgrade from v2.1.5

1. Stop ACE Studio cleanly.
2. Back up the existing ACE database using the Settings backup action or a known-good external copy.
3. Extract `v2.2.0-rc.1` to a new directory rather than overwriting the old source directory.
4. Carry over only intended runtime configuration/secrets through the supported settings/configuration path; do not copy `.venv`, `node_modules`, caches or old generated build output.
5. Start ACE normally. Schema head remains `20260919_06`.
6. Run a small local smoke flow before using larger simulation budgets.

## Evidence and safety invariants retained

- Missing evidence is never silently converted to zero or failure.
- Runtime/API failure is not alpha failure.
- Alpha PnL never defines independent market regimes.
- Novelty is not predictive fitness.
- Portfolio selection objectives are not fabricated portfolio Sharpe; combined-PnL metrics are reported only when an aligned portfolio PnL path is actually constructed.
- Autonomous work remains previewable, bounded by fresh-call budget, pausable, resumable, branchable, terminable and auditable.
- Region/delay/universe/neutralization/field compatibility is enforced in backend services, not only in the UI.

## External release-certification gates

The RC source can be considered blueprint-complete when its automated checks are green. A final release should not be called fully certified until:

- `npm ci` and `npm run build` pass on a clean supported environment;
- Linux and Windows launchers are smoke-tested on their target operating systems;
- the bounded real-account BRAIN smoke suite described in `ACE_STUDIO_FINALIZATION_CHECKLIST.md` passes without unintended production submission.
