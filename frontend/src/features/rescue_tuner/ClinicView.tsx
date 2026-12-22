import { useEffect, useRef, useState } from 'react'
import {
  Badge, Coverage, Details, Facts, Feedback, HandoffButton, Preflight, Reasons, ScopeBoundary, State,
  Table, VerifiedLinks, command, getRescue, postRescue, value,
} from './RescueTunerShared'
import type { Schema, VerifiedScope } from './RescueTunerShared'
import { isPreflightEligible } from './rescueTunerModel.mjs'
import type { RescueScope } from './rescueTunerModel.mjs'

const scans = [
  { route: 'near-miss', label: 'Near-Miss' },
  { route: 'negation', label: 'Negation Sweep' },
  { route: 'field-gap', label: 'Field Gap' },
] as const

type Scan = Schema<'NearMissScan'> | Schema<'NegationScan'> | Schema<'FieldGapScanResult'>

export function ClinicView({ scope }: { scope: RescueScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedClinic scope={verified} />}</ScopeBoundary>
}

function ScopedClinic({ scope }: { scope: VerifiedScope }) {
  const [includeLow, setIncludeLow] = useState(false)
  const [results, setResults] = useState<PromiseSettledResult<Scan | null>[]>()
  const [active, setActive] = useState(true)
  const alive = useRef(false)
  const rescanning = useRef(false)

  useEffect(() => {
    alive.current = true
    let current = true
    void readRecentScans(scope.region).then(saved => {
      if (current) { setResults(saved); setActive(false) }
    })
    return () => { current = false; alive.current = false }
  }, [scope])

  async function rescan() {
    if (rescanning.current || active) return
    rescanning.current = true
    setActive(true)
    setResults(undefined)
    const saved = await scanScope(scope, includeLow)
    if (alive.current) {
      setResults(saved)
      setActive(false)
    }
    rescanning.current = false
  }

  return <>
    <h2>Phòng khám Alpha</h2>
    <div className="rt-actions">
      <label className="rt-check"><input type="checkbox" checked={includeLow} disabled={active}
        onChange={event => setIncludeLow(event.target.checked)} />Xét cả trường ít dùng khi quét Field Gap</label>
      <button type="button" onClick={() => void rescan()} disabled={active}>Quét thư viện</button>
    </div>
    {active && <State kind="LOADING">{rescanning.current ? 'Đang quét' : 'Đang đọc kết quả đã lưu tại'} {scope.region}.</State>}
    {results?.map((result, i) => <section className="rt-card" key={scans[i].route}>
      <h3>{scans[i].label}</h3>
      {result.status === 'rejected' ? <Feedback error={result.reason} />
        : result.value ? <ScanResult scan={result.value} scope={scope} />
          : <State kind="EMPTY">Chưa có kết quả quét đã lưu cho {scope.region}.</State>}
    </section>)}
  </>
}

function readRecentScans(region: string) {
  return Promise.allSettled(scans.map(async ({ route }) => {
    const root = '/clinic/' + route + '/scans'
    const params = new URLSearchParams({ region, limit: '1' })
    const page = await getRescue<{ items: { id: string }[] }>(root + '?' + params)
    const latest = page.items[0]
    return latest ? getRescue<Scan>(root + '/' + encodeURIComponent(latest.id) + '?' + new URLSearchParams({ region })) : null
  }))
}

function scanScope(scope: VerifiedScope, includeLow: boolean) {
  return Promise.allSettled(scans.map(async ({ route }) => {
    const body: Schema<'FieldGapScan'> = {
      ...command(scope), request_id: crypto.randomUUID(),
      ...(route === 'field-gap' ? { include_low_usage: includeLow } : {}),
    }
    return postRescue<Scan>('/clinic/' + route + '/scan', body)
  }))
}

function ScanResult({ scan, scope }: { scan: Scan; scope: VerifiedScope }) {
  return <>
    <p><Badge status={scan.status} /> · {scan.as_of} · {scan.id}</p>
    <Coverage coverage={scan.coverage} />
    {scan.kind === 'NEAR_MISS' ? <>
      <p>Near-Miss {scan.summary.near_miss_count} / {scan.summary.alpha_count} alpha đã xét</p>
      {scan.results.rows.length ? scan.results.rows.map(row => <NearMiss key={row.alpha_id} row={row} />)
        : <State kind="EMPTY">Chưa có alpha trong kết quả quét.</State>}
    </> : <>
      {scan.kind === 'NEGATION' ? <NegationFields results={scan.results} /> : <FieldCoverage results={scan.results} />}
      <h4>Đề xuất nghiên cứu</h4>
      {scan.results.proposals.length ? scan.results.proposals.map(proposal =>
        <article className="rt-card" key={proposal.id}>
          <p>{proposal.id} · <Badge status={proposal.status} /></p>
          {'field_id' in proposal && <p>{proposal.field_id} · Mẫu {value(proposal.template_ref)}</p>}
          {proposal.expression !== null && <pre>{proposal.expression}</pre>}
          {proposal.settings && <Details label="Settings đề xuất" data={proposal.settings} />}
          <Preflight basis={proposal.preflight} /><Reasons items={proposal.reasons} />
          <VerifiedLinks links={proposal.links} />
          {proposal.status === 'ELIGIBLE' && isPreflightEligible(proposal.preflight) &&
            <HandoffButton scope={scope} body={{
              expected_revision: scan.revision, purpose: 'RESEARCH',
              candidate_ref: { kind: 'CLINIC_PROPOSAL', id: scan.id, candidate_id: proposal.id },
            }}>Research Handoff</HandoffButton>}
        </article>) : <State kind="EMPTY">Chưa có đề xuất.</State>}
    </>}
  </>
}

function NearMiss({ row }: { row: Schema<'NearMissRow'> }) {
  const trap = row.turnover_trap
  return <article className="rt-card">
    <p><strong>{row.alpha_id}</strong> · <Badge status={row.eligibility} /> · {row.failed_gate_count} gate trượt</p>
    <pre>{row.expression}</pre>
    <Facts values={{ Sharpe: row.sharpe, Fitness: row.fitness }} />
    <VerifiedLinks links={row.links} alphaId={row.alpha_id} />
    <Reasons items={row.reasons} />
    {row.gates.length > 0 && <Table caption="Gate chất lượng và căn cứ" headers={['Gate', 'Phán quyết', 'Đo được', 'Điều kiện', 'Biên', 'Bằng chứng']}>
      {row.gates.map((gate, i) => <tr key={i}>
        <th scope="row">{value(gate.code)} · {gate.kind}</th>
        <td><Badge status={gate.verdict} /><br /><Badge status={gate.applicability} /></td>
        <td className="numeric">{value(gate.observed)}</td><td className="numeric">{gate.comparator} {value(gate.threshold)}</td>
        <td className="numeric">{gate.margin !== null && gate.margin > 0 ? '+' + gate.margin : value(gate.margin)}</td>
        <td>{gate.reason}{gate.evidence.length > 0 && <Details label="Nguồn gate" data={gate.evidence} />}</td>
      </tr>)}
    </Table>}
    {trap && <section className="rt-stack">
      <h4>{trap.rescuable ? 'Turnover-Trap có thể cứu' : 'Đối chiếu Fitness tại sàn Turnover'}</h4>
      <Facts values={{
        'Fitness tái tính': trap.recomputed_fitness, 'Fitness tại sàn': trap.floor_fitness,
        'Fitness mục tiêu': trap.target_fitness,
        'Turnover mục tiêu': trap.target_max_turnover === null ? null : (trap.strict_target ? '< ' : '≤ ') + trap.target_max_turnover,
        'Turnover cần giảm': trap.turnover_reduction, 'So sánh Fitness': trap.comparator, 'Lý do': trap.reason,
      }} />
      <Reasons items={trap.assumptions} />
    </section>}
    {row.suggestions.length > 0 && <Table caption="Phương án cứu" headers={['Setting', 'Hiện tại', 'Đề xuất', 'Căn cứ']}>
      {row.suggestions.map((item, i) => <tr key={i}>
        <th scope="row">{item.parameter}</th><td>{value(item.current)}</td>
        <td>{value(item.change?.value)}</td>
        <td>{item.reason}{item.change && <Details label="Biến thể đã xác minh" data={item.change} />}</td>
      </tr>)}
    </Table>}
  </article>
}

function flag(value: boolean | null, yes: string, no: string) {
  return value === null ? 'Chưa xác minh' : value ? yes : no
}

function NegationFields({ results }: { results: Schema<'NegationResults'> }) {
  return <>
    {results.fields.length === 0 && <State kind="EMPTY">Chưa có trường được đối chiếu.</State>}
    {results.fields.map(field => <article className="rt-card" key={field.id}>
      <h4>{field.id}</h4>
      <p>{field.valid_pair_count} cặp hợp lệ · {flag(field.negation_dominant, 'Negation-Dominant', 'Không trội khi đảo dấu')}
        {' · '}{flag(field.dead_zone, 'Dead-Zone', 'Ngoài Dead-Zone')}</p>
      <Reasons items={field.reasons} />
      {field.pairs.length > 0 && <Table caption="Cặp gốc và đảo dấu" headers={['Gốc · Sharpe', 'Đảo dấu · Sharpe', 'Chênh lệch', 'Kỳ và trạng thái']}>
        {field.pairs.map(pair => <tr key={pair.id}>
          <td>{pair.pos_alpha_ids.join(', ')} · {value(pair.pos_sharpe)}</td>
          <td>{pair.neg_alpha_ids.join(', ')} · {value(pair.neg_sharpe)}</td>
          <td className="numeric">{value(pair.gap)}</td>
          <td><Badge status={pair.status} /> [{pair.period.join(', ')})<Reasons items={pair.reasons} />
            <Details label="Bối cảnh chung" data={pair.settings} />
          </td>
        </tr>)}
      </Table>}
      <Reasons items={field.unresolved.map(pair => value(pair.alpha_id) + ' · ' + pair.reason)} />
    </article>)}
    <Reasons items={results.unresolved.map(pair => value(pair.alpha_id) + ' · ' + pair.reason)} />
  </>
}

function FieldCoverage({ results }: { results: Schema<'FieldGapResults'> }) {
  return <>
    <p>Gini {value(results.gini, results.gini_reason)} · <Badge status={results.portfolio_status} /></p>
    <p>{results.proposal_count} đề xuất / trần {results.sample_cap} · Nhiệt độ trọng số {results.weighting.temperature}
      {' · '}{results.weighting.include_low_usage ? 'Gồm trường ít dùng' : 'Ưu tiên trường chưa dùng'}</p>
    <Reasons items={results.reasons} />
    <Details label="Tập trường tính trọng số" data={results.weighting.cohort} />
    {results.groups.length > 0 && <Table caption="Độ phủ theo nhóm trường" headers={['Nhóm', 'Độ phủ', 'Khoảng trống']}>
      {results.groups.map(group => <tr key={group.id}>
        <th scope="row">{group.id}</th>
        {[group.coverage, group.gap].map((ratio, i) => <td key={i}>
          {value(ratio.numerator)} / {ratio.denominator} · {value(ratio.value, ratio.reason)}
        </td>)}
      </tr>)}
    </Table>}
    {results.fields.length ? <Table caption="Trường và căn cứ loại mẫu" headers={['Trường', 'Nhóm', 'Số dùng', 'Cờ', 'Trọng số', 'Lý do']}>
      {results.fields.map(field => <tr key={field.id}>
        <th scope="row">{field.id}</th><td>{field.group}</td><td>{field.uses} · <Badge status={field.usage_status} /></td>
        <td>{flag(field.crowded, 'Crowded', 'Chưa crowded')} · {flag(field.saturated, 'Bão hòa', 'Chưa bão hòa')}
          {' · '}{flag(field.dead_zone, 'Dead-Zone', 'Ngoài Dead-Zone')}</td>
        <td className="numeric">{value(field.weight)}</td><td><Reasons items={field.reasons} /></td>
      </tr>)}
    </Table> : <State kind="EMPTY">Chưa có dữ liệu trường.</State>}
  </>
}
