
import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { CampaignRequestError } from './api'
import { CampaignControls } from './CampaignControls'
import { CampaignDiagram } from './CampaignDiagram'
import { Comparison } from './Comparison'
import { HistoryAudit } from './HistoryAudit'
import { AllocationView } from './AllocationView'
import { DirectionResults } from './SearchDirections'
import { campaignLink, dossierLink, probeLink } from './links'
import { mergeObserver, observerStale, type CampaignSelect } from './observerModel.mjs'
import { observe, type ObserverData } from './observerApi'
import { StageTable } from './StageTable'
import { WorkspaceHeading } from '../../ReviewWorkspace'
import { ExecutionScope, executionTime } from '../../ExecutionWorkspace'
import { Badge } from '../OpsCenterShared'

const label: Record<string, string> = {
  proposed: 'Đề xuất', guard: 'Qua Guard', received: 'Sim mới thực nhận',
  fitness: 'Đạt Fitness', correlation: 'Qua correlation', brain_pass: 'BRAIN PASS',
}
export function Observer({ query, scopeKey, account }: { query: CampaignSelect; scopeKey: string; account: string }) {
  const [, setQuery] = useSearchParams()
  const current = useRef<ObserverData | null>(null)
  const [data, setData] = useState<ObserverData | null>(null)
  const [notice, setNotice] = useState('')
  const [connectionProblem, setConnectionProblem] = useState('')
  const [dataFilter, setDataFilter] = useState('')
  const retryNotBefore = useRef(0)
  const acceptedWatermark = useRef<number | null>(null)
  const manualRead = useRef<() => void>()
  const last = useRef<number | null>(null)
  const [stale, setStale] = useState(false)
  const filterKey = JSON.stringify(
    ['arm', 'lab', 'round', 'family', 'status', 'node'].map(key => query[key as keyof CampaignSelect] ?? null)
  )

  useEffect(() => {
    const controller = new AbortController()
    let busy = false
    let polling: number | undefined
    current.current = null
    const schedule = (delay: number) => {
      if (polling !== undefined) window.clearTimeout(polling)
      polling = window.setTimeout(cycle, Math.min(delay, 2147483647))
    }
    async function cycle() {
      if (busy || document.hidden || controller.signal.aborted) return
      const remaining = retryNotBefore.current - Date.now()
      if (remaining > 0) { schedule(remaining); return }
      busy = true
      let next = 2000
      try {
        const reply = await observe(query, scopeKey, current.current?.bookmark, controller.signal)
        if (controller.signal.aborted) return
        if (reply.mode !== 'RESET' && acceptedWatermark.current !== null && reply.watermark < acceptedWatermark.current) {
          setConnectionProblem('Đã bỏ qua phản hồi có mốc thấp hơn ảnh đang hiển thị.')
          return
        }
        const snapshot = mergeObserver(current.current, reply, scopeKey)
        if (!snapshot) return
        current.current = snapshot
        acceptedWatermark.current = snapshot.watermark
        last.current = Date.now()
        retryNotBefore.current = 0
        setStale(false)
        setDataFilter(filterKey)
        setConnectionProblem('')
        setNotice(reply.mode === 'RESET' ? 'Đã tải lại ảnh trạng thái sau khi mốc cũ hết hiệu lực.' : '')
        setData(snapshot)
        if (reply.more) next = 0
      } catch (error) {
        if (controller.signal.aborted) return
        if (error instanceof CampaignRequestError && [401, 403, 404].includes(error.status)) {
          const missing = error.status === 404 && !current.current
          current.current = null
          acceptedWatermark.current = null
          last.current = null
          setData(null)
          setNotice(missing ? 'Không tìm thấy chiến dịch đã lưu trong phạm vi này.' : 'Phiên hoặc quyền xem chiến dịch đã đổi.')
          if (missing) {
            controller.abort()
            return
          }
          window.dispatchEvent(new Event('campaign-scope-invalid'))
        } else if (error instanceof CampaignRequestError && error.status === 429) {
          retryNotBefore.current = Math.max(Date.now() + 1000, error.retryAt ?? Date.now() + 5000)
          next = retryNotBefore.current - Date.now()
          setConnectionProblem('Nguồn tạm giới hạn (429). Lần đọc tiếp từ ' +
            executionTime(retryNotBefore.current / 1000) + '.')
        } else {
          setConnectionProblem('Mất kết nối với nguồn theo dõi. Đang giữ ảnh đã đọc gần nhất.')
        }
      } finally {
        busy = false
        if (!controller.signal.aborted) schedule(next)
      }
    }
    manualRead.current = () => { void cycle() }
    void cycle()
    const clock = window.setInterval(() => setStale(observerStale(Date.now(), last.current)), 250)
    const visible = () => { if (!document.hidden) void cycle() }
    document.addEventListener('visibilitychange', visible)
    return () => {
      controller.abort()
      manualRead.current = undefined
      window.clearInterval(clock)
      if (polling !== undefined) window.clearTimeout(polling)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [query.campaign, query.region, scopeKey, filterKey])

  function change(patch: CampaignSelect) {
    const next = campaignLink({ ...query, ...patch })
    setQuery(next.split('?')[1] ?? '')
  }
  const choose = (node: string) => change({ node: query.node === node ? '' : node, job: '' })
  if (!data) return <>
    <p role="status">{notice || connectionProblem || 'Đang đọc System Observer…'}</p>
    {notice && <Link to={campaignLink({ region: query.region })}>Danh sách chiến dịch</Link>}
  </>
  const snapshot = { campaign: data.campaign, durable: data.durable, admission_enabled: data.admission_enabled,
    jobs: data.jobs, stop_mode: data.stop_mode }
  const requestedJob = query.job && data.jobs.find(job => job.id === query.job)
  const updatingFilters = dataFilter !== filterKey
  const commandBlocker = connectionProblem || (stale ? 'Dữ liệu cũ. Cần đọc được trạng thái mới trước khi điều khiển.'
    : updatingFilters ? 'Đang đọc trạng thái cho bộ lọc đã chọn.' : undefined)
  const unresolved = data.jobs.filter(job => job.status === 'RECONCILE_REQUIRED').length
  const settings = data.campaign.preview?.settings
  return <div className="campaign029 campaign-observer">
    <WorkspaceHeading title="System Observer" level={2} description={'Ca ' + data.campaign.id.slice(0, 8)}
      actions={<><Link className="btn ghost" to={campaignLink({ region: query.region })}>Danh sách chiến dịch</Link>
        <button type="button" className="btn ghost" onClick={() => manualRead.current?.()}>Làm mới trạng thái</button></>} />
    <section className="campaign029-pane" aria-label="Tình trạng nguồn">
      <ExecutionScope scope={{ ...settings, region: data.campaign.region }}><Badge status={data.campaign.state} />
        <span>{data.stop_mode === 'AFTER_ROUND' ? 'Dừng sau vòng này' : data.stop_mode === 'NOW' ? 'Đang dừng ngay' : null}</span>
      </ExecutionScope>
      <p role="status" className={commandBlocker ? 'observer-stale' : undefined}>
        {stale ? 'Dữ liệu cũ' : updatingFilters ? 'Đang cập nhật bộ lọc' : 'Đã đọc ảnh trạng thái'}
        {connectionProblem && ' · ' + connectionProblem}{!connectionProblem && notice && ' · ' + notice}</p>
      <p className="observer-clock">Sự kiện cuối {executionTime(data.source.updated_at)} · Ảnh lúc {executionTime(data.source.server_at)}
        {' · '}Mốc {data.watermark}</p>
      <dl className="campaign029-metrics">
        <div><dt>Sim mới nhận</dt><dd>{data.budget.received}</dd></div>
        <div><dt>Dùng lại</dt><dd>{data.budget.reused}</dd></div>
        <div><dt>Suất còn giữ</dt><dd>{data.budget.held}</dd></div>
        <div><dt>Nhóm cần đối soát</dt><dd>{unresolved}</dd></div>
        <div><dt>Trần ca</dt><dd>{data.campaign.preview?.comparison
          ? data.campaign.preview.comparison.physical_cap + ' vật lý · ' + data.campaign.preview.comparison.per_arm + ' mỗi nhánh'
          : data.campaign.preview?.budget ?? 'Chưa xác minh'}</dd></div>
        <div><dt>Quota tài khoản</dt><dd title={data.account.quota.reason}>
          {data.account.quota.remaining ?? 'Chưa xác minh'}</dd></div>
        <div><dt>Suất corr tài khoản</dt><dd>{data.account.correlation.account_slot === 'HELD' ? 'Đang giữ' : 'Trống'}
          {' · '}{data.account.correlation.account_waiting} mục chờ</dd></div>
      </dl>
      {data.account.correlation.hold_reason && <p>Điều kiện chờ corr {data.account.correlation.hold_reason}
        {' · '}{executionTime(data.account.correlation.retry_not_before)}</p>}
      <nav className="workspace-controls" aria-label="Đi tới phần theo dõi">
        <a href="#campaign-stages">Tiến độ từng bước</a>
        {data.durable && <a href="#campaign-controls">Nhóm và đối soát</a>}
        <button type="button" className="btn ghost sm" onClick={() => change({ audit: query.audit ? '' : 'observer', version: '' })}>
          {query.audit ? 'Đóng kiểm toán' : 'Mở kiểm toán và xuất dữ liệu'}</button>
      </nav>
    </section>
    <section className="campaign029-pane" aria-label="Phễu chiến dịch">
      <h3>Phễu nghiên cứu</h3>
      <p className="observer-clock">Phễu theo bộ lọc. Ngân sách phía trên tính toàn ca.</p>
      <dl className="campaign029-metrics">{data.funnel.map(gate => <div key={gate.id}>
        <dt>{label[gate.id] || gate.id}</dt>
        <dd>{gate.count ?? 'Chưa rõ'} / {gate.denominator ?? 'Chưa rõ'}</dd>
      </div>)}</dl>
    </section>
    <details className="campaign029-pane observer-filters" aria-label="Bộ lọc Observer">
      <summary>Bộ lọc Observer</summary>
      <div className="campaign029-form">
        <label>Nhánh<select value={query.arm ?? ''} onChange={event => change({ arm: event.target.value })}>
          <option value="">Mọi nhánh</option><option value="SINGLE">Ca đơn</option>
          <option value="A">A</option><option value="B">B</option>
        </select></label>
        <label>Lab<select value={query.lab ?? ''} onChange={event => change({ lab: event.target.value })}>
          <option value="">Mọi Lab</option>
          {[...new Set([...data.nodes.map(node => node.lab), ...(query.lab ? [query.lab] : [])])].map(item => <option key={item}>{item}</option>)}
        </select></label>
        {(['round', 'family', 'status'] as const).map((field, i) =>
          <form key={field} onSubmit={event => {
            event.preventDefault()
            change({ [field]: String(new FormData(event.currentTarget).get(field) ?? '') })
          }}>
            <label>{['Vòng', 'Họ tín hiệu', 'Trạng thái'][i]}<input key={query[field] ?? ''} name={field}
              type={field === 'round' ? 'number' : 'text'}
              min={field === 'round' ? 1 : undefined} max={field === 'round' ? 10000 : undefined}
              defaultValue={query[field] ?? ''} /></label>
            <button type="submit">Lọc {['vòng', 'họ', 'trạng thái'][i]}</button>
          </form>)}
      </div>
      {query.node && <button onClick={() => choose(query.node!)}>Mọi bước</button>}
    </details>
    <CampaignDiagram nodes={data.nodes} selected={query.node} select={choose} />
    <StageTable rows={updatingFilters ? [] : data.rows} nodes={data.nodes} query={query} select={choose} loading={updatingFilters} />
    {query.audit && <HistoryAudit key={filterKey + query.audit + ':' + (query.version ?? '')}
      row={data.campaign} query={query} scopeKey={scopeKey} account={account} change={change} />}
    {query.job && <section className="campaign029-pane" aria-label="Job chiến dịch">
      <h3>Job chiến dịch</h3>
      {requestedJob ? <p><code>{requestedJob.id}</code> · <Badge status={requestedJob.status} />
        {' · '}{requestedJob.reason ?? 'Không có lý do chờ'}{' · '}{executionTime(requestedJob.updated_at)}</p>
        : <p>Job không có trong sổ của ca này.</p>}
      <Link to={campaignLink({ ...query, job: '' })}>Đóng chi tiết job</Link>
    </section>}
    {data.durable && <CampaignControls row={data.campaign} snapshot={snapshot} highlight={query.job}
      blocked={commandBlocker} onUpdate={() => manualRead.current?.()} />}
    <section className="campaign029-pane">
      <h3>Ca và công việc cùng tài khoản</h3>
      <p>{data.account.independent.reason}</p>
      <ul>{data.account.campaigns.filter(row => !row.selected).map(row => <li key={row.id}>
        <Link to={campaignLink({ campaign: row.id, region: row.region })}>{row.region} · {row.state} · {row.id.slice(0, 8)}</Link>
      </li>)}</ul>
      {data.account.independent.items.length > 0 && <ul>{data.account.independent.items.map(row => <li key={row.id}>
        {row.lab} · {row.status} · {row.held_groups} nhóm đang giữ
      </li>)}</ul>}
      {data.account.independent.jobs.length > 0 && <ul>{data.account.independent.jobs.map(row => <li key={row.id}>
        {row.source_branch} · {row.status}{row.reason ? ' · ' + row.reason : ''} · <Link to={'/ops-center?' + new URLSearchParams({ job: row.id, region: data.campaign.region })}>Mở job 027</Link>
      </li>)}</ul>}
    </section>
    {data.allocations && <AllocationView campaign={data.campaign.id} region={data.campaign.region}
      rounds={data.allocations} selected={query.node === 'allocation' ? query.round : undefined} />}
    {data.directions && data.directions.length > 0 &&
      <DirectionResults items={data.directions} campaign={data.campaign.id} region={data.campaign.region} />}
    {data.comparison && <Comparison report={data.comparison} query={query.audit ? { ...query, version: '' } : query} region={data.campaign.region} />}
    {!data.comparison && data.campaign.result && <section className="campaign029-pane" aria-label="Kết quả TWN giả lập">
      <h3>Kết quả TWN giả lập</h3>
      <ul>{data.campaign.result.shortlist.map(row => <li key={row.candidate}>
        {row.dossier_id && query.campaign && query.region ? <Link to={dossierLink({
          campaign_id: query.campaign, candidate_id: row.dossier_id, region: query.region,
        }, query)}>{row.expression}</Link> : row.expression}
        {' · '}{row.native} · {row.robustness} · {row.staging}
      </li>)}</ul>
      <ul>{data.campaign.result.probe_drafts?.map(row => <li key={row.id}>
        {row.work_id && query.campaign && query.region && (row.receiver === 'EVOLUTION' || row.receiver === 'HEURISTICS')
          && <Link to={probeLink({ campaign_id: query.campaign, draft_id: row.work_id, region: query.region }, row.receiver)}>
            Mở nháp {row.receiver === 'EVOLUTION' ? 'Evolution' : '022'}
          </Link>}
      </li>)}</ul>
    </section>}
  </div>
}
