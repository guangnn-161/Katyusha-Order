import { useEffect, useState } from 'react'
import {
  Evidence, Facts, Feedback, Pill, QualityRegionSelect, SavedPicker, State, formText, onForm, parseEvidenceRef, useQualityRegion,
  parseEvidenceRefs, path, query, useEvaluation, useQualityAction, useQualityQuery, utcDate,
} from './QualityGuardsShared'
import type { Schema } from './QualityGuardsShared'
import { formatEvidenceValue } from './qualityGuardsModel.mjs'

type Snapshot = Schema<'RadarSnapshot'>
type RadarRequest = Omit<Schema<'RadarRequest'>, 'request_id'>
const directions = ['BATCH', 'CAMPAIGN', 'DATASET', 'ALPHA_FAMILY'] as const satisfies readonly RadarRequest['direction_kind'][]
const pillars = {
  s_ttest: 'Bằng chứng thống kê', s_ceiling: 'Trần Sharpe', s_passrate: 'Tỷ lệ đạt', s_consist: 'Độ nhất quán',
} satisfies Record<keyof Schema<'RadarPillars'>, string>
const families = {
  time_series: 'Chuỗi thời gian', cross_sectional_group: 'Nhóm chéo', math_transform: 'Biến đổi toán học',
  conditional_boolean: 'Điều kiện và logic', global_rank_scale: 'Xếp hạng và chuẩn hóa toàn cục', lag_shift: 'Dịch độ trễ',
} satisfies Record<Schema<'OperatorCoverage'>['families'][number], string>

function makeRequest(data: FormData, region: string): RadarRequest {
  const observationRefs = (key: string) => parseEvidenceRefs(formText(data, key)).map(evidence_ref => ({ evidence_ref }))
  const body: RadarRequest = {
    region, direction_kind: formText(data, 'direction_kind') as RadarRequest['direction_kind'],
    direction_key: formText(data, 'direction_key'), as_of: utcDate(formText(data, 'as_of')),
    observations: observationRefs('observations'),
  }
  if (!body.observations.length) throw new Error('Nhập ít nhất một tham chiếu quan sát.')
  const previous = observationRefs('previous')
  const attempts = parseEvidenceRefs(formText(data, 'attempts'))
  const rounds = parseEvidenceRefs(formText(data, 'rounds'))
  const seed = formText(data, 'seed')
  if (previous.length) body.previous_observations = previous
  if (attempts.length) body.attempted_expression_refs = attempts
  if (rounds.length) body.round_refs = rounds
  if (seed) body.seed = Number(seed)

  const passed = formText(data, 'passed')
  const total = formText(data, 'total')
  const checks = formText(data, 'checks')
  if (passed || total || checks) {
    body.pass_counts = {
      ...(passed ? { passed: Number(passed) } : {}),
      ...(total ? { total: Number(total) } : {}),
      ...(checks ? { evidence_ref: parseEvidenceRef(checks) } : {}),
    }
  }
  return body
}

export function RadarView() {
  const scope = useQualityRegion()
  const { region } = scope
  const [selected, setSelected] = useState('')
  useEffect(() => { setSelected('') }, [region])
  const [latest, setLatest] = useState<Snapshot>()
  const [filter, setFilter] = useState<{ kind?: RadarRequest['direction_kind']; key?: string }>({})
  const list = useQualityQuery<Schema<'RadarList'>>(query('/radar/snapshots', { region, direction_kind: filter.kind, direction_key: filter.key }))
  const detail = useQualityQuery<Snapshot>(selected ? path('/radar/snapshots', selected) : null)
  const action = useQualityAction()
  const evaluate = useEvaluation()
  const saved = selected ? detail.data : latest
  const snapshot = saved?.region === region ? saved : undefined

  return <>
    <h2>Direction Radar</h2>
    <form className="qg-form" onSubmit={onForm(data => action.run(async () => {
      setLatest(await evaluate<Snapshot>('/radar/evaluate', makeRequest(data, region)))
      setSelected('')
      list.reload()
    }))}>
      <fieldset className="qg-form qg-span" disabled={action.busy}>
        <legend>Đánh giá hướng nghiên cứu</legend>
        <QualityRegionSelect {...scope} />
        <label>Loại hướng<select name="direction_kind">{directions.map(kind => <option key={kind}>{kind}</option>)}</select></label>
        <label>Khóa hướng<input required name="direction_key" /></label>
        <label>Thời điểm bằng chứng (giờ địa phương)<input required name="as_of" type="datetime-local" step={1} /></label>
        <label>Seed<input name="seed" type="number" min={0} max={Number.MAX_SAFE_INTEGER} step={1} /></label>
        <label className="qg-span">Quan sát hiện tại (mỗi dòng LOẠI:ID)
          <textarea required name="observations" rows={3} placeholder="SIM_RESULT:…" /></label>
        <details className="qg-span"><summary>Bằng chứng đối chiếu và tỷ lệ đạt</summary>
          <div className="qg-form">
            <label>Quan sát trước<textarea name="previous" rows={3} placeholder="SIM_RESULT:…" /></label>
            <label>Biểu thức đã thử<textarea name="attempts" rows={3} placeholder="SIM_RESULT:…" /></label>
            <label>Các vòng theo thứ tự<textarea name="rounds" rows={3} placeholder="LOẠI:ID" /></label>
            <label>Số đạt<input name="passed" type="number" min={0} step={1} /></label>
            <label>Tổng số<input name="total" type="number" min={0} step={1} /></label>
            <label>Bằng chứng kiểm tra<input name="checks" placeholder="CHECK_BUNDLE:…" /></label>
          </div>
        </details>
        <div><button>Đánh giá Radar</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} />

    <form className="qg-form" onSubmit={onForm(data => {
      setFilter({ kind: (formText(data, 'kind') || undefined) as RadarRequest['direction_kind'] | undefined, key: formText(data, 'key') })
      setSelected('')
    })}>
      <label>Loại hướng đã lưu<select name="kind"><option value="">Tất cả</option>
        {directions.map(kind => <option key={kind}>{kind}</option>)}
      </select></label>
      <label>Khóa hướng đã lưu<input name="key" /></label>
      <div className="qg-actions"><button>Lọc ảnh Radar</button></div>
    </form>
    <SavedPicker list={list} selected={selected} onSelect={setSelected} label="Ảnh Radar đã lưu"
      summarize={item => item.as_of + ' · ' + item.direction_key + ' · ' + item.signal + ' · ' + item.id} />
    <Feedback {...detail} />
    {snapshot && <SnapshotDetail snapshot={snapshot} />}
  </>
}

function SnapshotDetail({ snapshot }: { snapshot: Snapshot }) {
  const { metrics, input, comparison } = snapshot
  const coverage = input.operator_coverage
  return <article className="qg-stack">
    <div className="qg-actions"><h3>{snapshot.direction_key} · {snapshot.direction_kind}</h3><Pill status={snapshot.signal} /></div>
    <Facts values={{
      'Bằng chứng tính đến': snapshot.as_of, 'Thời điểm lưu': snapshot.created_at,
      'Tín hiệu ban đầu': metrics.initial_signal, 'Diễn giải': metrics.action, 'Mẫu hữu hạn': metrics.finite_count,
      'Phương pháp': metrics.method, 'Giá trị p': formatEvidenceValue(metrics.p_value, metrics.reasons.test),
      'Cận trên': formatEvidenceValue(metrics.upper_bound, metrics.reasons.upper_bound ?? metrics.reasons.test),
      'Sharpe cao nhất': metrics.max_sharpe, 'Số đạt / Tổng': [formatEvidenceValue(metrics.passed), formatEvidenceValue(metrics.total)].join(' / '),
    }} />
    <div className="qg-actions"><strong>DSI {formatEvidenceValue(snapshot.dsi)}</strong><Pill status={metrics.pass_rate_source} /></div>
    {metrics.pass_rate_label && <p>{metrics.pass_rate_label}</p>}
    {Object.keys(metrics.reasons).length > 0 && <State kind="incomplete"><Facts values={metrics.reasons} /></State>}
    <div className="qg-pillars">{(Object.keys(pillars) as (keyof typeof pillars)[]).map(key =>
      <div className="qg-card" key={key}><strong>{pillars[key]}</strong>
        <span className="qg-metric">{formatEvidenceValue(metrics.pillars[key])}</span>
      </div>)}</div>
    <h3>Hàng rào chống dừng sớm</h3>
    <div className="qg-guards">{snapshot.guards.map(guard => <section className="qg-card" key={guard.code}>
      <h4>{guard.code}</h4><div><Pill status={guard.status} /></div>
      <div className="qg-actions"><Pill status={guard.before_signal} /><span aria-label="chuyển thành">→</span><Pill status={guard.after_signal} /></div>
      <p>{guard.reason}</p><Evidence value={guard.evidence} />
    </section>)}</div>
    <h3>Đối chiếu qua các vòng</h3>
    <Facts values={{
      'Mann–Whitney U': formatEvidenceValue(comparison.mann_whitney.u1, comparison.mann_whitney.reason),
      'Mann–Whitney r': formatEvidenceValue(comparison.mann_whitney.r, comparison.mann_whitney.reason),
      'Mẫu hiện tại / trước': comparison.mann_whitney.n_current + ' / ' + comparison.mann_whitney.n_previous,
      'Spearman rho': formatEvidenceValue(comparison.spearman.rho, comparison.spearman.reason),
      'Xu hướng': comparison.spearman.trend,
    }} />
    <Evidence label="Bằng chứng từng vòng" value={comparison.spearman.rounds} />
    <h3>Độ phủ họ toán tử</h3>
    <p>{coverage.parsed_count} / {coverage.attempted_count} biểu thức đã phân tích · {coverage.classified_occurrences} / {coverage.occurrences} lượt dùng đã phân loại</p>
    {!coverage.complete && <State kind="incomplete">Độ phủ toán tử chưa đầy đủ{coverage.unclassified_operators.length
      ? ' · ' + coverage.unclassified_operators.join(', ') : ''}</State>}
    <Facts values={Object.fromEntries((Object.keys(families) as (keyof typeof families)[]).map(key => [
      families[key], coverage.family_counts[key] ?? (coverage.complete ? 0 : null),
    ]))} />
    <Evidence label="Đầu vào đóng băng" value={snapshot.input} />
  </article>
}
