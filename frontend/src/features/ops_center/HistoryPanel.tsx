import { WorkspaceHeading } from '../ReviewWorkspace'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { CampaignAuditReturn, historyAuditReturn } from './campaigns/HistoryAudit'
import { qualityFetch } from '../quality_guards/QualityGuardsShared'
import {
  HISTORY_EVENT_TYPES, HISTORY_STATUSES, buildHistoryExportUrl, freezeHistoryBookmark, normalizeHistoryFilters,
  opsClient, resetHistoryBookmark,
} from './opsCenterModel.mjs'
import type { HistoryBookmark, HistoryFilters, OpsLinkReasons, OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'
import { Badge, Facts, Feedback, ScopeBoundary, State, Table, VerifiedLinks, formText, onForm, useOpsAction, useOpsQuery } from './OpsCenterShared'
import type { Schema } from './OpsCenterShared'

const pageSize = 50
type HistoryEvent = Schema<'app__modules__ops_center__contracts__HistoryEvent'>

export function HistoryPanel({ scope }: { scope: OpsScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedHistory scope={verified} />}</ScopeBoundary>
}

function ScopedHistory({ scope }: { scope: VerifiedOpsScope }) {
  const { state } = useLocation()
  const initialEvent = historyAuditReturn(state, scope.region, scope.account) &&
    typeof state?.campaignAuditEvent === 'string' && /^[a-f0-9-]{36}$/i.test(state.campaignAuditEvent)
    ? state.campaignAuditEvent : ''
  const [filters, setFilters] = useState(() => normalizeHistoryFilters({ region: scope.region }))
  const [version, setVersion] = useState(0)
  const [filterError, setFilterError] = useState('')
  const [correction, setCorrection] = useState<string | null>(null)

  function apply(data: FormData) {
    const next = normalizeHistoryFilters({
      region: scope.region, view: formText(data, 'view'), event_type: formText(data, 'event_type'),
      status: formText(data, 'status'), from: formText(data, 'from'), to: formText(data, 'to'),
    })
    if ((formText(data, 'from') && !next.from) || (formText(data, 'to') && !next.to) ||
      (next.from && next.to && next.from >= next.to)) {
      setFilterError('Nhập mốc UTC hợp lệ và đặt mốc kết thúc sau mốc bắt đầu.')
      return
    }
    setFilterError('')
    setFilters(next)
    setVersion(value => value + 1)
  }

  return <>
    <WorkspaceHeading level={2} title="Lịch sử kiểm toán"
      description="Lọc sự kiện theo region hoặc tài khoản, rồi đọc bằng chứng theo mốc đã lưu."
      actions={<CampaignAuditReturn region={scope.region} account={scope.account} />} />
    <form className="ops-form" onSubmit={onForm(apply)}>
      <label>Phạm vi<select name="view" defaultValue={filters.view}>
        <option value="">{scope.region}</option><option value="account">Cấp tài khoản</option>
      </select></label>
      <label>Loại sự kiện<select name="event_type" defaultValue={filters.event_type}>
        <option value="">Tất cả</option>{HISTORY_EVENT_TYPES.map(type => <option key={type}>{type}</option>)}
      </select></label>
      <label>Trạng thái<select name="status" defaultValue={filters.status}>
        <option value="">Tất cả</option>{HISTORY_STATUSES.map(status => <option key={status}>{status}</option>)}
      </select></label>
      <label>Từ (UTC)<input name="from" placeholder="2026-12-01T00:00:00Z" /></label>
      <label>Đến (UTC, không gồm mốc cuối)<input name="to" placeholder="2027-01-01T00:00:00Z" /></label>
      <div className="ops-actions"><button>Áp dụng bộ lọc</button></div>
    </form>
    {filterError && <State kind="ERROR">{filterError}</State>}
    {correction && <p role="status">Đã thêm sự kiện đính chính {correction}.</p>}
    <HistoryResults key={version + ':' + correction} scope={scope} filters={filters}
      correction={correction} onCorrected={setCorrection} initialEvent={initialEvent} />
  </>
}

function HistoryResults({ scope, filters, correction, onCorrected, initialEvent }: {
  scope: VerifiedOpsScope; filters: HistoryFilters; correction: string | null; onCorrected: (id: string) => void; initialEvent: string
}) {
  const [continuation, setContinuation] = useState<HistoryBookmark | null>(null)
  const [eventId, setEventId] = useState(initialEvent)
  const download = useRef<AbortController | null>(null)
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState<unknown>()
  useEffect(() => () => download.current?.abort(), [])
  const previous = resetHistoryBookmark(continuation, scope, filters, correction)
  const cursor = previous?.cursor
  const partition = filters.view ? { view: 'account' as const } : { region: scope.region }
  const page = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/history', {
    query: {
      ...(filters.view ? { view: 'account' } : { region: filters.region }),
      event_type: filters.event_type || undefined, status: filters.status || undefined,
      from: filters.from || undefined, to: filters.to || undefined, cursor: cursor ?? undefined, limit: pageSize,
    }, signal,
  }), [filters, cursor]))
  const loadDetail = useCallback((signal: AbortSignal) => opsClient.get('/history/{event_id}', {
    params: { event_id: eventId }, query: filters.view ? { view: 'account' } : { region: scope.region }, signal,
  }), [eventId, filters.view, scope.region])
  const detail = useOpsQuery(eventId ? loadDetail : null)
  const action = useOpsAction(detail.reload)

  const bookmark = !page.loading && !page.error && page.data
    ? freezeHistoryBookmark(scope, filters, page.data, correction) : null
  const current = bookmark && (!previous || bookmark.watermark === previous.watermark) ? bookmark : null
  const rows = current ? page.data?.items : undefined
  const event = detail.data?.id === eventId && (filters.view || detail.data.region === scope.region)
    ? detail.data : undefined

  function refresh() {
    setContinuation(null)
    setEventId('')
    setExportError(undefined)
    page.reload()
  }

  function correct(data: FormData) {
    if (!event || detail.loading || detail.error || download.current) return
    const reason = formText(data, 'reason')
    const raw = formText(data, 'correction')
    action.run(async request_id => {
      if (!reason) throw new Error('Nhập lý do đính chính.')
      let values: unknown
      try {
        values = JSON.parse(raw)
      } catch {
        throw new Error('Nhập giá trị đính chính dưới dạng đối tượng JSON hợp lệ.')
      }
      if (!values || typeof values !== 'object' || Array.isArray(values) || !Object.keys(values).length) {
        throw new Error('Nhập ít nhất một trường trong đối tượng đính chính.')
      }
      const saved = await opsClient.post('/history/{event_id}/corrections', {
        ...partition, request_id, expected_revision: 1, reason, correction: values as Record<string, unknown>,
      }, { params: { event_id: event.id } })
      onCorrected(saved.id)
      return 'Đã thêm sự kiện đính chính ' + saved.id
    })
  }

  async function exportHistory(format: 'csv' | 'json') {
    const url = buildHistoryExportUrl(format, current, scope, filters, correction)
    if (!url || download.current || action.locked) return
    const controller = new AbortController()
    download.current = controller
    setExporting(true)
    setExportError(undefined)
    try {
      const response = await qualityFetch(url, { signal: controller.signal, redirect: 'error' })
      const blob = await response.blob()
      if (controller.signal.aborted) return
      const href = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = href
      anchor.download = 'ops-center-history.' + format
      anchor.click()
      window.setTimeout(() => URL.revokeObjectURL(href), 1000)
    } catch (failure) {
      if (!controller.signal.aborted) setExportError(failure)
    } finally {
      download.current = null
      if (!controller.signal.aborted) setExporting(false)
    }
  }

  return <section className="ops-card">
    <Feedback {...page} />
    {page.data && !page.loading && !page.error && !current &&
      <State kind="ERROR">Dấu trang không khớp với phiên xem. Hãy làm mới từ trang đầu.</State>}
    {rows?.length === 0 && <State kind="EMPTY">Chưa có sự kiện phù hợp.</State>}
    {rows && rows.length > 0 && <Table caption="Sự kiện trong phiên xem đã chốt"
      headers={['Thời điểm UTC', 'Sự kiện', 'Trạng thái', 'Phạm vi', 'Tác nhân', 'Lý do']}>
      {rows.map(row => <tr key={row.id}>
        <td>{row.occurred_at}</td>
        <th scope="row"><button type="button" disabled={action.locked} aria-pressed={eventId === row.id}
          onClick={() => setEventId(row.id)}>{row.event_type}</button></th>
        <td><Badge status={row.status} /></td><td>{row.region ?? 'Tài khoản'}</td>
        <td>{row.actor_id} · {row.channel}</td><td>{row.reason}</td>
      </tr>)}
    </Table>}
    <div className="ops-actions">
      <button type="button" disabled={action.locked || exporting} onClick={refresh}>Mở phiên mới</button>
      <button type="button" disabled={action.locked || exporting || !current?.cursor}
        onClick={() => { if (current?.cursor) { setContinuation(current); setEventId('') } }}>Trang tiếp</button>
      <button type="button" disabled={action.locked || exporting || !current} onClick={() => void exportHistory('csv')}>Tải CSV</button>
      <button type="button" disabled={action.locked || exporting || !current} onClick={() => void exportHistory('json')}>Tải JSON</button>
    </div>
    <Feedback loading={exporting} error={exportError} />
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {eventId && <Feedback {...detail} />}
    {event && <HistoryDetail key={event.id} event={event} scope={scope} load={loadDetail}
      disabled={action.locked || exporting || detail.loading || Boolean(detail.error)}
      correct={correct} close={() => setEventId('')} />}
  </section>
}

function HistoryDetail({ event, scope, load, disabled, correct, close }: {
  event: HistoryEvent; scope: VerifiedOpsScope; load: (signal: AbortSignal) => Promise<HistoryEvent>
  disabled: boolean; correct: (data: FormData) => void; close: () => void
}) {
  const recheck = useCallback(async (signal: AbortSignal) => {
    const fresh = await load(signal)
    return { links: fresh, region: fresh.id === event.id ? fresh.region : null, alphaId: fresh.alpha_id }
  }, [load, event.id])
  const sameRegion = event.region === scope.region
  const reasons: OpsLinkReasons = sameRegion ? event.link_reasons : {
    dossier: event.link_reasons.dossier ?? 'SCOPE_CHANGED',
    osmosis: event.link_reasons.osmosis ?? 'SCOPE_CHANGED',
  }
  return <section className="ops-card">
    <div className="ops-actions"><h3>Chi tiết sự kiện</h3>
      <button type="button" disabled={disabled} onClick={close}>Đóng</button></div>
    <p>{event.event_type} · <Badge status={event.status} /></p>
    <Facts values={{
      ID: event.id, 'Thứ tự tiếp nhận': event.ingest_seq, 'Thời điểm UTC': event.occurred_at,
      'Phạm vi': event.region ?? 'Tài khoản', 'Tác nhân': event.actor_id, Kênh: event.channel,
      Alpha: event.alpha_id, 'Lý do': event.reason, 'Sự kiện được đính chính': event.corrected_event_id,
      'Công cụ MCP': event.tool_name, 'Độ trễ (ms)': event.latency_ms,
    }} />
    <VerifiedLinks links={{ ...event, link_reasons: reasons }} scope={scope} alphaId={event.alpha_id}
      recheck={recheck} disabled={disabled} />
    <details><summary>Bằng chứng và tham chiếu</summary><pre>{JSON.stringify({
      job_id: event.job_id, queue_id: event.queue_id, overfit_id: event.overfit_id,
      knowledge_id: event.knowledge_id, spc_id: event.spc_id, evidence: event.evidence,
    }, null, 2)}</pre></details>
    <form onSubmit={onForm(correct)}>
      <fieldset disabled={disabled} className="ops-form">
        <legend>Thêm sự kiện đính chính</legend>
        <label>Lý do<input name="reason" required /></label>
        <label className="ops-span">Giá trị đính chính (đối tượng JSON)<textarea name="correction" rows={4} required /></label>
        <div><button>Lưu đính chính</button></div>
      </fieldset>
    </form>
  </section>
}
