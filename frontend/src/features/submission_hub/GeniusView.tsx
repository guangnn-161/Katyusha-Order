import { useState } from 'react'
import type { Schemas } from '../../lib/api.generated'
import { GENIUS_DIMENSIONS, GENIUS_TIERS, buildWhatIfPayload, summarizeGeniusTier } from './submissionHubModel.mjs'
import type { GeniusDimension, GeniusDomain, GeniusTier } from './submissionHubModel.mjs'
import {
  Badge, Empty, Facts, JsonDetails, ImportSnapshot, QueryRetry, Table, clock, path, query, record, rows,
  show, useHub, useHubQuery,
} from './HubShared'

type Snapshot = Schemas['GeniusSnapshotDetail']
type Analysis = Schemas['GeniusTierAnalysis']
type WhatIf = Schemas['GeniusWhatIfResponse']
type Gain = Schemas['GeniusGain']
type Gains = WhatIf['dimension_gains']
const snapshotsPath = '/genius/snapshots'
const dimensions = Object.keys(GENIUS_DIMENSIONS) as GeniusDimension[]
const quotaCaps = { EXPERT: 675, MASTER: 250, GRANDMASTER: 75 }
const quarterStarts = ['01-01', '04-01', '07-01', '10-01']

export function GeniusView() {
  const now = new Date()
  const { send, run, busy } = useHub()
  const [year, setYear] = useState(String(now.getUTCFullYear()))
  const [quarter, setQuarter] = useState(quarterStarts[Math.floor(now.getUTCMonth() / 3)])
  const [snapshotId, setSnapshotId] = useState('')
  const quarterDate = /^\d{4}$/.test(year) && Number(year) > 0 ? year + '-' + quarter : ''
  const snapshots = useHubQuery<Schemas['GeniusSnapshotList']>(quarterDate ? query(snapshotsPath, { quarter_date: quarterDate }) : null)
  const chosen = snapshotId || snapshots.data?.items[0]?.id || ''
  const detail = useHubQuery<Snapshot>(chosen ? path(snapshotsPath, chosen) : null)

  function save(action: 'capture' | 'import', body: Schemas['GeniusCaptureRequest'] | string) {
    void run(async () => {
      const snapshot = await send<Snapshot>(snapshotsPath + '/' + action, { method: 'POST', body })
      setYear(snapshot.quarter_date.slice(0, 4))
      setQuarter(snapshot.quarter_date.slice(5))
      setSnapshotId(snapshot.id)
      snapshots.reload()
    })
  }

  return <>
    <section className="submission-hub-card">
      <h2>Genius Board snapshots</h2>
      <div className="submission-hub-filters">
        <label>Năm <input type="number" min={1} max={9999} value={year}
          onChange={event => { setYear(event.target.value); setSnapshotId('') }} /></label>
        <label>Quý <select value={quarter} onChange={event => { setQuarter(event.target.value); setSnapshotId('') }}>
          {quarterStarts.map((start, index) => <option key={start} value={start}>Q{index + 1} · {start}</option>)}
        </select></label>
        <button className="btn" disabled={busy || !quarterDate}
          onClick={() => save('capture', { quarter_date: quarterDate })}>Capture Live Genius Board</button>
      </div>
      <ImportSnapshot onImport={json => save('import', json)} />
      <QueryRetry result={snapshots} />
      {snapshots.data?.items.length === 0 && <Empty>Chưa có snapshot cho quý {quarterDate}.</Empty>}
      {snapshots.data && snapshots.data.items.length > 0 && <label>Snapshot <select value={chosen} onChange={event => setSnapshotId(event.target.value)}>
        {snapshots.data.items.map(item => <option key={item.id} value={item.id}>{item.quarter_date} · {clock(item.as_of)} · {item.source}</option>)}
      </select></label>}
      <QueryRetry result={detail} />
      {detail.data && <Facts values={{ 'Quý': detail.data.quarter_date, 'As of': clock(detail.data.as_of),
        'Nguồn': detail.data.source, snapshot_hash: detail.data.snapshot_hash }} />}
    </section>
    {detail.data && <GeniusAnalysis key={detail.data.id} snapshot={detail.data} />}
  </>
}

function GeniusAnalysis({ snapshot }: { snapshot: Snapshot }) {
  const { busy, run, send } = useHub()
  const [tier, setTier] = useState<GeniusTier>('EXPERT')
  const [changes, setChanges] = useState<Partial<Record<GeniusDimension, string>>>({})
  const [baselines, setBaselines] = useState<Partial<Record<GeniusTier, Gains>>>({})
  const [result, setResult] = useState<WhatIf>()
  const [validation, setValidation] = useState('')
  const domains = record(snapshot.board_json.domains) as Partial<Record<GeniusDimension, GeniusDomain>>
  const scenario = result?.tier === tier ? result : undefined
  const currentTier = snapshot.analysis_json[tier]
  const steering = scenario?.steering_json ?? record(snapshot.steering_json[tier])
  const whatIfPath = path(snapshotsPath, snapshot.id) + '/what-if'

  function baselinePayload(selectedTier: GeniusTier) {
    // A saved value on its domain gives the server an identity scenario and preserves the baseline.
    const standing = snapshot.analysis_json[selectedTier]?.user ??
      Object.values(snapshot.analysis_json).find(analysis => analysis.user)?.user
    for (const dimension of dimensions) {
      const value = standing?.values[dimension]
      if (value == null) continue
      const input = buildWhatIfPayload(selectedTier, { [dimension]: value }, domains)
      if (input.valid) return input.payload
    }
    return null
  }

  return <>
    <div className="submission-hub-grid">
      {GENIUS_TIERS.map(name => {
        const analysis = snapshot.analysis_json[name]
        const payload = analysis ? baselinePayload(name) : null
        return <section className="submission-hub-card" key={name}>
          <h2>{name}</h2>
          {analysis ? <>
            <TierSummary analysis={analysis} />
            <DimensionTable analysis={analysis} gains={baselines[name]} />
            {!baselines[name] && <div><button disabled={busy || !payload} onClick={() => {
              if (!payload) return
              void run(async () => {
                const data = await send<WhatIf>(whatIfPath, { method: 'POST', body: payload })
                setBaselines(current => ({ ...current, [name]: data.baseline.dimension_gains }))
              })
            }}>Tính _gain theo từng chiều</button></div>}
            {!payload && <p>Thiếu giá trị người dùng trên miền và bước đã lưu để tính _gain.</p>}
          </> : <Empty>Thiếu phân tích cho bậc {name}.</Empty>}
        </section>
      })}
    </div>
    <form className="submission-hub-card" onSubmit={event => {
      event.preventDefault()
      const request = buildWhatIfPayload(tier, changes, domains)
      setValidation(request.error ?? '')
      if (!request.valid) return
      void run(async () => {
        const data = await send<WhatIf>(whatIfPath, { method: 'POST', body: request.payload })
        setResult(data)
        setBaselines(current => ({ ...current, [data.tier]: data.baseline.dimension_gains }))
      })
    }}>
      <h2>Multi-Dimension What-If</h2>
      <label>Bậc <select value={tier} onChange={event => {
        setTier(event.target.value as GeniusTier)
        setValidation('')
        setResult(undefined)
      }}>{GENIUS_TIERS.map(name => <option key={name}>{name}</option>)}</select></label>
      <div className="submission-hub-what-if-grid">{dimensions.map(dimension => {
        const domain = domains[dimension]
        const step = domain?.step ?? (GENIUS_DIMENSIONS[dimension].integer ? 1 : undefined)
        const baseline = currentTier?.user?.values[dimension]
        return <label className="submission-hub-what-if-cell" key={dimension}>
          <strong>{dimension}</strong>
          <span>{GENIUS_DIMENSIONS[dimension].direction} · baseline {show(baseline)}</span>
          <input type="number" value={changes[dimension] ?? ''} min={domain?.min ?? 0} max={domain?.max ?? undefined}
            step={step ?? 'any'} aria-invalid={validation.startsWith(dimension + ':')}
            onChange={event => {
              setChanges({ ...changes, [dimension]: event.target.value })
              setValidation('')
              setResult(undefined)
            }} />
          <small>Min {show(domain?.min ?? 0)} · Max {show(domain?.max)} · Step {show(step)}</small>
        </label>
      })}</div>
      {validation && <p role="alert">{validation}</p>}
      <div><button className="btn" disabled={busy}>Run offline what-if</button></div>
    </form>
    {scenario && <section className="submission-hub-card">
      <h2>Baseline → Scenario · {tier}</h2>
      <TierSummary analysis={scenario.scenario} />
      <WhatIfComparison result={scenario} />
      <DimensionTable analysis={scenario.scenario} gains={scenario.dimension_gains} />
    </section>}
    <ResearchSteering steering={steering} tier={tier} />
  </>
}

function TierSummary({ analysis }: { analysis: Analysis }) {
  const summary = summarizeGeniusTier(analysis)
  return <>
    <div><Badge badge={summary.quotaBadge} /> {summary.quota_label} · Cap {quotaCaps[analysis.tier]}</div>
    <Facts values={{
      'Cohort size': analysis.cohort_size, 'Đủ điều kiện': summary.user_tier_eligible, 'Vị trí': summary.user?.position,
      'Rank sum': summary.user?.rank_sum, 'Trong quota': summary.user?.quota_qualified,
    }} />
    {summary.hasBoundaryTie && <p><Badge badge={{ label: 'Đồng hạng tại ranh giới quota', tone: 'warn' }} />{' '}
      {show(summary.quota_boundary_tie)}</p>}
    {summary.median_inside_quota === null && <p>Median trong quota · — · {show(summary.median_inside_quota_reason)}</p>}
    {summary.coverage && <JsonDetails label="Độ phủ board và xếp hạng" value={summary.coverage} />}
  </>
}

function gainLabel(gain?: Gain) {
  return gain?.gain == null ? show(gain?.reason) : show(gain.gain)
}

function DimensionTable({ analysis, gains }: { analysis: Analysis; gains?: Gains }) {
  return <Table caption={analysis.tier + ' · 6D single-dimension gains'}
    headers={['Chiều', 'Giá trị', 'Hạng', 'Median trong quota', 'enter_quota_gain', 'beat_median_gain']}>
    {dimensions.map(dimension => <tr key={dimension}>
      <th scope="row">{dimension}</th><td className="numeric">{show(analysis.user?.values[dimension])}</td>
      <td className="numeric">{show(analysis.user?.ranks[dimension])}</td><td className="numeric">{show(analysis.median_inside_quota?.[dimension])}</td>
      <td className="numeric">{gainLabel(gains?.[dimension]?.enter_quota)}</td>
      <td className="numeric">{gainLabel(gains?.[dimension]?.beat_median_inside_quota)}</td>
    </tr>)}
  </Table>
}

function WhatIfComparison({ result }: { result: WhatIf }) {
  const { baseline, scenario } = result
  const metrics = {
    'Vị trí': [baseline.user?.position, scenario.user?.position],
    'Rank sum': [baseline.user?.rank_sum, scenario.user?.rank_sum],
    'Quota': [baseline.estimated_quota, scenario.estimated_quota],
    'Trong quota': [baseline.user?.quota_qualified, scenario.user?.quota_qualified],
    ...Object.fromEntries(dimensions.map(dimension =>
      [dimension + ' rank', [baseline.user?.ranks[dimension], scenario.user?.ranks[dimension]]])),
  }
  return <Table caption="So sánh mức thay đổi" headers={['Chỉ số', 'Baseline', 'Scenario', 'Δ']}>
    {Object.entries(metrics).map(([label, [before, after]]) => <tr key={label}>
      <th scope="row">{label}</th><td className="numeric">{show(before)}</td><td className="numeric">{show(after)}</td>
      <td className="numeric">{typeof before === 'number' && typeof after === 'number' ? after - before : '—'}</td>
    </tr>)}
  </Table>
}

function ResearchSteering({ steering, tier }: { steering: Record<string, unknown>; tier: GeniusTier }) {
  const bottlenecks = rows(steering.bottlenecks)
  const uncovered = steering.uncovered_categories
  return <section className="submission-hub-card">
    <h2>Research Steering · {tier}</h2>
    <p>{show(steering.source)} · {show(steering.quarter_date)}</p>
    {bottlenecks.length ? <Table caption="Genius bottlenecks" headers={['Chiều', 'Hạng', 'Gap tới median', 'Gain vào quota', 'Gợi ý nghiên cứu']}>
      {bottlenecks.map((hint, index) => <tr key={index}>
        <th scope="row">{show(hint.dimension)}</th><td className="numeric">{show(hint.rank)}</td><td className="numeric">{show(hint.rank_gap_to_quota_median)}</td>
        <td className="numeric">{show(record(hint.enter_quota).gain ?? record(hint.enter_quota).reason)}</td>
        <td>{show(hint.unused_fields ?? hint.unused_operators ?? hint.unused_items_reason ??
          hint.max_operators ?? hint.max_operators_reason)}</td>
      </tr>)}
    </Table> : <p>Chưa có bottleneck đã xác minh. {show(steering.median_reason)}</p>}
    <p>17-Pyramid chưa phủ · {Array.isArray(uncovered) && uncovered.length === 0 ? 'Đã phủ tất cả các nhóm' :
      show(uncovered ?? steering.pyramid_reason)}</p>
    <JsonDetails label="Tier gaps theo bằng chứng đã lưu" value={steering.verified_gaps} />
  </section>
}
