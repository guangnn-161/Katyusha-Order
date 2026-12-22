import { useEffect, useRef, useState } from 'react'
import { CampaignRequestError, execute, execution } from './api'
import type { Job, View } from './api'
import { ActionDialog, ExecutionFacts, ExecutionScope, executionTime } from '../../ExecutionWorkspace'
import { Badge } from '../OpsCenterShared'

type Action = {
  row: View; route: 'control' | 'approvals' | 'reconcile'; body: Record<string, unknown>; id: string
  title: string; effect: string; job?: Job
}
const permissions: Record<string, [string, string, string]> = {
  QUEUED: ['DISPATCH', 'Duyệt gửi nhóm', 'Cho phép runner gửi đúng nhóm đã duyệt nếu cổng nhận ca còn mở.'],
  RECEIPT_KNOWN: ['TRACK_RECEIPT', 'Duyệt đọc biên nhận', 'Cho phép đọc kết quả từ biên nhận đã lưu.'],
  POLLING: ['TRACK_RECEIPT', 'Duyệt đọc biên nhận', 'Cho phép tiếp tục đọc kết quả từ biên nhận đã lưu.'],
  RECONCILE_REQUIRED: ['RECONCILE_READ', 'Duyệt quyền đối soát', 'Cho phép đọc chứng từ và đối chiếu nhóm đang giữ suất.'],
}
const commands = {
  PAUSE: ['Tạm dừng chiến dịch', 'Tạm dừng tiếp nhận công việc mới cho ca này. Các biên nhận đã lưu vẫn có thể theo dõi.'],
  RESUME: ['Tiếp tục chiến dịch', 'Cho phép ca tiếp tục khi cổng nhận ca mở.'],
  STOP_AFTER_ROUND: ['Dừng sau vòng này', 'Kết thúc ca sau vòng đang xử lý, theo lệnh dừng đã lưu.'],
  STOP_NOW: ['Dừng ngay', 'Yêu cầu ngừng ca. Các nhóm chưa rõ kết quả vẫn giữ hồ sơ để đối soát.'],
} as const

type Execution = Awaited<ReturnType<typeof execution>>
const approvedForRead = (job: Job | undefined) => job?.status === 'RECONCILE_REQUIRED' &&
  job.approval?.allowed_operations.includes('RECONCILE_READ') && Date.parse(job.approval.expires_at) > Date.now()

export function CampaignControls({ row, onUpdate, snapshot, highlight, blocked }: {
  row: View; onUpdate: (row: View) => void; snapshot?: Execution; highlight?: string; blocked?: string
}) {
  const [local, setCurrent] = useState<Execution | null>(null)
  const current = snapshot && (!local || local.campaign.revision <= snapshot.campaign.revision) ? snapshot : local
  const external = !!snapshot
  const [review, setReview] = useState<Action | null>(null)
  const [pending, setPending] = useState(false)
  const [retry, setRetry] = useState<Action | null>(null)
  const [notice, setNotice] = useState('')
  const [readIssue, setReadIssue] = useState('')
  const controller = useRef<AbortController | null>(null)
  const update = useRef(onUpdate)
  update.current = onUpdate

  useEffect(() => {
    if (external) return
    const signal = new AbortController()
    let reading = false
    async function refresh() {
      if (reading || controller.current) return
      reading = true
      try {
        const result = await execution(row, signal.signal)
        if (!signal.signal.aborted && !controller.current) {
          setCurrent(previous => previous && previous.campaign.revision > result.campaign.revision ? previous : result)
          setReadIssue('')
          update.current(result.campaign)
        }
      } catch (error) {
        if (!signal.signal.aborted) setReadIssue(error instanceof CampaignRequestError && error.status === 401
          ? 'Cần xác thực lại phiên ACE để đọc chiến dịch.' : 'Chưa đọc được tiến độ chiến dịch.')
      } finally {
        reading = false
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, 3000)
    return () => { signal.abort(); window.clearInterval(timer) }
  }, [row.id, row.region, external])

  useEffect(() => () => controller.current?.abort(), [])

  const lockReason = blocked || readIssue || (snapshot && local && local.campaign.revision > snapshot.campaign.revision
    ? 'Đang đọc xác nhận mới nhất từ sổ chiến dịch.' : '')
  const changed = (action: Action) => {
    const campaign = current?.campaign
    const job = current?.jobs.find(item => item.id === action.job?.id)
    return !campaign || campaign.id !== action.row.id || campaign.region !== action.row.region ||
      campaign.revision !== action.row.revision || !!action.job && (
        action.job.revision !== job?.revision || action.job.digest !== job.digest || action.job.status !== job.status
      )
  }
  const closedAdmission = (action: Action) => !current?.admission_enabled &&
    (action.body.command === 'RESUME' || action.body.operation === 'DISPATCH')
  const canConfirm = (action: Action) => !lockReason && !changed(action) && !closedAdmission(action) &&
    (action.route !== 'reconcile' || approvedForRead(current?.jobs.find(job => job.id === action.job?.id)))

  async function send(action: Action) {
    if (controller.current || !canConfirm(action)) return
    const active = new AbortController()
    controller.current = active
    setPending(true); setNotice(''); setRetry(null)
    try {
      const updated = await execute(action.row, action.route, action.body, action.id, active.signal)
      if (active.signal.aborted) return
      setReview(null)
      onUpdate(updated)
      if (snapshot) {
        setCurrent({ ...snapshot, campaign: updated })
      } else {
        const result = await execution(updated, active.signal)
        if (!active.signal.aborted) { setCurrent(result); setReadIssue(''); onUpdate(result.campaign) }
      }
    } catch (error) {
      if (active.signal.aborted) return
      if (error instanceof CampaignRequestError && error.status === 409) {
        setReview(null)
        setNotice('Một phiên khác đã cập nhật ca. Hãy kiểm tra phiên bản mới trước khi xác nhận lại.')
        if (snapshot) onUpdate(row)
        else {
          try {
            const result = await execution(row, active.signal)
            if (!active.signal.aborted) { setCurrent(result); onUpdate(result.campaign) }
          } catch { /* The next scheduled read can recover the view. */ }
        }
      } else if (error instanceof CampaignRequestError && (error.status === 401 || error.status === 403)) {
        setReview(null)
        setReadIssue('Cần kiểm tra lại phiên ACE và quyền của vùng này.')
      } else {
        setNotice(error instanceof Error ? error.message : 'Chưa xác định được kết quả của lệnh.')
        if (!(error instanceof CampaignRequestError) || error.status >= 500) setRetry(action)
      }
    } finally {
      controller.current = null
      if (!active.signal.aborted) setPending(false)
    }
  }

  if (!current) return <p role="status">{readIssue || 'Đang đọc hàng đợi…'}</p>
  if (!current.durable) return null
  const campaign = current.campaign
  const active = ['RUNNING', 'PAUSED', 'DRAINING'].includes(campaign.state)
  const scope = { ...campaign.preview?.settings, region: campaign.region }
  const disabled = pending || !!retry || !!lockReason
  const control = (command: keyof typeof commands) => {
    const [title, effect] = commands[command]
    setReview({ row: campaign, route: 'control', body: { command }, title, effect, id: crypto.randomUUID() })
  }
  return <section id="campaign-controls" className="campaign029-pane execution-pane" aria-label="Điều khiển chiến dịch">
    <h3>Điều khiển chiến dịch</h3>
    <ExecutionScope scope={scope}><code>{campaign.id.slice(0, 8)}</code><Badge status={campaign.state} /></ExecutionScope>
    {notice && <p role="status">{notice}</p>}
    {lockReason && <p role="status">Tạm khóa điều khiển trong lúc xác minh ảnh trạng thái.</p>}
    {!current.admission_enabled && <p>Đang khóa gửi nhóm mới. Đối soát biên nhận vẫn khả dụng.</p>}
    {active && <div className="workspace-controls campaign-control-buttons">
      {campaign.state !== 'DRAINING' && <>
        <button className="btn ghost" disabled={disabled || campaign.state === 'PAUSED' && !current.admission_enabled}
          onClick={() => control(campaign.state === 'PAUSED' ? 'RESUME' : 'PAUSE')}>
          {campaign.state === 'PAUSED' ? 'Tiếp tục' : 'Tạm dừng'}
        </button>
        <button className="btn ghost" disabled={disabled} onClick={() => control('STOP_AFTER_ROUND')}>Dừng sau vòng này</button>
      </>}
      <button className="btn ghost" disabled={disabled} onClick={() => control('STOP_NOW')}>Dừng ngay</button>
    </div>}
    {retry && <div className="workspace-controls">
      <button disabled={pending || !canConfirm(retry)} onClick={() => void send(retry)}>Thử lại lệnh vừa gửi</button>
      <button disabled={pending} onClick={() => { setRetry(null); setReview(null) }}>Đóng lệnh</button>
    </div>}
    {current.jobs.length === 0 && active && <p>Đang chuẩn bị danh sách nhóm.</p>}
    <div className="execution-cards">
      {current.jobs.filter(job => !highlight || highlight === job.id).map(job => {
        const [operation, title, effect] = permissions[job.status] ?? []
        const usable = operation && (operation !== 'DISPATCH' ||
          current.admission_enabled && ['RUNNING', 'DRAINING'].includes(campaign.state))
        const count = (state: string) => job.members.filter(item => item.state === state).length
        return <article key={job.id} className="execution-card">
          <h4>{job.stage} · {job.arm === 'SINGLE' ? 'Ca đơn' : job.arm} · <code>{job.id.slice(-8)}</code></h4>
          <Badge status={job.status} />
          <ExecutionFacts facts={[
            ['Lần gửi', job.sends], ['Đã nhận', count('RECEIVED')],
            ['Nhả suất', count('RELEASED')], ['Còn giữ', count('HELD')],
          ]} />
          {job.source_charged > 0 && <p>{job.source_charged} lượt tính cho Rescue / Robustness</p>}
          {job.reason && <p>{job.reason}</p>}
          {job.wait_until && <p>Chờ đến {executionTime(job.wait_until)}</p>}
          <p className="observer-clock">Cập nhật {executionTime(job.updated_at)}</p>
          {job.approval && <p>Hiệu lực xác nhận đến {executionTime(job.approval.expires_at)}</p>}
          <div className="workspace-controls">
            {usable && <button disabled={disabled} onClick={() => setReview({ row: campaign, route: 'approvals',
              body: { job_id: job.id, job_revision: job.revision, operation, manifest_digest: job.digest, minutes: 10 },
              id: crypto.randomUUID(), title, effect, job })}>{title}</button>}
            {approvedForRead(job) && <button disabled={disabled} onClick={() => setReview({ row: campaign, route: 'reconcile',
              body: { job_id: job.id, job_revision: job.revision }, id: crypto.randomUUID(), title: 'Yêu cầu đối soát',
              effect: 'Ghi yêu cầu đọc chứng từ cho nhóm này. Không tạo lượt gửi mô phỏng mới.', job })}>Yêu cầu đối soát</button>}
          </div>
        </article>
      })}
    </div>
    {review && !retry && <ActionDialog title={review.title} close={() => setReview(null)} pending={pending}
      blocked={!canConfirm(review)} confirm={() => void send(review)}
      confirmLabel={review.route === 'approvals' ? 'Xác nhận danh sách' : 'Xác nhận lệnh'}>
      <ExecutionScope scope={scope}><code>{campaign.id}</code><span>Phiên bản {review.row.revision}</span></ExecutionScope>
      <p>{review.effect}</p>
      {review.job && <section aria-label="Xác nhận danh sách chính xác">
        <p>{review.job.manifest.length} công thức · Nhóm <code>{review.job.id}</code></p>
        {review.route === 'approvals' && <p>Xác nhận có hiệu lực tối đa 10 phút trong phiên hiện tại.</p>}
        <p>Mã danh sách <code>{review.job.digest}</code></p>
        {review.job.alpha_id && <p>Alpha cần kiểm tra <code>{review.job.alpha_id}</code></p>}
        <ul>{review.job.manifest.map(({ trial, candidate }) => <li key={trial}>
          <code>{candidate.expression}</code> · <code>{JSON.stringify(candidate.settings)}</code>
        </li>)}</ul>
        {review.job.warnings.length > 0 && <p>Cảnh báo {review.job.warnings.join(' · ')}</p>}
      </section>}
      {!canConfirm(review) && <p role="status">{lockReason || 'Ca hoặc quyền điều khiển đã thay đổi. Hãy mở yêu cầu mới.'}</p>}
    </ActionDialog>}
  </section>
}
