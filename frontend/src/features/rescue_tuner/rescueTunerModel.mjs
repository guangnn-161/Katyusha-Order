export const RESCUE_TUNER_TABS = Object.freeze([
  Object.freeze({ id: 'clinic', label: 'Phòng khám Alpha' }),
  Object.freeze({ id: 'combo', label: 'Tổ hợp' }),
  Object.freeze({ id: 'settings', label: 'Tối ưu settings' }),
  Object.freeze({ id: 'robustness', label: 'Kiểm định độ bền' }),
  Object.freeze({ id: 'history', label: 'Lịch sử' }),
])

export const HISTORY_EVENT_TYPES = Object.freeze([
  'POLICY_CHANGED', 'CLINIC_SCAN', 'COMBO_PLAN', 'SETTINGS_PREVIEW', 'ROBUSTNESS_PREVIEW',
  'SETTINGS_CREATED', 'ROBUSTNESS_CREATED', 'CONFIRMED', 'STEP_STARTED', 'INTERRUPTED', 'RESUMED',
  'RETRY_ADMITTED', 'CLOSED', 'ATTEMPT_RESERVED', 'ATTEMPT_SENT', 'ATTEMPT_RESULT', 'HANDOFF_RECORDED', 'CORRECTION',
])
export const HISTORY_STATUSES = Object.freeze([
  'OK', 'COMPLETE', 'INCOMPLETE', 'DRAFT', 'CONFIRMED', 'RUNNING', 'PAUSED', 'NEEDS_RECONCILE',
  'SEALED', 'CANCELLED', 'RESERVED', 'SENT', 'COMPLETED', 'FAILED', 'ELIGIBLE', 'NEEDS_SIMULATION',
])

const text = value => typeof value === 'string' ? value.trim() : ''
const regionCode = value => text(value).toUpperCase()
const count = value => Number.isSafeInteger(value) && value >= 0

export function resolveRescueTunerTab(segment) {
  return RESCUE_TUNER_TABS.find(({ id }) => id === text(segment).toLowerCase())?.id ?? 'clinic'
}

export function buildRescueTunerPath(tab, search = '') {
  const id = resolveRescueTunerTab(tab)
  const params = new URLSearchParams(search).toString()
  return '/rescue-tuner' + (id === 'clinic' ? '' : '/' + id) + (params ? '?' + params : '')
}

function utcBound(value) {
  const match = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?Z$/.exec(text(value))
  if (!match || match[1].startsWith('0000-')) return ''
  const fractional = (match[2] ?? '').padEnd(6, '0')
  const millis = match[1] + '.' + fractional.slice(0, 3) + 'Z'
  const parsed = new Date(millis)
  return Number.isFinite(parsed.getTime()) && parsed.toISOString() === millis
    ? match[1] + '.' + fractional + 'Z' : ''
}

export function normalizeHistoryFilters(filters) {
  const event_type = text(filters?.event_type).toUpperCase()
  const status = text(filters?.status).toUpperCase()
  return {
    region: regionCode(filters?.region),
    event_type: HISTORY_EVENT_TYPES.includes(event_type) ? event_type : '',
    status: HISTORY_STATUSES.includes(status) ? status : '',
    from: utcBound(filters?.from),
    to: utcBound(filters?.to),
  }
}

export function normalizeBookmark(value) {
  if (typeof value !== 'string' || value.length > 2048 || !/^[A-Za-z0-9_-]+$/.test(value)) return null
  const remainder = value.length % 4
  const last = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'.indexOf(value[value.length - 1])
  if (remainder === 1 || (remainder === 2 && last % 16) || (remainder === 3 && last % 4)) return null
  return value
}

export function normalizeHistoryLimit(value) {
  const limit = typeof value === 'number' ? value : /^\d+$/.test(text(value)) ? Number(value) : NaN
  return Number.isInteger(limit) && limit >= 1 && limit <= 200 ? limit : 50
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

export function buildHistoryBookmarkParams(filters, limit, cursor, watermark) {
  const params = buildHistoryQueryParams(filters, limit, cursor)
  const token = normalizeBookmark(watermark)
  if (token && params.has('cursor')) params.set('watermark', token)
  return params
}

export function buildHistoryExportUrl(format, filters, watermark) {
  const token = normalizeBookmark(watermark)
  const params = filterParams(filters)
  if (!params.has('region') || !token || (format !== 'csv' && format !== 'json')) return null
  params.set('format', format)
  params.set('watermark', token)
  return '/api/rescue-tuner/exports/history?' + params
}

export function parseRescueTunerLink(pathname, search = '') {
  const match = /^\/rescue-tuner(?:\/([^/]+))?\/?$/.exec(pathname)
  const params = new URLSearchParams(search)
  const filters = normalizeHistoryFilters(Object.fromEntries(params))
  const cursor = normalizeBookmark(params.get('cursor'))
  const watermark = normalizeBookmark(params.get('watermark'))
  return {
    tab: resolveRescueTunerTab(match?.[1]),
    filters,
    limit: normalizeHistoryLimit(params.get('limit')),
    cursor,
    watermark,
    stale: (params.has('cursor') && !cursor) || (params.has('watermark') && (!watermark || !cursor))
      || params.getAll('cursor').length > 1 || params.getAll('watermark').length > 1,
  }
}

export function isStaleHistoryBookmark(bookmark, pageWatermark, httpStatus) {
  return bookmark.stale === true
    || Boolean((bookmark.cursor || bookmark.watermark) && httpStatus === 400)
    || Boolean(bookmark.watermark && pageWatermark && bookmark.watermark !== pageWatermark)
}

export function recoverHistoryBookmark(link, pageWatermark, httpStatus) {
  if (!isStaleHistoryBookmark(link, pageWatermark, httpStatus)) return null
  return buildRescueTunerPath(link.tab, buildHistoryQueryParams(link.filters, link.limit))
}

export function resetHistoryBookmark(previous, next) {
  const changed = filterParams(previous.filters).toString() !== filterParams(next).toString()
  return changed ? { cursor: null, watermark: null } : {
    cursor: normalizeBookmark(previous.cursor), watermark: normalizeBookmark(previous.watermark),
  }
}

export function rescueScopeKey(scope) {
  return JSON.stringify([scope.account, regionCode(scope.region), scope.verified])
}

export function resetRescueScope(previous, next) {
  if (rescueScopeKey(previous.scope) === rescueScopeKey(next)) return previous
  return {
    scope: next, filters: normalizeHistoryFilters({ region: next.region }),
    drafts: {}, confirmations: {}, cursor: null, watermark: null, cachedResponses: {},
  }
}

const statuses = {
  PASS: ['Đạt', 'ok'], FAIL: ['Không đạt', 'error'], INCOMPLETE: ['Thiếu bằng chứng', 'warn'],
  NOT_APPLICABLE: ['Không áp dụng', 'muted'], ELIGIBLE: ['Đủ điều kiện', 'ok'],
  SELECTED: ['Đã chọn', 'ok'], VETOED: ['Bị veto', 'error'], BLOCKED: ['Bị chặn', 'error'],
  DRAFT: ['Bản nháp', 'muted'], CONFIRMED: ['Đã xác nhận', 'ok'], RUNNING: ['Đang chạy', 'warn'],
  PAUSED: ['Đã tạm dừng', 'warn'], NEEDS_RECONCILE: ['Cần đối soát', 'warn'],
  SEALED: ['Đã chốt', 'ok'], CANCELLED: ['Đã hủy', 'muted'], EXPIRED: ['Đã hết hạn', 'warn'],
  COMPLETE: ['Đầy đủ', 'ok'], COMPLETED: ['Hoàn tất', 'ok'], FAILED: ['Lỗi', 'error'],
  WARN: ['Cảnh báo', 'warn'], REJECT: ['Bị loại', 'error'], QUARANTINED: ['Bị cách ly', 'error'],
  MISSING: ['Thiếu bằng chứng', 'warn'], UNKNOWN: ['Chưa xác minh', 'warn'],
  REFERENCE: ['Tham khảo', 'muted'], VERIFIED: ['Đã xác minh', 'ok'],
  VERIFIED_EMPTY: ['Tập rỗng đã xác minh', 'ok'], EMPTY: ['Không có dữ liệu', 'muted'],
  PARTIAL: ['Chỉ có một phần bằng chứng', 'warn'], LOWER_BOUND: ['Số dùng tối thiểu đã xác minh', 'warn'],
  CONFLICTING: ['Bằng chứng mâu thuẫn', 'error'], INELIGIBLE: ['Chưa đủ điều kiện', 'muted'],
  NEAR_MISS: ['Suýt đạt', 'ok'], APPLICABLE: ['Áp dụng', 'ok'], VETO: ['Vượt ngưỡng veto', 'error'],
  CLEAR: ['Qua ngưỡng đối chiếu', 'ok'], OK: ['Đã ghi nhận', 'ok'],
  PENDING: ['Đang chờ', 'muted'], ADMITTED: ['Đã tiếp nhận', 'warn'], DONE: ['Hoàn tất bước', 'ok'],
  RESERVED: ['Đã giữ lượt', 'warn'], SENT: ['Đã gửi', 'warn'], REUSE: ['Có kết quả dùng lại', 'ok'],
  REUSED: ['Đã dùng lại', 'ok'], EXCLUDED: ['Đã loại khỏi kế hoạch', 'muted'],
  NEEDS_SIMULATION: ['Cần mô phỏng', 'warn'], LOADING: ['Đang tải', 'muted'], ERROR: ['Có lỗi', 'error'],
}

export function describeRescueStatus(status) {
  if (!status) return { label: 'Thiếu bằng chứng', tone: 'warn' }
  if (!Object.prototype.hasOwnProperty.call(statuses, status)) return { label: status, tone: 'muted' }
  const [label, tone] = statuses[status]
  return { label: status + ' · ' + label, tone }
}

export function isValidRationale(value) {
  return typeof value === 'string' && Array.from(value.replace(/\p{White_Space}/gu, '')).length >= 15
}

export function isPreflightEligible(basis) {
  return basis?.eligible === true && basis.blocking_checks_complete
    && (basis.status === 'PASS' || basis.status === 'WARN')
}

export function confirmationIssues(preview, approvedCap, warningIds, spent = 0) {
  const issues = []
  if (!preview.can_confirm || !preview.allowed_operations.length) issues.push('Bản xem trước chưa đủ điều kiện xác nhận.')
  if (!count(approvedCap) || !count(spent) || approvedCap < spent || approvedCap > preview.send_cap) {
    issues.push('Trần duyệt phải bao gồm lượt đã dùng và nằm trong trần của bản xem trước.')
  }
  if (preview.allowed_operations.includes('SIMULATE')
      && 'mode' in preview && preview.mode !== 'TPE' && preview.required_new_sends !== null
      && preview.required_new_sends > approvedCap - spent) {
    issues.push('Ngân sách còn lại chưa đủ cho lưới cố định.')
  }
  const expected = new Set(preview.allowed_operations.includes('SIMULATE') ? preview.warnings.map(warning => warning.id) : [])
  const actual = new Set(warningIds)
  if (actual.size !== warningIds.length || actual.size !== expected.size || [...expected].some(id => !actual.has(id))) {
    issues.push('Xác nhận đầy đủ và chính xác các ID cảnh báo.')
  }
  return issues
}

export function isUnexpired(expiresAt, now = Date.now()) {
  return typeof expiresAt === 'string' && Date.parse(expiresAt) > now
}

export function executionAvailability(subject, canReuse = false, now = Date.now()) {
  const open = subject.status !== 'SEALED' && subject.status !== 'CANCELLED'
  const confirmed = isUnexpired(subject.confirmation?.expires_at, now)
  const active = ['ADMITTED', 'RUNNING'].includes(subject.step?.status) && confirmed
  const unresolved = subject.progress.RESERVED + subject.progress.SENT + subject.progress.NEEDS_RECONCILE > 0
  const operations = confirmed ? subject.confirmation.allowed_operations : []
  const idle = open && !active
  const simulate = idle && !unresolved && operations.includes('SIMULATE')
  const remaining = subject.budget.remaining
  return {
    active,
    refresh: idle,
    next: simulate && subject.progress.PENDING > 0 && (remaining > 0 || canReuse),
    reconcile: idle && unresolved && operations.includes('POLL_RECEIPT'),
    retry: simulate && remaining > 0,
    close: idle && !unresolved,
  }
}

export function isRetryableItem(state, attempts) {
  return (state === 'FAILED' || state === 'CANCELLED') && attempts?.[attempts.length - 1]?.state === state
}

export function verifiedRescueLink(value, kind, alphaId) {
  if (typeof value !== 'string' || /[\s\\#]/u.test(value)) return null
  if (kind === 'dossier') {
    const match = /^\/results\?source=all&alpha=([^&]+)$/.exec(value)
    if (!match || /%(?![0-9a-f]{2})/i.test(match[1])) return null
    try {
      const alpha = decodeURIComponent(match[1].replace(/\+/g, ' '))
      if (!alpha.trim() || /\p{C}/u.test(alpha) || (alphaId !== undefined && alpha !== alphaId)) return null
      return '/results?' + new URLSearchParams({ source: 'all', alpha })
    } catch {
      return null
    }
  }
  // The backend also projects verified API detail references. Link to their owning UI.
  if (kind === 'staging') {
    return value === '/submission-hub' || /^\/api\/submission-hub\/staging\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)
      ? '/submission-hub' : null
  }
  if (kind === 'preflight') {
    return value === '/quality-guards' || /^\/api\/quality-guards\/preflight\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)
      ? '/quality-guards' : null
  }
  return null
}
