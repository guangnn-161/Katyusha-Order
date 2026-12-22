import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import type { Schemas } from '../../lib/api.generated'
import {
  COMBINED_LABELS, describeFreshnessState, filterClassifications,
  getEligibilityReasons, isSubmitLockedByAc10, validateDiversityOverrideInput,
} from './submissionHubModel.mjs'
import type { ClassificationFilters, SubmissionTrack } from './submissionHubModel.mjs'
import {
  Badge, Corr, Drawer, Empty, Facts, ImportSnapshot, JsonDetails, OverrideFields, QueryRetry,
  RegionSelect, Table, clock, path, query, record, show, tracks, useHub, useHubQuery,
} from './HubShared'

const osPool = '/os-pool'
const osSnapshots = osPool + '/snapshots'
type OsSnapshot = Schemas['OsSnapshotDetail']
type LocalResult = Schemas['LocalCorrResponse']
type Classification = Schemas['SubmissionClassificationResponse']
type ClassificationRequest = Schemas['ClassificationEvaluateRequest']

function Freshness({ snapshot }: { snapshot: Schemas['OsSnapshotMetadata'] }) {
  const expired = snapshot.expired || Date.parse(snapshot.expires_at) <= Date.now()
  const badge = describeFreshnessState({ status: 'OK', expired })
  return <Badge badge={expired ? badge : { ...badge, label: 'Còn hiệu lực' }} />
}

function LatestComplete({ snapshot }: { snapshot: Schemas['OsSnapshotMetadata'] }) {
  return snapshot.latest_complete_snapshot_id === snapshot.id
    ? <Badge badge={{ label: 'Latest COMPLETE', tone: 'ok' }} /> : null
}

export function OsPoolView() {
  const { send, run, busy } = useHub()
  const [region, setRegion] = useState('USA')
  const [snapshotId, setSnapshotId] = useState('')
  const [open, setOpen] = useState(false)
  const [alpha, setAlpha] = useState('')
  const [result, setResult] = useState<LocalResult>()
  const snapshots = useHubQuery<Schemas['OsSnapshotList']>(query(osSnapshots, { region }))
  const chosenId = snapshotId || snapshots.data?.items[0]?.id || ''
  const detail = useHubQuery<OsSnapshot>(open && chosenId ? path(osSnapshots, chosenId) : null)
  const currentResult = result?.snapshot_id === chosenId && result.alpha_id === alpha.trim() ? result : null

  function save(action: 'capture' | 'import', body: Schemas['OsCaptureRequest'] | string) {
    void run(async () => {
      const snapshot = await send<OsSnapshot>(osPool + '/' + action, { method: 'POST', body })
      setRegion(snapshot.region)
      setSnapshotId(snapshot.id)
      setResult(undefined)
      setOpen(true)
      snapshots.reload()
    })
  }

  return <>
    <section className="submission-hub-card">
      <h2>OS Pool snapshots</h2>
      <div className="submission-hub-actions">
        <RegionSelect value={region} onChange={value => { setRegion(value); setSnapshotId(''); setResult(undefined) }} />
        <button className="btn" disabled={busy} onClick={() => save('capture', { region, ttl_hours: 24 })}>
          Capture Live OS Pool
        </button>
      </div>
      <ImportSnapshot onImport={json => save('import', json)} />
      <QueryRetry result={snapshots} />
      {snapshots.data?.items.length === 0 && <Empty>Chưa có snapshot OS Pool cho {region}.</Empty>}
      {snapshots.data && snapshots.data.items.length > 0 && <Table caption="Snapshot OS Pool" headers={['As of', 'Nguồn', 'Trạng thái', 'TTL / Hết hạn', 'Độ phủ', '']}>
        {snapshots.data.items.map(snapshot => <tr key={snapshot.id}>
          <td>{clock(snapshot.as_of)}</td><td>{snapshot.source}</td>
          <td><Corr state={snapshot.status} /> <LatestComplete snapshot={snapshot} /></td>
          <td><Freshness snapshot={snapshot} /> · {snapshot.ttl_hours}h · {clock(snapshot.expires_at)}</td>
          <td>{show(snapshot.coverage_json.reasons)}</td>
          <td><button onClick={() => { setSnapshotId(snapshot.id); setOpen(true) }}>Chi tiết</button></td>
        </tr>)}
      </Table>}
    </section>
    <section className="submission-hub-card">
      <h2>Local Self-Corr & PP-Corr</h2>
      <LocalAdvisory />
      <form className="submission-hub-filters" onSubmit={event => {
        event.preventDefault()
        if (!chosenId || !alpha.trim()) return
        const body: Schemas['LocalCorrRequest'] = { snapshot_id: chosenId, alpha_id: alpha.trim() }
        void run(async () => setResult(await send<LocalResult>(osPool + '/local-corr', { method: 'POST', body })))
      }}>
        <label>Snapshot <select value={chosenId} onChange={event => setSnapshotId(event.target.value)}>
          {!snapshots.data?.items.length && <option value="">Chọn snapshot</option>}
          {snapshots.data?.items.map(item => <option key={item.id} value={item.id}>{clock(item.as_of)} · {item.status}</option>)}
        </select></label>
        <label>Alpha ID <input required value={alpha} onChange={event => setAlpha(event.target.value)} /></label>
        <button disabled={busy || !chosenId || !alpha.trim()}>Tính local corr</button>
      </form>
      {currentResult && <Table caption={currentResult.alpha_id} headers={['Tương quan', 'Bằng chứng', 'Alpha đối chứng', 'Ngày overlap', 'Khoảng ngày', 'Lý do']}>
        {(['self_corr', 'pp_corr'] as const).map(kind => {
          const corr = currentResult[kind]
          return <tr key={kind}><th scope="row">{kind}</th>
            <td><Corr state={corr.status} value={corr.value} /></td><td>{show(corr.comparator_alpha_id)}</td>
            <td className="numeric">{corr.comparator_alpha_id ? show(corr.matched_increments) : '—'}</td>
            <td>{show(corr.window)}</td><td>{show(corr.reason)}</td>
          </tr>
        })}
      </Table>}
    </section>
    {open && <Drawer title="Chi tiết snapshot OS Pool" onClose={() => setOpen(false)}>
      <QueryRetry result={detail} />
      {detail.data ? <>
        <div><Corr state={detail.data.status} /> <Freshness snapshot={detail.data} /> <LatestComplete snapshot={detail.data} /></div>
        <Facts values={{
          Region: detail.data.region, 'As of': clock(detail.data.as_of), TTL: detail.data.ttl_hours + 'h',
          'Hết hạn': clock(detail.data.expires_at), 'Số alpha': detail.data.alphas_json.length,
          'Lý do độ phủ': detail.data.coverage_json.reasons, snapshot_hash: detail.data.snapshot_hash,
        }} />
        <JsonDetails label="Bằng chứng độ phủ" value={detail.data.coverage_json} />
      </> : !detail.failed && <p role="status">Đang tải snapshot…</p>}
    </Drawer>}
  </>
}

function LocalAdvisory() {
  return <div><Badge source="local_os_pnl" badge={{ label: 'local_os_pnl · advisory · 0 BRAIN corr slots', tone: 'warn' }} /></div>
}

function parseClassificationRequests(input: string, snapshotId: string, rationale: string): ClassificationRequest[] {
  const trimmed = input.trim()
  const entries: unknown[] = trimmed.startsWith('{') || trimmed.startsWith('[')
    ? ([] as unknown[]).concat(JSON.parse(trimmed)) : trimmed.split(/[\s,]+/).filter(Boolean).map(alpha_id => ({ alpha_id }))
  const requests = new Map<string, ClassificationRequest>()
  for (const entry of entries) {
    const { alpha_id, snapshot_id = snapshotId, idea_rationale = rationale, ...extra } = record(entry)
    if (typeof alpha_id !== 'string' || !/^[A-Za-z0-9_-]+$/.test(alpha_id.trim()) || Object.keys(extra).length ||
        (snapshot_id != null && typeof snapshot_id !== 'string') || (idea_rationale != null && typeof idea_rationale !== 'string')) {
      throw new Error('Nhập Alpha ID hoặc JSON gồm alpha_id, snapshot_id và idea_rationale.')
    }
    requests.set(alpha_id.trim(), {
      alpha_id: alpha_id.trim(), snapshot_id: snapshot_id?.trim() || null, idea_rationale: idea_rationale?.trim() || null,
    })
  }
  if (!requests.size) throw new Error('Nhập ít nhất một Alpha ID.')
  return [...requests.values()]
}

export function EligibilityView({ filters, setFilters }: {
  filters: ClassificationFilters; setFilters: (filters: ClassificationFilters) => void
}) {
  const { send, run, busy } = useHub()
  const [input, setInput] = useState('')
  const [rationale, setRationale] = useState('')
  const [snapshotId, setSnapshotId] = useState('')
  const [selection, setSelection] = useState<{ id: string; stage: boolean } | null>(null)
  const inbox = useHubQuery<Schemas['SubmissionClassificationList']>(query('/classifications', {
    region: filters.region, combined_label: filters.combined_label,
  }))
  const snapshots = useHubQuery<Schemas['OsSnapshotList']>(osSnapshots)
  const detail = useHubQuery<Classification>(selection ? path('/classifications', selection.id) : null)
  const items = filterClassifications(inbox.data?.items ?? [], filters)

  function evaluate(mode: 'evaluate' | 'classify') {
    void run(async () => {
      const requests = parseClassificationRequests(input, snapshotId, rationale)
      try {
        for (const body of requests) {
          const saved = await send<Classification>('/classifications/' + mode, { method: 'POST', body })
          setSelection({ id: saved.id, stage: false })
        }
      } finally {
        inbox.reload()
      }
    })
  }

  return <>
    <form className="submission-hub-card" onSubmit={event => { event.preventDefault(); evaluate('evaluate') }}>
      <h2>Đánh giá Alpha</h2>
      <label>Alpha IDs hoặc JSON <textarea required rows={3} value={input} onChange={event => setInput(event.target.value)}
        placeholder={'Alpha ID hoặc {"alpha_id":"…","snapshot_id":"…"}'} /></label>
      <div className="submission-hub-filters">
        <label>OS snapshot <select value={snapshotId} onChange={event => setSnapshotId(event.target.value)}>
          <option value="">Không chọn</option>
          {snapshots.data?.items.map(item => <option key={item.id} value={item.id}>{item.region} · {clock(item.as_of)} · {item.status}</option>)}
        </select></label>
        <label>Idea / Rationale <input value={rationale} onChange={event => setRationale(event.target.value)} /></label>
        <button disabled={busy || !input.trim()}>Evaluate saved evidence</button>
        <button type="button" disabled={busy || !input.trim()} onClick={() => evaluate('classify')}>Classify live</button>
      </div>
      <QueryRetry result={snapshots} />
    </form>
    <section className="submission-hub-card">
      <h2>Power Pool & ATOM Inbox</h2>
      <div className="submission-hub-filters">
        <label>Nhãn <select value={filters.combined_label ?? ''} onChange={event => setFilters({ ...filters, combined_label: event.target.value as ClassificationFilters['combined_label'] })}>
          <option value="">Tất cả</option>{COMBINED_LABELS.map(label => <option key={label}>{label}</option>)}
        </select></label>
        <label>Track <select value={filters.track ?? ''} onChange={event => setFilters({ ...filters, track: event.target.value as ClassificationFilters['track'] })}>
          <option value="">Tất cả</option>{tracks.map(track => <option key={track}>{track}</option>)}
        </select></label>
        <RegionSelect all value={filters.region ?? ''} onChange={region => setFilters({ ...filters, region })} />
        <label>AC-10 <select value={filters.ac10_locked == null ? '' : String(filters.ac10_locked)}
          onChange={event => setFilters({ ...filters, ac10_locked: event.target.value === '' ? null : event.target.value === 'true' })}>
          <option value="">Tất cả</option><option value="true">Đang khóa</option><option value="false">Không khóa</option>
        </select></label>
        <label>Tìm kiếm <input type="search" value={filters.search ?? ''} onChange={event => setFilters({ ...filters, search: event.target.value })} /></label>
      </div>
      <QueryRetry result={inbox} />
      {inbox.data && !items.length && <Empty>Không có Alpha khớp bộ lọc.</Empty>}
      {items.length > 0 && <Table caption="Kết quả mới nhất theo Alpha" headers={['Alpha', 'Region', 'Nhãn', 'AC-10', 'Thao tác']}>
        {items.map(item => {
          const locked = isSubmitLockedByAc10(item)
          return <tr key={item.id}>
            <th scope="row"><button onClick={() => setSelection({ id: item.id, stage: false })}>{item.alpha_id}</button></th>
            <td>{item.region}</td><td><Badge badge={{ label: item.combined_label, tone: 'muted' }} /></td>
            <td>{locked && <Ac10Lock item={item} />}</td>
            <td><button disabled={locked || busy} onClick={() => setSelection({ id: item.id, stage: true })}>Stage Alpha</button></td>
          </tr>
        })}
      </Table>}
    </section>
    {selection && <Drawer title="Chi tiết phân loại" onClose={() => setSelection(null)}>
      <QueryRetry result={detail} />
      {detail.data ? <ClassificationInspector key={detail.data.id} item={detail.data} startStaging={selection.stage} />
        : !detail.failed && <p role="status">Đang tải kết quả phân loại…</p>}
    </Drawer>}
  </>
}

function Ac10Lock({ item }: { item: Classification }) {
  const { ac10 } = getEligibilityReasons(item)
  if (!ac10.locked) return null
  return <div className="submission-hub-ac10-banner">
    <Badge badge={{ label: 'AC-10 Submit Lock', tone: 'locked' }} />
    <p>{ac10.reasons.length ? ac10.reasons.map(reason => reason.label).join(' · ')
      : 'Cần bằng chứng tương quan BRAIN trước khi đưa vào Kho Chờ Nộp.'}</p>
  </div>
}

function ClassificationInspector({ item, startStaging }: { item: Classification; startStaging: boolean }) {
  const [stage, setStage] = useState(startStaging)
  const { budget, description, ac10, atomEstimate, regularBlockers, powerPoolBlockers, atomBlockers } = getEligibilityReasons(item)
  const raw = item.native_checks.raw
  const statuses = item.native_checks.normalized_statuses
  const localChecks = { SELF_CORRELATION: 'local_self_corr', POWER_POOL_CORRELATION: 'local_pp_corr' } as const
  const checkNames = [...new Set([...Object.keys(statuses), ...Object.keys(localChecks)])]
  return <>
    <h3>{item.alpha_id} · {item.region} · D{item.delay}</h3>
    <div><Badge badge={{ label: item.combined_label, tone: 'muted' }} /> <Badge badge={atomEstimate} />{' '}
      single_dataset: {show(item.single_dataset)} · ATOM live rules: {show(item.track_results.ATOM.live_rules_verified)}</div>
    <Ac10Lock item={item} />
    {stage && !ac10.locked ? <StageAdmission item={item} /> :
      <div><button disabled={ac10.locked} onClick={() => setStage(true)}>Stage Alpha</button></div>}
    <h3>Ngân sách FastExpr</h3>
    <Facts values={{
      Language: budget.languageReason ?? budget.language,
      'operators_pp ≤ 8': budget.operators.count, 'Trong giới hạn operators': budget.operators.withinLimit,
      'n_fields ≤ 3': budget.fields.count, 'Trong giới hạn fields': budget.fields.withinLimit,
      'Nguồn operator count': budget.operatorCountSource, free_operators: budget.freeOperators,
      '7 grouping fields được miễn': budget.groupingFields, excluded_grouping_fields: budget.excludedGroupingFields,
      REGULAR: regularBlockers, POWER_POOL: powerPoolBlockers, ATOM: atomBlockers,
    }} />
    <h3>PURE_PP · Mô tả ≥ 100 ký tự Unicode</h3>
    <Facts values={{
      'Bắt buộc': description.required, 'Số ký tự': description.characterCount, 'Đủ độ dài': description.lengthOk,
      'Kết quả': description.ok, 'Thiếu mô tả': description.missing, 'Native': description.nativeStatuses, 'Nguồn': description.source,
    }} />
    <LocalAdvisory />
    <Table caption="Native checks và local corr" headers={['Check', 'BRAIN native (WARNING ≠ PASS)', 'Raw evidence', 'Local corr · advisory']}>
      {checkNames.map(name => {
        const key = localChecks[name as keyof typeof localChecks]
        const local = record(key && item.local_corr[key])
        const native = raw.filter(check => String(check.name ?? check.check ?? '').toUpperCase() === name)
        return <tr key={name}><th scope="row">{name}</th>
          <td>{(statuses[name] ?? ['MISSING']).map((status, index) => <Corr key={index} state={status} />)}</td>
          <td>{native.length ? <JsonDetails label="Raw checks" value={native} /> : '—'}</td>
          <td>{key ? <Corr state={local.status} value={local.abs_value ?? null} /> : '—'}</td>
        </tr>
      })}
    </Table>
    <JsonDetails label="Tất cả raw native checks" value={raw} />
    <JsonDetails label="Bằng chứng ATOM / dataset" value={item.datasets_json} />
  </>
}

function StageAdmission({ item }: { item: Classification }) {
  const { send, run, busy } = useHub()
  const navigate = useNavigate()
  const [track, setTrack] = useState<SubmissionTrack>(() => tracks.find(track => item.track_results[track].eligible) ?? 'REGULAR')
  const [allow, setAllow] = useState(false)
  const [reason, setReason] = useState('')
  const override = validateDiversityOverrideInput(allow, reason)
  const eligible = item.track_results[track].eligible && (track !== 'ATOM' || item.track_results.ATOM.live_rules_verified === true)
  const locked = isSubmitLockedByAc10(item)
  return <form className="submission-hub-card" onSubmit={event => {
    event.preventDefault()
    if (!override.valid || locked || !eligible) return
    const body: Schemas['StagingAddRequest'] = { classification_id: item.id, track, ...override.payload }
    void run(async () => {
      await send<Schemas['StagingItemResponse']>('/staging', { method: 'POST', body })
      navigate('/submission-hub/staging')
    })
  }}>
    <h3>Đưa {item.alpha_id} vào Kho Chờ Nộp</h3>
    <div className="submission-hub-filters">
      <label>Track <select value={track} onChange={event => setTrack(event.target.value as SubmissionTrack)}>
        {tracks.map(option => <option key={option}>{option}</option>)}
      </select></label>
      <OverrideFields allow={allow} reason={reason} setAllow={setAllow} setReason={setReason} />
      <button className="btn" disabled={busy || !override.valid || locked || !eligible}>Thêm vào kho</button>
    </div>
    {!eligible && <p>Track {track} chưa đủ bằng chứng để staging.</p>}
  </form>
}
