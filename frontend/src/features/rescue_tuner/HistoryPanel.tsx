import { useCallback, useEffect, useRef, useState } from 'react'
import { useLocation, useSearchParams } from 'react-router-dom'
import type { ApiPaths } from '../../lib/api.generated'
import { QualityError, qualityFetch } from '../quality_guards/QualityGuardsShared'
import {
  Badge, Details, Facts, Feedback, RescueError, State, Table, VerifiedLinks, command, formText, onForm,
  path, query, useRescueAction, useRescueQuery, value,
} from './RescueTunerShared'
import type { VerifiedScope } from './RescueTunerShared'
import {
  HISTORY_EVENT_TYPES, HISTORY_STATUSES, buildHistoryBookmarkParams, buildHistoryExportUrl, buildHistoryQueryParams,
  normalizeHistoryFilters, parseRescueTunerLink, recoverHistoryBookmark,
} from './rescueTunerModel.mjs'
import type { HistoryFilters, RescueTunerLink } from './rescueTunerModel.mjs'

type Page = ApiPaths['/api/rescue-tuner/history']['get']['response']
type Event = ApiPaths['/api/rescue-tuner/history/{event_id}']['get']['response']
type Correction = ApiPaths['/api/rescue-tuner/history/{event_id}/corrections']['post']
type EvidenceKind = NonNullable<Correction['request']['evidence_ref']>['kind']
const evidenceKinds: readonly EvidenceKind[] = [
  'ALPHA', 'FIELD_CATALOG', 'CATALOG_FIELD', 'FIELD_AVAILABILITY', 'SIM_RESULT', 'SIMULATION_RESULT',
  'CHECK_BUNDLE', 'PREFLIGHT_RUN', 'STAGING_ITEM', 'CLINIC_SCAN', 'COMBO_PLAN', 'SETTINGS_STUDY', 'ROBUSTNESS_AUDIT',
]
const historyRoute = '/history'

export function HistoryPanel({ scope }: { scope: VerifiedScope }) {
  const { pathname, search } = useLocation()
  const [, setSearchParams] = useSearchParams()
  const parsed = parseRescueTunerLink(pathname, search)
  const filters = normalizeHistoryFilters({ ...parsed.filters, region: scope.region })
  const bookmark = { ...parsed, filters }
  const { limit, cursor, watermark, stale } = bookmark
  const firstPage = buildHistoryQueryParams(filters, limit).toString()
  const [version, setVersion] = useState(0)
  const [recovered, setRecovered] = useState(false)
  const [filterError, setFilterError] = useState('')
  const startFresh = useCallback((stale: boolean) => {
    setRecovered(stale)
    setVersion(value => value + 1)
    setSearchParams(firstPage, { replace: true })
  }, [firstPage, setSearchParams])

  return <section className="rt-history" aria-labelledby="rt-history-title">
    <h2 id="rt-history-title">Lịch sử kiểm toán</h2>
    <form key={firstPage} className="rt-form" onSubmit={onForm(data => {
      const next = normalizeHistoryFilters({ ...Object.fromEntries(data), region: scope.region })
      if ((formText(data, 'from') && !next.from) || (formText(data, 'to') && !next.to) ||
          (next.from && next.to && next.from >= next.to)) {
        setFilterError('Nhập mốc UTC hợp lệ và đặt mốc kết thúc sau mốc bắt đầu.')
        return
      }
      setFilterError('')
      setRecovered(false)
      setVersion(value => value + 1)
      setSearchParams(buildHistoryQueryParams(next, formText(data, 'limit')))
    })}>
      <HistoryFields filters={filters} limit={limit} />
      <div><button>Áp dụng bộ lọc</button></div>
    </form>
    {filterError && <State kind="ERROR">{filterError}</State>}
    {recovered && <State kind="INCOMPLETE">Dấu trang hết hạn hoặc không khớp. Đã mở lại trang đầu.</State>}
    <HistorySnapshot key={JSON.stringify([firstPage, cursor, watermark, stale, version])}
      scope={scope} bookmark={bookmark} startFresh={startFresh} nextPage={(nextCursor, frozenWatermark) => {
        setRecovered(false)
        setSearchParams(buildHistoryBookmarkParams(filters, limit, nextCursor, frozenWatermark))
      }} />
  </section>
}

function HistoryFields({ filters, limit }: { filters: HistoryFilters; limit: number }) {
  return <>
    <label>Loại sự kiện<select name="event_type" defaultValue={filters.event_type}>
      <option value="">Tất cả</option>{HISTORY_EVENT_TYPES.map(type => <option key={type}>{type}</option>)}
    </select></label>
    <label>Trạng thái<select name="status" defaultValue={filters.status}>
      <option value="">Tất cả</option>{HISTORY_STATUSES.map(status => <option key={status}>{status}</option>)}
    </select></label>
    <label>Từ (UTC)<input name="from" defaultValue={filters.from} placeholder="2026-01-01T00:00:00Z" /></label>
    <label>Đến (UTC, không gồm mốc này)<input name="to" defaultValue={filters.to} placeholder="2026-02-01T00:00:00Z" /></label>
    <label>Số dòng mỗi trang<input name="limit" type="number" min={1} max={200} defaultValue={limit} required /></label>
  </>
}

function HistorySnapshot({ scope, bookmark, startFresh, nextPage }: {
  scope: VerifiedScope; bookmark: RescueTunerLink; startFresh: (stale: boolean) => void
  nextPage: (cursor: string, watermark: string) => void
}) {
  const { filters, limit, cursor } = bookmark
  // The server embeds the cutoff in the cursor. The URL watermark is a cross-check and export anchor.
  const page = useRescueQuery<Page>(bookmark.stale ? null : historyRoute + '?' + buildHistoryQueryParams(filters, limit, cursor))
  const recover = Boolean(recoverHistoryBookmark(bookmark, page.data?.watermark,
    page.error instanceof RescueError ? page.error.status : undefined))
  const exporter = useRescueAction()
  const downloadRequest = useRef<AbortController>()
  const [eventId, setEventId] = useState('')
  useEffect(() => { if (recover) startFresh(true) }, [recover, startFresh])
  useEffect(() => () => downloadRequest.current?.abort(), [])

  if (recover) return null
  const watermark = bookmark.watermark ?? page.data?.watermark
  const continuation = page.data?.next_cursor
  const rows = page.data?.items

  function download(format: 'csv' | 'json') {
    const url = buildHistoryExportUrl(format, filters, watermark)
    if (!url) return
    void exporter.run(async () => {
      const request = new AbortController()
      downloadRequest.current = request
      try {
        const response = await qualityFetch(url, { signal: request.signal })
        const blob = await response.blob()
        if (request.signal.aborted) return
        const href = URL.createObjectURL(blob)
        const link = document.createElement('a')
        link.href = href
        link.download = 'rescue-tuner-history.' + format
        link.click()
        window.setTimeout(() => URL.revokeObjectURL(href), 1000)
      } catch (error) {
        if (request.signal.aborted) return
        if (error instanceof QualityError && error.status === 400) startFresh(true)
        else throw error
      }
    })
  }

  return <>
    <Feedback {...page} />
    {rows?.length === 0 && <State kind="EMPTY">Chưa có sự kiện phù hợp.</State>}
    {rows && rows.length > 0 && <Table caption="Sự kiện trong phạm vi đã xác minh"
      headers={['Thời điểm', 'Sự kiện', 'Trạng thái', 'Phạm vi', 'Nguồn', 'Lý do', 'Tham chiếu', 'Thao tác']}>
      {rows.map(event => <tr key={event.id}>
        <td>{event.occurred_at}</td><th scope="row">{event.event_type}</th><td><Badge status={event.status} /></td>
        <td>{event.region}</td><td>{event.actor_id} · {event.source}</td><td>{event.reason}</td>
        <td>{value(event.alpha_id)}<VerifiedLinks links={event} alphaId={event.alpha_id} /></td>
        <td><button type="button" onClick={() => setEventId(event.id)}>Xem sự kiện</button></td>
      </tr>)}
    </Table>}
    <div className="rt-actions">
      <button type="button" onClick={() => startFresh(false)}>Làm mới lịch sử</button>
      <button type="button" disabled={page.loading || !continuation || !watermark} onClick={() => {
        if (continuation && watermark) nextPage(continuation, watermark)
      }}>Trang tiếp</button>
      <button type="button" disabled={page.loading || !page.data || !watermark || exporter.busy}
        onClick={() => download('csv')}>Tải CSV</button>
      <button type="button" disabled={page.loading || !page.data || !watermark || exporter.busy}
        onClick={() => download('json')}>Tải JSON</button>
    </div>
    <Feedback loading={exporter.busy} error={exporter.error} />
    {eventId && <HistoryDetail key={eventId} scope={scope} eventId={eventId} close={() => setEventId('')} />}
  </>
}

function HistoryDetail({ scope, eventId, close }: { scope: VerifiedScope; eventId: string; close: () => void }) {
  const eventPath = path(historyRoute, eventId)
  const detail = useRescueQuery<Event>(query(eventPath, { region: scope.region }))
  const action = useRescueAction()
  const [saved, setSaved] = useState<Event>()
  const event = detail.data

  function correct(data: FormData) {
    return action.run(async () => {
      const reason = formText(data, 'reason')
      if (!reason) throw new Error('Nhập lý do đính chính.')
      const id = formText(data, 'evidenceId')
      const kind = evidenceKinds.find(item => item === formText(data, 'evidenceKind'))
      if (Boolean(id) !== Boolean(kind) || (id && !kind)) throw new Error('Chọn loại và nhập ID bằng chứng.')
      // Audit records are immutable and always have revision 1.
      const body: Omit<Correction['request'], 'request_id'> = {
        ...command(scope, 1), reason, ...(id && kind ? { evidence_ref: { kind, id } } : {}),
      }
      try {
        setSaved(await action.send<Correction['response']>(eventPath + '/corrections', body))
      } catch (error) {
        if (error instanceof RescueError && error.status === 409) detail.reload()
        throw error
      }
    })
  }

  return <section className="rt-card" aria-labelledby="rt-history-detail">
    <div className="rt-actions">
      <h3 id="rt-history-detail">Chi tiết sự kiện</h3>
      <button type="button" disabled={action.locked} onClick={close}>Đóng</button>
    </div>
    <Feedback {...detail} />
    {event && <>
      <p>{event.event_type} · <Badge status={event.status} /></p>
      <Facts values={{
        ID: event.id, 'Thời điểm': event.occurred_at, Region: event.region, 'Tác nhân': event.actor_id, 'Nguồn': event.source,
        Alpha: event.alpha_id, 'Lý do': event.reason, 'Sự kiện được đính chính': event.corrected_event_id,
      }} />
      <VerifiedLinks links={event} alphaId={event.alpha_id} />
      <Details label="Bằng chứng và tham chiếu" data={{
        evidence: event.evidence, clinic_scan_id: event.clinic_scan_id, combo_plan_id: event.combo_plan_id,
        study_id: event.study_id, audit_id: event.audit_id, operation_id: event.operation_id, attempt_id: event.attempt_id,
        preflight_run_id: event.preflight_run_id, link_reasons: event.link_reasons,
      }} />
      {!saved && <form onSubmit={onForm(correct)}>
        <fieldset className="rt-form" disabled={action.locked || detail.loading || Boolean(detail.error)}>
          <legend>Thêm đính chính</legend>
          <label className="rt-span">Lý do<textarea name="reason" rows={2} required /></label>
          <label>Loại bằng chứng<select name="evidenceKind">
            <option value="">Tùy chọn</option>{evidenceKinds.map(kind => <option key={kind}>{kind}</option>)}
          </select></label>
          <label>ID bằng chứng<input name="evidenceId" /></label>
          <div><button>Lưu đính chính</button></div>
        </fieldset>
      </form>}
      {saved && <p role="status">Đã lưu đính chính {saved.id}. Làm mới lịch sử để xem sự kiện mới.</p>}
    </>}
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
  </section>
}
