import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  Badge, Facts, Feedback, JobEvidenceStamp, Reasons, ScopeBoundary, State, Table, VerifiedLinks,
  formText, onForm, useExpiryRefresh, useOpsAction, useOpsQuery,
} from './OpsCenterShared'
import type { Schema } from './OpsCenterShared'
import {
  approvalBasis, buildJobApproval, eligibleJobActions, formatEvidenceValue, jobApprovalOperations,
  jobBlockers, opsClient, opsCommand, queueAggregate, queueClaimBlockers, queueSettlementOptions,
  sanitizeReceipt, scopedQueueItems, usableConfirmation,
} from './opsCenterModel.mjs'
import type { JobAction, OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'
import { CampaignAuditReturn } from './campaigns/HistoryAudit'
import { WorkspaceHeading } from '../ReviewWorkspace'
import { ExecutionScope } from '../ExecutionWorkspace'

type Job = Schema<'Job'>
type QueueItem = Schema<'QueueItem'>
type QueuePage = Schema<'QueuePage'>
type Action = ReturnType<typeof useOpsAction>
const pageSize = 25
const checkKinds = ['PRODUCTION', 'SELF', 'PP'] as const
const actionLabels: Record<JobAction, string> = {
  CONFIRM: 'CONFIRM · Lưu xác nhận', DISPATCH: 'DISPATCH · Điều phối',
  CANCEL: 'CANCEL · Hủy tác vụ', TRACK_RECEIPT: 'TRACK_RECEIPT · Theo dõi biên nhận',
  PAUSE_TRACKING: 'PAUSE_TRACKING · Tạm dừng theo dõi', RECONCILE: 'RECONCILE · Đối soát',
}

export function JobCenterView({ scope }: { scope: OpsScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedJobs scope={verified} />}</ScopeBoundary>
}

function ScopedJobs({ scope }: { scope: VerifiedOpsScope }) {
  const { region } = scope
  const [accountView, setAccountView] = useState(false)
  const [search] = useSearchParams()
  const [jobId, setJobId] = useState(() => search.get('job') || '')
  const [queueId, setQueueId] = useState('')
  const [jobsOffset, setJobsOffset] = useState(0)
  const [queueOffset, setQueueOffset] = useState(0)
  const partition = accountView ? null : region

  const jobs = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/jobs', {
    query: { ...(partition ? { region: partition } : { view: 'account' }), limit: pageSize, offset: jobsOffset }, signal,
  }), [partition, jobsOffset]))
  const loadJob = useCallback((signal: AbortSignal) => opsClient.get('/jobs/{job_id}', {
    params: { job_id: jobId }, query: partition ? { region: partition } : { view: 'account' }, signal,
  }), [jobId, partition])
  const jobDetail = useOpsQuery(jobId ? loadJob : null)
  const queue = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/correlation-queue', {
    query: { region, limit: pageSize, offset: queueOffset }, signal,
  }), [region, queueOffset]))
  const loadQueueItem = useCallback((signal: AbortSignal) => opsClient.get('/correlation-queue/{queue_id}', {
    params: { queue_id: queueId }, query: { region }, signal,
  }), [queueId, region])
  const queueDetail = useOpsQuery(queueId ? loadQueueItem : null)
  const item = queueDetail.data?.region === region ? queueDetail.data : undefined
  const linkedId = item?.job_id
  const linkedJob = useOpsQuery(useCallback((signal: AbortSignal) => linkedId
    ? opsClient.get('/jobs/{job_id}', { params: { job_id: linkedId }, query: { region }, signal })
    : Promise.resolve(undefined), [linkedId, region]))
  const refresh = () => {
    jobs.reload()
    jobDetail.reload()
    queue.reload()
    queueDetail.reload()
    linkedJob.reload()
  }
  const action = useOpsAction(refresh)
  const readyJob = jobDetail.data?.region === partition ? jobDetail.data : undefined
  const queueDeadline = queue.data?.retry_not_before
  const reloadQueue = queue.reload
  const reloadItem = queueDetail.reload

  useEffect(() => {
    const delay = queueDeadline ? Date.parse(queueDeadline) - Date.now() : 0
    if (!(delay > 0 && delay < 2147483647)) return
    const timer = window.setTimeout(() => { reloadQueue(); reloadItem() }, delay + 1)
    return () => window.clearTimeout(timer)
  }, [queueDeadline, reloadQueue, reloadItem])

  function enqueue(data: FormData) {
    const alpha_id = formText(data, 'alpha')
    const source_ref = formText(data, 'source')
    const check_kind = checkKinds.find(kind => kind === formText(data, 'kind'))
    const priority = Number(formText(data, 'priority'))
    action.run(async requestId => {
      if (!alpha_id || !source_ref || !check_kind || ![0, 1, 2].includes(priority)) {
        throw new Error('Nhập Alpha ID, hồ sơ nguồn, loại kiểm tra và mức ưu tiên.')
      }
      const result = await opsClient.post('/correlation-queue/enqueue', {
        ...opsCommand(scope, 0, requestId), alpha_id, source_ref, check_kind, priority,
      })
      setQueueId(result.item?.region === region ? result.item.id : '')
      setQueueOffset(0)
      return result.deduplicated ? 'Yêu cầu đã được gộp vào hàng đợi.' : 'Đã thêm yêu cầu vào hàng đợi.'
    })
  }

  return <>
    <WorkspaceHeading title="Trung tâm tác vụ" level={2}
      description={accountView ? 'Tác vụ cấp tài khoản' : 'Tác vụ theo vùng ' + scope.region}
      actions={<button type="button" disabled={action.locked} onClick={refresh}>Làm mới</button>} />
    <CampaignAuditReturn region={scope.region} account={scope.account} />
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {action.notice && <p role="status">{action.notice}</p>}
    <div className="ops-grid">
      <section className="ops-card">
        <h3>Tác vụ đã lưu</h3>
        <label>Phạm vi danh sách<select value={accountView ? 'account' : 'region'} disabled={action.locked}
          onChange={event => { setAccountView(event.target.value === 'account'); setJobsOffset(0); setJobId('') }}>
          <option value="region">{region}</option><option value="account">Cấp tài khoản</option>
        </select></label>
        <Feedback {...jobs} />
        {jobs.data && (jobs.data.items.length
          ? <Table caption="Tác vụ theo phạm vi" headers={['Tác vụ và nguồn', 'Trạng thái', 'Thời điểm chuyển']}>
            {jobs.data.items.map(job => <tr key={job.id}>
              <td><button type="button" disabled={action.locked} aria-pressed={jobId === job.id}
                onClick={() => setJobId(job.id)}>{job.id}</button><br />{job.source_branch} · {job.source_ref}</td>
              <td><Badge status={job.status} />{job.reason && <p>{job.reason}</p>}</td>
              <td><JobEvidenceStamp changed={job.state_changed_at} updated={job.updated_at} /></td>
            </tr>)}
          </Table> : <State kind="EMPTY">Chưa có tác vụ trong phạm vi này.</State>)}
        {jobs.data && <PageActions offset={jobsOffset} next={jobs.data.next_offset}
          disabled={action.locked || jobs.loading} change={setJobsOffset} />}
      </section>
      <section className="ops-card">
        <h3>Chi tiết tác vụ</h3>
        <Feedback {...jobDetail} />
        {!jobId && <State kind="EMPTY">Chọn một tác vụ để xem xác nhận và bằng chứng.</State>}
        {readyJob && <JobDetail key={readyJob.id + ':' + readyJob.revision}
          job={readyJob} scope={scope} action={action} disabled={action.locked || jobDetail.loading || Boolean(jobDetail.error)}
          recheck={loadJob} />}
      </section>
    </div>
    <section className="ops-card">
      <h3>Hàng đợi Correlation</h3>
      <Feedback {...queue} />
      {queue.data && <div className="ops-card">
        <h4>Suất và thời gian chờ cấp tài khoản</h4>
        <Badge status={queue.data.account_slot} /><Facts values={queueAggregate(queue.data)} />
      </div>}
      <form onSubmit={onForm(enqueue)}>
        <fieldset className="ops-form" disabled={action.locked}>
          <legend>Thêm yêu cầu Correlation</legend>
          <label>Alpha ID<input name="alpha" required /></label>
          <label>Tham chiếu nguồn đã xác minh<input name="source" required /></label>
          <label>Loại kiểm tra<select name="kind">{checkKinds.map(kind => <option key={kind}>{kind}</option>)}</select></label>
          <label>Mức ưu tiên<select name="priority" defaultValue="1">
            <option value="2">2 · Cao</option><option value="1">1 · Thường</option><option value="0">0 · Thấp</option>
          </select></label>
          <div><button>Thêm vào hàng đợi</button></div>
        </fieldset>
      </form>
      <div className="ops-grid">
        <div className="ops-stack">
          {queue.data && <QueueList page={queue.data} scope={scope} selected={queueId} open={setQueueId}
            disabled={action.locked} />}
          {queue.data && <PageActions offset={queueOffset} next={queue.data.next_offset}
            disabled={action.locked || queue.loading} change={setQueueOffset} />}
        </div>
        <div className="ops-stack">
          <Feedback {...queueDetail} />
          {linkedId && <Feedback {...linkedJob} />}
          {!queueId && <State kind="EMPTY">Chọn một mục để xem vị trí và biên nhận.</State>}
          {item && queue.data && <QueueDetail key={item.id + ':' + item.revision} page={queue.data}
            item={item} job={linkedJob.data} scope={scope} recheck={loadQueueItem} action={action}
            disabled={action.locked || queue.loading || queueDetail.loading || linkedJob.loading
              || Boolean(queue.error || queueDetail.error || linkedJob.error)}
            openJob={id => { setAccountView(false); setJobId(id) }} />}
        </div>
      </div>
    </section>
  </>
}

function PageActions({ offset, next, disabled, change }: {
  offset: number; next: number | null; disabled: boolean; change: (offset: number) => void
}) {
  if (!offset && next === null) return null
  return <div className="ops-actions">
    <button type="button" disabled={disabled || !offset} onClick={() => change(Math.max(0, offset - pageSize))}>Trang trước</button>
    <button type="button" disabled={disabled || next === null} onClick={() => { if (next !== null) change(next) }}>Trang sau</button>
  </div>
}

function JobDetail({ job, scope, action, disabled, recheck }: {
  job: Job; scope: VerifiedOpsScope; action: Action; disabled: boolean; recheck: (signal: AbortSignal) => Promise<Job>
}) {
  useExpiryRefresh(job.approval?.expires_at)
  const actions = eligibleJobActions(job)
  const blockers = jobBlockers(job)
  const basis = approvalBasis(job, scope)
  const operations = jobApprovalOperations(job)
  const params = { job_id: job.id }
  const command = (requestId: string) => ({
    request_id: requestId, expected_revision: job.revision, ...(job.region === null ? { view: 'account' as const } : { region: scope.region }),
  })
  const refreshLinks = useCallback(async (signal: AbortSignal) => {
    const fresh = await recheck(signal)
    return { links: fresh.links, region: fresh.region }
  }, [recheck])

  function transition(kind: Schema<'JobTransition'>['action'], data?: FormData) {
    if (disabled || !eligibleJobActions(job).includes(kind)) return
    action.run(async requestId => {
      const body: Schema<'JobTransition'> = { ...command(requestId), action: kind }
      if (kind === 'CONFIRM' && data) {
        const operation = operations.filter(op => data.getAll('operation').includes(op))
        const expires = new Date(formText(data, 'expires') + 'Z')
        const approval = buildJobApproval(job, {
          operation, approved_send_cap: Number(formText(data, 'cap')),
          expires_at: Number.isFinite(expires.getTime()) ? expires.toISOString() : '',
          acknowledged_warning_ids: formText(data, 'warnings').split(/[\s,]+/u).filter(Boolean),
        })
        if (!approval) throw new Error('Kiểm tra thao tác, trần gửi, thời hạn UTC và mã cảnh báo.')
        body.approval = approval
      }
      if (kind === 'TRACK_RECEIPT' || (kind === 'DISPATCH' && job.operation_kind === 'BRAIN')) {
        const confirmation = usableConfirmation(job, kind)
        if (!confirmation) throw new Error('Cần xác nhận còn hiệu lực cho thao tác này.')
        body.confirmation_id = confirmation
      }
      const result = await opsClient.post('/jobs/{job_id}/transition', body, { params })
      return kind + ' · ' + result.status
    })
  }

  const evidenceRefs = (data: FormData) => formText(data, 'evidence').split(/[\s,]+/u).filter(Boolean)
  const needsProof = job.budget.used > 0 || job.receipt !== null
  function cancel(data: FormData) {
    if (disabled || !eligibleJobActions(job).includes('CANCEL')) return
    action.run(async requestId => {
      const reason = formText(data, 'reason')
      const settlement_ref = formText(data, 'proof')
      if (!reason || (needsProof && !settlement_ref)) throw new Error('Cần lý do và hồ sơ kết thúc nếu tác vụ đã gửi.')
      const result = await opsClient.post('/jobs/{job_id}/cancel', {
        ...command(requestId), reason, ...(settlement_ref ? { settlement_ref } : {}),
      }, { params })
      return 'CANCEL · ' + result.status
    })
  }

  const readId = usableConfirmation(job, 'RECONCILE_READ')
  function reconcile(data: FormData) {
    if (disabled || !eligibleJobActions(job).includes('RECONCILE')) return
    action.run(async requestId => {
      const requested = formText(data, 'mode')
      const mode = requested === 'AUTHORIZED_READ' || requested === 'CLOSE_SETTLED' ? requested : 'LOCAL_EVIDENCE'
      const reason = formText(data, 'reason')
      const evidence_refs = evidenceRefs(data)
      const confirmation_id = mode === 'AUTHORIZED_READ' ? usableConfirmation(job, 'RECONCILE_READ') : null
      if (!reason || (mode === 'AUTHORIZED_READ' && !confirmation_id) || (mode === 'CLOSE_SETTLED' && !evidence_refs.length)) {
        throw new Error('Cần lý do, xác nhận đọc hoặc bằng chứng kết thúc phù hợp với chế độ đối soát.')
      }
      const result = await opsClient.post('/jobs/{job_id}/reconcile', {
        ...command(requestId), mode, reason, evidence_refs, ...(confirmation_id ? { confirmation_id } : {}),
      }, { params })
      return 'RECONCILE · ' + result.status
    })
  }

  return <>
    <ExecutionScope scope={job.region === null ? undefined : { region: job.region }}>
      <span>{job.region === null ? 'Cấp tài khoản' : job.source_branch}</span><code>{job.id}</code>
    </ExecutionScope>
    <p><Badge status={job.status} />{job.reason && <> · {job.reason}</>}</p>
    <Facts values={{
      'Loại thao tác': job.operation_kind, 'Lần thực hiện': job.attempt_no, 'Lần trước': job.retry_of_job_id,
      'Kết thúc': job.terminal_at, 'Theo dõi': job.monitoring_status,
    }} />
    <JobEvidenceStamp changed={job.state_changed_at} updated={job.updated_at} />
    <div className="ops-card">
      <h4>Căn cứ xác nhận</h4>
      <Badge status={job.approval?.status ?? 'EMPTY'} />
      <Facts values={{ ...basis, operation: basis.operation.join(', '), reason: job.approval?.reason }} />
    </div>
    <div className="ops-card"><h4>Ngân sách gửi</h4><Facts values={{ ...job.budget }} /></div>
    {blockers.length > 0 && <State kind="BLOCKED"><Reasons items={blockers} /></State>}
    <ReceiptTable receipts={[job.receipt]} />
    <details><summary>Bằng chứng tác vụ và mốc theo dõi</summary>
      <pre>{JSON.stringify({ checkpoint: job.checkpoint, evidence: job.evidence }, null, 2)}</pre>
    </details>
    {job.region === scope.region && <VerifiedLinks links={job.links} scope={scope} recheck={refreshLinks} disabled={disabled} />}
    {actions.includes('CONFIRM') && <form onSubmit={onForm(data => transition('CONFIRM', data))}>
      <fieldset className="ops-form" disabled={disabled}>
        <legend>Xác nhận theo căn cứ trên</legend>
        {operations.map(op => <label className="ops-check" key={op}><input type="checkbox" name="operation" value={op} />{op}</label>)}
        <label>Trần lượt gửi đã duyệt<input type="number" name="cap" min={0} max={Math.min(1, job.budget.remaining)} defaultValue={0} required /></label>
        <label>Hết hiệu lực (UTC)<input name="expires" type="datetime-local" required /></label>
        <label>Mã cảnh báo đã đọc<input name="warnings" placeholder="Phân cách bằng dấu phẩy" /></label>
        <div><button>{actionLabels.CONFIRM}</button></div>
      </fieldset>
    </form>}
    <div className="ops-actions">{(['DISPATCH', 'TRACK_RECEIPT', 'PAUSE_TRACKING'] as const).filter(kind => actions.includes(kind))
      .map(kind => <button key={kind} type="button" disabled={disabled} onClick={() => transition(kind)}>{actionLabels[kind]}</button>)}</div>
    {actions.includes('CANCEL') && <form onSubmit={onForm(cancel)}>
      <fieldset className="ops-form" disabled={disabled}>
        <legend>Hủy tác vụ</legend>
        <label>Lý do<input name="reason" required /></label>
        <label>Tham chiếu kết thúc đã xác minh<input name="proof" required={needsProof} /></label>
        <div><button>{actionLabels.CANCEL}</button></div>
      </fieldset>
    </form>}
    {actions.includes('RECONCILE') && <form onSubmit={onForm(reconcile)}>
      <fieldset className="ops-form" disabled={disabled}>
        <legend>Đối soát lượt hiện tại</legend>
        <label>Chế độ<select name="mode">
          <option value="LOCAL_EVIDENCE">Bằng chứng tại chỗ</option>
          <option value="AUTHORIZED_READ" disabled={!readId}>Đọc theo xác nhận</option>
          <option value="CLOSE_SETTLED">Kết thúc theo bằng chứng</option>
        </select></label>
        <label>Lý do<input name="reason" required /></label>
        <label>Tham chiếu bằng chứng<input name="evidence" placeholder="Phân cách bằng dấu phẩy" /></label>
        <div><button>{actionLabels.RECONCILE}</button></div>
      </fieldset>
    </form>}
    {actions.length === 0 && <State kind="BLOCKED">Hiện chưa có thao tác hợp lệ cho tác vụ này.</State>}
  </>
}

function ReceiptTable({ receipts }: { receipts: readonly (Schema<'Receipt'> | null)[] }) {
  const safe = receipts.flatMap(receipt => {
    const value = sanitizeReceipt(receipt)
    return value ? [value] : []
  })
  return safe.length ? <Table caption="Biên nhận công khai" headers={['ID', 'Nhận lúc', 'Trạng thái', 'Nguồn']}>
    {safe.map((receipt, index) => <tr key={receipt.id + ':' + index}>
      <td>{receipt.id}</td><td>{receipt.received_at}</td><td><Badge status={receipt.status} /></td><td>{receipt.source}</td>
    </tr>)}
  </Table> : <State kind="EMPTY">Chưa có biên nhận đã xác minh.</State>
}

function QueueList({ page, scope, selected, open, disabled }: {
  page: QueuePage; scope: VerifiedOpsScope; selected: string; open: (id: string) => void; disabled: boolean
}) {
  const items = scopedQueueItems(page, scope)
  return items.length ? <Table caption="Hàng đợi theo ưu tiên và thứ tự tiếp nhận"
    headers={['Alpha · Kiểm tra', 'Ưu tiên / Vị trí', 'Trạng thái', 'Chờ (giây)']}>
    {items.map(item => <tr key={item.id}>
      <td><button type="button" aria-pressed={selected === item.id} disabled={disabled}
        onClick={() => open(item.id)}>{item.alpha_id} · {item.check_kind}</button></td>
      <td className="numeric">{item.priority} / {formatEvidenceValue(item.position)}</td><td><Badge status={item.status} /></td>
      <td className="numeric">{formatEvidenceValue(item.wait_seconds)}{item.hold_reason && <p>{item.hold_reason}</p>}</td>
    </tr>)}
  </Table> : <State kind="EMPTY">Chưa có mục hàng đợi trong phạm vi này.</State>
}

function QueueDetail({ page, item, job, scope, action, disabled, recheck, openJob }: {
  page: QueuePage; item: QueueItem; job: Job | undefined; scope: VerifiedOpsScope; action: Action; disabled: boolean
  recheck: (signal: AbortSignal) => Promise<QueueItem>; openJob: (id: string) => void
}) {
  useExpiryRefresh(job?.approval?.expires_at)
  const blockers = queueClaimBlockers(page, item, job, scope)
  const options = queueSettlementOptions(item, job, page)
  const refreshLinks = useCallback(async (signal: AbortSignal) => {
    const fresh = await recheck(signal)
    return { links: fresh.links, region: fresh.region, alphaId: fresh.alpha_id }
  }, [recheck])

  function claim() {
    if (disabled || !job || queueClaimBlockers(page, item, job, scope).length) return
    const confirmation_id = usableConfirmation(job, 'DISPATCH')
    if (!confirmation_id) return
    action.run(async requestId => {
      const result = await opsClient.post('/correlation-queue/claim-next', {
        ...opsCommand(scope, item.revision, requestId), candidate_id: item.id, confirmation_id,
      })
      return 'Claim-next · ' + result.status
    })
  }

  function settle(data: FormData) {
    if (disabled) return
    const disposition = options.find(option => option === formText(data, 'disposition'))
    if (!disposition) return
    action.run(async requestId => {
      const reason = formText(data, 'reason')
      const evidence_refs = formText(data, 'evidence').split(/[\s,]+/u).filter(Boolean)
      const retry_deadline_ref = formText(data, 'deadline')
      if (!reason || (!evidence_refs.length && !retry_deadline_ref) || (disposition === 'THROTTLE_VERIFIED' && !retry_deadline_ref)) {
        throw new Error('Cần lý do và tham chiếu bằng chứng đã xác minh.')
      }
      const result = await opsClient.post('/correlation-queue/{queue_id}/settle', {
        ...opsCommand(scope, item.revision, requestId), disposition, reason, evidence_refs,
        ...(disposition === 'THROTTLE_VERIFIED' ? { retry_deadline_ref } : {}),
      }, { params: { queue_id: item.id } })
      return 'Settle · ' + result.item.status
    })
  }

  const latest = sanitizeReceipt(item.receipt)
  const history = item.receipt_history
  return <section className="ops-card">
    <h4>{item.alpha_id} · {item.check_kind}</h4>
    <Badge status={item.status} />
    <Facts values={{
      ID: item.id, Region: item.region, Revision: item.revision, 'Tác vụ liên kết': item.job_id,
      priority: item.priority, position: item.position, holds_slot: item.holds_slot,
      retry_not_before: item.retry_not_before, wait_seconds: item.wait_seconds, hold_reason: item.hold_reason,
      'Tiếp nhận': item.created_at, 'Cập nhật': item.updated_at, 'Lý do': item.reason,
    }} />
    <Reasons items={item.requesters.filter(requester => requester.region === scope.region)
      .map(requester => requester.source_branch + ' · ' + requester.source_ref)} />
    <ReceiptTable receipts={latest && !history.some(receipt => sanitizeReceipt(receipt)?.id === latest.id)
      ? [...history, latest] : history} />
    <VerifiedLinks links={item.links} scope={scope} alphaId={item.alpha_id} recheck={refreshLinks} disabled={disabled} />
    {blockers.length > 0 && <State kind="BLOCKED">Điều kiện giữ suất<Reasons items={blockers} /></State>}
    <div className="ops-actions">
      {item.job_id && <button type="button" disabled={disabled} onClick={() => openJob(item.job_id ?? '')}>Mở tác vụ liên kết</button>}
      <button type="button" disabled={disabled || blockers.length > 0} onClick={claim}>Claim-next · Giữ suất</button>
    </div>
    {options.length > 0 && <form onSubmit={onForm(settle)}>
      <fieldset className="ops-form" disabled={disabled}>
        <legend>Settle · Ghi nhận kết quả hàng đợi</legend>
        <label>Kết quả<select name="disposition">{options.map(option => <option key={option}>{option}</option>)}</select></label>
        <label>Lý do<input name="reason" required /></label>
        <label>Tham chiếu bằng chứng<input name="evidence" placeholder="Phân cách bằng dấu phẩy" /></label>
        {options.includes('THROTTLE_VERIFIED') && <label>Tham chiếu thời hạn Retry-After<input name="deadline" /></label>}
        <div><button>Ghi nhận kết quả</button></div>
      </fieldset>
    </form>}
  </section>
}
