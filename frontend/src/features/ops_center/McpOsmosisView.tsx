import { WorkspaceHeading } from '../ReviewWorkspace'
import { useCallback, useEffect, useRef, useState } from 'react'
import { createOpsClient, formatEvidenceValue, OpsApiError, opsClient, opsCommand } from './opsCenterModel.mjs'
import type { OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'
import {
  Badge, Facts, Feedback, Reasons, ScopeBoundary, State, Table, VerifiedLinks,
  formText, onForm, useOpsAction, useOpsQuery,
} from './OpsCenterShared'
import type { Schema } from './OpsCenterShared'

const pageSize = 25
const policyFields = [
  { name: 'dsr_threshold', label: 'Ngưỡng DSR', min: 0, max: 1, step: 'any' },
  { name: 'pbo_threshold', label: 'Ngưỡng PBO', min: 0, max: 1, step: 'any' },
  { name: 'cscv_blocks', label: 'Số khối CSCV', min: 2, max: 32, step: 2 },
  { name: 'n_splits', label: 'Số fold', min: 2, max: 100, step: 1 },
  { name: 'purge', label: 'Purge', min: 0, max: 100000, step: 1 },
  { name: 'embargo', label: 'Embargo', min: 0, max: 100000, step: 1 },
] as const
const policyToggles = ['mcp_osmosis_preview', 'mcp_queue_enqueue'] as const

export function McpOsmosisView({ scope, delay }: { scope: OpsScope; delay: number }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedMcpOsmosis scope={verified} delay={delay} />}</ScopeBoundary>
}

function ScopedMcpOsmosis({ scope, delay }: { scope: VerifiedOpsScope; delay: number }) {
  const [selectedDelay, setSelectedDelay] = useState(delay)
  const scopeKey = scope.region + '/D' + selectedDelay
  return <>
    <WorkspaceHeading level={2} title="MCP và Osmosis"
      description={`Chính sách tài khoản, công cụ cục bộ và điều kiện ghi điểm cho ${scopeKey}.`} />
    <div className="ops-grid">
      <PolicyPanel />
      <McpPanel region={scope.region} />
    </div>
    <section className="ops-card">
      <h3>Phạm vi Osmosis 023.1</h3>
      <form className="ops-actions" onSubmit={onForm(data => {
        const value = formText(data, 'delay')
        if (/^(0|[1-9][0-9]*)$/.test(value) && Number.isSafeInteger(Number(value))) setSelectedDelay(Number(value))
      })}>
        <label>{scope.region} · Delay<input type="number" name="delay" defaultValue={selectedDelay} min={0} step={1} required /></label>
        <button>Xem phạm vi</button>
      </form>
      <OrderPanel key={scopeKey} scope={scope} scopeKey={scopeKey} />
    </section>
    <SpcPanel scope={scope} />
  </>
}

function PolicyPanel() {
  const policy = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/policy', { signal }), []))
  const action = useOpsAction(policy.reload)
  const current = policy.data

  function save(data: FormData) {
    if (!current || policy.loading || policy.error) return
    const changes: Schema<'OpsPolicyChanges'> = {}
    for (const { name } of policyFields) {
      const value = Number(formText(data, name))
      if (value !== current[name]) changes[name] = value
    }
    for (const name of policyToggles) {
      const checked = data.has(name)
      if (checked !== current[name]) changes[name] = checked
    }
    const reason = formText(data, 'reason')
    action.run(async request_id => {
      if (!reason || !Object.keys(changes).length) throw new Error('Cần lý do và ít nhất một thay đổi.')
      const saved = await opsClient.patch('/policy', { request_id, expected_revision: current.revision, reason, changes })
      return 'Đã lưu chính sách revision ' + saved.revision
    })
  }

  return <section className="ops-card">
    <h3>Chính sách tài khoản</h3>
    <Feedback {...policy} />
    {current && <form key={current.revision} onSubmit={onForm(save)}>
      <fieldset className="ops-form" disabled={action.locked || policy.loading || Boolean(policy.error)}>
        <legend>Revision {current.revision}</legend>
        {policyFields.map(({ name, label, min, max, step }) => <label key={name}>{label}
          <input name={name} type="number" defaultValue={current[name]} min={min} max={max} step={step} required />
        </label>)}
        {policyToggles.map(name => <label key={name} className="ops-check">
          <input name={name} type="checkbox" defaultChecked={current[name]} />{name}
        </label>)}
        <label className="ops-span">Lý do thay đổi<input name="reason" required /></label>
        <div><button>Lưu chính sách</button></div>
      </fieldset>
    </form>}
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {action.notice && <p role="status">{action.notice}</p>}
  </section>
}

function McpPanel({ region }: { region: string }) {
  const audit = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/history', {
    query: { region, event_type: 'MCP_CALL', limit: pageSize }, signal,
  }), [region]))
  const [tools, setTools] = useState<Schema<'ToolDiscovery'>>()
  const [error, setError] = useState<unknown>()
  const [busy, setBusy] = useState(false)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  async function discover(credential: string) {
    if (request.current || !/^[!-~]+$/.test(credential)) return
    const controller = new AbortController()
    request.current = controller
    setTools(undefined)
    setError(undefined)
    setBusy(true)
    try {
      const client = createOpsClient((url, init) => {
        const headers = new Headers(init?.headers)
        headers.set('Authorization', 'Bearer ' + credential)
        return fetch(url, { ...init, headers })
      })
      const result = await client.get('/mcp/tools', { query: { region }, signal: controller.signal })
      if (!controller.signal.aborted) setTools(result)
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure)
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return <section className="ops-card">
    <h3>Công cụ MCP cục bộ</h3>
    <form className="ops-actions" onSubmit={event => {
      event.preventDefault()
      const credential = formText(new FormData(event.currentTarget), 'credential')
      event.currentTarget.reset()
      void discover(credential)
    }}>
      <label>Bearer của MCP đã cấp trên máy này
        <input type="password" name="credential" autoComplete="off" pattern="[!-~]+" required disabled={busy} />
      </label>
      <button disabled={busy}>Kiểm tra công cụ</button>
    </form>
    <Feedback loading={busy} error={error} />
    {tools && <>
      <p>Revision chính sách tại lúc đọc · {tools.policy_revision}</p>
      <Table caption="Quyền công cụ của caller" headers={['Công cụ', 'Quyền', 'Lý do']}>
        {tools.tools.map(tool => <tr key={tool.name}>
          <td>{tool.name}<br />{tool.description}</td><td><Badge status={tool.enabled ? 'OK' : 'DENIED'} /></td>
          <td>{tool.denied_reason}</td>
        </tr>)}
      </Table>
    </>}
    <div className="ops-actions"><h4>Lượt gọi MCP gần đây · {region}</h4>
      <button type="button" onClick={audit.reload} disabled={audit.loading}>Làm mới kiểm toán</button>
    </div>
    <Feedback {...audit} />
    {audit.data && (audit.data.items.length
      ? <Table caption="Kiểm toán lượt gọi MCP" headers={['Thời điểm', 'Công cụ', 'Caller · Phạm vi', 'Trạng thái', 'Độ trễ (ms)']}>
        {audit.data.items.map(event => <tr key={event.id}>
          <td>{event.occurred_at}</td><td>{event.tool_name}</td>
          <td>{event.actor_id} · {event.region} · {event.channel}</td>
          <td><Badge status={event.status} /> {event.reason}</td><td className="numeric">{formatEvidenceValue(event.latency_ms)}</td>
        </tr>)}
      </Table> : <State kind="EMPTY">Chưa có lượt gọi trong phạm vi này.</State>)}
  </section>
}

function LockFacts({ lock, remaining = lock.remaining_seconds }: { lock: Schema<'LockStatus'>; remaining?: number | null }) {
  return <>
    {lock.reason && <State kind="INCOMPLETE">{lock.reason}</State>}
    {remaining !== null && remaining < 6 * 3600 && <State kind="INCOMPLETE">Còn dưới 6 giờ đến mốc khóa.</State>}
    <Facts values={{
      'Quan sát UTC': lock.observed_at, 'Múi giờ': lock.timezone, 'Nguồn múi giờ / DST': lock.timezone_source,
      'Khóa Chủ nhật 23:59': lock.next_lock_local, 'Khóa UTC': lock.next_lock_utc,
      'Còn lại (giây)': remaining === null ? null : Math.ceil(remaining), 'Hiệu lực thứ Hai (+8 ngày)': lock.effective_date,
      'Tác vụ giữ khóa': lock.holding_job ? lock.holding_job.id + ' · ' + lock.holding_job.status : null,
      'Lượt gọi BRAIN': lock.brain_calls,
    }} />
  </>
}

function LockCountdown({ lock, reload }: { lock: Schema<'LockStatus'>; reload: () => void }) {
  const [elapsed, setElapsed] = useState(0)
  const seconds = lock.remaining_seconds
  useEffect(() => {
    if (seconds === null || seconds <= 0) return
    const started = performance.now()
    const timer = window.setInterval(() => {
      const elapsedSeconds = (performance.now() - started) / 1000
      setElapsed(elapsedSeconds)
      if (elapsedSeconds >= seconds) {
        window.clearInterval(timer)
        reload()
      }
    }, 1000)
    return () => window.clearInterval(timer)
  }, [seconds, reload])
  return <LockFacts lock={lock} remaining={seconds === null ? null : Math.max(0, seconds - elapsed)} />
}

function PreviewPages({ offset, next, change, disabled }: {
  offset: number; next: number | null; change: (offset: number) => void; disabled: boolean
}) {
  if (!offset && next === null) return null
  return <div className="ops-actions">
    <button type="button" disabled={disabled || !offset} onClick={() => change(Math.max(0, offset - pageSize))}>Trang trước</button>
    <button type="button" disabled={disabled || next === null} onClick={() => { if (next !== null) change(next) }}>Trang sau</button>
  </div>
}

function OrderPanel({ scope, scopeKey }: { scope: VerifiedOpsScope; scopeKey: string }) {
  const { region } = scope
  const [offset, setOffset] = useState(0)
  const [id, setId] = useState('')
  const lock = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/osmosis-safety/lock-status', {
    query: { region, scope_key: scopeKey }, signal,
  }), [region, scopeKey]))
  const list = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/osmosis-safety/order-previews', {
    query: { region, scope_key: scopeKey, limit: pageSize, offset }, signal,
  }), [region, scopeKey, offset]))
  const loadDetail = useCallback((signal: AbortSignal) => opsClient.get('/osmosis-safety/order-previews/{preview_id}', {
    params: { preview_id: id }, query: { region, scope_key: scopeKey }, signal,
  }), [id, region, scopeKey])
  const detail = useOpsQuery(id ? loadDetail : null)
  const action = useOpsAction(() => { list.reload(); detail.reload() })
  const recheck = useCallback(async (signal: AbortSignal) => {
    const fresh = await loadDetail(signal)
    return { links: fresh.links, region: fresh.id === id && fresh.scope_key === scopeKey ? fresh.region : null }
  }, [loadDetail, id, scopeKey])

  function create(data: FormData) {
    const plan_ref = formText(data, 'plan')
    action.run(async requestId => {
      if (!plan_ref) throw new Error('Nhập ID phương án Osmosis đã niêm phong.')
      const saved = await opsClient.post('/osmosis-safety/order-preview', {
        ...opsCommand(scope, 1, requestId), scope_key: scopeKey, plan_ref,
      })
      setOffset(0)
      setId(saved.id)
      return saved.status + ' · ' + saved.id
    })
  }

  const preview = detail.data
  return <>
    <div className="ops-actions"><h4>Mốc khóa · {scopeKey}</h4>
      <button type="button" disabled={lock.loading} onClick={lock.reload}>Cập nhật đồng hồ</button></div>
    {!lock.loading && lock.error instanceof OpsApiError && lock.error.code === 'NOT_FOUND'
      ? <State kind="EMPTY">Chưa có snapshot, phương án hoặc tác vụ Osmosis đã xác minh cho {scopeKey}. Chưa thể xác định mốc khóa.</State>
      : <Feedback {...lock} />}
    {!lock.loading && !lock.error && lock.data?.scope_key === scopeKey && lock.data.region === region &&
      <LockCountdown key={lock.data.observed_at} lock={lock.data} reload={lock.reload} />}
    <div className="ops-grid">
      <div className="ops-stack">
        <h4>Xem trước thứ tự đổi điểm</h4>
        <form className="ops-actions" onSubmit={onForm(create)}>
          <label>ID phương án 023<input name="plan" required disabled={action.locked} /></label>
          <button disabled={action.locked}>Tạo bản xem trước</button>
        </form>
        <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
        {action.notice && <p role="status">{action.notice}</p>}
        {!list.loading && list.error instanceof OpsApiError && list.error.code === 'NOT_FOUND'
          ? <State kind="EMPTY">Chưa có dữ liệu Osmosis cho {scopeKey}. <button type="button" onClick={list.reload}>Tải lại</button></State>
          : <Feedback {...list} />}
        {list.data && (list.data.items.length
          ? <Table caption="Bản xem trước đã lưu" headers={['Phương án', 'Thao tác', 'Trạng thái']}>
            {list.data.items.map(item => <tr key={item.id}>
              <td><button type="button" aria-pressed={id === item.id} disabled={action.locked}
                onClick={() => setId(item.id)}>{item.plan_ref ?? item.id}</button></td>
              <td>{item.action}</td><td><Badge status={item.status} /></td>
            </tr>)}
          </Table> : <State kind="EMPTY">Chưa có bản xem trước trong phạm vi này.</State>)}
        {list.data && <PreviewPages offset={offset} next={list.data.next_offset}
          change={setOffset} disabled={action.locked || list.loading} />}
      </div>
      <div className="ops-stack">
        <h4>Chi tiết thứ tự và tổng điểm</h4>
        <Feedback {...detail} />
        {!id && <State kind="EMPTY">Chọn phương án để xem từng pha.</State>}
        {preview?.region === region && preview.scope_key === scopeKey && <>
          <OrderDetail preview={preview} />
          <VerifiedLinks links={preview.links} scope={scope} recheck={recheck}
            disabled={action.locked || detail.loading || Boolean(detail.error)} />
        </>}
      </div>
    </div>
  </>
}

function OrderDetail({ preview }: { preview: Schema<'OrderPreview'> }) {
  return <>
    <Badge status={preview.status} />
    <Reasons items={preview.reasons} />
    <Facts values={{
      'Phương án': preview.plan_ref, 'Hash niêm phong': preview.plan_hash, 'Phiên bản thứ tự': preview.order_version,
      'Tổng ban đầu': preview.total_before, 'Tổng sau pha giảm': preview.total_after_reductions,
      'Tổng đích': preview.total_target, 'Điểm được bảo vệ': preview.protected_points, 'Trần hiệu dụng': preview.effective_cap,
      'Lượt gọi BRAIN': preview.brain_calls,
    }} />
    {(['REDUCTION', 'INCREASE'] as const).map((phase, index) => {
      const steps = preview.order_changes.filter(step => step.phase === phase)
      return <Table key={phase} caption={index === 0 ? 'Pha 1 · Giảm hoặc xóa điểm' : 'Pha 2 · Tăng điểm'}
        headers={['Alpha', 'Điểm trước', 'Điểm đích', 'Tổng trước bước', 'Tổng sau bước']}>
        {steps.length ? steps.map(step => <tr key={step.alpha_id}>
          <th scope="row">{step.alpha_id}</th><td>{formatEvidenceValue(step.before_points)}</td>
          <td className="numeric">{step.target_points === null ? 'null · Xóa điểm' : step.target_points}</td>
          <td className="numeric">{step.total_before}</td><td className="numeric">{step.total_after}</td>
        </tr>) : <tr><td colSpan={5}>Không có bước trong pha này.</td></tr>}
      </Table>
    })}
    {preview.lock && <details><summary>Kỳ khóa đã lưu trong phương án</summary><LockFacts lock={preview.lock} /></details>}
  </>
}

function SpcPanel({ scope }: { scope: VerifiedOpsScope }) {
  const { region } = scope
  const [offset, setOffset] = useState(0)
  const [id, setId] = useState('')
  const list = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/osmosis-safety/spc-previews', {
    query: { region, limit: pageSize, offset }, signal,
  }), [region, offset]))
  const loadDetail = useCallback((signal: AbortSignal) => opsClient.get('/osmosis-safety/spc-previews/{preview_id}', {
    params: { preview_id: id }, query: { region }, signal,
  }), [region, id])
  const detail = useOpsQuery(id ? loadDetail : null)
  const action = useOpsAction(() => { list.reload(); detail.reload() })
  const preview = detail.data

  function create(data: FormData) {
    const entry_ref = formText(data, 'entry')
    const weight = formText(data, 'weight')
    const target_weight = Number(weight)
    const unit = formText(data, 'unit')
    action.run(async requestId => {
      if (!entry_ref || !unit || !weight || !Number.isFinite(target_weight)) {
        throw new Error('Nhập bài đã nộp, tỷ trọng hữu hạn và đơn vị.')
      }
      const saved = await opsClient.post('/osmosis-safety/spc-preview', {
        ...opsCommand(scope, 0, requestId), entry_ref, target_weight, unit,
      })
      setOffset(0)
      setId(saved.id)
      return saved.status + ' · ' + saved.id
    })
  }

  return <section className="ops-card">
    <h3>SPC · Dry-run</h3>
    <form onSubmit={onForm(create)}>
      <fieldset className="ops-form" disabled={action.locked}>
        <legend>Tạo bản xem trước tại chỗ</legend>
        <label>ID bài đã nộp<input name="entry" required /></label>
        <label>Tỷ trọng đích<input name="weight" type="number" step="any" required /></label>
        <label>Đơn vị<input name="unit" required /></label>
        <div><button>Tạo dry-run</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {action.notice && <p role="status">{action.notice}</p>}
    <div className="ops-grid">
      <div className="ops-stack">
        <Feedback {...list} />
        {list.data && (list.data.items.length
          ? <Table caption="Bản xem trước SPC" headers={['Bài đã nộp', 'Đích', 'Trạng thái']}>
            {list.data.items.map(item => <tr key={item.id}>
              <td><button type="button" aria-pressed={id === item.id} disabled={action.locked}
                onClick={() => setId(item.id)}>{item.entry_id}</button></td>
              <td className="numeric">{formatEvidenceValue(item.target_weight, item.unit)}</td><td><Badge status={item.status} /></td>
            </tr>)}
          </Table> : <State kind="EMPTY">Chưa có dry-run trong phạm vi này.</State>)}
        {list.data && <PreviewPages offset={offset} next={list.data.next_offset}
          change={setOffset} disabled={action.locked || list.loading} />}
      </div>
      <div className="ops-stack">
        <h4>Chi tiết dry-run</h4>
        <Feedback {...detail} />
        {!id && <State kind="EMPTY">Chọn một dry-run để xem căn cứ.</State>}
        {preview?.region === region && <>
          <Badge status={preview.status} />
          <Reasons items={preview.reasons} />
          <Facts values={{
            'Bài đã nộp': preview.entry_id, 'Quan sát UTC': preview.as_of, 'Tỷ trọng trước': preview.before_weight,
            'Tỷ trọng đích': preview.target_weight, 'Đơn vị': preview.unit, 'Tối thiểu': preview.minimum_weight,
            'Tối đa': preview.maximum_weight, Model: preview.model, Frequency: preview.frequency,
            'Lượt gọi BRAIN': preview.brain_calls,
          }} />
          {preview.status === 'VALID' && preview.target_weight === 0 && preview.withdrawal_intent &&
            <p>Dự kiến rút bài đã nộp.</p>}
          {preview.prompt !== null && <details><summary>Prompt đã lưu</summary><pre>{preview.prompt}</pre></details>}
          {preview.source != null && <details><summary>Nguồn đã xác minh</summary>
            <pre>{JSON.stringify(preview.source, null, 2)}</pre></details>}
        </>}
      </div>
    </div>
  </section>
}
