
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i
const code = /^[A-Za-z0-9_-]{1,128}$/
const nodes = new Set(['campaign', 'generated', 'guard', 'pilot', 'ladder', 'rescue', 'allocation', 'search', 'validation',
  'shortlist', 'robustness', 'brain_check', 'correlation', 'staging'])
const ordered = ['campaign', 'region', 'arm', 'lab', 'round', 'family', 'status', 'node', 'job', 'candidate', 'draft', 'version', 'audit']

const scopeIssues = {
  SESSION_MISSING: ['login', 'Chưa có phiên BRAIN tại máy.'],
  SESSION_UNVERIFIED: ['login', 'Phiên BRAIN chưa được xác minh từ khi khởi động ACE.'],
  SESSION_EXPIRED: ['login', 'Phiên BRAIN đã hết hạn.'],
  SESSION_CHANGED: ['login', 'Phiên BRAIN đã thay đổi. Cần xác minh lại tài khoản.'],
  PROFILE_MISSING: ['login', 'Chưa xác minh được chủ tài khoản của phiên BRAIN.'],
  ACCOUNT_CHANGED: ['sync', 'Quyền thị trường đã lưu thuộc về tài khoản khác.'],
  SNAPSHOT_STALE: ['sync', 'Quyền thị trường đã lưu thuộc về phiên trước.'],
  SNAPSHOT_MISSING: ['sync', 'Phiên hợp lệ. ACE chưa xác minh quyền thị trường cho chiến dịch.'],
  SNAPSHOT_EMPTY: ['sync', 'Chưa có thị trường EQUITY được xác minh cho phiên này.'],
  SCOPE_UNAVAILABLE: ['regions', 'Vùng đã chọn nằm ngoài phạm vi được cấp cho phiên này.'],
}

export function scopeIssue(reason) {
  if (!Object.hasOwn(scopeIssues, reason)) return null
  const [action, message] = scopeIssues[reason]
  return { action, message }
}

export function localCampaignPath(path) {
  const value = path.toLowerCase()
  return value === '/ops-center/campaigns' || value === '/ops-center/campaigns/'
}

export function campaignQuery(raw) {
  const params = new URLSearchParams(raw)
  const result = {}
  for (const key of ordered) {
    const raw = params.get(key)
    if (!raw) continue
    const valid = ['campaign', 'job', 'candidate', 'draft'].includes(key) ? uuid.test(raw)
      : key === 'region' ? /^[A-Z][A-Z0-9_]{1,11}$/.test(raw)
      : key === 'arm' ? ['SINGLE', 'A', 'B'].includes(raw)
      : key === 'round' ? /^[0-9]{1,5}$/.test(raw) && Number(raw) > 0 && Number(raw) <= 10000
      : key === 'node' ? nodes.has(raw)
      : key === 'audit' ? ['observer', 'history', 'report'].includes(raw)
      : key === 'version' ? /^[1-9][0-9]{0,8}$/.test(raw) : code.test(raw)
    if (valid) result[key] = raw
  }
  if (!result.campaign) for (const key of ordered) if (key !== 'region') delete result[key]
  return result
}

export function campaignSearch(search) {
  return new URLSearchParams(campaignQuery(search)).toString()
}

export function mergeObserver(before, reply, scopeKey) {
  if (!reply || reply.scope_key !== scopeKey) return null
  if (!before || reply.mode !== 'DELTA' || before.scope_key !== scopeKey) return reply
  if (reply.watermark < before.watermark) return before
  const events = new Map([...before.events, ...reply.events].map(item => [item.cursor, item]))
  return { ...reply, events: [...events.values()].sort((a, b) => a.cursor - b.cursor).slice(-100) }
}

export function observerStale(now, lastSuccess) {
  return lastSuccess !== null && now - lastSuccess >= 5000
}
