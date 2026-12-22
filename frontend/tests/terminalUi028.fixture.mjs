import { readFile, realpath } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname, isAbsolute, relative, resolve, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { COMMAND_REGISTRY } from '../src/app/commandRegistry.mjs';

const host = '127.0.0.1';
const defaultDist = fileURLToPath(new URL('../dist', import.meta.url));
const icons = 'grid catalog database share bookmark layout flask flask flask play diff star share chart network scale list shield flask list footprint list globe'.split(' ');
const nav = [];
for (const [{ navId: id, path, titleEn: label, group }, icon] of COMMAND_REGISTRY.slice(0, -1).map((entry, i) => [entry, icons[i]])) {
  if (nav[nav.length - 1]?.group !== group) nav.push({ group, items: [] });
  nav[nav.length - 1].items.push({ id, path, label, icon, ready: true });
}

const owner = 'fixture-account';
const date = '2026-08-01T12:00:00Z';
const market = { region: 'USA', universe: 'TOP3000', delay: 1, instrument: 'EQUITY' };
const options = [
  { ...market, universes: ['TOP3000', 'TOP1000'], neutralizations: ['INDUSTRY', 'SECTOR', 'MARKET'] },
  { ...market, delay: 0, universes: ['TOP3000'], neutralizations: ['INDUSTRY'] },
  { ...market, region: 'KOR', universes: ['TOP500'], neutralizations: ['INDUSTRY'] },
];
const settings = { ...market, neutralization: 'INDUSTRY', decay: 5, truncation: 0.08,
  pasteurization: 'ON', nanHandling: 'OFF', unitHandling: 'VERIFY', language: 'FASTEXPR' };
const pnl = [['2026-07-29', 0], ['2026-07-30', 0.02], ['2026-07-31', -0.01], ['2026-08-01', 0.035]];
const metrics = { sharpe: 1.82, fitness: 1.16, turnover: 0.26, returns: 0.074, drawdown: 0.031,
  margin: 0.0007, long_count: 563, short_count: 487, prod_corr: 0.24, self_corr: 0.32 };
const alphaId = 'fixture01';
const jobId = 'fixture-job';
const scopeKey = 'USA';
const list = items => ({ items, total: items.length, next_cursor: null, next_offset: null });
const hashes = { revision: 1, input_hash: '1'.repeat(64), evidence_hash: '2'.repeat(64) };
const evidence = { ...hashes, id: 'fixture-evidence', region: 'USA', as_of: date, created_at: date,
  updated_at: date, brain_calls: 0, links: {}, reasons: [] };
const job = { id: jobId, kind: 'catalog', status: 'done', done: 3, total: 3,
  message: 'Fixture catalog synchronized', result: { fetched: 3 }, created_at: date };
const dateMs = Date.parse(date);
const datasetIds = ['fixture_a', 'fixture_b', 'fixture_c'];
const catalog = { datasets_ready: true, fields_ready: true, discovery_current: true };
const datasets = datasetIds.map((id, index) => ({
  id, name: ['Price and volume', 'Fundamental quality', 'Earnings revisions'][index],
  description: 'Synthetic research data with deterministic coverage.', category_id: 'fundamental',
  category_name: 'Fundamental', field_status: 'ready', fields_ready: true, field_count: 10,
  coverage: 0.93 - index * 0.03, pyramid: 'fundamental', value_score: 1.2,
}));
const fields = datasets.flatMap(({ id }) => Array.from({ length: 10 }, (_, i) => {
  const field = id + '_' + String(i).padStart(3, '0');
  return { id: field, field_id: field, dataset_id: id, type: 'MATRIX', coverage: 0.91, description: 'Fixture field ' + field };
}));
const operators = [
  { name: 'rank', category: 'Cross Sectional', definition: 'rank(x)', description: 'Cross-sectional rank', scope: ['REGULAR', 'SUPER'] },
  { name: 'ts_mean', category: 'Time Series', definition: 'ts_mean(x, d)', description: 'Trailing mean', scope: ['REGULAR', 'SUPER'] },
  { name: 'add', category: 'Arithmetic', definition: 'add(x, y)', description: 'Elementwise addition', scope: ['REGULAR', 'SUPER'] },
];
const prompt = { id: 1, name: 'Fixture research prompt', title: 'Fixture research prompt',
  scope: 'generate', body: 'Rank a hypothesis using stable fundamental data.', updated_at: date };
const policy = { ...hashes, region: 'USA', scope_key: scopeKey, updated_at: date, entries: [],
  strict_self_ratio: true, dedup_similarity_threshold: 0.95, dead_core_ttl_hours: 24,
  dead_core_exhaustion_threshold: 4, radar_sharpe_threshold: 1.58, near_miss_sharpe: 1.3,
  near_miss_fitness: 0.85, crowded_count: 10, dead_zone_min_pairs: 3, dead_zone_sharpe: 0.5,
  anti_monopoly_temperature: 1, max_field_samples: 20, hump_min: null, max_parent_rho: 0.7,
  max_lineages_per_companion: 2, settings_send_cap: 4, robustness_send_cap: 4, production_neighbours: false };
const noScanCoverage = { verified: 0, expected: 0, missing: 0, period: null, reasons: [], source_ids: [] };

function payloads(scenario) {
  const wide = scenario === 'wide';
  const blocked = scenario === 'blocked';
  const expression = wide ? 'rank(' + Array.from({ length: 22 }, (_, i) =>
    'ts_mean(' + fields[i].id + ',' + (i + 5) + ')').join('+') + ')' : 'rank(ts_mean(fixture_a_000, 22))';
  const alphas = scenario === 'empty' ? [] : Array.from({ length: wide ? 48 : 4 }, (_, i) => {
    const id = 'fixture' + String(i + 1).padStart(2, '0');
    return { id, alpha_id: id, candidate_id: 'candidate-' + id, dossier_key: id, key: id, ...market, settings,
      expression, expr: expression, regular: { code: expression }, type: 'REGULAR', status: 'ACTIVE', passed: true,
      sharpe: metrics.sharpe - i / 100, ...Object.fromEntries(Object.entries(metrics).filter(([key]) => key !== 'sharpe')),
      is: metrics, metrics, source: 'simulation', alpha_source: 'simulation', folder: 'Fixture research',
      dataset: 'fixture_a', dataset_id: 'fixture_a', fields: [['fixture_a', 'fixture_a_000']],
      reason: 'Synthetic alpha', run_id: 'fixture-run', date_created: date, date_submitted: date,
      dateCreated: date, dateSubmitted: date, name: 'Fixture mean reversion ' + (i + 1) };
  });
  const native = { normalized_statuses: { PRODUCTION_CORRELATION: blocked ? 'FAIL' : 'PASS', SELF_CORRELATION: 'PASS' },
    checks: [], values: {}, source: 'FIXTURE', as_of: date };
  const staged = alphas.map((alpha, i) => ({
    ...evidence, id: 'staged-' + alpha.id, classification_id: 'class-' + alpha.id, alpha_id: alpha.id,
    delay: 1, track: 'REGULAR', status: 'STAGED', priority_order: i + 1, pyramid: 'fundamental',
    pyramid_multiplier: 1.2, metrics: alpha.metrics, native_checks: native, local_corr: {}, mutual_corr: {},
    diversity_override: false, staged_at: date,
  }));
  const classifications = alphas.map(alpha => ({
    ...evidence, id: 'class-' + alpha.id, alpha_id: alpha.id, delay: 1, combined_label: 'REGULAR',
    evaluated_at: date, language: 'FASTEXPR', operator_count_source: 'LOCAL', operators_pp: 2, n_fields: 1,
    fields_json: ['fixture_a_000'], datasets_json: { fixture_a_000: 'fixture_a' }, single_dataset: true,
    expression_budget_json: {}, free_operators_json: {}, excluded_grouping_fields_json: [], pp_themes_matched: [],
    track_results: {}, native_checks: native, local_corr: {}, ac10_submit_locked: true,
    regular_blockers: ['Fixture read-only evidence'], pp_blockers: [], atom_blockers: [],
    description_missing: false, description_check: {},
  }));
  const snapshot = { ...evidence, id: 'fixture-snapshot', schema_version: 1, kind: 'os_pool', status: 'COMPLETE',
    source: 'IMPORT', expired: false, expires_at: '2099-01-01T00:00:00Z', ttl_hours: 24,
    coverage_json: { reasons: [], measured: alphas.length }, snapshot_hash: hashes.input_hash, alphas_json: alphas };
  const osmosisSnapshot = { ...snapshot, scope_key: scopeKey, status: 'COMPLETE',
    points_json: { [alphaId]: 180 }, coverage_json: { scans: [], reasons: [] },
    rules_json: { observed: [] }, diagnostics_json: [] };
  const osmosisHistory = alphas.map((alpha, i) => ({
    ...evidence, id: 'osmosis-' + alpha.id, account_id: owner, scope_key: scopeKey, source: 'IMPORT',
    plan_id: 'fixture-plan', action: 'APPLY', method: 'equal_weight', status: 'APPLIED', alpha_id: alpha.id,
    before_points: 100 + i, target_points: 180 + i, readback_points: 180 + i,
    before_present: true, target_present: true, readback_present: true,
  }));
  const osmosisPlan = { ...evidence, id: 'fixture-plan', account_id: owner, scope_key: scopeKey,
    action: 'APPLY', method: 'equal_weight', status: blocked ? 'DRAFT' : 'SEALED', feasibility: 'FEASIBLE',
    snapshot_hash: hashes.input_hash, config_hash: hashes.evidence_hash, plan_hash: '3'.repeat(64),
    config_json: {}, allocation_json: { diagnostics: [], changes: [] } };
  const reviewBatch = { ...evidence, id: 'fixture-batch', status: 'SEALED', sealed_at: date,
    selected_alpha_ids: alphas.slice(0, 1).map(alpha => alpha.id),
    pool_hash: hashes.input_hash, batch_hash: hashes.evidence_hash, daily_submit_cap: 1,
    blockers: blocked ? [{ code: 'NATIVE_CHECK_FAILED', message: 'Fixture production correlation gate failed' }] : [],
    diff: [], projected_impact_json: {}, pyramid_after_json: {}, receipts: [] };
  const preflight = { ...evidence, id: 'fixture-preflight', policy, coverage: { scanned: alphas.length, eligible: alphas.length, unparsed: 0 },
    counts: { total: alphas.length, passed: alphas.length, blocked: 0 }, sim_slots_saved: 0, saved_slot_ids: [], results: [] };
  const radar = { ...evidence, id: 'fixture-radar', direction_kind: 'DATASET', direction_key: 'fixture_a',
    signal: 'GREEN', dsi: 0.73, coverage: {}, summary: {}, rows: [], results: [] };
  const opsJob = { ...evidence, id: jobId, kind: 'CORRELATION', owner, account_id: owner,
    source_branch: 'MEMETIC', source_ref: 'fixture-run', region: market.region, action: 'CORRELATION',
    status: blocked ? 'RECONCILE_REQUIRED' : 'RUNNING', state_changed_at: date, reason: 'Fixture correlation read',
    operation_kind: 'BRAIN', approval: null, receipt: null, budget: { used: 0, remaining: 1 },
    available_actions: blocked ? ['RECONCILE'] : ['CANCEL'], blockers: blocked ? ['CONFIRMATION_REQUIRED'] : [],
    links: { link_reasons: {} },
    progress: { done: 2, total: 3 }, receipts: [], receipt_history: [], confirmation: null, controls: {} };
  const queue = { ...evidence, id: 'fixture-queue', alpha_id: alphaId, check_kind: 'PRODUCTION', priority: 1,
    position: 1, status: 'QUEUED', job_id: jobId, requesters: [], receipt: null, receipt_history: [], holds_slot: false };
  const journal = { ...evidence, id: 'fixture-event', event_id: 'fixture-event', scope_key: scopeKey,
    event_type: 'FIXTURE_READBACK', action: 'READBACK', status: 'COMPLETE', actor: owner,
    topic: 'jobs', occurred_at: date, entity_id: jobId, corrections: [], payload: {} };
  const period = { start: '2025-01-01', end: '2025-12-31' };
  const study = { ...evidence, id: 'fixture-study', status: 'DRAFT', fingerprint: hashes.input_hash,
    expression, base_settings: settings, preview_id: 'fixture-preview', preview_hash: hashes.evidence_hash,
    confirmation: null, step: null, budget: { cap: 4, spent: 0, remaining: 4 }, progress: {},
    seed: 1, mode: 'TURNOVER_RESCUE_PRESET', objective: 'FITNESS', study_period: period, holdout_period: period, trials: [] };
  const memeticRun = { run_id: 'fixture-run', status: 'DONE', phase: 'candidates', dataset: 'fixture_a',
    completed: 2, notes: ['Offline fixture · 0 BRAIN requests.'],
    results: alphas.map(alpha => ({ ...alpha, phase: 'candidates', status: 'DONE', decay: 5 })) };
  const evolutionRun = { id: 1, run_id: 1, status: 'done', name: 'Fixture replay', created_at: date,
    request: { ...market }, spent: 1, budget: 4, observations: 1,
    cost: { accepted: 1, reused: 0, reserved: 0, pending: 0, unknown: 0 } };
  const runPage = { runs: [evolutionRun], live_enabled: false };
  const diagnosis = { ...evidence, alpha_id: alphaId, report_kind: 'IS_LADDER', summary: {},
    observations: [], verdict: 'INCOMPLETE', rows: [], reasons: ['Synthetic evidence only'] };
  const history = list(scenario === 'empty' ? [] : [journal]);
  const libraryRows = alphas.map(alpha => ({ ...alpha, alpha_type: 'REGULAR',
    alpha_url: 'https://platform.worldquantbrain.com/alpha/' + alpha.id,
    sources: ['simulation'], records: [{ source: 'simulation', status: 'pass', run_id: alpha.run_id }],
    self_corr: 0, prod_corr: null, status: 'pass',
  }));
  const read = new Map(Object.entries({
    '/meta/nav': { nav },
    '/meta/info': { app: 'ACE Studio Fixture', version: '2.3.14' },
    '/meta/jobs': { jobs: [job] },
    ['/meta/jobs/' + jobId]: job,
    '/health/ping': { ok: true, status: 'ok', latency_ms: 0 },
    '/workspace/overview': { account_id: owner, ...market },
    '/workspace/options': { records: options },
    '/workspace/status': { ok: true, account_id: owner, offline: true },
    '/data/options': { records: options },
    '/settings': { preferences: {}, status: {} },
    '/settings/keys': { status: {} },
    '/settings/providers': { available: [], preferred: '', models: {} },
    '/settings/providers/gemini/models': { models: [] },
    '/settings/login/status': { credentials_saved: false },
    '/session/telegram/status': { available: true },
    '/session/profile': { user_id: owner, display_name: 'ACE Studio Offline Fixture' },
    '/update/check': { current: '2.3.14', latest: '2.3.14', available: false },
    '/account-research/overview': { updated_at: dateMs / 1000, local_submitted_alphas: alphas.length,
      account: { user_id: owner, display_name: 'ACE Studio Offline Fixture' },
      simulations: { total: 32, today: 8, month: 32 }, submissions: { total: alphas.length },
      alpha_summary: { total: alphas.length }, pyramids: { active_scopes: 2, max_multiplier: 1.2 },
      simulation_allowance: { remaining: 24, limit: 32 } },
    '/account-research/report': { account: { user_id: owner }, metrics, pyramids: [], alphas },
    '/catalog/health': { contexts: options.length, field_concepts: fields.length, datasets: datasets.length, categories: ['fundamental'] },
    '/catalog/datasets': { datasets: scenario === 'empty' ? [] : datasets, catalog },
    '/catalog/fields': { fields, catalog },
    '/catalog/matrix': { regions: ['USA', 'KOR'].map(region => ({ region, contexts: options.filter(o => o.region === region)
      .flatMap(o => o.universes.map(universe => ({ ...o, ...catalog, universe, key: 'EQUITY|' + region + '|' + o.delay + '|' + universe }))) })) },
    '/catalog/global-category/preview': { regions: 2, contexts: 4, known_category_count: 1,
      categories: [{ id: 'fundamental', name: 'Fundamental', count: datasets.length }], known_minimum_requests: 4 },
    '/catalog/runs': runPage,
    '/catalog/transfer': { contexts: options },
    '/generate/prompts': { prompts: [prompt] },
    '/generate/export': { prompts: [prompt], templates: [] },
    '/generate/operators': { operators },
    '/generate/templates/saved': { templates: [{ id: 1, name: 'Fixture rolling rank', expression, tags: ['fixture'] }] },
    '/research/providers': { available: [] },
    '/research/hypotheses': { hypotheses: [{ id: 1, title: 'Fixture mean reversion', body: prompt.body, status: 'draft' }] },
    '/research/notebook': { items: [{ id: 1, title: 'Fixture alpha evidence', body: expression, created_at: date }], notes: [] },
    '/forge/runs': runPage,
    '/forge/runs/1/result': { id: 1, status: 'done', rows: alphas, results: alphas, candidates: alphas },
    '/forge/runs/1/ledger': { items: alphas, rows: alphas, total: alphas.length },
    '/simulate/gate': { sharpe: 1.58, fitness: 1, max_turnover: 0.7, max_corr: 0.7 },
    '/evolution/runs': runPage,
    '/evolution/runs/1/replay': { ...evolutionRun, trials: [], generations: [], survivors: [], total: 0 },
    '/super/vocab': { selection: ['sharpe', 'fitness'], combo: ['rank', 'add'], fields: ['sharpe', 'fitness'],
      operators: ['rank', 'add'], selection_fields: ['sharpe', 'fitness'], combo_operators: ['rank', 'add'] },
    '/super/adaptive-search': runPage,
    '/heuristics/studies': { items: [], studies: [] },
    '/heuristics/probes': list([]),
    '/memetic/capabilities': { offline: true, owner, can_run: true, runner: 'fixture', scheduler: 'disabled', auto_recovery: false },
    '/memetic/runs': { runs: [memeticRun], next_cursor: null },
    '/memetic/runs/fixture-run': memeticRun,
    '/memetic/jobs': { jobs: [] },
    '/memetic/results': { ...list(alphas), unique_ids: alphas.length, runs: 1 },
    '/memetic/library': { ...list(libraryRows), rows: libraryRows, counts: { total: libraryRows.length } },
    '/memetic/rechecks/current': { id: 'fixture-recheck', status: 'DONE', total: 0, attempts: 0, checked: 0 },
    '/memetic/telegram/status': { available: true, linked: false, revision: 0, notifications: false },
    '/analytics/results': { results: alphas },
    '/analytics/ledger': { rows: alphas, total: alphas.length },
    '/analytics/test-period': { comparisons: [] },
    '/analytics/passed': { alpha_ids: alphas.map(alpha => alpha.id) },
    '/analytics/summary': { total: alphas.length, operators: [] },
    '/insights/results': { families: [], results: alphas },
    '/insights/report': { simulations: alphas.length, families: [] },
    '/insights/learned': { learned: [] },
    '/insights/shortlist': { items: alphas },
    '/experiments/coverage': { cells: [], summary: { measured: alphas.length }, occupancy: [] },
    '/experiments/graph/search': { items: alphas.map(alpha => ({ id: alpha.id, kind: 'candidate', label: alpha.name })) },
    '/experiments/graph/candidate/fixture01': { root: alphaId, nodes: [{ id: alphaId, kind: 'candidate', label: expression }], edges: [] },
    '/experiments/intelligence/regions/USA': { region: 'USA', datasets, summary: {} },
    '/experiments/intelligence/dataset-relationships': { relationships: [], pairs: [] },
    '/heuristics/watchlist': list([]),
    '/heuristics/recheck-queue': list([]),
    '/my-alphas': { alphas },
    '/operators/list': { operators },
    '/operators/empirical-effects': { effects: [{ operator: 'rank', matched_pairs: 8,
      shrunken_fitness_delta: 0.12, standard_error: 0.06 }] },
    '/operators/interactions': { interactions: [] },
    '/regions/info': { options, regions: ['USA', 'KOR'].map(region => {
      const records = options.filter(record => record.region === region);
      return { region, delays: records.map(record => record.delay),
        universes: [...new Set(records.flatMap(record => record.universes))],
        neutralizations: [...new Set(records.flatMap(record => record.neutralizations))],
        datasets_known: datasets.length, fields_known: fields.length, cross_region_datasets: 0,
        delay0: records.some(record => record.delay === 0), note: 'Offline fixture' };
    }) },
    '/regions/studies/active': { study: scenario === 'transfer' ? {
      id: 1, name: 'Fixture regional transfer', mode: 'regions', instrument: 'EQUITY',
      status: 'ready', current_stage: 'fields', active_job_id: '', contexts: [market,
        { ...market, region: 'KOR', universe: 'TOP600' }], datasets: [], fields: [],
      selected_dataset_ids: [], selected_field_ids: [],
    } : null },
    '/osmosis/policies': { ...policy, scope_key: 'USA/D1' },
    '/osmosis/history': list(osmosisHistory),
    '/osmosis/plans/fixture-plan': osmosisPlan,
    '/osmosis/jobs': list([]),
    '/osmosis/snapshots': list([osmosisSnapshot]),
    '/osmosis/snapshots/fixture-snapshot': osmosisSnapshot,
    '/submission-hub/staging': list(staged),
    '/submission-hub/pyramids': { region: 'USA', items: [], pyramids: [], multipliers: {} },
    '/submission-hub/os-pool/snapshots': list([snapshot]),
    '/submission-hub/os-pool/snapshots/fixture-snapshot': snapshot,
    '/submission-hub/os-pools': list([snapshot]),
    '/submission-hub/classifications': list(classifications),
    '/submission-hub/genius/snapshots': list([{ ...snapshot, id: 'fixture-genius', quarter_date: '2026-07-01', coverage: {} }]),
    '/submission-hub/genius/snapshots/fixture-genius': { ...snapshot, id: 'fixture-genius',
      quarter_date: '2026-07-01', board_json: { domains: {} }, analysis_json: {}, steering_json: {}, coverage: {} },
    '/submission-hub/review': list(scenario === 'empty' ? [] : [reviewBatch]),
    '/submission-hub/review/fixture-batch': reviewBatch,
    '/submission-hub/history': history,
    '/quality-guards/policy': policy,
    '/quality-guards/preflight': list([preflight]),
    '/quality-guards/preflight/fixture-preflight': preflight,
    '/quality-guards/dead-cores': list([{ ...evidence, core_hash: hashes.input_hash, core_preview: expression,
      status: 'ACTIVE', attempt_count: 4, reason: 'Fixture quarantine', source: 'LOCAL', expires_at: '2099-01-01T00:00:00Z' }]),
    '/quality-guards/field-blacklist': list([{ ...evidence, field_name: 'fixture_b_009', scope: 'SESSION',
      status: 'ACTIVE', effective_blocked: true, reason_code: 'LOW_COVERAGE', reason: 'Fixture missing coverage',
      source: 'LOCAL', evidence: {}, blocked_at: date, override: null }]),
    '/quality-guards/radar/snapshots': list([radar]),
    '/quality-guards/radar/snapshots/fixture-radar': radar,
    '/quality-guards/history': history,
    '/rescue-tuner/policy': policy,
    '/rescue-tuner/combo/plans': list([]),
    '/rescue-tuner/settings-tuner/studies': list([study]),
    '/rescue-tuner/settings-tuner/studies/fixture-study': study,
    '/rescue-tuner/robustness/audits': list([{ ...study, id: 'fixture-audit', verdict: null, valid_for_handoff: false }]),
    '/rescue-tuner/robustness/audits/fixture-audit': { ...study, id: 'fixture-audit', verdict: null, valid_for_handoff: false },
    '/rescue-tuner/history': history,
    '/ops-center/jobs': list([opsJob]),
    '/ops-center/jobs/fixture-job': opsJob,
    '/ops-center/correlation-queue': { ...list([queue]), account_slot: 'FREE', counts: { queued: 1 } },
    '/ops-center/correlation-queue/fixture-queue': queue,
    '/ops-center/policy': { ...policy, allowed_tools: [], tools: [], brain_calls: 0 },
    '/ops-center/overfit/reports': list([{ ...evidence, status: 'INCOMPLETE', campaign_ref: 'fixture-campaign',
      period, coverage: {}, results: {}, inputs: {} }]),
    '/ops-center/knowledge/playbook': { ...evidence, items: [], source_refs: [], version: 1,
      previous_version: null, previous_id: null, next_offset: null, status: 'COMPLETE' },
    '/ops-center/knowledge/cost-roi': { ...evidence, period, totals: {}, buckets: [], rows: [], coverage: {} },
    '/ops-center/knowledge/snapshots': list([]),
    '/ops-center/mcp/tools': { tools: [], brain_calls: 0 },
    '/ops-center/osmosis-safety/lock-status': { ...evidence, scope_key: scopeKey, observed_at: date, timezone: 'America/New_York',
      remaining_seconds: 7200, warning_under_six_hours: true, holding_job: null, reason: 'Fixture lock window' },
    '/ops-center/osmosis-safety/order-previews': list([]),
    '/ops-center/osmosis-safety/spc-previews': list([]),
    '/ops-center/history': history,
  }));
  for (const alpha of alphas) {
    read.set('/analytics/alpha/' + alpha.id + '/pnl', { pnl, yearly: [{ year: 2026, ...alpha.metrics }] });
    read.set('/experiments/alpha/' + alpha.id, { candidate: { ...alpha, fingerprint: alpha.candidate_id }, observations: [] });
    read.set('/experiments/candidates/' + alpha.candidate_id + '/diagnostics', { items: [], status: 'INCOMPLETE' });
    const dossier = {
      overview: { ...alpha, candidate_id: alpha.candidate_id, alpha_id: alpha.id },
      lineage: { parent_refs: [] }, observations: [], checks: [], links: {},
      performance: { phases: [] }, diagnostics: {}, super_components: null,
    };
    read.set('/heuristics/alphas/' + alpha.id, dossier);
    read.set('/heuristics/alphas/' + alpha.candidate_id, dossier);
    read.set('/memetic/results/' + alpha.id, alpha);
  }
  for (const item of classifications) read.set('/submission-hub/classifications/' + item.id, item);
  for (const prefix of ['/submission-hub', '/quality-guards', '/rescue-tuner', '/ops-center']) {
    read.set(prefix + '/history/fixture-event', journal);
  }
  return { read, alphas, libraryRows, diagnosis, fields, memeticRun, osmosisSnapshot, snapshot, staged, study };
}

function fixtureRead(path, query, { read, alphas, libraryRows, diagnosis, fields }, state) {
  const signedIn = state.session !== 'signed_out';
  const renewal = state.session === 'renewal';
  switch (path) {
    case '/session':
    case '/session/status':
      return { ok: signedIn, state: signedIn ? 'valid' : 'none',
        remaining: renewal ? 240 : signedIn ? 7200 : 0,
        remaining_human: renewal ? '4m' : signedIn ? '2h' : '',
        status: signedIn ? 'Fixture session' : 'Sign-in required', renew_required: renewal,
        ...(signedIn ? { user_id: owner, display_name: 'ACE Studio Offline Fixture' } : {}) };
    case '/catalog/fields': {
      const selected = query.get('dataset_ids')?.split(',') ?? [];
      return { fields: fields.filter(field => !selected.length || selected.includes(field.dataset_id)), catalog };
    }
    case '/memetic/catalog': {
      const region = query.get('region') ?? 'USA';
      const delay = Number(query.get('delay') ?? 1);
      const universe = query.get('universe') ?? 'TOP3000';
      return { region, delay, universe, owner, markets: options, datasets,
        fields, exclusions: [], catalog_revision: 'fixture-catalog-r1', offline: true };
    }
    case '/quality-guards/diagnostics':
      return list([{ ...diagnosis, report_kind: query.get('report_kind') === 'FAILURE_TAXONOMY' ? 'FAILURE_TAXONOMY' : 'IS_LADDER' }]);
    case '/quality-guards/diagnostics/fixture-evidence':
      return diagnosis;
    case '/rescue-tuner/clinic/near-miss/scans':
    case '/rescue-tuner/clinic/negation/scans':
    case '/rescue-tuner/clinic/field-gap/scans':
    case '/rescue-tuner/clinic/field-exhaustion/scans':
    case '/rescue-tuner/clinic/anti-monopoly/scans':
      return list([]);
    case '/memetic/library': {
      const offset = Number(query.get('offset')) || 0;
      const limit = Number(query.get('limit')) || libraryRows.length;
      return { ...read.get(path), items: libraryRows.slice(offset, offset + limit) };
    }
    case '/analytics/results': {
      const offset = Number(query.get('offset')) || 0;
      const limit = Number(query.get('limit')) || alphas.length;
      const items = alphas.slice(offset, offset + limit);
      return { ...read.get(path), items, results: items };
    }
    default:
      return read.get(path);
  }
}

// Each modeled mutation has a fixture-local outcome. Unknown methods and paths fail closed.
function fixtureWrites(data, state, updates) {
  const login = () => {
    state.session = 'signed_in';
    return { state: 'done', remaining: 7200 };
  };
  const savePolicy = (path, draft) => {
    const before = updates.get(path) ?? data.read.get(path);
    const updated = { ...before, ...draft, revision: before.revision + 1 };
    updates.set(path, updated);
    return updated;
  };
  return new Map([
    ['POST /account-research/sync', () => ({ job_id: jobId, offline: true })],
    ['POST /my-alphas/sync', () => ({ job_id: jobId, offline: true })],
    ['POST /data/options/sync', () => ({ records: options })],
    ['POST /generate/templates/check', body => ({
      ok: true, bad: 0, max_operators: body.max_operators,
      lines: (Array.isArray(body.templates) ? body.templates : []).map((template, i) => ({
        line: i + 1, template, ok: true, operators: 0, issues: [], advisory: [],
        vector_ok: null, vector_issues: [],
      })),
    })],
    ['POST /catalog/ensure', () => ({ job_id: jobId })],
    ['POST /session/logout', () => { state.session = 'signed_out'; return { ok: true }; }],
    ['POST /regions/studies/1/deactivate', () => {
      const active = updates.get('/regions/studies/active') ?? data.read.get('/regions/studies/active');
      if (active.study?.id !== 1) throw new ClientError(409, 'Fixture transfer is inactive.');
      updates.set('/regions/studies/active', { study: null });
      return { ok: true };
    }],
    ['POST /settings/login/begin', () => state.scenario === 'blocked'
      ? { state: 'biometrics', url: '/__fixture/biometrics' } : login()],
    ['POST /settings/login/complete', login],
    ['POST /session/telegram/renew', () => { login(); return { state: 'sent' }; }],
    ['POST /meta/jobs/' + jobId + '/cancel', () => {
      updates.set('/meta/jobs', { jobs: [{ ...job, status: 'cancelled' }] });
      return { cancelled: true };
    }],
    ['POST /osmosis/snapshots/capture', () => data.osmosisSnapshot],
    ['POST /osmosis/snapshots/import', () => data.osmosisSnapshot],
    ['POST /osmosis/plans/fixture-plan/confirm', body => {
      const plan = data.read.get('/osmosis/plans/fixture-plan');
      if (plan.status !== 'SEALED' || !body.confirmation_id?.trim() ||
          ['snapshot_hash', 'config_hash', 'plan_hash'].some(field => body[field] !== plan[field])) {
        throw new ClientError(409, 'Fixture requires a sealed plan and all three verified hashes.');
      }
      const done = { ...evidence, id: 'fixture-osmosis-job', plan_id: plan.id, action: plan.action,
        scope_key: plan.scope_key, status: 'APPLIED', holds_scope_lock: false, diff: [], receipts: [] };
      updates.set('/osmosis/jobs', list([done]));
      updates.set('/osmosis/jobs/' + done.id, done);
      return done;
    }],
    ['PUT /osmosis/policies', body => savePolicy('/osmosis/policies', { entries: body.entries ?? [] })],
    ['PATCH /quality-guards/policy', body => savePolicy('/quality-guards/policy', {
      ...Object.fromEntries(Object.keys(policy).filter(key => typeof body[key] === 'number' || typeof body[key] === 'boolean')
        .map(key => [key, body[key]])),
    })],
    ['PATCH /ops-center/policy', () => savePolicy('/ops-center/policy', {})],
    ['POST /quality-guards/preflight', () => data.read.get('/quality-guards/preflight/fixture-preflight')],
    ['POST /quality-guards/radar/evaluate', () => data.read.get('/quality-guards/radar/snapshots/fixture-radar')],
    ['POST /quality-guards/diagnostics/is-ladder', () => data.diagnosis],
    ['POST /quality-guards/diagnostics/failures', () => ({ ...data.diagnosis, report_kind: 'FAILURE_TAXONOMY' })],
    ['POST /submission-hub/os-pool/capture', () => data.snapshot],
    ['POST /submission-hub/os-pool/import', () => data.snapshot],
    ['POST /submission-hub/review/fixture-batch/confirm', body => {
      const batch = updates.get('/submission-hub/review/fixture-batch') ?? data.read.get('/submission-hub/review/fixture-batch');
      if (batch.status !== 'SEALED' || batch.blockers.length || !body.confirmation_id?.trim() ||
          body.pool_hash !== batch.pool_hash || body.batch_hash !== batch.batch_hash) {
        throw new ClientError(409, 'Fixture requires a sealed batch, both verified hashes and no blockers.');
      }
      const done = { ...batch, status: 'COMPLETED', confirmation_id: body.confirmation_id };
      updates.set('/submission-hub/review/fixture-batch', done);
      updates.set('/submission-hub/review', list([done]));
      return done;
    }],
    ['POST /rescue-tuner/clinic/near-miss/scan', () => ({ ...evidence, id: 'fixture-near-miss', coverage: noScanCoverage,
      kind: 'NEAR_MISS', status: 'COMPLETE', summary: { near_miss_count: 0, alpha_count: 0 }, results: { rows: [] } })],
    ['POST /rescue-tuner/clinic/negation/scan', () => ({ ...evidence, id: 'fixture-negation', coverage: noScanCoverage,
      kind: 'NEGATION', status: 'COMPLETE', results: { fields: [], unresolved: [], proposals: [] } })],
    ['POST /rescue-tuner/clinic/field-gap/scan', () => ({ ...evidence, id: 'fixture-field-gap', coverage: noScanCoverage,
      kind: 'FIELD_GAP', status: 'COMPLETE', results: { fields: [], groups: [], proposals: [], proposal_count: 0,
        sample_cap: 0, gini: null, gini_reason: 'No fixture portfolio', portfolio_status: 'INCOMPLETE', reasons: [],
        weighting: { temperature: 1, include_low_usage: false, cohort: [] } } })],
    ['POST /rescue-tuner/settings-tuner/preview', () => data.study],
    ['POST /ops-center/jobs/fixture-job/cancel', body => {
      const current = updates.get('/ops-center/jobs/fixture-job') ?? data.read.get('/ops-center/jobs/fixture-job');
      if (body.expected_revision !== current.revision || !body.reason?.trim() || !current.available_actions.includes('CANCEL')) {
        throw new ClientError(409, 'Fixture requires the current revision, available action and cancellation reason.');
      }
      const cancelled = { ...current, status: 'CANCELLED', revision: 2, available_actions: [] };
      updates.set('/ops-center/jobs/fixture-job', cancelled);
      updates.set('/ops-center/jobs', list([cancelled]));
      return cancelled;
    }],
    ['POST /ops-center/jobs/fixture-job/reconcile', body => {
      const current = data.read.get('/ops-center/jobs/fixture-job');
      if (body.expected_revision !== current.revision || !body.reason?.trim() ||
          body.mode !== 'LOCAL_EVIDENCE' || !current.available_actions.includes('RECONCILE')) {
        throw new ClientError(409, 'Fixture accepts local reconciliation only for the current revision.');
      }
      return { ...evidence, status: 'RECONCILE_REQUIRED', readback_only: true };
    }],
  ]);
}

const authWrites = new Set(['/settings/login/begin', '/settings/login/complete', '/session/telegram/renew']);
const sessions = new Map([
  ['active', 'signed_in'], ['signed_in', 'signed_in'], ['signed-out', 'signed_out'],
  ['signed_out', 'signed_out'], ['renewal', 'renewal'],
]);
const scenarios = new Set(['normal', 'wide', 'loading', 'empty', 'error', 'blocked', 'transfer']);
const mime = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.jpg': 'image/jpeg', '.webp': 'image/webp', '.ico': 'image/x-icon',
  '.woff': 'font/woff', '.woff2': 'font/woff2', '.ttf': 'font/ttf',
};
const viewportPolicy = "default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'";

class ClientError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function requestJson(request) {
  let size = 0;
  const chunks = [];
  for await (const chunk of request) {
    size += chunk.length;
    if (size <= 1024 * 1024) chunks.push(chunk);
  }
  if (size > 1024 * 1024) throw new ClientError(413, 'Fixture payload exceeds 1 MiB.');
  if (!size) return {};
  try {
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error();
    return body;
  } catch {
    throw new ClientError(400, 'Fixture expects a JSON object.');
  }
}

function redact(value) {
  if (Array.isArray(value)) return value.map(redact);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([key, entry]) => [
      key, /password|passphrase|token|secret|email|cookie|api[_-]?key|credential|authorization/i.test(key)
        ? '[redacted]' : redact(entry),
    ]));
  }
  return value;
}

function updateState(state, input) {
  const named = input.state;
  const session = input.session ?? (sessions.has(named) ? named : scenarios.has(named) ? 'active' : undefined);
  const scenario = input.scenario ?? (scenarios.has(named) ? named : named === undefined ? undefined : 'normal');
  if ((named !== undefined && !sessions.has(named) && !scenarios.has(named)) ||
    (session !== undefined && !sessions.has(session)) || (scenario !== undefined && !scenarios.has(scenario))) {
    throw new ClientError(400, 'Use signed_in, signed_out, renewal, wide, loading, empty, error, blocked or transfer.');
  }
  if (session !== undefined) state.session = sessions.get(session);
  if (scenario !== undefined) state.scenario = scenario;
}

function stateView(state) {
  return { ...state, state: state.session === 'signed_in' && state.scenario !== 'normal' ? state.scenario : state.session };
}

function inside(root, file) {
  const entry = relative(root, file);
  return entry !== '..' && !entry.startsWith('..' + sep) && !isAbsolute(entry);
}

async function staticResponse(path, root, index) {
  const name = decodeURIComponent(path);
  if (name.includes('\\') || name.includes('\0') || name.split('/').some(segment => segment === '..')) {
    throw new ClientError(400, 'Invalid asset path.');
  }
  const file = resolve(root, '.' + name);
  if (!inside(root, file)) throw new ClientError(400, 'Invalid asset path.');
  try {
    const existing = await realpath(file);
    if (!inside(root, existing)) throw new ClientError(404, 'Asset is outside the fixture build.');
    return { type: mime[extname(existing)] ?? 'application/octet-stream', body: await readFile(existing) };
  } catch (error) {
    if (!['ENOENT', 'ENOTDIR', 'EISDIR'].includes(error.code)) throw error;
    if (path.startsWith('/assets/') || extname(name)) throw new ClientError(404, 'Fixture asset not found.');
    return { type: mime['.html'], body: index };
  }
}

export async function startTerminalFixture({ hostname = host, port = 8766, dist = defaultDist, extraRead, extraWrite, initialState, preview = false } = {}) {
  if (hostname !== host) throw new Error('Fixture host must be 127.0.0.1.');
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error('Fixture port must be an integer from 0 to 65535.');
  async function readBundle(dir) {
    const root = await realpath(dir);
    const indexPath = await realpath(resolve(root, 'index.html'));
    if (!inside(root, indexPath)) throw new Error('Fixture index.html must be inside the build.');
    const html = await readFile(indexPath, 'utf8');
    return { root, index: preview ? html.replace('</head>', '<meta name="ace-environment" content="synthetic"></head>') : html };
  }
  let bundle = await readBundle(dist);
  const state = { session: 'signed_in', scenario: 'normal' };
  if (initialState) updateState(state, initialState);
  const requests = [];
  const updates = new Map();
  let data = payloads(state.scenario);
  let writeCount = 0;
  let checkpoint = 0;
  let origin;
  const server = createServer(async (request, response) => {
    const method = request.method;
    const send = (status, body, type = mime['.json'], headers = {}) => {
      response.writeHead(status, {
        'Content-Type': type, 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': viewportPolicy, ...headers,
      });
      response.end(method === 'HEAD' ? undefined : type === mime['.json'] ? JSON.stringify(body) : body);
    };
    let logged;
    try {
      if (request.socket.remoteAddress !== host || request.headers.host !== new URL(origin).host ||
        (request.headers.origin && request.headers.origin !== origin) || request.headers['sec-fetch-site'] === 'cross-site') {
        throw new ClientError(403, 'Fixture accepts same-origin loopback requests only.');
      }
      if (!request.url?.startsWith('/') || request.url.startsWith('//')) throw new ClientError(400, 'Invalid fixture URL.');
      const { pathname, searchParams: query } = new URL(request.url, origin);
      const path = pathname.replace(/\/+$/, '') || '/';
      const readable = method === 'GET' || method === 'HEAD';
      if (path === '/__fixture/state') {
        if (method === 'POST') {
          updateState(state, { ...Object.fromEntries(query), ...await requestJson(request) });
          checkpoint = writeCount;
          updates.clear();
          data = payloads(state.scenario);
        } else if (!readable) throw new ClientError(405, 'Use GET or POST for fixture state.');
        return send(200, stateView(state));
      }
      if (readable && (path === '/__fixture/requests' || path === '/__fixture/log')) {
        return send(200, { requests, writeCount, writeDelta: writeCount - checkpoint,
          effects: requests.filter(({ method, path }) => !['GET', 'HEAD'].includes(method)
            && /\/(?:run|start|apply|submit|approve|approvals|control|dispatch|simulate|rechecks?)(?:\/|$)/.test(path)) });
      }
      if (readable && path === '/__fixture/observe.js') {
        return send(200, 'export ' + observeTerminalLayout.toString() + '\n', mime['.js']);
      }
      if (readable && path === '/__fixture/biometrics') {
        return send(200, '<!doctype html><title>Offline biometric fixture</title><h1>Fixture verification complete</h1>', mime['.html']);
      }
      if (path.startsWith('/__fixture/')) throw new ClientError(404, 'Unknown fixture control.');
      if (path === '/api' || path.startsWith('/api/')) {
        const endpoint = path.slice(4);
        logged = { method, path, query: redact(Object.fromEntries(query)), fixtureWrite: false };
        requests.push(logged);
        if (!readable) {
          const mutate = extraWrite?.({ method, endpoint, state }) ??
            fixtureWrites(data, state, updates).get(method + ' ' + endpoint);
          if (!mutate) throw new ClientError(405, 'Unmodeled fixture mutation: ' + method + ' ' + path);
          const body = await requestJson(request);
          logged.body = authWrites.has(endpoint) || endpoint === '/settings/keys' ? { credentials: '[redacted]' } : redact(body);
          if (state.session === 'signed_out' && !authWrites.has(endpoint)) throw new ClientError(401, 'Fixture sign-in required.');
          if (state.scenario === 'error') throw new ClientError(503, 'Deterministic fixture service error.');
          const result = mutate(body);
          logged.fixtureWrite = true;
          writeCount++;
          logged.status = 200;
          return send(200, result);
        }
        const custom = extraRead?.({ endpoint, query, state, data });
        if (custom !== undefined) {
          logged.status = custom.status ?? 200;
          return send(logged.status, custom.body, custom.type ?? mime['.json'], custom.headers);
        }
        const result = updates.get(endpoint) ?? fixtureRead(endpoint, query, data, state);
        if (result === undefined) throw new ClientError(404, 'Unmodeled fixture read: ' + path);
        const bootRead = /^(?:\/session(?:\/|$)|\/meta\/nav$|\/data\/options$|\/regions\/studies\/active$|\/settings\/login\/status$)/.test(endpoint);
        if (!bootRead && state.scenario === 'loading') await new Promise(done => setTimeout(done, 1000));
        if (!bootRead && state.scenario === 'error') throw new ClientError(503, 'Deterministic fixture service error.');
        logged.status = 200;
        return send(200, result);
      }
      if (!readable) throw new ClientError(405, 'Only GET and HEAD can read the fixture build.');
      const asset = await staticResponse(path, bundle.root, bundle.index);
      send(200, asset.body, asset.type);
    } catch (error) {
      const status = error.status ?? (error instanceof URIError ? 400 : 500);
      if (logged) logged.status = status;
      if (status === 500) console.error('Fixture request failed:', error.message);
      send(status, { error: status === 500 ? 'Fixture request failed.' : error.message });
    }
  });
  await new Promise((ready, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      server.off('error', reject);
      origin = 'http://' + host + ':' + server.address().port;
      ready();
    });
  });
  return { url: origin, switchBundle: async dir => { bundle = await readBundle(dir); }, close: () => new Promise((done, reject) => {
    server.close(error => error ? reject(error) : done());
  }) };
}

export function observeTerminalLayout(surface, zoomPercent = 100) {
  const docEl = document.documentElement;
  const rootEl = document.getElementById('root');
  const mainEl = document.querySelector('main.shell-content');
  const headerEl = document.querySelector('.shell > header');
  const renewalOverlay = document.querySelector('dialog.login-renew[open]');
  const isRenewal = surface === 'renewal' || Boolean(renewalOverlay && mainEl);
  const isSignIn = surface === 'sign-in' || (!mainEl && !isRenewal);
  const scrollOwner = isRenewal ? 'overlay-body' : isSignIn ? 'document' : 'main';
  const scrollContainer = isRenewal
    ? (renewalOverlay?.querySelector('.auth-form-body') || renewalOverlay || docEl)
    : isSignIn
      ? (document.scrollingElement || docEl)
      : (mainEl || document.scrollingElement || docEl);

  const rootStyle = rootEl ? getComputedStyle(rootEl) : null;
  const zoomCss = rootStyle && 'zoom' in rootStyle ? Number.parseFloat(String(rootStyle.zoom || '1')) : 1;
  const uiScaleVar = getComputedStyle(docEl).getPropertyValue('--ui-scale').trim();
  const appliedAppScale = Number.isFinite(zoomCss) && zoomCss > 0 && !uiScaleVar ? zoomCss : (Number.parseFloat(uiScaleVar) || zoomCss || 1);

  const headerOffsetCssPx = scrollOwner === 'main' && headerEl
    ? Math.round(headerEl.getBoundingClientRect().height * 100) / 100
    : 0;
  const mainScrollPaddingTopPx = mainEl ? Math.round((Number.parseFloat(getComputedStyle(mainEl).scrollPaddingTop) || 0) * 100) / 100 : 0;

  const docOverflow = Math.max(0, Math.ceil(docEl.scrollWidth - docEl.clientWidth));
  const mainOverflow = mainEl ? Math.max(0, Math.ceil(mainEl.scrollWidth - mainEl.clientWidth)) : 0;
  const outerHorizontalOverflowPx = Math.max(docOverflow, mainOverflow);

  const active = document.activeElement;
  let focusedControlVisible = true;
  if (active instanceof HTMLElement && active !== document.body && active !== docEl) {
    const rect = active.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      focusedControlVisible = rect.left >= -1 && rect.top >= headerOffsetCssPx - 1 &&
        rect.right <= window.innerWidth + 1 && rect.bottom <= window.innerHeight + 1;
    }
  }

  const ownerStyle = scrollContainer ? getComputedStyle(scrollContainer) : null;
  const overflowY = ownerStyle ? ownerStyle.overflowY : 'auto';
  const maxScrollTop = scrollContainer ? Math.max(0, scrollContainer.scrollHeight - scrollContainer.clientHeight) : 0;
  let endReachable = true;
  if (scrollContainer && maxScrollTop > 1) {
    if (overflowY === 'hidden' || overflowY === 'clip') {
      endReachable = false;
    } else {
      const prev = scrollContainer.scrollTop;
      scrollContainer.scrollTop = maxScrollTop;
      const reached = scrollContainer.scrollTop;
      endReachable = reached >= Math.max(0, maxScrollTop - 2);
      scrollContainer.scrollTop = prev;
    }
  }

  let localWideContentRecoverable = true;
  const wideRegions = Array.from(document.querySelectorAll('.table-scroll, .tbl-wrap, .local-scroll, [role="region"][tabindex], table'));
  for (const el of wideRegions) {
    if (el.tagName === 'TABLE') {
      const host = el.closest('.table-scroll, .tbl-wrap, .local-scroll, .review-table-wrap, [tabindex="0"]');
      if (el.scrollWidth > el.clientWidth + 2 && host) {
        const hs = getComputedStyle(host);
        if (hs.overflowX === 'hidden' || hs.overflowX === 'clip') localWideContentRecoverable = false;
      }
      continue;
    }
    if (el.scrollWidth > el.clientWidth + 2) {
      const es = getComputedStyle(el);
      if (es.overflowX === 'hidden' || es.overflowX === 'clip') localWideContentRecoverable = false;
    }
  }

  let minRenderedFontPx = Infinity;
  const visibleNodes = Array.from(document.querySelectorAll('body, main *, header *, aside *, [role="dialog"] *, form *')).slice(0, 600);
  for (const node of visibleNodes) {
    if (!(node instanceof HTMLElement)) continue;
    const rect = node.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) continue;
    const hasText = Array.from(node.childNodes).some(c => c.nodeType === 3 && c.textContent && c.textContent.trim().length > 0);
    if (!hasText) continue;
    const cs = getComputedStyle(node);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const fs = Number.parseFloat(cs.fontSize);
    if (Number.isFinite(fs) && fs > 0 && fs < minRenderedFontPx) minRenderedFontPx = fs;
  }
  if (!Number.isFinite(minRenderedFontPx)) {
    minRenderedFontPx = Number.parseFloat(getComputedStyle(document.body).fontSize) || 14;
  }

  return {
    surface,
    scrollOwner,
    viewportWidthCssPx: window.innerWidth,
    viewportHeightCssPx: window.innerHeight,
    zoomPercent: Number(zoomPercent),
    appliedAppScale,
    headerOffsetCssPx,
    mainScrollPaddingTopPx,
    outerHorizontalOverflowPx,
    endReachable,
    focusedControlVisible,
    localWideContentRecoverable,
    minRenderedFontPx: Math.round(minRenderedFontPx * 100) / 100,
    bodyFontPx: Math.round((Number.parseFloat(getComputedStyle(document.body).fontSize) || 0) * 100) / 100,
    theme: docEl.dataset.theme || 'dark',
    density: docEl.dataset.density || 'standard',
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  const { values } = parseArgs({
    options: {
      host: { type: 'string', default: host },
      port: { type: 'string', default: process.env.PORT || '8766' },
      dist: { type: 'string', default: defaultDist },
    },
  });
  const port = Number.parseInt(values.port, 10);
  const running = await startTerminalFixture({ hostname: values.host, port, dist: resolve(values.dist) });
  console.log('FIXTURE_READY ' + running.url);
  const stop = async () => { await running.close(); process.exit(0); };
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
}
