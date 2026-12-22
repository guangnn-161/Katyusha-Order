export const SUBMISSION_HUB_TABS = Object.freeze([
  Object.freeze({ id: 'os-pool', label: 'OS Pool & Local Corr' }),
  Object.freeze({ id: 'eligibility', label: 'Power Pool & ATOM Inbox' }),
  Object.freeze({ id: 'staging', label: 'Kho Chờ Nộp & 17-Pyramid' }),
  Object.freeze({ id: 'genius', label: 'Genius 6D & What-If' }),
  Object.freeze({ id: 'review', label: 'Lịch sử & Xuất' }),
])

const hubPath = '/submission-hub'
const defaultTab = 'staging'

export function resolveSubmissionHubTab(segment) {
  return SUBMISSION_HUB_TABS.find(({ id }) => id === segment)?.id ?? defaultTab
}

export function buildSubmissionHubPath(tab) {
  const segment = resolveSubmissionHubTab(tab)
  return segment === defaultTab ? hubPath : `${hubPath}/${segment}`
}

const evidenceBadges = {
  OK: ['OK', 'ok'],
  PASS: ['PASS', 'ok'],
  WARNING: ['WARNING · Cảnh báo', 'warn'],
  FAIL: ['FAIL · Không đạt', 'danger'],
  PENDING: ['PENDING · Đang chờ', 'locked'],
  MISSING: ['MISSING · Thiếu bằng chứng', 'muted'],
  UNKNOWN: ['UNKNOWN · Chưa xác định', 'muted'],
  NO_COMPARATORS: ['NO_COMPARATORS · Không có đối chứng', 'muted'],
  STALE: ['STALE · Dữ liệu đã cũ', 'warn'],
  EXPIRED: ['EXPIRED · Đã hết hạn', 'danger'],
  PARTIAL: ['PARTIAL · Dữ liệu một phần', 'warn'],
  COMPLETE: ['COMPLETE · Đầy đủ', 'ok'],
}

function badgeFor(badges, status) {
  const [label, tone] = Object.prototype.hasOwnProperty.call(badges, status) ? badges[status] : evidenceBadges.UNKNOWN
  return { label, tone }
}

export function describeCorrState(state) {
  return badgeFor(evidenceBadges, (typeof state === 'string' ? state : state?.status) ?? 'MISSING')
}

export function describeFreshnessState(state) {
  return describeCorrState(state?.expired === true ? 'EXPIRED' : state)
}

export function formatEvidenceValue(value, status) {
  const state = describeCorrState(status)
  if (status != null && state.tone !== 'ok' && status !== 'WARNING') return state
  if (typeof value === 'string' && Object.prototype.hasOwnProperty.call(evidenceBadges, value)) return describeCorrState(value)
  if (!Number.isFinite(value)) return status === 'WARNING' ? state : describeCorrState('MISSING')
  const formatted = String(value)
  return { label: status === 'WARNING' ? `${state.label} · ${formatted}` : formatted, tone: status == null ? 'ok' : state.tone }
}

export const COMBINED_LABELS = Object.freeze([
  'PP+ATOM+REGULAR', 'PP+REGULAR', 'PP+ATOM', 'PURE_PP', 'ATOM+REGULAR', 'ATOM', 'REGULAR', 'NONE',
])

const nativeCorrChecks = ['SELF_CORRELATION', 'PROD_CORRELATION', 'POWER_POOL_CORRELATION']
const groupingFields = Object.freeze(['country', 'industry', 'subindustry', 'currency', 'market', 'sector', 'exchange'])
const textInput = (value) => typeof value === 'string' ? value.trim() : ''
const numberOrNull = (value) => Number.isFinite(value) ? value : null

function ac10Reasons(classification) {
  const statuses = classification?.native_checks?.normalized_statuses
  return nativeCorrChecks.flatMap((check) => [...new Set(statuses?.[check] ?? [])]
    .filter((status) => status === 'PENDING' || status === 'MISSING')
    .map((status) => ({ check, status, label: `${check} · ${status}`, tone: 'locked' })))
}

export function isSubmitLockedByAc10(classification) {
  return classification?.ac10_submit_locked === true || ac10Reasons(classification).length > 0
}

function budgetLimit(value, maximum) {
  const count = numberOrNull(value)
  return { count, maximum, withinLimit: count === null ? null : count <= maximum }
}

export function getEligibilityReasons(classification) {
  const description = classification?.description_check
  const purePowerPool = classification?.combined_label === 'PURE_PP'
  const language = classification?.language ?? null
  const powerPoolLanguageEligible = language ? language.toUpperCase() === 'FASTEXPR' : null
  const lockReasons = ac10Reasons(classification)
  const locked = classification?.ac10_submit_locked === true || lockReasons.length > 0
  return {
    budget: {
      operators: budgetLimit(classification?.operators_pp, 8),
      fields: budgetLimit(classification?.n_fields, 3),
      operatorCountSource: classification?.operator_count_source ?? 'UNKNOWN',
      freeOperators: {
        ts_backfill: numberOrNull(classification?.free_operators_json?.ts_backfill),
        group_backfill: numberOrNull(classification?.free_operators_json?.group_backfill),
      },
      groupingFields,
      excludedGroupingFields: classification?.excluded_grouping_fields_json ?? [],
      language,
      powerPoolLanguageEligible,
      languageReason: powerPoolLanguageEligible === false ? `${language} không đủ điều kiện Power Pool.` : null,
    },
    regularBlockers: classification?.regular_blockers ?? [],
    powerPoolBlockers: classification?.pp_blockers ?? [],
    atomBlockers: classification?.atom_blockers ?? [],
    atomEstimate: { label: 'Ước tính ATOM', tone: 'warn' },
    description: {
      required: purePowerPool || description?.required === true,
      minimumCharacters: 100,
      characterCount: numberOrNull(description?.character_count),
      lengthOk: description?.length_ok ?? null,
      ok: description?.ok ?? null,
      missing: classification?.description_missing ?? description?.description_missing ?? null,
      nativeStatuses: description?.native_statuses ?? [],
      source: description?.source ?? null,
    },
    ac10: {
      locked,
      reasons: lockReasons,
      badge: locked ? { label: 'AC-10 · Khóa duyệt nộp, cần kiểm tra tương quan BRAIN.', tone: 'locked' } : null,
    },
  }
}

export function filterClassifications(items, filters) {
  const label = textInput(filters?.combined_label)
  const track = textInput(filters?.track)
  const region = textInput(filters?.region).toUpperCase()
  const alphaId = textInput(filters?.alpha_id)
  const search = textInput(filters?.search).toLowerCase()
  const locked = filters?.ac10_locked
  return items.filter((item) => (
    (!label || item.combined_label === label)
    && (!track || item.track_results?.[track]?.eligible === true)
    && (!region || item.region === region)
    && (!alphaId || item.alpha_id === alphaId)
    && (typeof locked !== 'boolean' || item.ac10_submit_locked === locked)
    && (!search || [item.alpha_id, item.region, item.combined_label, item.language]
      .some((value) => value?.toLowerCase().includes(search)))
  ))
}

export const PYRAMID_CATEGORIES = Object.freeze([
  'pv', 'risk', 'earnings', 'other', 'option', 'model', 'fundamental', 'institutions', 'analyst',
  'shortinterest', 'insiders', 'socialmedia', 'news', 'sentiment', 'macro', 'imbalance', 'broker',
])

export const PYRAMID_TIER_TARGETS = Object.freeze({ Expert: 10, Master: 30, Grandmaster: 60 })

function compareIds(left, right) {
  if (left === right) return 0
  return left < right ? -1 : 1
}

export function sortStagingItems(items) {
  return [...items].sort((left, right) => left.priority_order - right.priority_order || compareIds(left.id, right.id))
}

export function moveStagingOrder(items, itemId, direction) {
  if (direction !== 'up' && direction !== 'down') return null
  const ordered = sortStagingItems(items.filter(({ status }) => status == null || status === 'STAGED'))
  const index = ordered.findIndex(({ id }) => id === itemId)
  const target = index + (direction === 'up' ? -1 : 1)
  if (index < 0 || target < 0 || target >= ordered.length) return null

  const [item] = ordered.splice(index, 1)
  ordered.splice(target, 0, item)
  return { items: ordered.map(({ id, revision }, priority_order) => ({ item_id: id, expected_revision: revision, priority_order })) }
}

export function validateDiversityOverrideInput(allow, reason) {
  if (typeof allow !== 'boolean') return { valid: false, payload: null, error: 'Chọn rõ có cho phép ngoại lệ đa dạng hay không.' }
  const trimmed = textInput(reason)
  if (allow && !trimmed) return { valid: false, payload: null, error: 'Nhập lý do cho ngoại lệ đa dạng.' }
  return {
    valid: true,
    payload: { allow_diversity_override: allow, diversity_override_reason: allow ? trimmed : null },
    error: null,
  }
}

export function buildStagingSelectionOrder(items, selectedIds) {
  const byItemId = new Map(items.map((item) => [item.id, item]))
  const alphaIds = new Set()
  for (const id of selectedIds) {
    const item = byItemId.get(id)
    if (!item?.alpha_id || (item.status != null && item.status !== 'STAGED') || alphaIds.has(item.alpha_id)) return []
    alphaIds.add(item.alpha_id)
  }
  return [...alphaIds]
}

export function summarizePyramidMatrix(matrix) {
  const rows = new Map(matrix?.items?.map((row) => [row.pyramid, row]))
  const pyramidCount = numberOrNull(matrix?.pyramid_count)
  return {
    items: PYRAMID_CATEGORIES.map((pyramid) => {
      const row = rows.get(pyramid)
      return {
        pyramid,
        submitted: numberOrNull(row?.submitted),
        staged: numberOrNull(row?.staged),
        total: numberOrNull(row?.total),
        pyramid_multiplier: numberOrNull(row?.pyramid_multiplier),
        source: row?.source ?? null,
        status: row?.status ?? 'UNKNOWN',
        reason: row?.reason ?? (row ? null : 'PYRAMID_COVERAGE_INCOMPLETE'),
      }
    }),
    covered_groups: numberOrNull(matrix?.covered_groups),
    pyramid_count: pyramidCount,
    gaps: Object.fromEntries(Object.entries(PYRAMID_TIER_TARGETS).map(([tier, target]) => [
      tier, pyramidCount === null ? null : Math.max(0, target - pyramidCount),
    ])),
    missing_regions: matrix?.missing_regions ?? [],
    coverage_reasons: matrix?.coverage_reasons ?? [],
  }
}

const batchBadges = {
  SEALED: ['Đã niêm phong', 'ok'],
  BLOCKED: ['Bị chặn', 'locked'],
  QUEUED: ['Chờ xử lý', 'muted'],
  RUNNING: ['Đang nộp', 'warn'],
  VERIFYING: ['Đang xác minh', 'warn'],
  SUBMITTED: ['Đã nộp', 'ok'],
  PARTIAL_SUBMITTED: ['Đã nộp một phần', 'warn'],
  NEEDS_RECONCILE: ['Cần đối soát', 'locked'],
  ABORTED: ['Đã dừng', 'danger'],
}

const receiptBadges = {
  PENDING: ['Chờ gửi', 'muted'],
  SENT: ['Đã gửi · Chờ xác minh', 'warn'],
  CONFIRMED: ['Đã xác minh', 'ok'],
  FAILED: ['Thất bại', 'danger'],
  AMBIGUOUS: ['Chưa rõ kết quả', 'locked'],
}

export function canConfirmBatch(batch, confirmationId) {
  return batch?.status === 'SEALED' && Boolean(textInput(batch.pool_hash) && textInput(batch.batch_hash))
    && Array.isArray(batch.blockers) && batch.blockers.length === 0 && Boolean(textInput(confirmationId))
}

export function canReconcileBatch(batch) {
  return batch?.status === 'NEEDS_RECONCILE'
    || (batch?.receipts?.some(({ status }) => status === 'SENT' || status === 'AMBIGUOUS') ?? false)
}

export function describeBatchStatus(status) {
  return badgeFor(batchBadges, status)
}

export function describeReceiptStatus(status) {
  return badgeFor(receiptBadges, status)
}

export function projectReceipts(receipts) {
  return [...(receipts ?? [])].sort((left, right) => left.sequence_no - right.sequence_no)
    .map((receipt) => ({ ...receipt, badge: describeReceiptStatus(receipt.status) }))
}

export function formatRetryAfterBanner(retryAfter) {
  const value = typeof retryAfter === 'string' && /^\d+$/.test(retryAfter.trim())
    ? Number(retryAfter.trim()) : retryAfter
  if (!Number.isSafeInteger(value) || value < 0) return null
  return { label: `BRAIN giới hạn tần suất. Thời gian chờ còn ${value} giây.`, tone: 'warn' }
}

export function summarizePoolChangedDiff(payload) {
  const error = payload?.error ?? payload?.stop_reason ?? payload
  if (error?.code !== 'POOL_CHANGED') return null
  const changes = error.details?.diff ?? error.details?.batch?.diff ?? payload?.diff ?? []
  return {
    label: 'Kho chờ nộp hoặc điều kiện nộp đã thay đổi. Tạo bản xem trước mới để xác nhận lại.',
    tone: 'locked',
    changes,
    fields: [...new Set(changes.map(({ field }) => field).filter((field) => typeof field === 'string'))],
  }
}

export const GENIUS_DIMENSIONS = Object.freeze({
  operatorCount: Object.freeze({ direction: 'higher-is-better', integer: true }),
  fieldCount: Object.freeze({ direction: 'higher-is-better', integer: true }),
  operatorAvg: Object.freeze({ direction: 'lower-is-better', integer: false }),
  fieldAvg: Object.freeze({ direction: 'lower-is-better', integer: false }),
  communityActivity: Object.freeze({ direction: 'higher-is-better', integer: false }),
  maxSimulationStreak: Object.freeze({ direction: 'higher-is-better', integer: true }),
})

export const GENIUS_TIERS = Object.freeze(['EXPERT', 'MASTER', 'GRANDMASTER'])

function draftNumber(input) {
  if (typeof input === 'number') return input
  const trimmed = textInput(input)
  return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(trimmed) ? Number(trimmed) : NaN
}

// Match the server's decimal step arithmetic using the numbers as serialized in JSON.
function isOnStep(value, min, step) {
  const parts = [value, min, step].map((number) => {
    const [mantissa, exponent = '0'] = String(number).split('e')
    const [whole, fraction = ''] = mantissa.split('.')
    return { digits: BigInt(whole + fraction), power: Number(exponent) - fraction.length }
  })
  const scale = Math.min(...parts.map(({ power }) => power))
  const [point, origin, increment] = parts.map(({ digits, power }) => digits * 10n ** BigInt(power - scale))
  return (point - origin) % increment === 0n
}

function isAllowedChange(value, domain, integer) {
  const min = domain?.min ?? 0
  const max = domain?.max ?? Infinity
  const step = domain?.step ?? (integer ? 1 : null)
  return Number.isFinite(value) && Number.isFinite(min) && min >= 0
    && (domain?.max == null || Number.isFinite(max)) && value >= min && value <= max
    && Number.isFinite(step) && step > 0
    && (!integer || (Number.isInteger(min) && (max === Infinity || Number.isInteger(max)) && step === 1))
    && isOnStep(value, min, step)
}

export function buildWhatIfPayload(tier, draftChanges, domains) {
  if (!GENIUS_TIERS.includes(tier)) return { valid: false, payload: null, error: 'Chọn bậc Genius hợp lệ.' }

  const changes = {}
  for (const [dimension, input] of Object.entries(draftChanges ?? {})) {
    if (!Object.prototype.hasOwnProperty.call(GENIUS_DIMENSIONS, dimension)) {
      return { valid: false, payload: null, error: `Chiều Genius không hợp lệ: ${dimension}.` }
    }
    if (input == null || (typeof input === 'string' && !input.trim())) continue
    const value = draftNumber(input)
    if (!isAllowedChange(value, domains?.[dimension], GENIUS_DIMENSIONS[dimension].integer)) {
      return { valid: false, payload: null, error: `${dimension}: giá trị phải hữu hạn và khớp miền và bước đã lưu.` }
    }
    changes[dimension] = value
  }
  if (Object.keys(changes).length === 0) return { valid: false, payload: null, error: 'Nhập thay đổi cho ít nhất một chiều Genius.' }
  return { valid: true, payload: { tier, changes }, error: null }
}

export function summarizeGeniusTier(tierAnalysis) {
  const quota = numberOrNull(tierAnalysis?.estimated_quota)
  const median = tierAnalysis?.median_inside_quota ?? null
  const user = tierAnalysis?.user ?? null
  const boundaryTie = tierAnalysis?.quota_boundary_tie ?? []
  return {
    tier: tierAnalysis?.tier ?? null,
    estimated_quota: quota,
    quota_label: tierAnalysis?.quota_label ?? 'Ước tính quota',
    quotaBadge: quota === 0 ? { label: '0 · Quota không có vị trí', tone: 'warn' } : formatEvidenceValue(quota),
    user,
    user_tier_eligible: tierAnalysis?.user_tier_eligible ?? null,
    quota_boundary_tie: boundaryTie,
    hasBoundaryTie: boundaryTie.length > 0 || user?.at_quota_boundary_tie === true,
    median_inside_quota: median,
    median_inside_quota_reason: tierAnalysis?.median_inside_quota_reason ?? (median === null && quota === 0 ? 'QUOTA_ZERO' : null),
    coverage: tierAnalysis?.coverage ?? null,
  }
}

const historyFilterKeys = ['region', 'event_type', 'status', 'alpha_id', 'from', 'to']
const exportFilterKeys = {
  staging: ['region', 'status', 'track'],
  pyramids: ['region'],
  classifications: ['region', 'alpha_id', 'combined_label', 'track'],
  history: historyFilterKeys,
}

function appendFilters(params, filters, keys) {
  for (const key of keys) {
    const value = textInput(filters?.[key])
    if (value) params.set(key, key === 'region' ? value.toUpperCase() : value)
  }
}

export function buildHistoryQueryParams(filters, limit, cursor) {
  const params = new URLSearchParams()
  appendFilters(params, filters, historyFilterKeys)
  if (Number.isInteger(limit) && limit >= 1 && limit <= 200) params.set('limit', String(limit))
  if (textInput(cursor)) params.set('cursor', cursor)
  return params
}

export function buildExportUrl(view, format, filters, watermark) {
  if (!Object.prototype.hasOwnProperty.call(exportFilterKeys, view)) throw new RangeError('Chọn bảng xuất hợp lệ.')
  if (format !== 'csv' && format !== 'json') throw new RangeError('Chọn định dạng csv hoặc json.')
  const params = new URLSearchParams({ format })
  appendFilters(params, filters, exportFilterKeys[view])
  if (view === 'history' && textInput(watermark)) params.set('watermark', watermark)
  return `/api/submission-hub/exports/${view}?${params}`
}

export function isSafeDossierUrl(url) {
  if (typeof url !== 'string') return false
  const match = /^\/results\?source=all&alpha=((?:[A-Za-z0-9_-]|%[A-Fa-f0-9]{2})+)$/.exec(url)
  if (!match || match[0] !== url) return false
  try {
    return !/[^A-Za-z0-9_+-]/.test(decodeURIComponent(match[1]))
  } catch {
    return false
  }
}
