import { useReviewTabStrip, WorkspaceHeading } from '../ReviewWorkspace'
import { useState } from 'react'
import type { KeyboardEvent } from 'react'
import { Link, useLocation, useParams } from 'react-router-dom'
import type { Schemas } from '../../lib/api.generated'
import {
  SUBMISSION_HUB_TABS, buildExportUrl, buildHistoryQueryParams, isSafeDossierUrl, resolveSubmissionHubTab,
} from './submissionHubModel.mjs'
import type { ClassificationFilters, ExportFormat, HistoryFilters } from './submissionHubModel.mjs'
import { Drawer, Empty, HubActivityProvider, QueryRetry, RegionSelect, Table, clock, path, show, useHubQuery } from './HubShared'
import { EligibilityView, OsPoolView } from './PoolAndEligibility'
import { StagingView } from './StagingView'
import { GeniusView } from './GeniusView'
import './submissionHub.css'

type HistoryEvent = Schemas['SubmissionHistoryEvent']
const eventTypes: readonly HistoryEvent['event_type'][] = [
  'STAGING_ADD', 'STAGING_REMOVE', 'DIVERSITY_OVERRIDE', 'CLASSIFICATION', 'OS_POOL_SYNC',
  'GENIUS_SNAPSHOT', 'REVIEW_PREVIEW', 'REVIEW_CONFIRM', 'SUBMISSION_RECEIPT',
]
const eventStatuses: readonly HistoryEvent['status'][] = ['OK', 'PARTIAL', 'BLOCKED', 'PENDING', 'FAILED', 'AMBIGUOUS']
const formats = ['csv', 'json'] as const

export function SubmissionHub() {
  const { tab: segment } = useParams()
  const tab = resolveSubmissionHubTab(segment)
  const { search, hash } = useLocation()
  const tabStrip = useReviewTabStrip(tab)
  const [focused, setFocused] = useState<typeof tab | null>(null)
  const [classifications, setClassifications] = useState<ClassificationFilters>({})
  const [pyramidRegion, setPyramidRegion] = useState('')

  function moveTab(event: KeyboardEvent<HTMLAnchorElement>, index: number) {
    const count = SUBMISSION_HUB_TABS.length
    const next = { ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count, Home: 0, End: count - 1 }[event.key]
    if (event.key === ' ') {
      event.preventDefault()
      event.currentTarget.click()
    } else if (next !== undefined) {
      event.preventDefault()
      tabStrip.current?.querySelectorAll<HTMLAnchorElement>('[role="tab"]')[next]?.focus()
    }
  }

  return <div className="submission-hub review-workspace">
    <WorkspaceHeading title="Submission Hub"
      description="Đối chiếu điều kiện BRAIN, theo dõi Kho Chờ Nộp và đọc lịch sử xác nhận." />
    <div ref={tabStrip} className="review-tabs" role="tablist" aria-label="Submission Hub"
      onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setFocused(null) }}>
      {SUBMISSION_HUB_TABS.map(({ id, label }, index) => <Link key={id} id={'hub-tab-' + id}
        role="tab" aria-selected={tab === id} aria-controls={'hub-panel-' + id}
        aria-current={tab === id ? 'page' : undefined} tabIndex={(focused ?? tab) === id ? 0 : -1}
        to={'/submission-hub/' + id + search + hash}
        onFocus={() => setFocused(id)} onKeyDown={event => moveTab(event, index)}>{label}</Link>)}
    </div>
    <HubActivityProvider>
      {SUBMISSION_HUB_TABS.map(({ id }) => <div key={id} className="submission-hub-panel" id={'hub-panel-' + id}
        role="tabpanel" aria-labelledby={'hub-tab-' + id} tabIndex={0} hidden={id !== tab}>
        {id === tab && <>
          {tab === 'os-pool' && <OsPoolView />}
          {tab === 'eligibility' && <EligibilityView filters={classifications} setFilters={setClassifications} />}
          {tab === 'staging' && <StagingView pyramidRegion={pyramidRegion} setPyramidRegion={setPyramidRegion} />}
          {tab === 'genius' && <GeniusView />}
          {tab === 'review' && <HistoryView classifications={classifications} pyramidRegion={pyramidRegion} />}
        </>}
      </div>)}
    </HubActivityProvider>
  </div>
}

function HistoryView({ classifications, pyramidRegion }: { classifications: ClassificationFilters; pyramidRegion: string }) {
  const [draft, setDraft] = useState<HistoryFilters>({})
  const [filters, setFilters] = useState<HistoryFilters>({})
  const [limit, setLimit] = useState('50')
  const [pageSize, setPageSize] = useState(50)
  const [cursor, setCursor] = useState<string | null>(null)
  const [eventId, setEventId] = useState<string | null>(null)
  const page = useHubQuery<Schemas['SubmissionHistoryPage']>('/history?' + buildHistoryQueryParams(filters, pageSize, cursor))
  const detail = useHubQuery<HistoryEvent>(eventId ? path('/history', eventId) : null)
  const pageSizeValid = Number.isInteger(Number(limit)) && Number(limit) >= 1 && Number(limit) <= 200
  const exports = [
    { view: 'staging', url: (format: ExportFormat) => buildExportUrl('staging', format, { status: 'STAGED' }) },
    { view: 'pyramids', url: (format: ExportFormat) => buildExportUrl('pyramids', format, { region: pyramidRegion }) },
    { view: 'classifications', url: (format: ExportFormat) => buildExportUrl('classifications', format, classifications) },
    { view: 'history', url: (format: ExportFormat) => page.data?.watermark
      ? buildExportUrl('history', format, filters, page.data.watermark) : null },
  ]

  return <>
    <section className="submission-hub-card">
      <h2>Lịch sử</h2>
      <form className="submission-hub-filters" onSubmit={event => {
        event.preventDefault()
        if (!pageSizeValid) return
        setFilters(draft)
        setPageSize(Number(limit))
        setCursor(null)
      }}>
        <label>Event type <select value={draft.event_type ?? ''} onChange={event => setDraft({ ...draft, event_type: event.target.value as HistoryFilters['event_type'] })}>
          <option value="">Tất cả</option>{eventTypes.map(type => <option key={type}>{type}</option>)}
        </select></label>
        <label>Status <select value={draft.status ?? ''} onChange={event => setDraft({ ...draft, status: event.target.value as HistoryFilters['status'] })}>
          <option value="">Tất cả</option>{eventStatuses.map(status => <option key={status}>{status}</option>)}
        </select></label>
        <RegionSelect all value={draft.region ?? ''} onChange={region => setDraft({ ...draft, region })} />
        <label>Alpha ID <input value={draft.alpha_id ?? ''} onChange={event => setDraft({ ...draft, alpha_id: event.target.value })} /></label>
        <label>Số dòng / trang <input required type="number" min={1} max={200} step={1} value={limit} onChange={event => setLimit(event.target.value)} /></label>
        <button disabled={!pageSizeValid}>Áp dụng bộ lọc</button>
      </form>
      <QueryRetry result={page} />
      {page.data?.items.length === 0 && <Empty>Không có sự kiện trong khoảng dữ liệu này.</Empty>}
      {page.data && page.data.items.length > 0 && <Table caption="Audit history" headers={['Thời điểm', 'Event', 'Trạng thái', 'Region', 'Alpha', 'Lý do', '']}>
        {page.data.items.map(event => <tr key={event.id}>
          <td>{clock(event.created_at)}</td><th scope="row">{event.event_type}</th><td>{event.status}</td>
          <td>{show(event.region)}</td><td><Dossier event={event} /></td><td>{show(event.reason)}</td>
          <td><button onClick={() => setEventId(event.id)}>Chi tiết</button></td>
        </tr>)}
      </Table>}
      <div className="submission-hub-actions">
        <button disabled={!cursor} onClick={() => setCursor(null)}>Trang đầu</button>
        <button disabled={!page.data?.next_cursor} onClick={() => setCursor(page.data?.next_cursor ?? null)}>Next Page</button>
      </div>
    </section>
    <section className="submission-hub-card">
      <h2>Xuất dữ liệu</h2>
      {exports.map(({ view, url }) => <div className="submission-hub-actions" key={view}>
        <strong>{view}</strong>
        {formats.map(format => {
          const href = url(format)
          return href ? <a key={format} href={href} download aria-label={'Export ' + view + ' ' + format.toUpperCase()}>
            {format.toUpperCase()}
          </a> : <span key={format} className="submission-hub-muted">{format.toUpperCase()} · đang chờ watermark</span>
        })}
      </div>)}
      {(classifications.search || classifications.ac10_locked != null) && <p className="submission-hub-muted">
        Bộ lọc tìm kiếm và khóa AC-10 chỉ áp dụng trong Inbox.
      </p>}
    </section>
    {eventId && <Drawer title="Chi tiết sự kiện" onClose={() => setEventId(null)}>
      <QueryRetry result={detail} />
      {detail.data ? <><p><Dossier event={detail.data} /></p>
        <pre>{JSON.stringify(detail.data, null, 2)}</pre></>
        : !detail.failed && <p role="status">Đang tải sự kiện…</p>}
    </Drawer>}
  </>
}

function Dossier({ event }: { event: HistoryEvent }) {
  return isSafeDossierUrl(event.dossier_url) ? <Link to={event.dossier_url}>{show(event.alpha_id)}</Link> : <>{show(event.alpha_id)}</>
}
