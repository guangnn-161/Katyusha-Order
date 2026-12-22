import { useState } from 'react'
import type { Schemas } from '../../lib/api.generated'
import {
  PYRAMID_CATEGORIES, PYRAMID_TIER_TARGETS, buildStagingSelectionOrder, canConfirmBatch, canReconcileBatch,
  describeBatchStatus, moveStagingOrder, projectReceipts, sortStagingItems, summarizePoolChangedDiff,
  summarizePyramidMatrix, validateDiversityOverrideInput,
} from './submissionHubModel.mjs'
import type { SubmissionTrack } from './submissionHubModel.mjs'
import {
  Badge, Corr, Empty, Facts, HubError, JsonDetails, OverrideFields, QueryRetry, RegionSelect, Table,
  clock, path, query, record, rows, show, tracks, useHub, useHubQuery,
} from './HubShared'

type StagingItem = Schemas['StagingItemResponse']
type Batch = Schemas['ReviewBatchResponse']
type Matrix = Schemas['PyramidMatrixResponse']
const stagingPath = '/staging'
const reviewPath = '/review'
const tierTargets = Object.entries(PYRAMID_TIER_TARGETS) as [keyof Matrix['gaps'], number][]
const projectionMetrics = ['prod_corr', 'self_corr', 'pp_corr'] as const

export function StagingView({ pyramidRegion, setPyramidRegion }: {
  pyramidRegion: string; setPyramidRegion: (region: string) => void
}) {
  const { send, run, busy } = useHub()
  const queue = useHubQuery<Schemas['StagingListResponse']>(stagingPath + '?status=STAGED')
  const matrix = useHubQuery<Matrix>(query('/pyramids', { region: pyramidRegion }))
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const items = sortStagingItems(queue.data?.items.filter(item => item.status === 'STAGED') ?? [])
  const byId = new Map(items.map(item => [item.id, item]))
  const activeSelection = selectedIds.filter(id => byId.has(id))
  const orderedAlphas = buildStagingSelectionOrder(items, activeSelection)
  const selectedRegion = byId.get(activeSelection[0])?.region
  const sameRegion = activeSelection.every(id => byId.get(id)?.region === selectedRegion)

  function reload() {
    queue.reload()
    matrix.reload()
  }

  function mutate(operation: () => Promise<unknown>, removedId?: string) {
    void run(async () => {
      try {
        await operation()
        if (removedId) setSelectedIds(ids => ids.filter(id => id !== removedId))
        reload()
      } catch (error) {
        if (error instanceof HubError && error.code === 'REVISION_CONFLICT') reload()
        throw error
      }
    })
  }

  function move(id: string, direction: 'up' | 'down') {
    const body = moveStagingOrder(items, id, direction)
    if (body) mutate(() => send(stagingPath + '/reorder', { method: 'POST', body }))
  }

  return <>
    <section className="submission-hub-card">
      <h2>Kho Chờ Nộp</h2>
      <QueryRetry result={queue} />
      {queue.data && !items.length && <Empty>Kho Chờ Nộp chưa có Alpha đang hoạt động.</Empty>}
      {items.length > 0 && <Table caption="Staging queue" headers={['Thứ tự nộp', 'Alpha', 'Vị trí / Revision', 'Track / Pyramid', 'Diversity', 'Mutual corr', 'Thao tác']}>
        {items.map((item, index) => {
          const sequence = activeSelection.indexOf(item.id)
          return <tr key={item.id}>
            <td><label><input type="checkbox" checked={sequence >= 0} disabled={busy} aria-label={'Chọn ' + item.alpha_id}
              onChange={event => {
                const checked = event.target.checked
                setSelectedIds(ids => checked ? [...ids, item.id] : ids.filter(id => id !== item.id))
              }} /> {sequence >= 0 ? sequence + 1 : '—'}</label></td>
            <th scope="row">{item.alpha_id} · {item.region}</th>
            <td className="numeric">{item.priority_order} / {item.revision}</td>
            <td>{item.track}<br />{show(item.pyramid)} × {show(item.pyramid_multiplier)}</td>
            <td>{item.diversity_override && <><Badge badge={{ label: 'Diversity override', tone: 'warn' }} /><p>{show(item.diversity_override_reason)}</p></>}</td>
            <td><MutualEvidence item={item} /></td>
            <td>
              <div className="submission-hub-actions">
                <button aria-label={'Đưa lên ' + item.alpha_id} disabled={busy || index === 0} onClick={() => move(item.id, 'up')}>↑</button>
                <button aria-label={'Đưa xuống ' + item.alpha_id} disabled={busy || index === items.length - 1} onClick={() => move(item.id, 'down')}>↓</button>
              </div>
              <StagingEditor key={item.revision} item={item} save={body => mutate(() => send(path(stagingPath, item.id), { method: 'PATCH', body }))}
                remove={body => mutate(() => send(path(stagingPath, item.id) + '/remove', { method: 'POST', body }), item.id)} />
            </td>
          </tr>
        })}
      </Table>}
    </section>
    <section className="submission-hub-card">
      <h2>17-Pyramid Coverage Matrix</h2>
      <RegionSelect value={pyramidRegion} onChange={setPyramidRegion} all />
      <QueryRetry result={matrix} />
      {matrix.data && <PyramidMatrix matrix={matrix.data} />}
    </section>
    <BatchReview region={sameRegion ? selectedRegion : undefined} alphaIds={orderedAlphas} mixed={!sameRegion}
      refreshQueue={reload} />
  </>
}

function StagingEditor({ item, save, remove }: {
  item: StagingItem; save: (body: Schemas['StagingUpdateRequest']) => void; remove: (body: Schemas['StagingRemoveRequest']) => void
}) {
  const { busy } = useHub()
  const [track, setTrack] = useState(item.track)
  const [allow, setAllow] = useState(item.diversity_override)
  const [reason, setReason] = useState(item.diversity_override_reason ?? '')
  const [removeReason, setRemoveReason] = useState('')
  const override = validateDiversityOverrideInput(allow, reason)
  const overrideChanged = allow !== item.diversity_override || (allow && reason.trim() !== item.diversity_override_reason)
  const changed = track !== item.track || overrideChanged
  return <>
    <details><summary>Chỉnh sửa</summary>
      <form className="submission-hub-card" onSubmit={event => {
        event.preventDefault()
        if (!changed || !override.valid) return
        save({ expected_revision: item.revision, ...(track !== item.track ? { track } : {}), ...(overrideChanged ? override.payload : {}) })
      }}>
        <label>Track <select value={track} onChange={event => setTrack(event.target.value as SubmissionTrack)}>
          {tracks.map(option => <option key={option}>{option}</option>)}
        </select></label>
        <p>Pyramid từ bằng chứng phân loại · {show(item.pyramid)}</p>
        <OverrideFields allow={allow} reason={reason} setAllow={setAllow} setReason={setReason} />
        <button disabled={busy || !changed || !override.valid}>Lưu revision {item.revision}</button>
      </form>
    </details>
    <details><summary>Loại khỏi kho</summary>
      <form className="submission-hub-card" onSubmit={event => {
        event.preventDefault()
        if (removeReason.trim()) remove({ expected_revision: item.revision, reason: removeReason.trim() })
      }}>
        <label>Lý do <input required value={removeReason} onChange={event => setRemoveReason(event.target.value)} /></label>
        <button disabled={busy || !removeReason.trim()}>Remove Alpha</button>
      </form>
    </details>
  </>
}

function MutualEvidence({ item }: { item: StagingItem }) {
  const pairs = Object.values(item.mutual_corr)
  return pairs.length ? <details><summary>{pairs.length} cặp đối chứng</summary>
    {pairs.map(pair => <div key={pair.other_alpha_id}>
      <strong>{pair.other_alpha_id}</strong> <Corr state={pair.status} value={pair.abs_r} />
      <p>r {show(pair.r)} · {show(pair.overlap_days)} ngày · {show(pair.period)} · {show(pair.source)} · {show(pair.reason)}</p>
      <p>Safety &lt; {show(pair.safety_threshold)} · Diversity &lt; {show(pair.diversity_threshold)}</p>
    </div>)}
  </details> : <p>Chưa có cặp đối chứng.</p>
}

function PyramidMatrix({ matrix }: { matrix: Matrix }) {
  const summary = summarizePyramidMatrix(matrix)
  return <>
    <p>Nhóm đã phủ {show(summary.covered_groups)} / 17 · Pyramid count {show(summary.pyramid_count)}</p>
    {summary.coverage_reasons.length > 0 && <p>Độ phủ chưa đủ · {show(summary.coverage_reasons)}</p>}
    {summary.missing_regions.length > 0 && <p>Thiếu dữ liệu region · {show(summary.missing_regions)}</p>}
    <div className="submission-hub-grid">{tierTargets.map(([tier, target]) => {
      const gap = summary.gaps[tier]
      return <div key={tier} className="submission-hub-card">
        <h3>{tier} ({target})</h3>
        {gap == null ? <p>— · Thiếu Pyramid count đã xác minh</p> :
          <><meter aria-label={tier + ' Pyramid coverage'} min={0} max={target} value={target - gap} /><p>Còn thiếu {gap}</p></>}
      </div>
    })}</div>
    <div className="submission-hub-pyramid-grid">{summary.items.map(row =>
      <article key={row.pyramid} className="submission-hub-pyramid-tile" data-status={row.status}>
        <h3>{row.pyramid}</h3>
        <Badge badge={{ label: row.status, tone: row.status === 'COVERED' ? 'ok' : row.status === 'UNCOVERED' ? 'warn' : 'muted' }} />
        <p>Đã nộp {show(row.submitted)} · Staged {show(row.staged)}<br />Tổng Alpha duy nhất {show(row.total)}</p>
        <p>Multiplier {show(row.pyramid_multiplier)} · {show(row.source)}</p>
        {(row.reason || row.pyramid_multiplier == null) && <p className="submission-hub-muted">
          {row.reason ?? 'Thiếu bằng chứng multiplier đã xác minh'}
        </p>}
      </article>)}</div>
  </>
}

function BatchReview({ region, alphaIds, mixed, refreshQueue }: {
  region?: string; alphaIds: string[]; mixed: boolean; refreshQueue: () => void
}) {
  const { send, run, busy } = useHub()
  const saved = useHubQuery<Schemas['ReviewBatchList']>(reviewPath)
  const [savedId, setSavedId] = useState('')
  const [batch, setBatch] = useState<Batch>()
  const [cap, setCap] = useState('')
  const [confirmation, setConfirmation] = useState('')
  const [attempted, setAttempted] = useState(false)
  const picked = savedId || saved.data?.items[0]?.id || ''
  const exceedsCap = cap !== '' && alphaIds.length > Number(cap)

  function open(id: string) {
    void run(async () => {
      const current = await send<Batch>(path(reviewPath, id))
      if (id !== batch?.id) {
        setConfirmation(current.confirmation_id ?? '')
        setAttempted(Boolean(current.confirmation_id))
      }
      setBatch(current)
    })
  }

  function confirm() {
    if (!batch || !canConfirmBatch(batch, confirmation)) return
    const body: Schemas['ReviewConfirmRequest'] = {
      pool_hash: batch.pool_hash, batch_hash: batch.batch_hash, confirmation_id: confirmation.trim(),
    }
    void run(async () => {
      setAttempted(true)
      try {
        setBatch(await send<Batch>(path(reviewPath, batch.id) + '/confirm', { method: 'POST', body }))
      } catch (error) {
        if (error instanceof HubError && error.status === 409 && error.code === 'POOL_CHANGED') {
          const returned = error.details.batch as Batch | undefined
          const diff = rows(error.details.diff)
          setBatch(returned ?? { ...batch, status: 'BLOCKED', diff,
            stop_reason: { code: 'POOL_CHANGED', message: error.message, details: { diff } } })
        }
        throw error
      } finally {
        saved.reload()
        refreshQueue()
      }
    })
  }

  function reconcile() {
    if (!batch || !canReconcileBatch(batch)) return
    void run(async () => {
      setBatch(await send<Batch>(path(reviewPath, batch.id) + '/reconcile', { method: 'POST' }))
      refreshQueue()
      saved.reload()
    })
  }

  return <section className="submission-hub-card">
    <h2>Ordered Batch Review</h2>
    <form className="submission-hub-card" onSubmit={event => {
      event.preventDefault()
      if (!region || !alphaIds.length || exceedsCap) return
      const body: Schemas['ReviewPreviewRequest'] = { region, selected_alpha_ids: alphaIds }
      void run(async () => {
        const next = await send<Batch>(reviewPath + '/preview', { method: 'POST', body })
        setBatch(next)
        setSavedId(next.id)
        setConfirmation('')
        setAttempted(false)
        saved.reload()
      })
    }}>
      {alphaIds.length ? <ol>{alphaIds.map(alpha => <li key={alpha}>{alpha}</li>)}</ol> : <p>Chọn Alpha theo thứ tự muốn nộp.</p>}
      {mixed && <p role="alert">Mỗi batch chỉ nhận Alpha cùng region.</p>}
      <div className="submission-hub-filters">
        <label>Daily submit cap (giới hạn lựa chọn) <input type="number" min={0} step={1} value={cap} onChange={event => setCap(event.target.value)} /></label>
        <button className="btn" disabled={busy || !region || !alphaIds.length || exceedsCap}>Preview & Seal Batch</button>
      </div>
      {exceedsCap && <p role="alert">Số Alpha đã chọn vượt giới hạn nhập.</p>}
    </form>
    <div className="submission-hub-actions">
      <label>Batch đã lưu <select value={picked} onChange={event => setSavedId(event.target.value)}>
        {!saved.data?.items.length && <option value="">Chưa có batch</option>}
        {saved.data?.items.map(item => <option key={item.id} value={item.id}>{item.region} · {clock(item.sealed_at)} · {item.status}</option>)}
      </select></label>
      <button disabled={busy || !picked} onClick={() => open(picked)}>Mở batch</button>
      {batch && <button disabled={busy} onClick={() => open(batch.id)}>Tải lại batch hiện tại</button>}
    </div>
    <QueryRetry result={saved} />
    {batch && <>
      <BatchReport batch={batch} />
      {batch.status === 'SEALED' && <form className="submission-hub-card" onSubmit={event => { event.preventDefault(); confirm() }}>
        <h3>Xác nhận nộp Alpha lên BRAIN</h3>
        <div className="submission-hub-filters">
          <label>confirmation_id <input required value={confirmation} readOnly={attempted}
            onChange={event => setConfirmation(event.target.value)} /></label>
          <button type="button" disabled={busy || attempted} onClick={() => setConfirmation(crypto.randomUUID())}>Tạo ID</button>
          <button className="btn danger" disabled={busy || !canConfirmBatch(batch, confirmation)}>Confirm Submission</button>
        </div>
      </form>}
      {canReconcileBatch(batch) && <div><button disabled={busy} onClick={reconcile}>Reconcile (Readback Only)</button></div>}
    </>}
  </section>
}

function BatchReport({ batch }: { batch: Batch }) {
  const status = describeBatchStatus(batch.status)
  const changed = summarizePoolChangedDiff(batch)
  const receipts = projectReceipts(batch.receipts)
  const diff = changed?.changes.length ? changed.changes : batch.diff
  return <>
    <div><Badge badge={{ ...status, label: batch.status + ' · ' + status.label }} /></div>
    <Facts values={{
      Region: batch.region, 'Thứ tự nộp': batch.selected_alpha_ids, pool_hash: batch.pool_hash,
      batch_hash: batch.batch_hash, 'Daily cap (BRAIN)': batch.daily_submit_cap, 'BRAIN day': batch.brain_day,
    }} />
    {batch.blockers.length > 0 && <ul>{batch.blockers.map((blocker, index) =>
      <li key={index}>{blocker.code} · {blocker.alpha_id && blocker.alpha_id + ' · '}{blocker.message}
        {blocker.details && <JsonDetails label="Bằng chứng" value={blocker.details} />}
      </li>)}</ul>}
    {batch.stop_reason && <p role="status">{batch.stop_reason.code} · {batch.stop_reason.message}</p>}
    {changed && <p className="submission-hub-ac10-banner" role="alert">409 POOL_CHANGED · {changed.label}</p>}
    {diff.length > 0 && <JsonDetails label={changed ? 'POOL_CHANGED diff' : 'Seal / Readback diff'} value={diff} />}
    <PrefixProjection impact={batch.projected_impact_json} />
    <PyramidDiff projection={batch.pyramid_after_json} />
    {receipts.length > 0 && <Table caption="Ordered receipts" headers={['Thứ tự', 'Alpha / Track', 'Trạng thái', 'Receipt BRAIN', 'Gửi / Xác minh', 'Lỗi / Readback']}>
      {receipts.map(receipt => <tr key={receipt.id}>
        <td className="numeric">{receipt.sequence_no}</td><th scope="row">{receipt.alpha_id} · {receipt.track}</th>
        <td><Badge badge={{ ...receipt.badge, label: String(receipt.status) === 'CANCELLED' ? 'CANCELLED' : receipt.status + ' · ' + receipt.badge.label }} /></td>
        <td>{show(receipt.platform_receipt_id)}</td>
        <td>{receipt.sent_at ? clock(receipt.sent_at) : '—'}<br />{receipt.resolved_at ? clock(receipt.resolved_at) : '—'}</td>
        <td>{show(receipt.error_code)}<JsonDetails label="Readback" value={receipt.readback_json} /></td>
      </tr>)}
    </Table>}
  </>
}

function PrefixProjection({ impact }: { impact: Record<string, unknown> }) {
  const steps = rows(impact.steps)
  if (!steps.length) return <Empty>Chưa có dự báo tương quan theo prefix.</Empty>
  return <Table caption="Dự báo tương quan theo thứ tự nộp · Bằng chứng tham khảo"
    headers={['Alpha / Prefix', 'Projected prod', 'Projected self', 'Projected PP', 'Lower bound only', 'Cặp chi phối', 'Rủi ro ngưỡng']}>
    {steps.map((step, index) => <tr key={index}>
      <th scope="row">{index + 1}. {show(step.alpha_id)}<br />{show(step.prefix_alpha_ids)}</th>
      {projectionMetrics.map(metric => {
        const evidence = record(step[metric])
        return <td key={metric}>{step[metric] === null ? '—' : <>
          <Corr value={step['projected_' + metric] ?? null} state={evidence.status} />
          {evidence.lower_bound_only === true && <p>Cận dưới {show(evidence.observed_lower_bound)}</p>}
        </>}</td>
      })}
      <td>{show(step.lower_bound_only)}</td>
      <td>{projectionMetrics.map(metric => {
        const evidence = record(step[metric])
        return evidence.dominant_alpha_id == null ? null :
          <p key={metric}>{metric} · {show(step.alpha_id)} / {show(evidence.dominant_alpha_id)} · r {show(evidence.dominant_corr)}</p>
      })}{projectionMetrics.every(metric => record(step[metric]).dominant_alpha_id == null) && '—'}</td>
      <td>{Object.entries(record(step.risk_flags)).map(([metric, risk]) => <p key={metric}>{metric} · {show(risk)}</p>)}</td>
    </tr>)}
  </Table>
}

function PyramidDiff({ projection }: { projection: Record<string, unknown> }) {
  const before = record(projection.before)
  const after = record(projection.after)
  if (!projection.before || !projection.after) return <Empty>17-Pyramid diff · {show(projection.reason)}</Empty>
  const beforeCategories = record(before.categories)
  const afterCategories = record(after.categories)
  return <details open><summary>17-Pyramid trước → sau</summary>
    <p>Pyramid count {show(before.pyramid_count_submitted)} → {show(after.pyramid_count_submitted)}</p>
    <p>Tier gaps · {show(before.gaps_submitted)} → {show(after.gaps_submitted)}</p>
    <Table caption="Tác động dự kiến theo nhóm" headers={['Pyramid', 'Đã nộp', 'Staged', 'Tổng Alpha duy nhất']}>
      {PYRAMID_CATEGORIES.map(category => <tr key={category}><th scope="row">{category}</th>
        {['submitted_count', 'staged_count', 'total_unique_count'].map(key => <td key={key}>
          {show(record(beforeCategories[category])[key])} → {show(record(afterCategories[category])[key])}
        </td>)}
      </tr>)}
    </Table>
  </details>
}
