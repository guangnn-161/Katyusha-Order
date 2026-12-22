import { useEffect, useState } from 'react'
import {
  Evidence, Facts, Feedback, Pill, QualityRegionSelect, SavedPicker, State, formText, onForm, path, query, useQualityRegion,
  useEvaluation, useQualityAction, useQualityQuery,
} from './QualityGuardsShared'
import type { Schema } from './QualityGuardsShared'
import { formatCoverageGap, formatEvidenceValue } from './qualityGuardsModel.mjs'

type Candidate = Schema<'PreflightCandidate'>
type Step = Schema<'PreflightResult'>['steps'][number]

function objectInput(value: unknown, label: string): Record<string, unknown> {
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as Record<string, unknown>
  throw new Error(label + ' phải là đối tượng JSON.')
}

function candidatesFromForm(data: FormData, batch: boolean): Candidate[] {
  const settings: Candidate['settings'] = objectInput(JSON.parse(formText(data, 'settings') || '{}'), 'Settings 021')
  if (!batch) {
    const expression = String(data.get('expression') ?? '')
    if (!expression.trim()) throw new Error('Nhập biểu thức FastExpr.')
    const planned_slot_id = formText(data, 'slot')
    return [{ candidate_id: 'candidate-1', expression, settings, ...(planned_slot_id ? { planned_slot_id } : {}) }]
  }
  const rows: unknown = JSON.parse(formText(data, 'candidates'))
  if (!Array.isArray(rows) || rows.length === 0) throw new Error('Nhập một mảng JSON có ít nhất một ứng viên.')
  const ids = new Set<string>()
  return rows.map((row, index) => {
    const candidate = objectInput(row, 'Ứng viên')
    const { candidate_id = 'candidate-' + (index + 1), expression } = candidate
    if (typeof candidate_id !== 'string' || !candidate_id.trim() || ids.has(candidate_id)
        || typeof expression !== 'string' || !expression.trim()) {
      throw new Error('Mỗi dòng cần ID duy nhất và biểu thức FastExpr.')
    }
    ids.add(candidate_id)
    const candidateSettings = candidate.settings === undefined ? settings : objectInput(candidate.settings, 'Settings 021')
    return { ...candidate, candidate_id, expression, settings: candidateSettings }
  })
}

export function PreflightView() {
  const scope = useQualityRegion()
  const { region } = scope
  const [batch, setBatch] = useState(false)
  const [latest, setLatest] = useState<Schema<'PreflightRun'>>()
  const [selected, setSelected] = useState('')
  useEffect(() => { setSelected('') }, [region])
  const action = useQualityAction()
  const evaluate = useEvaluation()
  const list = useQualityQuery<Schema<'PreflightList'>>(query('/preflight', { region }))
  const detail = useQualityQuery<Schema<'PreflightRun'>>(selected ? path('/preflight', selected) : null)
  const saved = selected ? detail.data : latest
  const result = saved?.region === region ? saved : undefined

  return <>
    <h2>Preflight</h2>
    <form className="qg-form" onSubmit={onForm(data => action.run(async () => {
      const body: Omit<Schema<'PreflightRequest'>, 'request_id'> = { region, candidates: candidatesFromForm(data, batch) }
      setLatest(await evaluate<Schema<'PreflightRun'>>('/preflight', body))
      setSelected('')
      list.reload()
    }))}>
      <fieldset className="qg-form qg-span" disabled={action.busy}>
        <legend>Ứng viên FastExpr</legend>
        <QualityRegionSelect {...scope} />
        <label>Chế độ<select value={batch ? 'batch' : 'single'} onChange={event => setBatch(event.target.value === 'batch')}>
          <option value="single">Một biểu thức</option><option value="batch">Lô ứng viên</option>
        </select></label>
        {!batch && <label>Slot mô phỏng đã lên lịch<input name="slot" /></label>}
        {batch
          ? <label className="qg-span">Ứng viên theo thứ tự (mảng JSON)
            <textarea name="candidates" rows={5} required placeholder={'[{"expression":"rank(close)"}]'} />
            <small>Mỗi dòng có expression và có thể có candidate_id, settings, planned_slot_id, candidate_ref.</small>
          </label>
          : <label className="qg-span">Biểu thức FastExpr<textarea name="expression" rows={4} required /></label>}
        <label className="qg-span">Settings 021{batch ? ' mặc định cho lô' : ''} (đối tượng JSON)
          <textarea name="settings" rows={3} defaultValue="{}" spellCheck={false} />
        </label>
        <div><button>Chạy preflight</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} />
    <SavedPicker list={list} selected={selected} onSelect={setSelected} label="Lần sàng lọc đã lưu"
      summarize={run => run.created_at + ' · ' + run.results.length + ' ứng viên · ' + run.id} />
    <Feedback {...detail} />
    {result && <section className="qg-stack" aria-label="Kết quả preflight">
      <h3>Kết quả đã lưu</h3>
      <div className="qg-actions">
        {Object.entries(result.counts).map(([status, count]) => <span key={status}><Pill status={status} /> {count}</span>)}
        <strong>Slot mô phỏng tiết kiệm {result.sim_slots_saved}</strong>
      </div>
      {result.saved_slot_ids.length > 0 && <p>Slot đã chặn {result.saved_slot_ids.join(', ')}</p>}
      <Coverage coverage={result.coverage} />
      {result.results.map(candidate => <article className="qg-card" key={candidate.candidate_id}>
        <div className="qg-actions"><h3>{candidate.candidate_id}</h3><Pill status={candidate.status} /></div>
        <pre>{candidate.expression}</pre>
        <Facts values={{ 'Core hash': candidate.core_hash, 'Slot đã lên lịch': candidate.planned_slot_id }} />
        {!candidate.settings_context.complete && <State kind="incomplete">
          Bối cảnh Settings 021 còn thiếu {candidate.settings_context.unresolved.join(', ')}
        </State>}
        <Evidence label="Settings 021 đã resolve" value={candidate.settings_context.settings} />
        <Findings items={candidate.reasons} label="Lý do" />
        <Findings items={candidate.warnings} label="Cảnh báo" />
        <ol className="qg-steps">{candidate.steps.map(step => <li className="qg-card" key={step.step}>
          <h4>{step.step}</h4><Pill status={step.status} />
          {step.reason && <p>{step.reason}</p>}
          <StepDetail step={step} />
        </li>)}</ol>
      </article>)}
    </section>}
  </>
}

function Findings({ items, label }: { items: Schema<'PreflightReason'>[]; label: string }) {
  if (!items.length) return null
  return <div><strong>{label}</strong><ul>{items.map((item, index) =>
    <li key={index}><b>{item.code}</b> · {item.message}
      {item.offset !== null && <> · Offset {item.end_offset === null ? item.offset : '[' + item.offset + ', ' + item.end_offset + ')'}</>}
    </li>)}</ul></div>
}

function Gaps({ items }: { items: Schema<'CoverageGap'>[] }) {
  return items.length > 0 && <State kind="incomplete"><strong>Khoảng trống độ phủ</strong>
    <ul>{items.map((gap, index) => <li key={index}>{formatCoverageGap(gap)}</li>)}</ul>
  </State>
}

function Coverage({ coverage }: { coverage: Schema<'CorpusCoverage'> }) {
  return <p>Kho đối chứng {coverage.scanned} đã quét · {coverage.eligible} đủ điều kiện · {coverage.unparsed} chưa phân tích được</p>
}

function StepDetail({ step }: { step: Step }) {
  switch (step.step) {
    case 'EXPRESSION_GUARD':
      return step.detail && <>
        <Pill status={step.detail.verdict} />
        <Findings items={step.detail.findings} label="Phát hiện biểu thức" />
        <Gaps items={step.detail.coverage_gaps} />
        {step.detail.not_evaluated.length > 0 && <State kind="incomplete">{step.detail.not_evaluated.join(', ')}</State>}
      </>
    case 'FIELD_BLACKLIST':
      return step.detail && <>
        <p>Trường dữ liệu {step.detail.datafields.join(', ') || 'không có'}</p>
        {step.detail.matched_entries.map(entry => <p key={entry.id}>
          {entry.field_name} · {entry.scope} · {entry.effective_blocked ? 'Đang chặn' : 'Không chặn'} · {entry.reason}
        </p>)}
        {step.detail.active_overrides.map(override => <p key={override.entry_id}>Ngoại lệ đến {override.expires_at} · {override.reason}</p>)}
        <Gaps items={step.detail.unresolved_fields} />
      </>
    case 'DEAD_CORE':
      return step.detail && (step.detail.entry ? <>
        <Pill status={step.detail.entry.status} />
        <Facts values={{
          'Core hash': step.detail.core_hash, 'Kích hoạt': step.detail.entry.activated_at,
          'Hết hạn': step.detail.entry.expires_at, 'Lý do': step.detail.entry.reason, 'Nguồn': step.detail.entry.source,
        }} />
      </> : <p>Không có mục Dead-Core khớp.</p>)
    case 'AST_DEDUP': {
      const detail = step.detail
      if (!detail) return null
      const best = detail.highest_similarity
      return <>
        <p><strong>Trùng ngữ nghĩa chính xác</strong> · {detail.exact_matches.length} đối chứng</p>
        {detail.exact_matches.map((match, index) => <p key={index}>
          {match.id} · {match.corpus_kind} · {match.region} · <Pill status={match.context_match} />
        </p>)}
        <p>Điểm tương đồng cấu trúc {formatEvidenceValue(detail.score, detail.reason)} · Ngưỡng {detail.similarity_threshold}</p>
        {detail.high_similarity && <Pill status="WARN" />}
        {best && <p>Đối chứng gần nhất {best.id} · {best.corpus_kind} · {best.region} · <Pill status={best.context_match} /></p>}
        <Coverage coverage={detail.coverage} />
      </>
    }
  }
}
