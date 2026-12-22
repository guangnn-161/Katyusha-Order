export function liveStatus(response) {
  if (response?.httpStatus === 401) return 'unauthorized'
  if (response?.error || !Array.isArray(response?.runs) || typeof response.live_enabled !== 'boolean') return 'error'
  return response.live_enabled ? 'enabled' : 'disabled'
}

export const statusText = {
  loading: 'Đang đọc trạng thái Live…',
  enabled: 'Máy chủ cho phép Live. Kiểm tra ngân sách và lập dự toán mới trước khi xác nhận.',
  disabled: 'Live đang tắt trên máy chủ. Quản trị viên có thể bật ACE_EVOLUTION_LIVE_ENABLED trong cấu hình máy chủ sau khi duyệt ngân sách. Sau đó tải lại trạng thái và lập dự toán mới.',
  unauthorized: 'Không đọc được trạng thái Live (401). Đăng nhập lại rồi tải lại trạng thái.',
  error: 'Không đọc được trạng thái Live. Kiểm tra kết nối máy chủ rồi thử lại.',
}

export function secondsRemaining(offer, now) {
  return Number.isFinite(offer?.expires_at) ? Math.max(0, Math.ceil(offer.expires_at - now / 1000)) : 0
}

export function launchBlock(status, offer, formKey, now) {
  if (status !== 'enabled') return statusText[status]
  if (!offer?.preview_id || !offer.digest) return 'Thiếu ID hoặc digest. Lập lại dự toán.'
  if (offer.formKey !== formKey) return 'Cấu hình đã đổi. Lập lại dự toán.'
  if (!secondsRemaining(offer, now)) return 'Dự toán đã hết hạn. Lập lại dự toán.'
  return ''
}
