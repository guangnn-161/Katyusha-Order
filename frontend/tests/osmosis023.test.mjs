import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  OSMOSIS_METHODS,
  OSMOSIS_TABS,
  POINT_BUCKETS,
  buildConfirmPayload,
  buildHistoryExportUrl,
  buildHistoryQueryParams,
  canConfirmPlan,
  canPreviewResume,
  canPreviewRollback,
  canReconcileJob,
  canReleaseJobLock,
  classifyPointState,
  describeApiError,
  formatNativePoints,
  normalizeScopeInput,
  resolveDossierLink,
} from '../src/features/osmosis/osmosisModel.mjs'

function sealedPlan(overrides = {}) {
  return {
    account_id: 'account-023',
    scope_key: 'USA/D1',
    action: 'APPLY',
    status: 'SEALED',
    feasibility: 'FEASIBLE',
    snapshot_hash: '1'.repeat(64),
    config_hash: 'a'.repeat(64),
    plan_hash: 'f'.repeat(64),
    ...overrides,
  }
}

function reconciledJob(overrides = {}) {
  return {
    id: 'job-023',
    account_id: 'account-023',
    scope_key: 'USA/D1',
    status: 'PARTIAL_APPLIED',
    holds_scope_lock: true,
    reconciled_at: '2026-01-02T00:00:00Z',
    readback_state_json: { complete: true },
    receipts: [],
    ...overrides,
  }
}

test('T038 exposes all allocation methods, tabs and point buckets in order', () => {
  assert.deepEqual(OSMOSIS_METHODS.map(({ id }) => id), [
    'equal_weight', 'shrinkage_max_sharpe', 'min_variance', 'risk_parity',
    'mixed_quality', 'mdc', 'inverse_vol', 'greedy_sharpe',
  ])
  for (const { id, label, description } of OSMOSIS_METHODS) {
    assert.match(label, /\S/, id)
    assert.match(description, /\S/, id)
  }
  assert.deepEqual(OSMOSIS_TABS, [
    { id: 'status', label: 'Hiện trạng' },
    { id: 'plan', label: 'Lập phương án' },
    { id: 'compare', label: 'So sánh' },
    { id: 'apply', label: 'Áp dụng & đối soát' },
    { id: 'history', label: 'Lịch sử' },
  ])
  assert.deepEqual(POINT_BUCKETS, ['<500', '500-1k', '1-2k', '2-5k', '5-10k', '10-20k', '>20k'])
})

test('T038 normalizes valid scopes and rejects malformed scope input', () => {
  for (const [raw, scopeKey] of [
    ['USA/D1', 'USA/D1'],
    ['  eur / d001  ', 'EUR/D1'],
    ['apac_2/D000', 'APAC_2/D0'],
    ['GLB/D12', 'GLB/D12'],
  ]) {
    assert.deepEqual(normalizeScopeInput(raw), { valid: true, scopeKey, error: null }, raw)
  }

  for (const raw of ['', '  ', null, undefined, 123, 'USA', 'USA/1', 'USA/D', 'USA/D-1',
    'USA/D1.5', 'USA/D1/extra', 'US A/D1', '1USA/D1', 'USA/D 1']) {
    const result = normalizeScopeInput(raw)
    assert.equal(result.valid, false, String(raw))
    assert.equal(result.scopeKey, null, String(raw))
    assert.match(result.error, /REGION\/D<delay>/)
  }
})

test('T038 distinguishes explicit zero, native null, positive points and missing observations', () => {
  for (const [points, present, state, label] of [
    [0, true, 'zero', '0'],
    [null, true, 'null', 'null (chưa cấp)'],
    [1250, true, 'positive', '1,250'],
    [undefined, true, 'missing', 'Thiếu bằng chứng'],
    [0, false, 'missing', 'Thiếu bằng chứng'],
    [null, false, 'missing', 'Thiếu bằng chứng'],
    [1250, false, 'missing', 'Thiếu bằng chứng'],
    ['0', true, 'missing', 'Thiếu bằng chứng'],
    [-1, true, 'missing', 'Thiếu bằng chứng'],
    [1.5, true, 'missing', 'Thiếu bằng chứng'],
  ]) {
    assert.equal(classifyPointState(points, present), state)
    assert.equal(formatNativePoints(points, present), label)
  }
  assert.equal(classifyPointState(null), 'null')
  assert.notEqual(formatNativePoints(null), '0')
  assert.equal(classifyPointState(), 'missing')
  assert.equal(formatNativePoints(), 'Thiếu bằng chứng')
})

test('T038 confirms only a sealed feasible plan and builds a payload with all three hashes', () => {
  const plan = sealedPlan()
  const confirmationId = '00000000-0000-4000-8000-000000000023'
  assert.deepEqual(canConfirmPlan(plan), { allowed: true, reasons: [] })
  assert.deepEqual(buildConfirmPayload(plan, confirmationId), {
    confirmation_id: confirmationId,
    snapshot_hash: plan.snapshot_hash,
    config_hash: plan.config_hash,
    plan_hash: plan.plan_hash,
  })

  for (const [invalid, reason] of [
    [null, /Chưa có phương án/],
    [sealedPlan({ status: 'BLOCKED' }), /chưa được niêm phong/],
    [sealedPlan({ status: 'DRAFT' }), /chưa được niêm phong/],
    [sealedPlan({ feasibility: 'INFEASIBLE_POOL' }), /ràng buộc/],
    [sealedPlan({ feasibility: undefined }), /ràng buộc/],
  ]) {
    const result = canConfirmPlan(invalid)
    assert.equal(result.allowed, false)
    assert.equal(result.reasons.length, 1)
    assert.match(result.reasons[0], reason)
    assert.equal(buildConfirmPayload(invalid, confirmationId), null)
  }

  for (const field of ['snapshot_hash', 'config_hash', 'plan_hash']) {
    const missingHash = { ...plan }
    delete missingHash[field]
    for (const invalid of [
      missingHash,
      ...[null, 123, 'a'.repeat(63), 'a'.repeat(65), 'g'.repeat(64)]
        .map(value => ({ ...plan, [field]: value })),
    ]) {
      const result = canConfirmPlan(invalid)
      assert.equal(result.allowed, false, field)
      assert.equal(result.reasons.length, 1, field)
      assert.match(result.reasons[0], /mã băm/, field)
      assert.equal(buildConfirmPayload(invalid, confirmationId), null, field)
    }
  }
})

test('T038 blocks stale 409 SNAPSHOT_CHANGED plans and conflicting active scope locks', () => {
  const plan = sealedPlan()
  const job = reconciledJob()
  for (const staleError of [{ httpStatus: 409, error_code: 'SNAPSHOT_CHANGED' }, 'SNAPSHOT_CHANGED']) {
    const result = canConfirmPlan(plan, { staleError })
    assert.equal(result.allowed, false)
    assert.match(result.reasons.join(' '), /Hiện trạng đã thay đổi/)
  }

  const locked = canConfirmPlan(plan, { activeLockJob: job })
  assert.equal(locked.allowed, false)
  assert.match(locked.reasons.join(' '), /giữ khóa/)
  for (const overrides of [{ holds_scope_lock: false }, { account_id: 'other-account' }, { scope_key: 'EUR/D1' }]) {
    assert.deepEqual(canConfirmPlan(plan, { activeLockJob: { ...job, ...overrides } }), { allowed: true, reasons: [] })
  }
})

test('T038 allows RESUME and ROLLBACK children to transfer a reconciled parent lock', () => {
  const job = reconciledJob()
  const parent = { parent_job_id: job.id, account_id: job.account_id, scope_key: job.scope_key }

  for (const action of ['RESUME', 'ROLLBACK']) {
    const child = sealedPlan({ action, config_json: { parent_context: parent } })
    assert.deepEqual(canConfirmPlan(child, { activeLockJob: job }), { allowed: true, reasons: [] }, action)

    for (const overrides of [{ id: 'unrelated-job' }, { reconciled_at: null }, { status: 'NEEDS_RECONCILE' }]) {
      assert.equal(canConfirmPlan(child, { activeLockJob: { ...job, ...overrides } }).allowed, false, action)
    }
    for (const overrides of [{ account_id: 'other-account' }, { scope_key: 'EUR/D1' }]) {
      const invalidChild = { ...child, config_json: { parent_context: { ...parent, ...overrides } } }
      assert.equal(canConfirmPlan(invalidChild, { activeLockJob: job }).allowed, false, action)
    }
    assert.equal(canConfirmPlan(child, { activeLockJob: job, staleError: 'SNAPSHOT_CHANGED' }).allowed, false, action)
  }
  const apply = sealedPlan({ config_json: { parent_context: parent } })
  assert.equal(canConfirmPlan(apply, { activeLockJob: job }).allowed, false)
})

test('T038 describes each Osmosis API error with specific guidance and a rate-limit countdown', () => {
  for (const [code, message, actionHint] of [
    ['SNAPSHOT_CHANGED', /Hiện trạng đã thay đổi/, /Chụp lại/],
    ['SCOPE_LOCKED', /Phạm vi đang bị khóa/, /tác vụ giữ khóa/],
    ['HASH_MISMATCH', /Mã băm/, /ba mã băm/],
    ['INFEASIBLE_POOL', /ràng buộc phân bổ/, /thiếu điểm hoặc thiếu alpha/],
    ['MISSING_BASELINE_PNL', /Thiếu PnL/, /độ phủ PnL/],
    ['POLICY_CONFLICT', /danh sách đen/, /hai chính sách/],
    ['AUTH_REQUIRED', /phiên BRAIN/, /Đăng nhập lại/],
    ['RATE_LIMITED', /giới hạn tần suất/, /Chờ hết thời gian/],
    ['CAPTCHA_REQUIRED', /xác minh CAPTCHA/, /Hoàn tất CAPTCHA/],
    ['AMBIGUOUS_WRITE', /đã ghi điểm hay chưa/, /Chạy đối soát/],
    ['ROLLBACK_UNSUPPORTED', /khôi phục chính xác/, /giá trị trước khi áp dụng/],
    ['RECONCILE_REQUIRED', /cần đối soát/, /điểm đọc lại cùng biên nhận/],
  ]) {
    const guidance = describeApiError({ error: { code } })
    assert.equal(guidance.code, code)
    assert.match(guidance.message, message, code)
    assert.match(guidance.actionHint, actionHint, code)
  }

  for (const seconds of [0, 37]) {
    const error = { error: { code: 'RATE_LIMITED', details: { retry_after_seconds: seconds } } }
    const guidance = describeApiError(error)
    assert.equal(guidance.code, 'RATE_LIMITED')
    assert.match(guidance.message, new RegExp('còn ' + seconds + ' giây'))
    assert.equal(guidance.actionHint, describeApiError('RATE_LIMITED').actionHint)
  }
  assert.match(describeApiError({ error_code: 'RATE_LIMITED', retry_after_seconds: 12 }).message, /còn 12 giây/)
  assert.doesNotMatch(describeApiError({ error_code: 'RATE_LIMITED', retry_after_seconds: -1 }).message, /giây/)
})

test('T038 gates reconciliation and releases only a reconciled partial job still holding its lock', () => {
  for (const [overrides, canReconcile, canRelease] of [
    [{}, true, true],
    [{ reconciled_at: null }, true, false],
    [{ holds_scope_lock: false }, false, false],
    [{ holds_scope_lock: undefined }, false, false],
    [{ status: 'NEEDS_RECONCILE' }, true, false],
    [{ status: 'RUNNING' }, true, false],
    [{ status: 'VERIFYING' }, true, false],
    [{ status: 'APPLIED' }, false, false],
  ]) {
    const job = reconciledJob(overrides)
    const label = JSON.stringify(overrides)
    assert.equal(canReconcileJob(job), canReconcile, label)
    assert.equal(canReleaseJobLock(job), canRelease, label)
  }
  assert.equal(canReconcileJob(null), false)
  assert.equal(canReleaseJobLock(null), false)
})

test('T038 requires complete readback and resolved receipts before either recovery preview', () => {
  assert.equal(canPreviewResume(reconciledJob()), true)
  assert.equal(canPreviewRollback(reconciledJob()), true)
  assert.equal(canPreviewResume(reconciledJob({ status: 'APPLIED' })), false)
  assert.equal(canPreviewRollback(reconciledJob({ status: 'APPLIED', reconciled_at: null })), true)

  for (const job of [null, reconciledJob({ status: 'NEEDS_RECONCILE' }), reconciledJob({ reconciled_at: null })]) {
    assert.equal(canPreviewResume(job), false)
    assert.equal(canPreviewRollback(job), false)
  }

  for (const overrides of [
    { readback_state_json: { complete: false } },
    { readback_state_json: {} },
    { readback_state_json: null },
    { receipts: undefined },
    { receipts: [{ status: 'SENT' }] },
    { receipts: [{ status: 'AMBIGUOUS' }] },
  ]) {
    assert.equal(canPreviewResume(reconciledJob(overrides)), false, JSON.stringify(overrides))
    for (const status of ['PARTIAL_APPLIED', 'APPLIED']) {
      assert.equal(canPreviewRollback(reconciledJob({ ...overrides, status })), false, JSON.stringify(overrides))
    }
  }
})

test('T038 exports CSV and JSON with exactly the history filters and no pagination', () => {
  const expectedFilters = {
    scope_key: 'USA/D1',
    method: 'risk_parity',
    action: 'ROLLBACK',
    status: 'PARTIAL_APPLIED',
    date_from: '2026-01-01T00:00:00Z',
    date_to: '2026-01-31T23:59:59Z',
  }
  const filters = {
    ...expectedFilters, scope_key: ' USA/D1 ', cursor: 'ignored', limit: '1', unexpected: 'ignored',
  }
  const pagination = { cursor: 'page+2/=', limit: 50 }
  const query = buildHistoryQueryParams(filters, pagination)
  assert.deepEqual(Object.fromEntries(query), { ...expectedFilters, cursor: pagination.cursor, limit: '50' })
  assert.deepEqual([...buildHistoryQueryParams({ method: ' ', status: null }, { limit: 201 })], [])
  query.delete('cursor')
  query.delete('limit')

  for (const format of ['csv', 'json']) {
    const url = new URL(buildHistoryExportUrl(filters, format), 'https://katyusha.test')
    assert.equal(url.origin, 'https://katyusha.test')
    assert.equal(url.pathname, '/api/osmosis/history/export')
    const expectedParams = [...query, ['format', format]]
    assert.deepEqual([...url.searchParams], expectedParams)
    assert.deepEqual([...buildHistoryQueryParams(filters, { ...pagination, format })], expectedParams)
  }
  assert.throws(() => buildHistoryExportUrl(filters, 'xml'), RangeError)
  assert.throws(() => buildHistoryQueryParams(filters, { format: 'xml' }), RangeError)
})

test('T038 uses only safe 022 Alpha Dossier URLs supplied by the API', () => {
  for (const dossier_url of ['/results?source=all&alpha=AbC_123-4', '/results?source=all&alpha=alpha%20one']) {
    assert.equal(resolveDossierLink({ dossier_url }), dossier_url)
  }

  assert.equal(resolveDossierLink(null), null)
  assert.equal(resolveDossierLink({ alpha_id: 'AbC_123-4' }), null)
  for (const dossier_url of [
    '', null, undefined, 123,
    'https://example.com/results?source=all&alpha=abc',
    '//example.com/results?source=all&alpha=abc',
    'javascript:alert(1)',
    '/other?source=all&alpha=abc',
    '/results?source=pool&alpha=abc',
    '/results?alpha=abc&source=all',
    '/results?source=all&alpha=',
    '/results?source=all&alpha=abc&source=pool',
    '/results?source=all&alpha=abc#fragment',
    '/results?source=all&alpha=%ZZ',
    '/results?source=all&alpha=%FF',
  ]) {
    assert.equal(resolveDossierLink({ dossier_url }), null, String(dossier_url))
  }
})

test('T038 wires Osmosis endpoints through the shared API client and its export helpers', () => {
  const source = readFileSync(new URL('../src/features/osmosis/OsmosisAllocator.tsx', import.meta.url), 'utf8')
  assert.match(source, /import \{ api \} from ['"]\.\.\/\.\.\/lib\/api['"]/)
  assert.match(source, /const endpoint = ['"]\/osmosis['"]/)
  assert.match(source, /return endpoint \+ '\/' \+ resource \+ '\/' \+ encodeURIComponent\(id\)/)
  assert.doesNotMatch(source, /\bfetch\s*\(|\bapi\.(?:get|post|put)\s*(?:<[^>]+>)?\s*\(\s*['"]\/api\/osmosis\b/)

  for (const [endpoint, wire] of [
    ['GET /snapshots', /api\.get<[^>]+>\(endpoint \+ '\/snapshots'\)/],
    ['GET /snapshots/:id', /api\.get<Snapshot>\(route\('snapshots', savedId\)\)/],
    ['POST /snapshots/capture', /api\.post<Snapshot>\(\s*endpoint \+ '\/snapshots\/capture', \{ scope_key: scopeKey \}/],
    ['POST /snapshots/import', /api\.post<Snapshot>\(endpoint \+ '\/snapshots\/import', payload\)/],
    ['GET /policies', /const query = endpoint \+ '\/policies\?' \+ new URLSearchParams\(\{ scope_key: scope \}\)[\s\S]*?api\.get<Policy>\(query\)/],
    ['PUT /policies', /api\.put<Policy>\(endpoint \+ '\/policies', payload\)/],
    ['POST /plans/preview', /api\.post<Plan>\(endpoint \+ '\/plans\/preview', body\)/],
    ['GET /plans/:id', /api\.get<Plan>\(route\('plans', id\)\)/],
    ['POST /plans/:id/confirm', /api\.post<Job>\(route\('plans', review\.id\) \+ '\/confirm', payload\)/],
    ['GET /jobs', /api\.get<[^>]+>\(endpoint \+ '\/jobs\?' \+ query\)/],
    ['GET /jobs/:id', /api\.get<Job>\(route\('jobs', job\.id\)\)/],
    ['GET /history', /api\.get<[^>]+>\(endpoint \+ '\/history\?' \+ buildHistoryQueryParams\(filters, \{ limit: 50 \}\)\)/],
    ['GET /history (next page)', /api\.get<[^>]+>\(endpoint \+ '\/history\?' \+ buildHistoryQueryParams\(filters, \{ cursor, limit: 50 \}\)\)/],
  ]) {
    assert.match(source, wire, endpoint)
  }

  assert.match(source, /const endpoint = route\('jobs', job\.id\) \+ '\/' \+ action/)
  assert.match(source, /api\.post<Plan>\(endpoint\)/)
  assert.match(source, /api\.post<Job>\(endpoint\)/)
  for (const [action, gate] of [
    ['reconcile', 'canReconcileJob'],
    ['resume/preview', 'canPreviewResume'],
    ['rollback/preview', 'canPreviewRollback'],
    ['release-lock', 'canReleaseJobLock'],
  ]) {
    assert.ok(source.includes('!' + gate + "(job)} onClick={() => recover('" + action + "')}"), action)
  }

  assert.match(source, /canConfirmPlan\(plan, \{ activeLockJob, staleError: rejected \}\)/)
  assert.match(source, /setRejectedPlans\(previous => \(\{ \.\.\.previous, \[review\.id\]: 'SNAPSHOT_CHANGED' \}\)\)/)
  assert.match(source, /const payload = buildConfirmPayload\(review, crypto\.randomUUID\(\)\)\s+if \(!payload\) return/)
  assert.match(source, /href=\{buildHistoryExportUrl\(filters, 'csv'\)\} download/)
  assert.match(source, /href=\{buildHistoryExportUrl\(filters, 'json'\)\} download/)
  assert.match(source, /resolveDossierLink\(row\)/)
})

test('T038 mounts the named OsmosisAllocator export at /osmosis', () => {
  const app = readFileSync(new URL('../src/app/App.tsx', import.meta.url), 'utf8')
  const allocator = readFileSync(new URL('../src/features/osmosis/OsmosisAllocator.tsx', import.meta.url), 'utf8')
  assert.match(allocator, /export function OsmosisAllocator\(/)
  assert.match(app, /const OsmosisAllocator = lazy\(\(\) => import\(['"]\.\.\/features\/osmosis\/OsmosisAllocator['"]\)\.then\(m => \(\{ default: m\.OsmosisAllocator \}\)\)\)/)
  assert.match(app, /^\s*['"]\/osmosis['"]:\s*OsmosisAllocator,\s*$/m)
})
