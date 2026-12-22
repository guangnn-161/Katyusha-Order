import { isSafeDossierUrl } from '../submission_hub/submissionHubModel.mjs'

export const QUALITY_GUARDS_TABS = Object.freeze([
  Object.freeze({ id: 'preflight', label: 'Preflight' }),
  Object.freeze({ id: 'quarantine', label: 'Cách ly' }),
  Object.freeze({ id: 'radar', label: 'Direction Radar' }),
  Object.freeze({ id: 'ladder', label: 'IS-Status Ladder' }),
  Object.freeze({ id: 'failures', label: 'Phân loại lỗi' }),
])

export const HISTORY_EVENT_TYPES = Object.freeze([
  'POLICY_CHANGED', 'PREFLIGHT_RUN', 'EXPR_FINDING', 'DEAD_CORE_ATTEMPT', 'DEAD_CORE_BANNED',
  'DEAD_CORE_EXTENDED', 'DEAD_CORE_RELEASED', 'DEAD_CORE_EXPIRED', 'FIELD_ADDED', 'FIELD_RELEASED',
  'FIELD_EXPIRED', 'FIELD_OVERRIDDEN', 'FIELD_OVERRIDE_ENDED', 'RADAR_SNAPSHOT', 'IS_LADDER',
  'FAILURE_TAXONOMY', 'FAILURE_CLASSIFIED', 'CORRECTION',
])

export const HISTORY_STATUSES = Object.freeze([
  'OK', 'PASS', 'WARN', 'REJECT', 'QUARANTINED', 'STRICT_REJECT', 'ACTIVE', 'RELEASED', 'EXPIRED',
  'GREEN', 'YELLOW', 'RED', 'DEAD', 'FAIL', 'NOT_EVALUATED', 'RESEARCH_HYPOTHESIS',
  'PLATFORM_PERMISSION_RULE', 'TECHNICAL_NOISE', 'UNCLASSIFIED',
])

const text = value => typeof value === 'string' ? value.trim() : ''

export function qualityRegion(currentMarket, selection) {
  const market = text(currentMarket).toUpperCase()
  const region = selection?.market === market ? text(selection.region).toUpperCase() || market : market
  return { market, region, mismatch: region !== market }
}

export function resolveQualityGuardsTab(segment) {
  return QUALITY_GUARDS_TABS.find(({ id }) => id === text(segment).toLowerCase())?.id ?? 'preflight'
}

export function buildQualityGuardsPath(tab, search = '') {
  const segment = resolveQualityGuardsTab(tab)
  const params = new URLSearchParams(search).toString()
  return '/quality-guards' + (segment === 'preflight' ? '' : '/' + segment) + (params ? '?' + params : '')
}

export function normalizeHistoryFilters(filters) {
  const eventType = text(filters?.event_type)
  const status = text(filters?.status)
  return {
    region: text(filters?.region).toUpperCase(),
    event_type: HISTORY_EVENT_TYPES.includes(eventType) ? eventType : '',
    status: HISTORY_STATUSES.includes(status) ? status : '',
    alpha_id: text(filters?.alpha_id),
    from: text(filters?.from),
    to: text(filters?.to),
  }
}

export function normalizeBookmark(value) {
  const token = text(value)
  return token.length <= 2048 && /^[A-Za-z0-9_-]+$/.test(token) ? token : null
}

export function normalizeHistoryLimit(value) {
  const limit = typeof value === 'number' ? value : /^[0-9]+$/.test(text(value)) ? Number(value) : NaN
  return Number.isInteger(limit) && limit >= 1 && limit <= 200 ? limit : 50
}

function filterParams(filters) {
  return new URLSearchParams(Object.entries(normalizeHistoryFilters(filters)).filter(([, value]) => value))
}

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
  if (!token || (format !== 'csv' && format !== 'json')) return null
  const params = filterParams(filters)
  params.set('format', format)
  params.set('watermark', token)
  return '/api/quality-guards/exports/history?' + params
}

export function parseQualityGuardsLink(pathname, search = '') {
  const match = /^\/quality-guards(?:\/([^/]+))?\/?$/.exec(pathname)
  const params = new URLSearchParams(search)
  const filters = normalizeHistoryFilters(Object.fromEntries(params))
  const cursor = normalizeBookmark(params.get('cursor'))
  const watermark = normalizeBookmark(params.get('watermark'))
  return {
    tab: resolveQualityGuardsTab(match?.[1]),
    filters,
    limit: normalizeHistoryLimit(params.get('limit')),
    cursor,
    watermark,
    stale: (params.has('cursor') && !cursor) || (params.has('watermark') && (!watermark || !cursor)),
  }
}

export function resetHistoryScope(previous, next) {
  const changed = previous.account !== next.account
    || filterParams(previous.filters).toString() !== filterParams(next.filters).toString()
  return changed ? { cursor: null, watermark: null } : {
    cursor: normalizeBookmark(previous.cursor), watermark: normalizeBookmark(previous.watermark),
  }
}

export function isStaleHistoryBookmark(bookmark, pageWatermark, httpStatus) {
  return bookmark.stale === true
    || Boolean((bookmark.cursor || bookmark.watermark) && httpStatus === 400)
    || Boolean(bookmark.watermark && pageWatermark && bookmark.watermark !== pageWatermark)
}

const statuses = {
  PASS: ['Đạt', 'ok'], WARN: ['Cảnh báo', 'warn'], REJECT: ['Bị loại', 'error'],
  STRICT_REJECT: ['Chặn theo quy tắc', 'error'], QUARANTINED: ['Bị cách ly', 'error'],
  FAIL: ['Không đạt', 'error'], CONDITION_INACTIVE: ['Điều kiện không áp dụng', 'muted'],
  NOT_EVALUATED: ['Chưa đánh giá', 'muted'], EVALUATED: ['Đã đánh giá', 'ok'],
  ACTIVE: ['Đang hiệu lực', 'warn'], RELEASED: ['Đã gỡ', 'muted'], EXPIRED: ['Đã hết hạn', 'muted'],
  GREEN: ['Tiếp tục nghiên cứu', 'ok'], YELLOW: ['Theo dõi', 'warn'], RED: ['Cân nhắc dừng', 'error'],
  DEAD: ['Tín hiệu dừng', 'error'], COMPLETE: ['Hoàn tất', 'ok'],
  TRIGGERED: ['Đã kích hoạt', 'warn'], NOT_TRIGGERED: ['Không kích hoạt', 'muted'],
  SAME: ['Cùng bối cảnh', 'ok'], DIFFERENT: ['Khác bối cảnh', 'muted'], UNKNOWN: ['Chưa xác minh', 'muted'],
  VERIFIED_CHECKS: ['Từ kiểm tra đã xác minh', 'ok'],
  SHARPE_THRESHOLD_PROXY: ['Ước tính theo ngưỡng Sharpe', 'warn'], UNAVAILABLE: ['Thiếu bằng chứng', 'muted'],
  RESEARCH_HYPOTHESIS: ['Giả thuyết nghiên cứu', 'muted'],
  PLATFORM_PERMISSION_RULE: ['Quyền hoặc quy tắc nền tảng', 'muted'],
  TECHNICAL_NOISE: ['Nhiễu kỹ thuật', 'muted'], UNCLASSIFIED: ['Chưa phân loại', 'warn'],
  SESSION: ['Theo phiên', 'muted'], PERSISTENT: ['Duy trì qua phiên', 'muted'],
  OK: ['Đã ghi nhận', 'ok'],
}

export function describeQualityStatus(status) {
  if (!status) return { label: 'Thiếu bằng chứng', tone: 'muted' }
  if (!Object.prototype.hasOwnProperty.call(statuses, status)) return { label: status, tone: 'muted' }
  const [label, tone] = statuses[status]
  return { label: status + ' · ' + label, tone }
}

export function formatEvidenceValue(value, reason) {
  if (value == null || value === '' || (typeof value === 'number' && !Number.isFinite(value))) {
    return reason ? 'Thiếu bằng chứng · ' + reason : 'Thiếu bằng chứng'
  }
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

export function formatSignedMargin(value) {
  if (!Number.isFinite(value)) return formatEvidenceValue(null)
  return value > 0 ? '+' + value : String(value)
}

export function formatCoverageGap(gap) {
  return gap.kind + ' · ' + gap.symbol + ' [' + gap.span_start + ', ' + gap.span_end + ') · ' + gap.reason
}

export function preserveCasDraft(draft, latestRevision) {
  return { ...draft, expected_revision: Number.isSafeInteger(latestRevision) && latestRevision >= 0 ? latestRevision : null }
}

export function hasAsciiDigit(value) {
  return typeof value === 'string' && /[0-9]/.test(value)
}

export function isWeakSignalText(value) {
  return typeof value === 'string' && Boolean(value.trim()) && !hasAsciiDigit(value)
}

export function sanitizeWeakSignalText(value) {
  // Withhold invalid prose as a whole so removing a numeral cannot change its meaning.
  return isWeakSignalText(value) ? value.trim() : 'Thiếu diễn giải định tính hợp lệ.'
}

export function verifiedDossierUrl(event) {
  if (!isSafeDossierUrl(event?.dossier_url) || !event.alpha_id) return null
  const alpha = new URLSearchParams(event.dossier_url.split('?')[1]).get('alpha')
  return alpha === event.alpha_id ? event.dossier_url : null
}
