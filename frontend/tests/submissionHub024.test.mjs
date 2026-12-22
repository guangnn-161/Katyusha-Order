import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  COMBINED_LABELS,
  GENIUS_DIMENSIONS,
  GENIUS_TIERS,
  SUBMISSION_HUB_TABS,
  buildExportUrl,
  buildHistoryQueryParams,
  buildStagingSelectionOrder,
  buildSubmissionHubPath,
  buildWhatIfPayload,
  canConfirmBatch,
  canReconcileBatch,
  describeBatchStatus,
  describeCorrState,
  describeFreshnessState,
  describeReceiptStatus,
  filterClassifications,
  formatEvidenceValue,
  formatRetryAfterBanner,
  getEligibilityReasons,
  isSafeDossierUrl,
  isSubmitLockedByAc10,
  moveStagingOrder,
  projectReceipts,
  resolveSubmissionHubTab,
  sortStagingItems,
  summarizeGeniusTier,
  summarizePoolChangedDiff,
  summarizePyramidMatrix,
  validateDiversityOverrideInput,
} from '../src/features/submission_hub/submissionHubModel.mjs'

const readHubSource = (file) => readFileSync(new URL(`../src/features/submission_hub/${file}`, import.meta.url), 'utf8')

test('T039 exposes five Submission Hub views and defaults to Kho Chờ Nộp', () => {
  assert.deepEqual(SUBMISSION_HUB_TABS.map(({ id }) => id), ['os-pool', 'eligibility', 'staging', 'genius', 'review'])
  assert.match(SUBMISSION_HUB_TABS.find(({ id }) => id === 'staging').label, /Kho Chờ Nộp/)

  for (const [tab, path] of [
    ['os-pool', '/submission-hub/os-pool'],
    ['eligibility', '/submission-hub/eligibility'],
    ['staging', '/submission-hub'],
    ['genius', '/submission-hub/genius'],
    ['review', '/submission-hub/review'],
  ]) {
    assert.equal(resolveSubmissionHubTab(tab), tab)
    assert.equal(buildSubmissionHubPath(tab), path)
  }
  for (const segment of ['unknown', '', null, undefined]) {
    assert.equal(resolveSubmissionHubTab(segment), 'staging', String(segment))
    assert.equal(buildSubmissionHubPath(segment), '/submission-hub', String(segment))
  }

  const app = readFileSync(new URL('../src/app/App.tsx', import.meta.url), 'utf8')
  assert.match(app, /const SCREENS\b[^\n]*\{[^}]*['"]\/submission-hub['"]:\s*SubmissionHub\s*,/)
  assert.match(app, /<Route\s+path=['"]\/submission-hub\/:tab\?['"]\s+element=\{<SubmissionHub\s*\/>\}/)
  const hub = readHubSource('SubmissionHub.tsx')
  for (const [tab, view] of [
    ['os-pool', 'OsPoolView'], ['eligibility', 'EligibilityView'], ['staging', 'StagingView'],
    ['genius', 'GeniusView'], ['review', 'HistoryView'],
  ]) {
    assert.match(hub, new RegExp(`tab === '${tab}' && <${view}\\b`))
  }
})

test('T039 distinguishes absent and incomplete evidence from an observed zero', () => {
  const missing = { label: 'MISSING · Thiếu bằng chứng', tone: 'muted' }
  for (const value of [null, undefined, NaN]) {
    assert.deepEqual(formatEvidenceValue(value), missing)
    assert.deepEqual(formatEvidenceValue(value, 'PASS'), missing)
  }
  assert.deepEqual(describeCorrState(), missing)
  for (const [status, tone] of [
    ['MISSING', 'muted'], ['UNKNOWN', 'muted'], ['NO_COMPARATORS', 'muted'], ['PARTIAL', 'warn'],
  ]) {
    const badge = describeCorrState({ status })
    assert.match(badge.label, new RegExp(`^${status} · `))
    assert.equal(badge.tone, tone)
    assert.deepEqual(formatEvidenceValue(status), badge)
    assert.deepEqual(formatEvidenceValue(0, status), badge)
  }
  assert.deepEqual(describeCorrState('PASS'), { label: 'PASS', tone: 'ok' })
  assert.deepEqual(describeCorrState('WARNING'), { label: 'WARNING · Cảnh báo', tone: 'warn' })
  assert.deepEqual(formatEvidenceValue(0.6, 'WARNING'), { label: 'WARNING · Cảnh báo · 0.6', tone: 'warn' })
  assert.deepEqual(formatEvidenceValue(null, 'WARNING'), describeCorrState('WARNING'))
  assert.deepEqual(formatEvidenceValue(0, 'PASS'), { label: '0', tone: 'ok' })
})

test('T039 distinguishes fresh, expired and partial evidence with the 24-hour OS Pool TTL', () => {
  const asOf = Date.parse('2026-01-02T12:00:00Z')
  const expiresAt = asOf + 24 * 60 * 60 * 1000
  for (const [now, badge] of [
    [expiresAt - 1, { label: 'OK', tone: 'ok' }],
    [expiresAt, { label: 'EXPIRED · Đã hết hạn', tone: 'danger' }],
  ]) {
    assert.deepEqual(describeFreshnessState({ status: 'OK', expired: now >= expiresAt }), badge)
  }
  assert.deepEqual(describeFreshnessState({ status: 'PARTIAL', expired: false }), describeCorrState('PARTIAL'))
  assert.deepEqual(describeFreshnessState(null), describeCorrState('MISSING'))

  const pool = readHubSource('PoolAndEligibility.tsx')
  assert.match(pool, /ttl_hours:\s*24\b/)
  assert.match(pool, /snapshot\.expired\s*\|\|\s*Date\.parse\(snapshot\.expires_at\)\s*<=\s*Date\.now\(\)/)
  assert.match(pool, /describeFreshnessState\(\{\s*status:\s*'OK',\s*expired\s*\}\)/)
})

test('T039 keeps the AC-10 submit lock when local OS correlations pass', () => {
  const classification = {
    ac10_submit_locked: false,
    local_corr: {
      local_self_corr: { status: 'PASS', abs_value: 0.2 },
      local_pp_corr: { status: 'PASS', abs_value: 0.3 },
    },
    native_checks: { normalized_statuses: {
      SELF_CORRELATION: ['PENDING', 'PENDING'],
      PROD_CORRELATION: ['PASS'],
      POWER_POOL_CORRELATION: ['MISSING'],
    } },
  }
  assert.equal(isSubmitLockedByAc10(classification), true)
  const { ac10 } = getEligibilityReasons(classification)
  assert.equal(ac10.locked, true)
  assert.equal(ac10.badge.tone, 'locked')
  assert.deepEqual(ac10.reasons.map(({ label }) => label), ['SELF_CORRELATION · PENDING', 'POWER_POOL_CORRELATION · MISSING'])
  assert.equal(isSubmitLockedByAc10({ ac10_submit_locked: true }), true)
  const nativePass = { ...classification, native_checks: { normalized_statuses: {
    SELF_CORRELATION: ['PASS'], PROD_CORRELATION: ['PASS'], POWER_POOL_CORRELATION: ['PASS'],
  } } }
  assert.equal(isSubmitLockedByAc10(nativePass), false)
  assert.deepEqual(getEligibilityReasons(nativePass).ac10, { locked: false, reasons: [], badge: null })
})

test('T039 exposes Power Pool budget boundaries, PURE_PP description and ATOM estimate reasons', () => {
  for (const [operators, fields, characters, withinLimit] of [[8, 3, 100, true], [9, 4, 99, false]]) {
    const { budget, description } = getEligibilityReasons({
      combined_label: 'PURE_PP', language: 'FASTEXPR', operators_pp: operators, n_fields: fields,
      description_check: { character_count: characters, length_ok: withinLimit, ok: withinLimit },
    })
    assert.deepEqual(budget.operators, { count: operators, maximum: 8, withinLimit })
    assert.deepEqual(budget.fields, { count: fields, maximum: 3, withinLimit })
    assert.equal(budget.powerPoolLanguageEligible, true)
    assert.equal(description.required, true)
    assert.equal(description.minimumCharacters, 100)
    assert.equal(description.characterCount, characters)
    assert.equal(description.lengthOk, withinLimit)
  }
  const python = getEligibilityReasons({
    combined_label: 'NONE', language: 'PYTHON', operators_pp: null,
    regular_blockers: ['LOW_SHARPE:FAIL'],
    pp_blockers: ['PYTHON_INELIGIBLE_FOR_POWER_POOL'],
    atom_blockers: ['ATOM_SINGLE_DATASET_UNVERIFIED', 'ATOM_LIVE_RULES_UNVERIFIED'],
  })
  assert.equal(python.budget.powerPoolLanguageEligible, false)
  assert.match(python.budget.languageReason, /PYTHON.*Power Pool/)
  assert.deepEqual(python.budget.operators, { count: null, maximum: 8, withinLimit: null })
  assert.equal(python.description.required, false)
  assert.deepEqual(python.regularBlockers, ['LOW_SHARPE:FAIL'])
  assert.deepEqual(python.powerPoolBlockers, ['PYTHON_INELIGIBLE_FOR_POWER_POOL'])
  assert.deepEqual(python.atomBlockers, ['ATOM_SINGLE_DATASET_UNVERIFIED', 'ATOM_LIVE_RULES_UNVERIFIED'])
  assert.deepEqual(python.atomEstimate, { label: 'Ước tính ATOM', tone: 'warn' })
})

test('T039 lists all eight combined labels and intersects classification filters', () => {
  assert.deepEqual(COMBINED_LABELS, ['PP+ATOM+REGULAR', 'PP+REGULAR', 'PP+ATOM', 'PURE_PP', 'ATOM+REGULAR', 'ATOM', 'REGULAR', 'NONE'])
  const match = {
    alpha_id: 'Alpha-1', region: 'USA', combined_label: 'PP+ATOM', language: 'FASTEXPR', ac10_submit_locked: false,
    track_results: { ATOM: { eligible: true } },
  }
  const locked = { ...match, ac10_submit_locked: true }
  const items = [
    { ...match, region: 'EUR' }, { ...match, combined_label: 'ATOM' }, { ...match, alpha_id: 'Alpha-2' },
    { ...match, language: 'PYTHON' }, { ...match, track_results: { ATOM: { eligible: false } } }, locked, match,
  ]
  const filters = {
    region: ' usa ', combined_label: 'PP+ATOM', alpha_id: ' Alpha-1 ', search: ' FaStExPr ', track: 'ATOM', ac10_locked: false,
  }
  assert.deepEqual(filterClassifications(items, filters), [match])
  assert.deepEqual(filterClassifications(items, { ...filters, ac10_locked: true }), [locked])
  assert.deepEqual(filterClassifications(items, { ...filters, ac10_locked: null }), [locked, match])
  assert.deepEqual(filterClassifications(items, { search: 'alpha-2' }), [items[2]])
})

const staging = Object.freeze([
  { id: 'c', alpha_id: 'Alpha-C', priority_order: 10, revision: 4, status: 'STAGED' },
  { id: 'b', alpha_id: 'Alpha-B', priority_order: 2, revision: 9, status: 'STAGED' },
  { id: 'a', alpha_id: 'Alpha-A', priority_order: 2, revision: 7, status: 'STAGED' },
  { id: 'd', alpha_id: 'Alpha-D', priority_order: 0, revision: 2, status: 'REMOVED' },
].map(Object.freeze))

test('T039 sorts staging by priority then ID and keeps each expected revision during reorder', () => {
  assert.deepEqual(sortStagingItems(staging).map(({ id }) => id), ['d', 'a', 'b', 'c'])
  const reordered = { items: [
    { item_id: 'b', expected_revision: 9, priority_order: 0 },
    { item_id: 'a', expected_revision: 7, priority_order: 1 },
    { item_id: 'c', expected_revision: 4, priority_order: 2 },
  ] }
  assert.deepEqual(moveStagingOrder(staging, 'b', 'up'), reordered)
  assert.deepEqual(moveStagingOrder(staging, 'a', 'down'), reordered)
  for (const [id, direction] of [['a', 'up'], ['c', 'down'], ['d', 'up'], ['missing', 'down'], ['b', 'left']]) {
    assert.equal(moveStagingOrder(staging, id, direction), null, `${id} ${direction}`)
  }
})

test('T039 keeps the explicit Alpha selection order and rejects invalid selections', () => {
  assert.deepEqual(buildStagingSelectionOrder(staging, ['c', 'b', 'a']), ['Alpha-C', 'Alpha-B', 'Alpha-A'])
  for (const selection of [[], ['a', 'missing'], ['a', 'd'], ['a', 'a']]) {
    assert.deepEqual(buildStagingSelectionOrder(staging, selection), [])
  }
  const duplicateAlpha = [...staging, { ...staging[0], id: 'copy' }]
  assert.deepEqual(buildStagingSelectionOrder(duplicateAlpha, ['c', 'copy']), [])
})

test('T039 requires a boolean diversity override and a trimmed reason when enabled', () => {
  for (const [allow, reason] of [['true', 'reason'], [1, 'reason'], [null, 'reason'], [true, ' \t '], [true, 123]]) {
    const result = validateDiversityOverrideInput(allow, reason)
    assert.equal(result.valid, false)
    assert.equal(result.payload, null)
    assert.match(result.error, /\S/)
  }
  for (const [allow, reason, expectedReason] of [[true, '  Documented exception \n', 'Documented exception'], [false, 'unused', null]]) {
    assert.deepEqual(validateDiversityOverrideInput(allow, reason), {
      valid: true, payload: { allow_diversity_override: allow, diversity_override_reason: expectedReason }, error: null,
    })
  }
})

test('T039 projects all 17 pyramids with distinct submitted, staged and incomplete counts', () => {
  const categories = [
    'pv', 'risk', 'earnings', 'other', 'option', 'model', 'fundamental', 'institutions', 'analyst',
    'shortinterest', 'insiders', 'socialmedia', 'news', 'sentiment', 'macro', 'imbalance', 'broker',
  ]
  const pv = { pyramid: 'pv', submitted: 3, staged: 2, total: 4, pyramid_multiplier: 1, source: 'OS_POOL', status: 'COVERED', reason: null }
  const risk = { ...pv, pyramid: 'risk', submitted: 0, staged: 2, total: 2 }
  const complete = summarizePyramidMatrix({ items: [risk, pv], covered_groups: 2, pyramid_count: 6 })
  assert.deepEqual(complete.items.map(({ pyramid }) => pyramid), categories)
  assert.deepEqual(complete.items.slice(0, 2), [pv, risk])
  assert.equal(complete.covered_groups, 2)
  assert.deepEqual(complete.gaps, { Expert: 4, Master: 24, Grandmaster: 54 })
  assert.deepEqual(summarizePyramidMatrix({ pyramid_count: 31 }).gaps, { Expert: 0, Master: 0, Grandmaster: 29 })

  const incomplete = summarizePyramidMatrix({
    items: [{ ...risk, submitted: null, total: null, status: 'UNKNOWN', reason: 'OS_POOL_MISSING' }],
    pyramid_count: null, missing_regions: ['USA'], coverage_reasons: ['OS_POOL_MISSING'],
  })
  assert.deepEqual(incomplete.items.map(({ pyramid }) => pyramid), categories)
  assert.deepEqual(incomplete.items[1], { ...risk, submitted: null, total: null, status: 'UNKNOWN', reason: 'OS_POOL_MISSING' })
  assert.deepEqual(incomplete.items[16], {
    pyramid: 'broker', submitted: null, staged: null, total: null, pyramid_multiplier: null,
    source: null, status: 'UNKNOWN', reason: 'PYRAMID_COVERAGE_INCOMPLETE',
  })
  assert.deepEqual(incomplete.gaps, { Expert: null, Master: null, Grandmaster: null })
  assert.deepEqual(incomplete.missing_regions, ['USA'])
  assert.deepEqual(incomplete.coverage_reasons, ['OS_POOL_MISSING'])
})

test('T039 confirms only sealed batches with both hashes, empty blockers and a nonblank confirmation ID', () => {
  const sealed = { status: 'SEALED', pool_hash: 'a'.repeat(64), batch_hash: 'b'.repeat(64), blockers: [] }
  const confirmationId = '00000000-0000-4000-8000-000000000024'
  assert.equal(canConfirmBatch(sealed, ` ${confirmationId} `), true)
  for (const id of ['', ' \t ', null, undefined, 24]) assert.equal(canConfirmBatch(sealed, id), false)
  for (const overrides of [
    { status: 'BLOCKED' }, { status: 'NEEDS_RECONCILE' }, { pool_hash: null }, { batch_hash: ' ' },
    { blockers: [{ code: 'AC10_SUBMIT_LOCKED' }] }, { blockers: null },
  ]) {
    assert.equal(canConfirmBatch({ ...sealed, ...overrides }, confirmationId), false, JSON.stringify(overrides))
  }
  assert.deepEqual(describeBatchStatus('SEALED'), { label: 'Đã niêm phong', tone: 'ok' })
  assert.deepEqual(describeBatchStatus('BLOCKED'), { label: 'Bị chặn', tone: 'locked' })
  assert.match(readHubSource('StagingView.tsx'), /confirmation_id:\s*confirmation\.trim\(\)/)
})

test('T039 enables readback-only reconcile for unresolved batches and receipts', () => {
  assert.equal(canReconcileBatch({ status: 'NEEDS_RECONCILE', receipts: [] }), true)
  assert.deepEqual(describeBatchStatus('NEEDS_RECONCILE'), { label: 'Cần đối soát', tone: 'locked' })
  for (const [status, allowed] of [['SENT', true], ['AMBIGUOUS', true], ['PENDING', false], ['FAILED', false], ['CONFIRMED', false]]) {
    assert.equal(canReconcileBatch({ status: 'PARTIAL_SUBMITTED', receipts: [{ status }] }), allowed, status)
  }
  assert.equal(canReconcileBatch(null), false)
  const stagingView = readHubSource('StagingView.tsx')
  assert.match(stagingView, /canReconcileBatch\(batch\) &&[^\n]+onClick=\{reconcile\}>Reconcile \(Readback Only\)/)
  assert.match(stagingView, /send<Batch>\(path\(reviewPath, batch\.id\) \+ '\/reconcile', \{ method: 'POST' \}\)/)
})

test('T039 projects receipts in numeric sequence order with their verification status', () => {
  const receipts = Object.freeze([
    { sequence_no: 8, alpha_id: 'Alpha-A', status: 'AMBIGUOUS' },
    { sequence_no: 10, alpha_id: 'Alpha-M', status: 'PENDING' },
    { sequence_no: 2, alpha_id: 'Alpha-Z', status: 'CONFIRMED' },
    { sequence_no: 5, alpha_id: 'Alpha-B', status: 'SENT' },
  ].map(Object.freeze))
  assert.deepEqual(projectReceipts(receipts), [
    { ...receipts[2], badge: { label: 'Đã xác minh', tone: 'ok' } },
    { ...receipts[3], badge: { label: 'Đã gửi · Chờ xác minh', tone: 'warn' } },
    { ...receipts[0], badge: { label: 'Chưa rõ kết quả', tone: 'locked' } },
    { ...receipts[1], badge: { label: 'Chờ gửi', tone: 'muted' } },
  ])
  assert.deepEqual(describeReceiptStatus('FAILED'), { label: 'Thất bại', tone: 'danger' })
  assert.deepEqual(projectReceipts(null), [])
})

test('T039 formats POOL_CHANGED details and Retry-After banners', () => {
  const diff = [
    { field: 'native_checks', alpha_id: 'Alpha-A' },
    { field: 'quota', expected: { remaining: 3 }, observed: { remaining: 1 } },
    { field: 'native_checks', alpha_id: 'Alpha-B' },
  ]
  for (const payload of [
    { error: { code: 'POOL_CHANGED', details: { diff } } },
    { error: { code: 'POOL_CHANGED', details: { batch: { diff } } } },
    { stop_reason: { code: 'POOL_CHANGED' }, diff },
  ]) {
    const summary = summarizePoolChangedDiff(payload)
    assert.deepEqual(summary.changes, diff)
    assert.deepEqual(summary.fields, ['native_checks', 'quota'])
    assert.equal(summary.tone, 'locked')
    assert.match(summary.label, /Tạo bản xem trước mới/)
  }
  assert.equal(summarizePoolChangedDiff({ error: { code: 'RATE_LIMITED' } }), null)

  for (const [input, seconds] of [[' 37 ', 37], [12, 12], [0, 0]]) {
    assert.deepEqual(formatRetryAfterBanner(input), {
      label: `BRAIN giới hạn tần suất. Thời gian chờ còn ${seconds} giây.`, tone: 'warn',
    })
  }
  for (const input of [null, undefined, -1, 0.5, Infinity, '', 'soon']) {
    assert.equal(formatRetryAfterBanner(input), null)
  }
})

test('T039 exposes six Genius dimensions and distinguishes zero quota, boundary ties and tier caps', () => {
  assert.deepEqual(GENIUS_TIERS, ['EXPERT', 'MASTER', 'GRANDMASTER'])
  assert.deepEqual(GENIUS_DIMENSIONS, {
    operatorCount: { direction: 'higher-is-better', integer: true },
    fieldCount: { direction: 'higher-is-better', integer: true },
    operatorAvg: { direction: 'lower-is-better', integer: false },
    fieldAvg: { direction: 'lower-is-better', integer: false },
    communityActivity: { direction: 'higher-is-better', integer: false },
    maxSimulationStreak: { direction: 'higher-is-better', integer: true },
  })
  const zero = summarizeGeniusTier({ tier: 'MASTER', estimated_quota: 0, median_inside_quota: null })
  assert.equal(zero.estimated_quota, 0)
  assert.equal(zero.median_inside_quota, null)
  assert.equal(zero.median_inside_quota_reason, 'QUOTA_ZERO')
  assert.equal(zero.hasBoundaryTie, false)
  assert.deepEqual(zero.quotaBadge, { label: '0 · Quota không có vị trí', tone: 'warn' })
  assert.deepEqual(summarizeGeniusTier(null).quotaBadge, describeCorrState('MISSING'))

  const tie = summarizeGeniusTier({
    tier: 'GRANDMASTER', estimated_quota: 75, quota_boundary_tie: ['user-a', 'user-b'],
    user: { user_id: 'user-a', at_quota_boundary_tie: true, quota_qualified: null },
    median_inside_quota: null, median_inside_quota_reason: 'QUOTA_BOUNDARY_TIE',
  })
  assert.equal(tie.hasBoundaryTie, true)
  assert.deepEqual(tie.quota_boundary_tie, ['user-a', 'user-b'])
  assert.equal(tie.user.quota_qualified, null)
  assert.equal(tie.median_inside_quota_reason, 'QUOTA_BOUNDARY_TIE')
  assert.deepEqual(tie.quotaBadge, { label: '75', tone: 'ok' })
  const geniusView = readHubSource('GeniusView.tsx')
  assert.match(geniusView, /const quotaCaps = \{\s*EXPERT: 675,\s*MASTER: 250,\s*GRANDMASTER: 75\s*\}/)
  assert.match(geniusView, /Cap \{quotaCaps\[analysis\.tier\]\}/)
  assert.match(geniusView, /summary\.hasBoundaryTie &&/)
})

test('T039 validates Genius What-If domains and sends only valid edited dimensions', () => {
  const domains = {
    operatorCount: { min: 0, max: 20, step: 1 },
    operatorAvg: { min: 0.1, max: 2.1, step: 0.2 },
    communityActivity: { min: 0, max: 1, step: 0.05 },
  }
  const input = { operatorCount: ' 20 ', operatorAvg: '0.3', communityActivity: 0, fieldAvg: ' ' }
  assert.deepEqual(buildWhatIfPayload('EXPERT', input, domains), {
    valid: true, payload: { tier: 'EXPERT', changes: { operatorCount: 20, operatorAvg: 0.3, communityActivity: 0 } }, error: null,
  })
  for (const value of ['not a number', '0x1', NaN, Infinity, '1e999', 0, 2.3, 0.2]) {
    const invalid = buildWhatIfPayload('EXPERT', { operatorAvg: value }, domains)
    assert.equal(invalid.valid, false, String(value))
    assert.equal(invalid.payload, null)
    assert.match(invalid.error, /^operatorAvg:/)
  }
  for (const [tier, edits, overrides, error] of [
    ['NOVICE', input, {}, /bậc Genius hợp lệ/],
    ['EXPERT', { other: 1 }, {}, /Chiều Genius không hợp lệ/],
    ['EXPERT', { operatorAvg: '', fieldCount: null }, {}, /ít nhất một chiều/],
    ['EXPERT', { operatorCount: 2.5 }, {}, /^operatorCount:/],
    ['EXPERT', { fieldAvg: 0.5 }, {}, /^fieldAvg:/],
    ['EXPERT', { operatorAvg: 0.3 }, { operatorAvg: { min: 0, max: 2, step: 0 } }, /^operatorAvg:/],
  ]) {
    const invalid = buildWhatIfPayload(tier, edits, { ...domains, ...overrides })
    assert.equal(invalid.valid, false)
    assert.equal(invalid.payload, null)
    assert.match(invalid.error, error)
  }
})

test('T039 accepts verified 022 dossier paths and rejects unsafe or incomplete URLs', () => {
  assert.equal(isSafeDossierUrl('/results?source=all&alpha=A%2B1'), true)
  assert.equal(isSafeDossierUrl('/results?source=all&alpha=Alpha_2-3'), true)
  for (const url of [
    'https://other.test/results?source=all&alpha=A%2B1', '//other.test/results?source=all&alpha=A%2B1',
    'javascript:alert(1)', null, undefined, '/results?source=all', '/results?source=all&alpha=',
    '/results?source=all&alpha=A+1', '/results?source=all&alpha=A%26alpha%3DB',
    '/results?source=all&alpha=A%ZZ', '/results?source=all&alpha=A%FF', '/results?source=all&alpha=A#fragment',
  ]) {
    assert.equal(isSafeDossierUrl(url), false, String(url))
  }
})

const historyFilters = {
  region: ' usa ', event_type: 'REVIEW_CONFIRM', status: 'BLOCKED', alpha_id: ' A+1 ',
  from: '2026-01-01T00:00:00Z', to: '2026-02-01T00:00:00Z',
}
const expectedHistory = { ...historyFilters, region: 'USA', alpha_id: 'A+1' }

test('T039 serializes history filters and the opaque keyset cursor', () => {
  const cursor = 'page+2/='
  const query = buildHistoryQueryParams({ ...historyFilters, cursor: 'ignored', limit: '1' }, 50, cursor)
  assert.deepEqual(Object.fromEntries(query), { ...expectedHistory, limit: '50', cursor })
  assert.match(query.toString(), /alpha_id=A%2B1/)
  assert.match(query.toString(), /cursor=page%2B2%2F%3D/)
  for (const limit of [0, 201, 1.5, '50']) {
    assert.equal(buildHistoryQueryParams({ region: ' ', status: null }, limit, ' ').toString(), '')
  }
  for (const limit of [1, 200]) assert.equal(buildHistoryQueryParams({}, limit).get('limit'), String(limit))
})

test('T039 keeps CSV and JSON export filters aligned and preserves the history watermark', () => {
  const watermark = 'watermark+1/='
  const classificationFilters = { region: ' usa ', alpha_id: ' A+1 ', combined_label: 'PP+ATOM', track: 'ATOM' }
  for (const [view, filters, expected] of [
    ['staging', { region: ' eur ', status: 'STAGED', track: 'REGULAR' }, { region: 'EUR', status: 'STAGED', track: 'REGULAR' }],
    ['pyramids', { region: ' glb ' }, { region: 'GLB' }],
    ['classifications', { ...classificationFilters, search: 'local', ac10_locked: true },
      { ...classificationFilters, region: 'USA', alpha_id: 'A+1' }],
    ['history', { ...historyFilters, cursor: 'page+2/=', limit: '50' }, { ...expectedHistory, watermark }],
  ]) {
    for (const format of ['csv', 'json']) {
      const url = new URL(buildExportUrl(view, format, filters, watermark), 'https://katyusha.test')
      assert.equal(url.origin, 'https://katyusha.test')
      assert.equal(url.pathname, `/api/submission-hub/exports/${view}`)
      assert.deepEqual(Object.fromEntries(url.searchParams), { format, ...expected }, `${view} ${format}`)
    }
  }
  assert.throws(() => buildExportUrl('history', 'xml'), RangeError)
})
