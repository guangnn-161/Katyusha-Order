import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import type { ApiPaths } from '../../lib/api.generated'
import {
  Evidence, Facts, Feedback, Pill, QualityError, RegionSelect, State, Table, clock, formText,
  onForm, parseEvidenceRef, path, postQuality, qualityFetch, useQualityAction, useQualityQuery,
} from './QualityGuardsShared'
import {
  HISTORY_EVENT_TYPES, HISTORY_STATUSES, buildHistoryBookmarkParams, buildHistoryExportUrl,
  buildHistoryQueryParams, formatEvidenceValue, isStaleHistoryBookmark, normalizeHistoryFilters,
  parseQualityGuardsLink, verifiedDossierUrl,
} from './qualityGuardsModel.mjs'
import type { ExportFormat, HistoryFilters, HistoryLink } from './qualityGuardsModel.mjs'

type HistoryPage = ApiPaths['/api/quality-guards/history']['get']['response']
type HistoryEvent = ApiPaths['/api/quality-guards/history/{event_id}']['get']['response']
type Correction = ApiPaths['/api/quality-guards/history/{event_id}/corrections']['post']

export function HistoryPanel() {
  const { pathname, search } = useLocation()
  const [, setSearchParams] = useSearchParams()
  const bookmark = parseQualityGuardsLink(pathname, search)
  const { filters, limit, cursor, watermark } = bookmark
  const firstPageQuery = buildHistoryQueryParams(filters, limit).toString()
  const [version, setVersion] = useState(0)
  const [recovered, setRecovered] = useState(false)
  const startFresh = useCallback((stale: boolean) => {
    setRecovered(stale)
    setVersion(value => value + 1)
    setSearchParams(firstPageQuery, { replace: true })
  }, [firstPageQuery, setSearchParams])

  return <section className="qg-panel" aria-labelledby="qg-history-title">
    <h2 id="qg-history-title">Lịch sử kiểm toán</h2>
    <HistoryFilterForm key={firstPageQuery} filters={filters} limit={limit} apply={(nextFilters, nextLimit) => {
      setRecovered(false)
      setVersion(value => value + 1)
      setSearchParams(buildHistoryQueryParams(nextFilters, nextLimit))
    }} />
    {recovered && <State kind="incomplete">Dấu trang đã hết hạn hoặc không khớp. Lịch sử được mở lại từ trang đầu.</State>}
    <HistorySnapshot key={JSON.stringify([firstPageQuery, cursor, watermark, bookmark.stale, version])}
      bookmark={bookmark} startFresh={startFresh} nextPage={(nextCursor, frozenWatermark) => {
        setRecovered(false)
        setSearchParams(buildHistoryBookmarkParams(filters, limit, nextCursor, frozenWatermark), { replace: true })
      }} />
  </section>
}

function HistoryFilterForm({ filters, limit, apply }: {
  filters: HistoryFilters; limit: number; apply: (filters: HistoryFilters, limit: string) => void
}) {
  const [region, setRegion] = useState(filters.region)
  return <form className="qg-form" onSubmit={onForm(data =>
    apply(normalizeHistoryFilters({ ...Object.fromEntries(data), region }), formText(data, 'limit')))}>
    <RegionSelect all value={region} onChange={setRegion} />
    <label>Loại sự kiện<select name="event_type" defaultValue={filters.event_type}>
      <option value="">Tất cả</option>{HISTORY_EVENT_TYPES.map(type => <option key={type}>{type}</option>)}
    </select></label>
    <label>Trạng thái<select name="status" defaultValue={filters.status}>
      <option value="">Tất cả</option>{HISTORY_STATUSES.map(status => <option key={status}>{status}</option>)}
    </select></label>
    <label>Alpha ID<input name="alpha_id" defaultValue={filters.alpha_id} pattern="[A-Za-z0-9_\-]{1,128}" /></label>
    <label>Từ (UTC)<input name="from" defaultValue={filters.from} placeholder="2026-01-01T00:00:00Z" /></label>
    <label>Đến (UTC)<input name="to" defaultValue={filters.to} placeholder="2026-02-01T00:00:00Z" /></label>
    <label>Số dòng mỗi trang<input name="limit" type="number" min={1} max={200} defaultValue={limit} required /></label>
    <div><button>Áp dụng bộ lọc</button></div>
  </form>
}

function HistorySnapshot({ bookmark, startFresh, nextPage }: {
  bookmark: HistoryLink; startFresh: (stale: boolean) => void; nextPage: (cursor: string, watermark: string) => void
}) {
  const { filters, limit, cursor } = bookmark
  // The history endpoint accepts the cursor, which already encodes the frozen watermark.
  const page = useQualityQuery<HistoryPage>(bookmark.stale ? null : '/history?' + buildHistoryQueryParams(filters, limit, cursor))
  const stale = isStaleHistoryBookmark(bookmark, page.data?.watermark,
    page.error instanceof QualityError ? page.error.status : undefined)
  const [eventId, setEventId] = useState('')
  const exporter = useQualityAction()
  const downloadRequest = useRef<AbortController>()
  useEffect(() => {
    if (stale) startFresh(true)
  }, [stale, startFresh])
  useEffect(() => () => downloadRequest.current?.abort(), [])

  if (stale) return null
  const watermark = bookmark.watermark ?? page.data?.watermark
  const rows = page.data?.items
  const continuation = page.data?.next_cursor

  function download(format: ExportFormat) {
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
        link.download = 'quality-guards-history.' + format
        link.click()
        setTimeout(() => URL.revokeObjectURL(href), 1000)
      } catch (error) {
        if (request.signal.aborted) return
        if (error instanceof QualityError && error.status === 400) startFresh(true)
        else throw error
      }
    })
  }

  return <>
    <Feedback {...page} />
    {rows?.length === 0 && <State kind="empty">Không có sự kiện phù hợp với bộ lọc.</State>}
    {rows && rows.length > 0 && <Table caption="Sự kiện kiểm toán"
      headers={['Thời điểm', 'Sự kiện', 'Trạng thái', 'Region', 'Alpha', 'Lý do', 'Thao tác']}>
      {rows.map(event => <tr key={event.id}>
        <td>{clock(event.occurred_at)}</td><th scope="row">{event.event_type}</th><td><Pill status={event.status} /></td>
        <td>{formatEvidenceValue(event.region)}</td><td><Dossier event={event} /></td><td>{event.reason}</td>
        <td><button type="button" onClick={() => setEventId(event.id)}>Xem sự kiện</button></td>
      </tr>)}
    </Table>}
    <div className="qg-actions">
      <button type="button" onClick={() => startFresh(false)}>Làm mới lịch sử</button>
      <button type="button" disabled={!continuation || !watermark} onClick={() => {
        if (continuation && watermark) nextPage(continuation, watermark)
      }}>Trang tiếp</button>
      <button type="button" disabled={!page.data || !watermark || exporter.busy} onClick={() => download('csv')}>Tải CSV</button>
      <button type="button" disabled={!page.data || !watermark || exporter.busy} onClick={() => download('json')}>Tải JSON</button>
    </div>
    <Feedback loading={exporter.busy} error={exporter.error} />
    {eventId && <HistoryDetail key={eventId} eventId={eventId} close={() => setEventId('')} />}
  </>
}

function Dossier({ event }: { event: HistoryEvent }) {
  const url = verifiedDossierUrl(event)
  return <>{formatEvidenceValue(event.alpha_id)}{url && <> · <Link to={url}>Chi tiết alpha</Link></>}</>
}

function HistoryDetail({ eventId, close }: { eventId: string; close: () => void }) {
  const eventPath = path('/history', eventId)
  const detail = useQualityQuery<HistoryEvent>(eventPath)
  const action = useQualityAction()
  const [saved, setSaved] = useState(false)
  const event = detail.data

  return <section className="qg-card" aria-labelledby="qg-history-detail">
    <div className="qg-actions">
      <h3 id="qg-history-detail">Chi tiết sự kiện</h3>
      <button type="button" onClick={close} disabled={action.busy}>Đóng</button>
    </div>
    <Feedback {...detail} />
    {event && <>
      <div className="qg-actions"><strong>{event.event_type}</strong><Pill status={event.status} /></div>
      <Dossier event={event} />
      <Facts values={{
        'ID': event.id, 'Thời điểm': clock(event.occurred_at), 'Region': event.region,
        'Người thực hiện': event.actor_id, 'Nguồn': event.source, 'Lý do': event.reason,
        'Sự kiện được đính chính': event.corrected_event_id,
      }} />
      <Evidence label="Bằng chứng và tham chiếu" value={{
        evidence: event.evidence, dead_core_id: event.dead_core_id, field_entry_id: event.field_entry_id,
        preflight_run_id: event.preflight_run_id, radar_snapshot_id: event.radar_snapshot_id,
        diagnostic_report_id: event.diagnostic_report_id,
      }} />
      <form onSubmit={submit => {
        submit.preventDefault()
        const form = submit.currentTarget
        const data = new FormData(form)
        void action.run(async () => {
          setSaved(false)
          const reason = formText(data, 'reason')
          if (!reason) throw new Error('Nhập lý do đính chính.')
          const reference = formText(data, 'evidence_ref')
          const body: Correction['request'] = { reason, ...(reference ? { evidence_ref: parseEvidenceRef(reference) } : {}) }
          await postQuality<Correction['response']>(eventPath + '/corrections', body)
          form.reset()
          setSaved(true)
        })
      }}>
        <fieldset className="qg-form" disabled={action.busy}>
          <legend>Thêm đính chính</legend>
          <label>Lý do đính chính<textarea name="reason" required rows={2} /></label>
          <label>Bằng chứng (LOẠI:ID, tùy chọn)<input name="evidence_ref" /></label>
          <div><button>Lưu đính chính</button></div>
        </fieldset>
      </form>
      <Feedback loading={action.busy} error={action.error} />
      {saved && <p role="status">Đã lưu đính chính. Làm mới lịch sử để xem sự kiện mới.</p>}
    </>}
  </section>
}
