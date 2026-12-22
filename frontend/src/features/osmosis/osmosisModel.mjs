export const OSMOSIS_TABS = Object.freeze([
  Object.freeze({ id: 'status', label: 'Hiện trạng' }),
  Object.freeze({ id: 'plan', label: 'Lập phương án' }),
  Object.freeze({ id: 'compare', label: 'So sánh' }),
  Object.freeze({ id: 'apply', label: 'Áp dụng & đối soát' }),
  Object.freeze({ id: 'history', label: 'Lịch sử' }),
])

export const OSMOSIS_METHODS = Object.freeze([
  Object.freeze({ id: 'equal_weight', label: 'Chia đều', description: 'Chia đều điểm cho các alpha trong danh sách chọn.' }),
  Object.freeze({ id: 'shrinkage_max_sharpe', label: 'Sharpe tối đa có co rút', description: 'Tối đa hóa Sharpe ước tính với các ước lượng được co rút để giảm nhiễu.' }),
  Object.freeze({ id: 'min_variance', label: 'Phương sai tối thiểu', description: 'Phân bổ để giảm phương sai PnL ước tính của danh mục.' }),
  Object.freeze({ id: 'risk_parity', label: 'Cân bằng rủi ro', description: 'Cân bằng mức đóng góp vào rủi ro danh mục giữa các alpha.' }),
  Object.freeze({ id: 'mixed_quality', label: 'Chất lượng tổng hợp', description: 'Phân bổ theo điểm tổng hợp từ các chỉ tiêu chất lượng alpha.' }),
  Object.freeze({ id: 'mdc', label: 'Đóng góp đa dạng hóa (MDC)', description: 'Ưu tiên alpha có đóng góp đa dạng hóa tốt dựa trên tương quan.' }),
  Object.freeze({ id: 'inverse_vol', label: 'Nghịch đảo độ biến động', description: 'Tăng tỷ trọng cho alpha có PnL ít biến động hơn.' }),
  Object.freeze({ id: 'greedy_sharpe', label: 'Sharpe tham lam', description: 'Chọn ở mỗi bước phương án phân bổ giúp Sharpe ước tính cải thiện nhiều nhất.' }),
])

export const POINT_BUCKETS = Object.freeze(['<500', '500-1k', '1-2k', '2-5k', '5-10k', '10-20k', '>20k'])

export const CORRELATION_SOURCE_LABELS = Object.freeze({
  platform: 'Tương quan từ BRAIN',
  pnl: 'Tương quan từ PnL',
  code_signature: 'Ước lượng từ dấu hiệu mã',
  missing: 'Thiếu dữ liệu tương quan',
})

const sealFields = ['snapshot_hash', 'config_hash', 'plan_hash']
const historyFilterKeys = ['scope_key', 'method', 'action', 'status', 'date_from', 'date_to']
const dossierPrefix = '/results?source=all&alpha='

export function normalizeScopeInput(raw) {
  const match = typeof raw === 'string' && /^([A-Z][A-Z0-9_]*)\s*\/\s*D(\d+)$/i.exec(raw.trim())
  if (!match) {
    return { valid: false, scopeKey: null, error: 'Nhập phạm vi theo dạng REGION/D<delay>, ví dụ USA/D1.' }
  }

  const region = match[1].toUpperCase()
  const delay = match[2].replace(/^0+(?=\d)/, '')
  return { valid: true, scopeKey: region + '/D' + delay, error: null }
}

export function classifyPointState(points, present = true) {
  if (!present) return 'missing'
  if (points === null) return 'null'
  if (points === 0) return 'zero'
  return Number.isInteger(points) && points > 0 ? 'positive' : 'missing'
}

export function formatNativePoints(points, present = true) {
  switch (classifyPointState(points, present)) {
    case 'missing': return 'Thiếu bằng chứng'
    case 'null': return 'null (chưa cấp)'
    case 'zero': return '0'
    case 'positive': return points.toLocaleString('en-US')
  }
}

function apiErrorCode(payload) {
  if (typeof payload === 'string') return payload
  const error = payload?.error ?? payload
  return error?.code ?? error?.error_code ?? null
}

function sameScope(left, right) {
  return (!left.account_id || !right.account_id || left.account_id === right.account_id)
    && (!left.scope_key || !right.scope_key || left.scope_key === right.scope_key)
}

function canTransferLock(plan, job) {
  const parent = plan.config_json?.parent_context
  return (plan.action === 'RESUME' || plan.action === 'ROLLBACK')
    && Boolean(job.id)
    && parent?.parent_job_id === job.id
    && sameScope(parent, plan)
    && sameScope(parent, job)
    && job.status === 'PARTIAL_APPLIED'
    && Boolean(job.reconciled_at)
}

export function canConfirmPlan(plan, { activeLockJob = null, staleError = null } = {}) {
  if (!plan) return { allowed: false, reasons: ['Chưa có phương án để xác nhận.'] }

  const reasons = []
  if (plan.status !== 'SEALED') reasons.push('Phương án chưa được niêm phong.')
  if (plan.feasibility !== 'FEASIBLE') reasons.push('Phương án chưa đáp ứng các ràng buộc.')
  if (sealFields.some((field) => typeof plan[field] !== 'string' || !/^[0-9a-f]{64}$/.test(plan[field]))) {
    reasons.push('Thiếu hoặc sai định dạng mã băm dùng để xác nhận.')
  }
  if (apiErrorCode(staleError) === 'SNAPSHOT_CHANGED') {
    reasons.push('Hiện trạng đã thay đổi. Hãy chụp lại và lập phương án mới.')
  }
  if (activeLockJob && activeLockJob.holds_scope_lock !== false
    && sameScope(plan, activeLockJob) && !canTransferLock(plan, activeLockJob)) {
    reasons.push('Một tác vụ khác đang giữ khóa của phạm vi này.')
  }

  return { allowed: reasons.length === 0, reasons }
}

export function buildConfirmPayload(plan, confirmationId) {
  if (!canConfirmPlan(plan).allowed) return null
  return {
    confirmation_id: confirmationId,
    snapshot_hash: plan.snapshot_hash,
    config_hash: plan.config_hash,
    plan_hash: plan.plan_hash,
  }
}

export function canReconcileJob(job) {
  return job?.status === 'NEEDS_RECONCILE'
    || job?.status === 'RUNNING'
    || job?.status === 'VERIFYING'
    || (job?.status === 'PARTIAL_APPLIED' && job.holds_scope_lock === true)
}

export function canReleaseJobLock(job) {
  return job?.status === 'PARTIAL_APPLIED'
    && job.holds_scope_lock === true
    && Boolean(job.reconciled_at)
}

function hasResolvedReadback(job) {
  return job.readback_state_json?.complete === true
    && Array.isArray(job.receipts)
    && job.receipts.every(({ status }) => status !== 'SENT' && status !== 'AMBIGUOUS')
}

export function canPreviewResume(job) {
  return job?.status === 'PARTIAL_APPLIED'
    && Boolean(job.reconciled_at)
    && hasResolvedReadback(job)
}

export function canPreviewRollback(job) {
  return (job?.status === 'APPLIED' || (job?.status === 'PARTIAL_APPLIED' && Boolean(job.reconciled_at)))
    && hasResolvedReadback(job)
}

const errorGuidance = {
  SNAPSHOT_CHANGED: ['Hiện trạng đã thay đổi hoặc thiếu bằng chứng để xác minh.', 'Chụp lại hiện trạng và lập phương án mới.'],
  SCOPE_LOCKED: ['Phạm vi đang bị khóa bởi một tác vụ khác.', 'Mở tác vụ giữ khóa và kiểm tra tiến độ hoặc đối soát.'],
  HASH_MISMATCH: ['Mã băm hoặc mã xác nhận không khớp với phương án đã lưu.', 'Tải lại phương án đã niêm phong và kiểm tra ba mã băm trước khi xác nhận.'],
  INFEASIBLE_POOL: ['Tập alpha hiện tại không đáp ứng được các ràng buộc phân bổ.', 'Xem ràng buộc thiếu điểm hoặc thiếu alpha trong chẩn đoán.'],
  OPTIMIZER_FAILED: ['Bộ tối ưu không tìm được phương án hợp lệ.', 'Kiểm tra dữ liệu PnL và tham số, hoặc chọn một phương pháp khác.'],
  MISSING_BASELINE_PNL: ['Thiếu PnL của phân bổ hiện tại để tính chỉ số đối chiếu.', 'Kiểm tra độ phủ PnL và khoảng ngày dùng để so sánh.'],
  POLICY_CONFLICT: ['Alpha có cả chính sách bảo vệ và danh sách đen. Chính sách bảo vệ được ưu tiên.', 'Rà lại hai chính sách trước khi lập phương án mới.'],
  AUTH_REQUIRED: ['Cần phiên BRAIN đã xác minh cho đúng tài khoản.', 'Đăng nhập lại và xác minh tài khoản đang chọn.'],
  RATE_LIMITED: ['BRAIN đang giới hạn tần suất yêu cầu.', 'Chờ hết thời gian giới hạn rồi kiểm tra trạng thái tác vụ trước khi thử lại.'],
  CAPTCHA_REQUIRED: ['BRAIN yêu cầu xác minh CAPTCHA.', 'Hoàn tất CAPTCHA trong phiên BRAIN rồi kiểm tra trạng thái tác vụ.'],
  AMBIGUOUS_WRITE: ['Chưa xác định được BRAIN đã ghi điểm hay chưa.', 'Chạy đối soát để xác minh điểm trên BRAIN trước khi tiếp tục.'],
  ROLLBACK_UNSUPPORTED: ['Bằng chứng hiện có chưa đủ để khôi phục chính xác điểm ban đầu.', 'Kiểm tra chẩn đoán và các giá trị trước khi áp dụng.'],
  PLAN_BLOCKED: ['Phương án chưa đủ điều kiện xác nhận.', 'Xem chẩn đoán và xử lý các điều kiện còn thiếu.'],
  RECONCILE_REQUIRED: ['Tác vụ cần đối soát với BRAIN.', 'Chạy đối soát và kiểm tra điểm đọc lại cùng biên nhận.'],
  RECOVERY_NOT_READY: ['Tác vụ chưa đủ điều kiện phục hồi hoặc giải phóng khóa.', 'Kiểm tra kết quả đối soát, điểm đọc lại và các biên nhận chưa xử lý.'],
  INVALID_REQUEST: ['Yêu cầu có trường hoặc bộ lọc không hợp lệ.', 'Kiểm tra các trường đã nhập và tải lại danh sách nếu con trỏ đã hết hiệu lực.'],
  FORBIDDEN: ['Yêu cầu bị từ chối do giới hạn truy cập.', 'Kiểm tra tài khoản và địa chỉ truy cập Katyusha.'],
  NOT_FOUND: ['Không tìm thấy dữ liệu trong tài khoản hoặc phạm vi đang chọn.', 'Kiểm tra phạm vi và tải lại danh sách.'],
  BRAIN_UNAVAILABLE: ['Hiện chưa lấy được dữ liệu cần thiết từ BRAIN.', 'Kiểm tra kết nối và trạng thái tác vụ trước khi thử lại.'],
}

export function describeApiError(errorPayload) {
  const code = apiErrorCode(errorPayload)
  const [message, actionHint] = Object.prototype.hasOwnProperty.call(errorGuidance, code)
    ? errorGuidance[code]
    : ['Không thể hoàn tất yêu cầu Osmosis.', 'Kiểm tra trạng thái tác vụ và thử lại khi có thể.']

  if (code === 'RATE_LIMITED') {
    const error = errorPayload?.error ?? errorPayload
    const seconds = error?.details?.retry_after_seconds ?? error?.retry_after_seconds ?? errorPayload?.retry_after_seconds
    if (Number.isInteger(seconds) && seconds >= 0) {
      return { code, message: message + ' Thời gian chờ còn ' + seconds + ' giây.', actionHint }
    }
  }

  return { code, message, actionHint }
}

export function buildHistoryQueryParams(filters, { cursor, limit, format } = {}) {
  const params = new URLSearchParams()
  for (const key of historyFilterKeys) {
    const value = filters?.[key]
    if (typeof value === 'string' && value.trim()) params.set(key, value.trim())
  }

  if (format !== undefined) {
    if (format !== 'csv' && format !== 'json') throw new RangeError('Chọn định dạng csv hoặc json.')
    params.set('format', format)
  } else {
    if (typeof cursor === 'string' && cursor.trim()) params.set('cursor', cursor)
    if (Number.isInteger(limit) && limit >= 1 && limit <= 200) params.set('limit', String(limit))
  }

  return params
}

export function buildHistoryExportUrl(filters, format) {
  if (format !== 'csv' && format !== 'json') throw new RangeError('Chọn định dạng csv hoặc json.')
  return '/api/osmosis/history/export?' + buildHistoryQueryParams(filters, { format })
}

export function resolveDossierLink(row) {
  const link = row?.dossier_url
  if (typeof link !== 'string' || !link.startsWith(dossierPrefix)) return null

  const alpha = link.slice(dossierPrefix.length)
  if (!/^(?:[A-Za-z0-9._~!'()*-]|%[0-9a-f]{2})+$/i.test(alpha)) return null
  try {
    decodeURIComponent(alpha)
    return link
  } catch {
    return null
  }
}

export function computeSnapshotAgeLabel(asOfIso, nowMs = Date.now()) {
  const asOfMs = typeof asOfIso === 'string' ? Date.parse(asOfIso) : NaN
  if (!Number.isFinite(asOfMs) || !Number.isFinite(nowMs)) return 'Chưa rõ thời điểm chụp'

  const minutes = Math.floor((nowMs - asOfMs) / 60_000)
  if (minutes < 1) return 'Vừa chụp'
  if (minutes < 60) return minutes + ' phút trước'

  const hours = Math.floor(minutes / 60)
  if (hours < 24) return hours + ' giờ trước'
  return Math.floor(hours / 24) + ' ngày trước'
}
