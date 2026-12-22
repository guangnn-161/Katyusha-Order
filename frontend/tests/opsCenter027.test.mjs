import test from 'node:test'
import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'
import {
  OPS_CENTER_TABS, resolveOpsCenterTab, buildOpsCenterPath, parseOpsCenterLink, resetOpsScope,
  approvalBasis, buildJobApproval, eligibleJobActions, jobBlockers, sanitizeReceipt, latestReceipt,
  queueAggregate, scopedQueueItems, queueClaimBlockers, queueSettlementOptions,
  formatEvidenceValue, describeMetric, describeCost, describePbo, describeOpsStatus,
  buildHistoryQueryParams, freezeHistoryBookmark, resetHistoryBookmark, buildHistoryExportUrl,
  verifiedOpsLinks, createOpsClient, opsCommand,
} from '../src/features/ops_center/opsCenterModel.mjs'

const scope = { account: 'desk-a', region: 'USA', verified: true }
const otherScope = { ...scope, account: 'desk-b' }
const cutoff = '2026-12-17T12:00:00.000000Z'
const now = Date.parse(cutoff)
const expires = '2026-12-17T13:00:00.000000Z'
const links = { dossier_url: '/results?source=all&alpha=A%2B%26B', osmosis_url: '/osmosis',
  osmosis_scope_key: 'USA/D1', link_reasons: {} }
const receipt = { id: 'a'.repeat(64), received_at: cutoff, source: 'MEMETIC', status: 'RECEIPT_KNOWN' }
const approval = { confirmation_id: 'confirmation', confirmation_hash: 'hash', confirmed_at: cutoff,
  expires_at: expires, approved_send_cap: 1, allowed_operations: ['DISPATCH'], status: 'RECORDED', reason: null }
const job = {
  id: 'job', region: 'USA', scope_key: 'USA/D1', status: 'QUEUED', revision: 3, source_branch: 'MEMETIC',
  source_ref: 'source-1', action: 'CHECK_CORRELATION', operation_kind: 'BRAIN', target_ref: 'A+&B',
  plan_revision: 9, plan_hash: 'complete-plan-hash', approval, budget: { cap: 1, used: 0, remaining: 1 },
  available_actions: ['CONFIRM', 'DISPATCH', 'CANCEL'], blockers: [], receipt: null, evidence: {},
}
const item = {
  id: 'item', job_id: job.id, region: 'USA', alpha_id: 'A+&B', check_kind: 'SELF', status: 'QUEUED',
  priority: 2, position: 2, holds_slot: false, wait_seconds: 0, retry_not_before: null, hold_reason: null,
}
const queue = { account_slot: 'FREE', account_waiting: 3, retry_not_before: null, wait_seconds: 0,
  hold_reason: null, items: [item] }
const filters = { region: ' usa ', event_type: 'job_transition', status: 'queued', from: '2026-12-01T00:00:00Z', to: cutoff }
const cursor = Buffer.from('next page').toString('base64url')
const watermark = Buffer.from('frozen cutoff').toString('base64url')

test('all Ops Center tabs round-trip through canonical URLs; invalid tabs fall back to Jobs', () => {
  const ids = ['jobs', 'overfit', 'knowledge', 'mcp-osmosis', 'history', 'campaigns']
  assert.deepEqual(OPS_CENTER_TABS.map(tab => tab.id), ids)
  for (const tab of ids) {
    assert.equal(resolveOpsCenterTab(' ' + tab.toUpperCase() + ' '), tab)
    assert.equal(parseOpsCenterLink('/ops-center/' + tab.toUpperCase() + '/'), tab)
    assert.equal(parseOpsCenterLink(buildOpsCenterPath(tab).split('?')[0]), tab)
  }
  assert.equal(parseOpsCenterLink('/ops-center/%6Fverfit'), 'overfit')
  for (const path of ['/ops-center', '/ops-center/unknown', '/ops-center/%ZZ', '/ops-center/overfit/extra']) {
    assert.equal(parseOpsCenterLink(path), 'jobs')
  }
  assert.equal(resolveOpsCenterTab(), 'jobs')
  assert.equal(buildOpsCenterPath('jobs'), '/ops-center')
  assert.equal(buildOpsCenterPath('history', '?status=QUEUED'), '/ops-center/history?status=QUEUED')
})

test('account, region or verification changes clear results, approvals, selections and history state', () => {
  const bookmark = freezeHistoryBookmark(scope, filters, { next_cursor: cursor, watermark })
  const previous = { scope, results: { job }, pendingApprovals: { approval }, selections: { jobs: job.id },
    bookmark, cursor, watermark }
  assert.equal(resetOpsScope(previous, { ...scope, region: ' usa ' }), previous)
  for (const next of [otherScope, { ...scope, region: 'EUR' }, { ...scope, verified: false }]) {
    assert.deepEqual(resetOpsScope(previous, next), {
      scope: next, results: {}, pendingApprovals: {}, selections: {}, bookmark: null, cursor: null, watermark: null,
    })
  }
})

test('approval display preserves the exact scope, action, target, revisions, full hashes and recorded limits', () => {
  assert.deepEqual(approvalBasis(job, scope), {
    account: 'desk-a', region: 'USA', scope_key: 'USA/D1', job_id: 'job', job_revision: 3, source_branch: 'MEMETIC',
    source_ref: 'source-1', action: 'CHECK_CORRELATION', target_ref: 'A+&B', plan_revision: 9, plan_hash: 'complete-plan-hash',
    confirmation_id: 'confirmation', confirmation_hash: 'hash', confirmed_at: cutoff,
    operation: ['DISPATCH'], approved_send_cap: 1, expires_at: expires,
  })
  assert.equal(approvalBasis({ ...job, approval: null }, scope).approved_send_cap, null)
  assert.equal(approvalBasis({ ...job, approval: null }, scope).expires_at, null)
})

test('confirmation uses the saved plan and target verbatim, with explicit operations, expiry and warning IDs', () => {
  const input = { operation: ['DISPATCH'], approved_send_cap: 1, expires_at: expires, acknowledged_warning_ids: ['W-1'] }
  assert.deepEqual(buildJobApproval(job, input, now), { ...input, plan_revision: 9, plan_hash: job.plan_hash, target_ref: job.target_ref })
  for (const patch of [{ operation: [] }, { operation: ['DISPATCH', 'DISPATCH'] }, { approved_send_cap: 2 },
    { approved_send_cap: 0 }, { expires_at: cutoff }, { expires_at: 'not UTC' }, { acknowledged_warning_ids: ['W-1', 'W-1'] }]) {
    assert.equal(buildJobApproval(job, { ...input, ...patch }, now), null)
  }
  assert.equal(buildJobApproval({ ...job, status: 'POLLING' }, input, now), null)
  assert.equal(buildJobApproval(job, { ...input, operation: ['TRACK_RECEIPT'] }, now), null)
  assert.equal(buildJobApproval(job, { ...input, operation: ['TRACK_RECEIPT'], approved_send_cap: 0 }, now).approved_send_cap, 0)
})

test('eligible job actions combine server availability, confirmation, budget, and action-specific blockers', () => {
  assert.deepEqual(eligibleJobActions(job, now), ['CONFIRM', 'DISPATCH', 'CANCEL'])
  assert.deepEqual(eligibleJobActions({ ...job, approval: null }, now), ['CONFIRM', 'CANCEL'])
  assert.deepEqual(eligibleJobActions(job, Date.parse(expires)), ['CONFIRM', 'CANCEL'])
  for (const blocker of ['QUEUE_OWNED_DISPATCH', 'PREFLIGHT_BLOCKED', 'BASIS_CHANGED', 'SEND_CAP_EXHAUSTED']) {
    assert.deepEqual(eligibleJobActions({ ...job, blockers: [blocker] }, now), ['CONFIRM', 'CANCEL'])
  }
  assert.deepEqual(eligibleJobActions({ ...job, budget: { cap: 1, used: 1, remaining: 0 } }, now), ['CONFIRM', 'CANCEL'])
  assert.deepEqual(eligibleJobActions({ ...job, operation_kind: 'LOCAL', approval: null,
    blockers: ['CONFIRMATION_REQUIRED', 'SEND_CAP_EXHAUSTED'] }, now), ['DISPATCH', 'CANCEL'])
  const tracking = { ...job, status: 'RECEIPT_KNOWN', receipt, available_actions: ['TRACK_RECEIPT', 'PAUSE_TRACKING'],
    approval: { ...approval, allowed_operations: ['TRACK_RECEIPT'] } }
  assert.deepEqual(eligibleJobActions(tracking, now), tracking.available_actions)
  assert.deepEqual(eligibleJobActions({ ...tracking, receipt: null }, now), ['PAUSE_TRACKING'])
  assert.deepEqual(eligibleJobActions({ ...tracking, approval }, now), ['PAUSE_TRACKING'])
  assert.deepEqual(eligibleJobActions({ ...job, status: 'RECONCILE_REQUIRED', approval: null,
    available_actions: ['CONFIRM', 'RECONCILE', 'PAUSE_TRACKING'], blockers: ['RECONCILE_REQUIRED'] }, now),
  ['CONFIRM', 'RECONCILE', 'PAUSE_TRACKING'])
  assert.deepEqual(eligibleJobActions({ ...job, available_actions: [] }, now), [])
  assert.deepEqual(jobBlockers({ ...job, blockers: ['A', 'A', 'B'] }, Date.parse(expires)), ['A', 'B', 'CONFIRMATION_EXPIRED'])
  assert.deepEqual(jobBlockers({ ...job, blockers: null }, now), [])
})

test('receipt projection has four public fields and suppresses raw locations, credentials and malformed metadata', () => {
  const unsafe = { ...receipt, location: 'https://brain.example/secret?token=abc', authorization: 'Bearer secret' }
  assert.deepEqual(sanitizeReceipt(unsafe), receipt)
  assert.equal(sanitizeReceipt(null), null)
  for (const patch of [{ id: unsafe.location }, { id: 'token=abc' }, { source: 'Bearer secret' }, { received_at: unsafe.location }]) {
    assert.equal(sanitizeReceipt({ ...receipt, ...patch }), null)
  }
  assert.equal(latestReceipt([]), null)
  assert.deepEqual(latestReceipt([{ ...receipt, id: 'b'.repeat(64) }, unsafe]), receipt)
})

test('queue aggregate exposes only allowed account fields and scoped rows retain server priority/FIFO order', () => {
  const held = { ...queue, account_slot: 'HELD', wait_seconds: null, retry_not_before: expires,
    hold_reason: 'RETRY_AFTER_UNVERIFIED', owner_id: 'hidden', alpha_id: 'hidden' }
  assert.deepEqual(queueAggregate(held), { account_slot: 'HELD', account_waiting: 3, retry_not_before: expires,
    wait_seconds: null, hold_reason: 'RETRY_AFTER_UNVERIFIED' })
  assert.equal(queueAggregate(queue).wait_seconds, 0)
  const samePriority = { ...item, position: 4, id: 'later' }
  const settled = { ...item, position: null, id: 'settled', status: 'COMPLETED' }
  assert.deepEqual(scopedQueueItems({ ...held, items: [item, { ...item, region: 'EUR', id: 'hidden' }, samePriority, settled] }, scope),
    [item, samePriority, settled])
  assert.deepEqual(scopedQueueItems(queue, { ...scope, verified: false }), [])
})

test('queue claim requires the selected item’s linked confirmation, free slot, and known clear wait', () => {
  const blockers = (page, row, linked) => queueClaimBlockers(page, row, linked, scope, now)
  const queued = { ...job, blockers: ['QUEUE_OWNED_DISPATCH'] }
  assert.deepEqual(blockers(queue, item, queued), [])
  assert.ok(blockers(queue, { ...item, position: null }, queued).includes('QUEUE_ITEM_NOT_WAITING'))
  assert.ok(blockers(queue, item, { ...queued, id: 'other' }).includes('LINKED_JOB_UNAVAILABLE'))
  assert.ok(blockers(queue, item, { ...queued, approval: null }).includes('CONFIRMATION_REQUIRED'))
  assert.ok(blockers(queue, item, { ...queued, blockers: ['BASIS_CHANGED'] }).includes('BASIS_CHANGED'))
  assert.ok(blockers(queue, item, { ...queued, budget: { remaining: 0 } }).includes('SEND_CAP_EXHAUSTED'))
  assert.deepEqual(blockers({ ...queue, account_slot: 'HELD', wait_seconds: null, hold_reason: 'RETRY_AFTER_UNVERIFIED' },
    item, queued), ['ACCOUNT_SLOT_HELD', 'RETRY_AFTER_UNVERIFIED'])
  assert.ok(blockers({ ...queue, retry_not_before: expires, wait_seconds: 0 }, item, queued).includes('RETRY_AFTER'))
  assert.ok(blockers(queue, { ...item, wait_seconds: 60, hold_reason: 'RETRY_AFTER' }, queued).includes('RETRY_AFTER'))
  assert.ok(blockers(queue, { ...item, region: 'EUR' }, queued).includes('SCOPE_CHANGED'))
  assert.deepEqual(queueSettlementOptions(item, queued, queue), ['CANCELLED_UNSENT'])
  assert.deepEqual(queueSettlementOptions({ ...item, status: 'RECONCILE_REQUIRED', holds_slot: true },
    { ...queued, status: 'RECONCILE_REQUIRED' }, { ...queue, hold_reason: 'RETRY_AFTER_UNVERIFIED' }),
  ['RECEIPT_RECOVERED', 'NOT_ACQUIRED', 'TERMINAL_FAILED', 'THROTTLE_VERIFIED'])
  assert.deepEqual(queueSettlementOptions({ ...item, status: 'COMPLETED' }, queued, queue), [])
})

test('nullable evidence keeps unknown values distinct from zero, incomplete metrics and missing cost', () => {
  assert.equal(formatEvidenceValue(null), '—')
  assert.equal(formatEvidenceValue(0), '0')
  assert.equal(formatEvidenceValue(false), 'false')
  assert.deepEqual(describeMetric({ value: null, status: 'INCOMPLETE', reason: 'NO_GRID', unit: 'ratio' }),
    { text: '—', status: 'INCOMPLETE', reason: 'NO_GRID' })
  assert.deepEqual(describeMetric({ value: 0, status: 'OK', reason: null, unit: 's' }),
    { text: '0 s', status: 'OK', reason: null })
  assert.deepEqual(describeCost({ value: null, status: 'MISSING', reason: 'MISSING_USAGE_COST', unit: 'USD' }),
    { text: '—', status: 'MISSING', reason: 'MISSING_USAGE_COST' })
  assert.equal(describeCost({ value: '0.000000', status: 'OK', reason: null, unit: 'USD' }).text, '0.000000 USD')
  assert.equal(describeOpsStatus('BLOCKED').tone, 'error')
  assert.equal(describeOpsStatus('INCOMPLETE').tone, 'warn')
})

test('PBO sampled estimates stay labelled with measured coverage and preserve null', () => {
  const sampled = { value: 0, verdict: 'PASS', reason: null, mode: 'SAMPLED', estimate: true,
    sampled_pairs: 100, possible_splits: 924, evaluated_splits: 200 }
  assert.deepEqual(describePbo(sampled), { text: '0', status: 'PASS', reason: null, estimate: true,
    sampledPairs: 100, possibleSplits: 924, evaluatedSplits: 200 })
  assert.equal(describePbo({ ...sampled, mode: 'EXACT', estimate: false }).estimate, false)
  assert.equal(describePbo({ ...sampled, value: null, verdict: 'INCOMPLETE' }).text, '—')
})

test('history queries and exports bind identical normalized filters and the original watermark', () => {
  const bookmark = freezeHistoryBookmark(scope, filters, { next_cursor: cursor, watermark })
  const paging = Object.fromEntries(buildHistoryQueryParams(filters, 25, bookmark.cursor))
  const { limit, cursor: sentCursor, ...normalized } = paging
  assert.equal(limit, '25')
  assert.equal(sentCursor, cursor)
  assert.deepEqual(normalized, { region: 'USA', event_type: 'JOB_TRANSITION', status: 'QUEUED',
    from: '2026-12-01T00:00:00.000000Z', to: cutoff })
  for (const format of ['csv', 'json']) {
    const url = new URL(buildHistoryExportUrl(format, bookmark, scope, filters), 'http://localhost')
    assert.equal(url.pathname, '/api/ops-center/exports/history')
    assert.deepEqual(Object.fromEntries(url.searchParams), { ...normalized, format, watermark })
  }
  const account = freezeHistoryBookmark(scope, { view: 'account' }, { next_cursor: null, watermark })
  assert.equal(buildHistoryExportUrl('json', account, scope, { view: 'account' }),
    '/api/ops-center/exports/history?view=account&format=json&watermark=' + watermark)
  assert.equal(freezeHistoryBookmark(scope, { ...filters, region: 'EUR' }, { watermark }), null)
  assert.equal(freezeHistoryBookmark(scope, filters, { watermark: 'non/canonical' }), null)
  assert.equal(freezeHistoryBookmark(scope, filters, { watermark, next_cursor: 'AB' }), null)
  assert.equal(buildHistoryQueryParams({ from: '2026-02-30T00:00:00Z' }).has('from'), false)
})

test('history bookmark is invalidated by every filter, scope or correction change', () => {
  const previous = freezeHistoryBookmark(scope, filters, { next_cursor: cursor, watermark })
  assert.equal(resetHistoryBookmark(previous, scope, { ...filters, region: 'USA', status: 'QUEUED' }), previous)
  for (const key of Object.keys(filters)) {
    const changed = { ...filters, [key]: '' }
    assert.equal(resetHistoryBookmark(previous, scope, changed), null, key)
    assert.equal(buildHistoryExportUrl('csv', previous, scope, changed), null, key)
  }
  assert.equal(resetHistoryBookmark(previous, otherScope, filters), null)
  assert.equal(resetHistoryBookmark(previous, { ...scope, region: 'EUR' }, filters), null)
  assert.equal(resetHistoryBookmark(previous, scope, filters, 'new-correction'), null)
  assert.equal(buildHistoryExportUrl('json', previous, scope, filters, 'new-correction'), null)
  assert.equal(buildHistoryExportUrl('xml', previous, scope, filters), null)
})

test('022 Dossier and 023 Osmosis targets are available only with verified current scope and exact routes', () => {
  const actions = () => verifiedOpsLinks(links, scope, scope, 'A+&B')
  assert.deepEqual(actions(), {
    dossier: { href: links.dossier_url }, osmosis: { href: '/osmosis', scopeKey: 'USA/D1' }, link_reasons: {},
  })
  for (const current of [otherScope, { ...scope, region: 'EUR' }, { ...scope, verified: false }]) {
    assert.deepEqual(verifiedOpsLinks(links, scope, current), {
      dossier: null, osmosis: null, link_reasons: { dossier: 'SCOPE_CHANGED', osmosis: 'SCOPE_CHANGED' },
    })
  }
  for (const url of ['https://other.test' + links.dossier_url, links.dossier_url + '&alpha=second',
    '/results?source=all&alpha=%00', '/results?source=all&alpha=%FF']) {
    assert.equal(verifiedOpsLinks({ ...links, dossier_url: url }, scope, scope).link_reasons.dossier, 'INVALID_DOSSIER_URL')
  }
  assert.equal(verifiedOpsLinks(links, scope, scope, 'different').dossier, null)
  for (const key of ['EUR/D1', 'USA/D01', null]) {
    assert.equal(verifiedOpsLinks({ ...links, osmosis_scope_key: key }, scope, scope).osmosis, null)
  }
  assert.equal(verifiedOpsLinks({ ...links, osmosis_url: '/osmosis?scope=EUR%2FD1' }, scope, scope).osmosis, null)
  const missing = { ...links, dossier_url: null, osmosis_url: null, osmosis_scope_key: null,
    link_reasons: { dossier: 'ALPHA_UNAUTHORIZED_OR_UNVERIFIED', osmosis: 'TARGET_MISSING' } }
  assert.deepEqual(verifiedOpsLinks(missing, scope, scope), { dossier: null, osmosis: null, link_reasons: missing.link_reasons })
})

test('local client encodes route parameters, uses no-store and sends only the exact command body', async () => {
  const seen = []
  const client = createOpsClient(async (url, init) => {
    seen.push({ url, init })
    return new Response(JSON.stringify({ brain_calls: 0, id: 'item' }))
  })
  const signal = new AbortController().signal
  await client.get('/correlation-queue/{queue_id}', { params: { queue_id: 'item /?' }, query: { region: 'USA' }, signal })
  const command = opsCommand(scope, 3, undefined, webcrypto)
  assert.match(command.request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i)
  assert.notEqual(command.request_id, opsCommand(scope, 3, undefined, webcrypto).request_id)
  assert.deepEqual(opsCommand(scope, 1, command.request_id), { region: 'USA', expected_revision: 1, request_id: command.request_id })
  await client.post('/correlation-queue/claim-next', { ...command, candidate_id: 'item', confirmation_id: 'approval' })
  assert.equal(seen[0].url, '/api/ops-center/correlation-queue/item%20%2F%3F?region=USA')
  assert.equal(seen[0].init.signal, signal)
  assert.equal(seen[1].url, '/api/ops-center/correlation-queue/claim-next')
  assert.deepEqual(JSON.parse(seen[1].init.body), { ...command, candidate_id: 'item', confirmation_id: 'approval' })
  for (const { init } of seen) {
    assert.equal(init.cache, 'no-store')
    assert.equal(new Headers(init.headers).get('Cache-Control'), 'no-store')
    assert.equal(init.redirect, 'error')
  }
  await assert.rejects(client.get('/jobs/{job_id}', { params: { job_id: '..' }, query: { region: 'USA' } }), TypeError)
})

test('client retains typed conflict details for the UI and normalizes malformed and network errors', async () => {
  const failure = { error: { code: 'THROTTLED', message: 'On hold', details: {
    wait_seconds: null, account_slot: 'HELD', hold_reason: 'RETRY_AFTER_UNVERIFIED', hidden_owner: 'secret',
  } } }
  const throttle = createOpsClient(async () => new Response(JSON.stringify(failure), { status: 409 }))
  await assert.rejects(throttle.get('/policy'), { status: 409, code: 'THROTTLED', message: 'On hold',
    details: { wait_seconds: null, account_slot: 'HELD', hold_reason: 'RETRY_AFTER_UNVERIFIED' } })
  const malformed = createOpsClient(async () => new Response('<html>private server error</html>', { status: 500 }))
  await assert.rejects(malformed.get('/policy'), { status: 500, code: 'HTTP_ERROR', details: {} })
  const offline = createOpsClient(async () => { throw new Error('private network details') })
  await assert.rejects(offline.get('/policy'), { code: 'NETWORK_ERROR', details: {} })
})
