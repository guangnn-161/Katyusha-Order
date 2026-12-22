import { useState } from 'react'
import type { Bootstrap } from './api'
import { mergeTransfers, type Plan } from './sourceModel.mjs'

type Reject = { kind: string; input?: string; expression?: string; reason: string }
export type Pool = { digest: string; plan: Plan; candidates: { expression: string; origins: { kind: string }[] }[];
  rejected: Reject[]; reserves: Reject[] }
const labels: Record<string, string> = {
  DATA: 'Data Explorer', STRATEGY: 'Strategy Lab', ALPHA_LAB: 'Alpha Lab',
  TEMPLATE: 'Template Studio', AUTOPILOT: 'AutoPilot', LIBRARY: 'Kho alpha',
  COVERAGE_ZERO: 'Coverage bằng 0', COVERAGE_UNKNOWN: 'Chưa xác minh coverage',
  FIELD_NOT_AVAILABLE: 'Field chưa được cấp quyền', VECTOR_NO_REDUCE: 'VECTOR thiếu phép giảm chiều',
  MATRIX_VEC: 'MATRIX dùng phép giảm VECTOR', SOURCE_PROFILE_MISMATCH: 'Nguồn khác profile',
  SOURCE_DISPATCH_UNSEPARABLE: 'Nguồn chưa tách được bước mô phỏng',
  EXTERNAL_APPROVAL_REQUIRED: 'Thiếu phê duyệt sinh ngoài', SOURCE_REPLAY_DUPLICATE: 'Nguồn đã được thêm',
  EXTERNAL_RESULT_UNCERTAIN: 'Kết quả sinh ngoài còn chờ đối soát',
}
const tokens = (value: string) => value.split(/[\s,]+/).filter(Boolean)

export function SourceBuilder({ profile, plan, saved, disabled, update }: {
  profile?: Bootstrap['profiles'][number]; plan: Plan | null; saved?: Pool; disabled: boolean
  update: (value: Plan | null) => void
}) {
  const [fields, setFields] = useState('')
  const [datasetInput, setDatasetInput] = useState<string | null>(null)
  const [manual, setManual] = useState('')
  const version = profile?.catalog_version, universe = profile?.universe, delay = profile?.delay, instrument = profile?.instrument
  if (!version || !universe || delay == null || !instrument) {
    return <p role="status">Profile này chưa có catalog đề xuất đã xác minh.</p>
  }
  const current = { catalog_version: version, sources: [], ...plan }
  const add = (kind: 'DATA' | 'AUTOPILOT' | 'LIBRARY') => {
    const expressions = manual.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    update({ ...current, clear: false, sources: mergeTransfers(current.sources, {
      universe, delay, instrument, kind, ...(kind === 'LIBRARY'
        ? { expressions } : { fields: tokens(fields), method: 'LOCAL' }),
    }) })
    if (kind === 'LIBRARY') setManual('')
  }
  return <fieldset className="campaign-source-builder" disabled={disabled}>
    <legend>Nguồn đề xuất</legend>
    <p className="observer-clock">Catalog <code>{version}</code> · {universe} · D{delay} · {instrument}</p>
    <label>Field <input value={fields} onChange={e => setFields(e.target.value)} placeholder="Theo quyền đã xác minh" /></label>
    <label>Dataset lọc <input value={datasetInput ?? current.datasets?.join(', ') ?? ''} onChange={e => {
      setDatasetInput(e.target.value); update({ ...current, datasets: tokens(e.target.value) })
    }} /></label>
    <label>Pyramid <input value={current.pyramid ?? ''} onChange={e => update({ ...current, pyramid: e.target.value.trim() || null })} /></label>
    <div className="campaign029-toolbar">
      <button type="button" onClick={() => add('DATA')}>Thêm field từ catalog</button>
      <button type="button" onClick={() => add('AUTOPILOT')}>Thêm phép sinh AutoPilot cục bộ</button>
    </div>
    <label>Công thức lưu sẵn <textarea value={manual} rows={2} onChange={e => setManual(e.target.value)} /></label>
    <button type="button" disabled={!manual.trim()} onClick={() => add('LIBRARY')}>Thêm công thức</button>
    {current.sources.length > 0 && <ol>{current.sources.map((item, index) =>
      <li key={index}>{labels[item.kind] || item.kind} · {item.expressions?.length || item.hypotheses?.length || item.fields?.length || 'theo catalog'}
        {item.expressions?.length ? ' công thức' : item.hypotheses?.length ? ' giả thuyết' : item.fields?.length ? ' field' : ''}
        {' '}<button type="button" onClick={() => update({ ...current, sources: current.sources.filter((_, i) => i !== index) })}>
          Bỏ nguồn {index + 1}</button></li>)}</ol>}
    {(saved || plan) && <button type="button" onClick={() => {
      setDatasetInput(null)
      update(saved ? { catalog_version: version, sources: [], clear: true } : null)
    }}>Dùng pool có sẵn</button>}
    {saved && <details>
      <summary>{saved.candidates.length} đề xuất · {saved.rejected.length} bị loại · {saved.reserves.length} dự phòng</summary>
      <ul>{saved.candidates.map(item => <li key={item.expression}>{item.expression} · {item.origins.map(x => labels[x.kind] || x.kind).join(', ')}</li>)}</ul>
      <ul>{[...saved.rejected, ...saved.reserves].map((item, index) =>
        <li key={index}>{item.input ?? item.expression} · {labels[item.reason] ?? item.reason}</li>)}</ul>
    </details>}
  </fieldset>
}
