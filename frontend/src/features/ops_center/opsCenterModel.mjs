import {
  describeRescueStatus, isUnexpired, normalizeBookmark, normalizeHistoryLimit, verifiedRescueLink,
} from '../rescue_tuner/rescueTunerModel.mjs'

const API_ROOT = '/api/ops-center'
const text = value => typeof value === 'string' ? value.trim() : ''
const regionCode = value => text(value).toUpperCase()
const record = value => value && typeof value === 'object' && !Array.isArray(value) ? value : {}
const count = value => Number.isSafeInteger(value) && value >= 0

export const OPS_CENTER_TABS = Object.freeze([
  Object.freeze({ id: 'jobs', label: 'Trung tâm tác vụ' }),
  Object.freeze({ id: 'overfit', label: 'Overfit và chế độ thị trường' }),
  Object.freeze({ id: 'knowledge', label: 'Tri thức và ROI' }),
  Object.freeze({ id: 'mcp-osmosis', label: 'MCP và Osmosis' }),
  Object.freeze({ id: 'history', label: 'Lịch sử' }),
  Object.freeze({ id: 'campaigns', label: 'Chiến dịch Regular' }),
])

export function resolveOpsCenterTab(segment) {
  return OPS_CENTER_TABS.find(tab => tab.id === text(segment).toLowerCase())?.id ?? 'jobs'
}

export function buildOpsCenterPath(tab, search = '') {
  const id = resolveOpsCenterTab(tab)
  const params = new URLSearchParams(search).toString()
  return '/ops-center' + (id === 'jobs' ? '' : '/' + id) + (params ? '?' + params : '')
}

export function parseOpsCenterLink(pathname) {
  const match = /^\/ops-center(?:\/([^/]+))?\/?$/.exec(pathname)
  try {
    return resolveOpsCenterTab(decodeURIComponent(match?.[1] ?? ''))
  } catch {
    return 'jobs'
  }
}

export function opsScopeKey(scope) {
  return JSON.stringify([scope.account, regionCode(scope.region), scope.verified])
}

export function isVerifiedOpsScope(scope) {
  return scope.verified === true && Boolean(text(scope.account)) && /^[A-Z0-9_]+$/.test(regionCode(scope.region))
}

export function resetOpsScope(previous, scope) {
  if (opsScopeKey(previous.scope) === opsScopeKey(scope)) return previous
  return { scope, results: {}, pendingApprovals: {}, selections: {}, bookmark: null, cursor: null, watermark: null }
}

function utcBound(value) {
  const match = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?Z$/.exec(text(value))
  if (!match || match[1].startsWith('0000-')) return ''
  const fraction = (match[2] ?? '').padEnd(6, '0')
  const millis = match[1] + '.' + fraction.slice(0, 3) + 'Z'
  const date = new Date(millis)
  return Number.isFinite(+date) && date.toISOString() === millis ? match[1] + '.' + fraction + 'Z' : ''
}

export const HISTORY_EVENT_TYPES = Object.freeze([
  'COMMAND_CALL', 'CORRECTION', 'CORRELATION_REQUESTED', 'CORRELATION_STATE', 'CORRELATION_THROTTLE',
  'COST_ROI_RECORDED', 'DISTILLED', 'JOB_TRANSITION', 'MCP_CALL', 'OSMOSIS_ORDER_PREVIEW',
  'OVERFIT_EVALUATED', 'PLAYBOOK_PUBLISHED', 'POLICY_CHANGED', 'SPC_PREVIEW',
])
export const HISTORY_STATUSES = Object.freeze([
  'CANCELLED', 'CLEARED', 'COMPLETE', 'COMPLETED', 'CONFLICT', 'DENIED', 'ERROR', 'EVIDENCE_PENDING',
  'FAILED', 'HOLD', 'INCOMPLETE', 'INVALID', 'OK', 'POLLING', 'POSTING', 'PROCESSING', 'QUEUED',
  'RECEIPT_KNOWN', 'RECONCILE_REQUIRED', 'REPLAY', 'RESERVED', 'VALID', 'WAITING',
])

export function normalizeHistoryFilters(filters) {
  const view = text(filters?.view).toLowerCase() === 'account' ? 'account' : ''
  const event_type = regionCode(filters?.event_type)
  const status = regionCode(filters?.status)
  return {
    region: view ? '' : regionCode(filters?.region), view,
    event_type: HISTORY_EVENT_TYPES.includes(event_type) ? event_type : '',
    status: HISTORY_STATUSES.includes(status) ? status : '',
    from: utcBound(filters?.from), to: utcBound(filters?.to),
  }
}

const filterParams = filters => new URLSearchParams(
  Object.entries(normalizeHistoryFilters(filters)).filter(([, value]) => value),
)

export function buildHistoryQueryParams(filters, limit, cursor) {
  const params = filterParams(filters)
  params.set('limit', String(normalizeHistoryLimit(limit)))
  const token = normalizeBookmark(cursor)
  if (token) params.set('cursor', token)
  return params
}

export function freezeHistoryBookmark(scope, filters, page, correction = null) {
  const normalized = normalizeHistoryFilters(filters)
  const watermark = normalizeBookmark(page.watermark)
  const cursor = normalizeBookmark(page.next_cursor)
  if (!isVerifiedOpsScope(scope) || (!normalized.view && normalized.region !== regionCode(scope.region))
      || !watermark || (page.next_cursor != null && !cursor)) return null
  return Object.freeze({
    scopeKey: opsScopeKey(scope), filters: Object.freeze(normalized), correction, cursor, watermark,
  })
}

export function resetHistoryBookmark(bookmark, scope, filters, correction = null) {
  return bookmark && bookmark.scopeKey === opsScopeKey(scope) && bookmark.correction === correction
    && filterParams(bookmark.filters).toString() === filterParams(filters).toString() ? bookmark : null
}

export function buildHistoryExportUrl(format, bookmark, scope, filters, correction) {
  const current = resetHistoryBookmark(bookmark, scope, filters, correction)
  if (!current || (format !== 'csv' && format !== 'json')) return null
  const params = filterParams(current.filters)
  params.set('format', format)
  params.set('watermark', current.watermark)
  return API_ROOT + '/exports/history?' + params
}

export function approvalBasis(job, scope) {
  const approval = job.approval
  return {
    account: scope.account, region: job.region, scope_key: job.scope_key, job_id: job.id,
    job_revision: job.revision, source_branch: job.source_branch, source_ref: job.source_ref, action: job.action,
    target_ref: job.target_ref, plan_revision: job.plan_revision, plan_hash: job.plan_hash,
    confirmation_id: approval?.confirmation_id ?? null, confirmation_hash: approval?.confirmation_hash ?? null,
    confirmed_at: approval?.confirmed_at ?? null, operation: approval?.allowed_operations ?? [],
    approved_send_cap: approval?.approved_send_cap ?? null, expires_at: approval?.expires_at ?? null,
  }
}

export function jobApprovalOperations(job) {
  if (job.operation_kind !== 'BRAIN' || !job.available_actions.includes('CONFIRM')) return []
  switch (job.status) {
    case 'QUEUED':
    case 'RESERVED':
      return job.budget.remaining > 0 ? ['DISPATCH', 'TRACK_RECEIPT', 'RECONCILE_READ'] : ['TRACK_RECEIPT', 'RECONCILE_READ']
    case 'RECEIPT_KNOWN':
    case 'POLLING':
      return ['TRACK_RECEIPT', 'RECONCILE_READ']
    case 'RECONCILE_REQUIRED':
      return ['RECONCILE_READ', 'TRACK_RECEIPT']
    default:
      return []
  }
}

export function buildJobApproval(job, draft, now = Date.now()) {
  const { operation, approved_send_cap, acknowledged_warning_ids } = draft
  const expires_at = utcBound(draft.expires_at)
  const allowed = jobApprovalOperations(job)
  if (!operation.length || new Set(operation).size !== operation.length || !operation.every(op => allowed.includes(op))
      || !isUnexpired(expires_at, now) || !count(approved_send_cap)
      || new Set(acknowledged_warning_ids).size !== acknowledged_warning_ids.length
      || acknowledged_warning_ids.some(id => !text(id) || /[\s\p{C}]/u.test(id))) return null
  if (operation.includes('DISPATCH')
    ? approved_send_cap !== 1 || job.budget.remaining < approved_send_cap
    : approved_send_cap !== 0) return null
  return { plan_revision: job.plan_revision, plan_hash: job.plan_hash, target_ref: job.target_ref,
    operation, approved_send_cap, expires_at, acknowledged_warning_ids }
}

export function jobBlockers(job, now = Date.now()) {
  const blockers = new Set(job.blockers ?? [])
  if (job.approval && (job.approval.status === 'EXPIRED' || !isUnexpired(job.approval.expires_at, now))) {
    blockers.add('CONFIRMATION_EXPIRED')
  }
  return [...blockers]
}

export function usableConfirmation(job, operation, now = Date.now()) {
  const approval = job.approval
  return approval?.status === 'RECORDED' && isUnexpired(approval.expires_at, now)
    && approval.allowed_operations.includes(operation) && Boolean(text(approval.confirmation_id))
    ? approval.confirmation_id : null
}

const sendAvailable = job => job.budget.remaining > 0 && job.approval?.approved_send_cap > 0

export function eligibleJobActions(job, now = Date.now()) {
  const blockers = jobBlockers(job, now)
  return job.available_actions.filter(action => {
    switch (action) {
      case 'CONFIRM':
        return jobApprovalOperations(job).length > 0
      case 'DISPATCH':
        if (job.operation_kind === 'LOCAL') {
          return blockers.every(reason => reason === 'CONFIRMATION_REQUIRED' || reason === 'SEND_CAP_EXHAUSTED')
        }
        return blockers.length === 0 && sendAvailable(job) && Boolean(usableConfirmation(job, 'DISPATCH', now))
      case 'TRACK_RECEIPT':
        return Boolean(sanitizeReceipt(job.receipt) && usableConfirmation(job, 'TRACK_RECEIPT', now))
          && blockers.every(reason => reason === 'SEND_CAP_EXHAUSTED')
      case 'CANCEL':
      case 'PAUSE_TRACKING':
      case 'RECONCILE':
        return true
      default:
        return false
    }
  })
}

const receiptSources = new Set(['MEMETIC', 'EVOLUTION', 'HEURISTICS', 'OSMOSIS', 'SUBMISSION_HUB', 'RESCUE_TUNER', 'STAGED_SIMULATION'])
const receiptStates = new Set(['QUEUED', 'RESERVED', 'POSTING', 'RECEIPT_KNOWN', 'POLLING', 'EVIDENCE_PENDING',
  'RECONCILE_REQUIRED', 'COMPLETED', 'FAILED', 'CANCELLED'])

export function sanitizeReceipt(receipt) {
  const { id, received_at, status, source } = record(receipt)
  // 027 exposes a receipt hash. Never render arbitrary identifiers or upstream response fields.
  if (typeof id !== 'string' || !/^[a-f0-9]{64}$/i.test(id) || !utcBound(received_at)
      || !receiptSources.has(source) || !receiptStates.has(status)) return null
  return { id, received_at, status, source }
}

export function latestReceipt(receipts) {
  return receipts.length ? sanitizeReceipt(receipts[receipts.length - 1]) : null
}

export function queueAggregate(page) {
  const { account_slot, account_waiting, retry_not_before, wait_seconds, hold_reason } = page
  return { account_slot, account_waiting, retry_not_before, wait_seconds, hold_reason }
}

export function scopedQueueItems(page, scope) {
  if (!isVerifiedOpsScope(scope)) return []
  // The API owns priority and enqueue sequence. Position may be null or skip hidden items.
  return page.items.filter(item => item.region === regionCode(scope.region))
}

export function queueClaimBlockers(page, item, job, scope, now = Date.now()) {
  if (!isVerifiedOpsScope(scope) || item.region !== regionCode(scope.region)) return ['SCOPE_CHANGED']
  const blockers = new Set()
  if (item.status !== 'QUEUED' || item.position === null || item.holds_slot) blockers.add('QUEUE_ITEM_NOT_WAITING')
  if (page.account_slot !== 'FREE') blockers.add('ACCOUNT_SLOT_' + page.account_slot)
  for (const wait of [page, item]) {
    if (wait.hold_reason) blockers.add(wait.hold_reason)
    else if (wait.wait_seconds === null) blockers.add('WAIT_UNVERIFIED')
    else if (wait.wait_seconds > 0 || isUnexpired(wait.retry_not_before, now)) blockers.add('RETRY_AFTER')
  }
  if (!job || job.id !== item.job_id || job.region !== item.region || job.status !== 'QUEUED') {
    blockers.add('LINKED_JOB_UNAVAILABLE')
  } else {
    for (const reason of jobBlockers(job, now)) {
      if (reason !== 'QUEUE_OWNED_DISPATCH') blockers.add(reason)
    }
    if (!usableConfirmation(job, 'DISPATCH', now)) blockers.add('CONFIRMATION_REQUIRED')
    if (job.budget.remaining <= 0) blockers.add('SEND_CAP_EXHAUSTED')
  }
  return [...blockers]
}

export function queueSettlementOptions(item, job, page) {
  if (!job || job.id !== item.job_id || job.region !== item.region
      || ['COMPLETED', 'FAILED', 'CANCELLED'].includes(item.status)) return []
  const options = []
  if (item.holds_slot) {
    if (item.status === 'RECONCILE_REQUIRED' && job.status === 'RECONCILE_REQUIRED') options.push('RECEIPT_RECOVERED')
    if (item.status === 'RESERVED' || item.status === 'RECONCILE_REQUIRED') options.push('NOT_ACQUIRED')
    if (sanitizeReceipt(job.receipt) && ['RECEIPT_KNOWN', 'POLLING', 'EVIDENCE_PENDING', 'COMPLETED'].includes(job.status)) {
      options.push('BRAIN_RELEASED')
    }
    options.push('TERMINAL_FAILED')
  }
  if ((item.holds_slot || item.status === 'QUEUED') && ['QUEUED', 'RESERVED'].includes(job.status)
      && job.budget.used === 0 && job.receipt === null) options.push('CANCELLED_UNSENT')
  if (page.hold_reason === 'RETRY_AFTER_UNVERIFIED') options.push('THROTTLE_VERIFIED')
  return options
}

export function formatEvidenceValue(value, unit) {
  const available = typeof value === 'number' && Number.isFinite(value)
    || typeof value === 'string' && Boolean(value.trim()) || typeof value === 'boolean'
  return available ? String(value) + (unit ? ' ' + unit : '') : '—'
}

export function describeMetric(metric) {
  return { text: formatEvidenceValue(metric.value, metric.unit), status: metric.status, reason: metric.reason }
}

export function describeCost(metric) {
  // Monetary decimal strings carry precision and their source unit verbatim.
  return describeMetric(metric)
}

export function describePbo(result) {
  return {
    text: formatEvidenceValue(result.value), status: result.verdict, reason: result.reason,
    estimate: result.estimate || result.mode === 'SAMPLED', sampledPairs: result.sampled_pairs ?? null,
    possibleSplits: result.possible_splits, evaluatedSplits: result.evaluated_splits,
  }
}

const statuses = {
  FREE: ['Suất trống', 'ok'], HELD: ['Đang giữ suất', 'warn'], HOLD: ['Đang giữ', 'warn'],
  QUEUED: ['Đang xếp hàng', 'muted'], POSTING: ['Đang gửi', 'warn'], RECEIPT_KNOWN: ['Đã ghi biên nhận', 'ok'],
  POLLING: ['Đang theo dõi', 'warn'], PROCESSING: ['Đang xử lý', 'warn'], EVIDENCE_PENDING: ['Chờ bằng chứng', 'warn'],
  RECONCILE_REQUIRED: ['Cần đối soát', 'warn'], RECORDED: ['Đã ghi nhận', 'ok'], UNDEFINED: ['Không xác định', 'warn'],
  DENIED: ['Bị từ chối', 'error'], INVALID: ['Không hợp lệ', 'error'],
}

export function describeOpsStatus(status) {
  if (!Object.prototype.hasOwnProperty.call(statuses, status)) return describeRescueStatus(status)
  const [label, tone] = statuses[status]
  return { label: status + ' · ' + label, tone }
}

export function verifiedOpsLinks(links, recordedScope, currentScope, alphaId) {
  if (!isVerifiedOpsScope(currentScope) || opsScopeKey(recordedScope) !== opsScopeKey(currentScope)) {
    return { dossier: null, osmosis: null, link_reasons: { dossier: 'SCOPE_CHANGED', osmosis: 'SCOPE_CHANGED' } }
  }
  const link_reasons = {}
  const dossier = verifiedRescueLink(links.dossier_url, 'dossier', alphaId)
  const key = /^(?<region>[A-Z0-9_]+)\/D(?:0|[1-9][0-9]*)$/.exec(links.osmosis_scope_key ?? '')
  const osmosis = links.osmosis_url === '/osmosis' && key?.groups?.region === regionCode(currentScope.region) ? '/osmosis' : null
  if (!dossier || links.link_reasons.dossier) {
    link_reasons.dossier = links.link_reasons.dossier || (links.dossier_url ? 'INVALID_DOSSIER_URL' : 'ALPHA_UNAUTHORIZED_OR_UNVERIFIED')
  }
  if (!osmosis || links.link_reasons.osmosis) {
    link_reasons.osmosis = links.link_reasons.osmosis || (links.osmosis_url ? 'INVALID_OSMOSIS_SCOPE' : 'TARGET_UNAUTHORIZED_OR_UNVERIFIED')
  }
  return {
    dossier: dossier && !link_reasons.dossier ? { href: dossier } : null,
    osmosis: osmosis && !link_reasons.osmosis ? { href: osmosis, scopeKey: key[0] } : null,
    link_reasons,
  }
}

export class OpsApiError extends Error {
  constructor(status, code, message, details = {}) {
    super(message)
    this.name = 'OpsApiError'
    this.status = status
    this.code = code
    this.details = details
  }
}

function responseError(status, data) {
  const { code, message, details } = record(record(data).error)
  if (typeof code !== 'string' || !/^[A-Z_]+$/.test(code) || !text(message)) {
    return new OpsApiError(status, 'HTTP_ERROR', 'Yêu cầu Ops Center thất bại (HTTP ' + status + ').')
  }
  const input = record(details)
  const safe = {}
  for (const name of ['current_revision', 'wait_seconds', 'account_waiting']) {
    if (input[name] === null || count(input[name])) safe[name] = input[name]
  }
  for (const name of ['retry_not_before', 'hold_reason', 'field']) {
    if (input[name] === null || typeof input[name] === 'string') safe[name] = input[name]
  }
  if ([null, 'FREE', 'HELD', 'UNKNOWN'].includes(input.account_slot)) safe.account_slot = input.account_slot
  if (input.issues === null) safe.issues = null
  if (Array.isArray(input.issues)) safe.issues = input.issues.flatMap(issue => {
    const { location, type } = record(issue)
    return typeof type === 'string' && Array.isArray(location)
        && location.every(part => ['query', 'body', 'path', 'header', 'cookie'].includes(part)) ? [{ location, type }] : []
  })
  return new OpsApiError(status, code, message, safe)
}

function apiUrl(route, params, query) {
  if (!/^\/(?:[a-z-]+|\{[a-z_]+\})(?:\/(?:[a-z-]+|\{[a-z_]+\}))*$/.test(route)) {
    throw new TypeError('Invalid Ops Center endpoint')
  }
  const pathname = route.replace(/\{([a-z_]+)\}/g, (_, key) => {
    const value = params?.[key]
    if (typeof value !== 'string' || !value.trim() || value === '.' || value === '..') throw new TypeError('Invalid path parameter')
    return encodeURIComponent(value)
  })
  const search = new URLSearchParams()
  const entries = query instanceof URLSearchParams ? query.entries() : Object.entries(query ?? {})
  for (const [key, value] of entries) {
    if (value != null && value !== '') search.append(key, String(value))
  }
  const serialized = search.toString()
  return API_ROOT + pathname + (serialized ? '?' + serialized : '')
}

export function createOpsClient(fetcher = (...args) => globalThis.fetch(...args)) {
  async function request(method, route, options = {}, body) {
    const url = apiUrl(route, options.params, options.query)
    const headers = { Accept: route === '/mcp/rpc' ? 'application/json, text/event-stream' : 'application/json',
      'Cache-Control': 'no-store' }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    let response
    let raw
    try {
      response = await fetcher(url, { method, headers, cache: 'no-store', redirect: 'error',
        signal: options.signal, body: body === undefined ? undefined : JSON.stringify(body) })
      raw = await response.text()
    } catch (error) {
      if (options.signal?.aborted) throw error
      throw new OpsApiError(undefined, 'NETWORK_ERROR', 'Không nhận được phản hồi từ Ops Center.')
    }
    let data
    try {
      if (raw) data = JSON.parse(raw)
    } catch {
      // The fallback below never exposes a non-JSON response body.
    }
    if (!response.ok) throw responseError(response.status, data)
    if (route === '/mcp/rpc' && response.status === 202 && !raw) return undefined
    if (data === undefined) throw new OpsApiError(response.status, 'INVALID_RESPONSE', 'Phản hồi Ops Center không hợp lệ.')
    return data
  }

  return {
    get: (route, options) => request('GET', route, options),
    post: (route, body, options) => request('POST', route, options, body),
    patch: (route, body, options) => request('PATCH', route, options, body),
  }
}

export const opsClient = createOpsClient()

export function opsCommand(scope, expected_revision = 0, requestId, cryptoProvider = globalThis.crypto) {
  return { region: regionCode(scope.region), expected_revision, request_id: requestId ?? cryptoProvider.randomUUID() }
}
