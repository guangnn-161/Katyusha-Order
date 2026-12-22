import { useState } from 'react'
import {
  Evidence, Facts, Feedback, Pill, RegionSelect, SavedPicker, State, Table, formText, onForm,
  parseEvidenceRefs, useDiagnostics, useEvaluation, useQualityAction,
} from './QualityGuardsShared'
import type { Schema } from './QualityGuardsShared'
import { formatEvidenceValue, sanitizeWeakSignalText } from './qualityGuardsModel.mjs'

type Bucket = Schema<'ClassifiedError'>['bucket']
const buckets = ['RESEARCH_HYPOTHESIS', 'PLATFORM_PERMISSION_RULE', 'TECHNICAL_NOISE'] as const satisfies readonly Bucket[]
const weakLabels = {
  LOW_SHARPE: 'Sharpe thấp', LOW_FITNESS: 'Fitness thấp', LOW_SUB_UNIVERSE_SHARPE: 'Sharpe sub-universe thấp',
} satisfies Record<Schema<'WeakSignalRow'>['check_code'], string>

export function FailuresView() {
  const [region, setRegion] = useState('')
  const saved = useDiagnostics('FAILURE_TAXONOMY')
  const action = useQualityAction()
  const evaluate = useEvaluation()

  return <>
    <h2>Phân loại lỗi</h2>
    <form className="qg-form" onSubmit={onForm(data => action.run(async () => {
      const alpha_id = formText(data, 'alpha')
      const evidence_refs = parseEvidenceRefs(formText(data, 'evidence'))
      const unique = new Set(evidence_refs.map(ref => JSON.stringify(ref)))
      if (!evidence_refs.length || evidence_refs.length !== unique.size) throw new Error('Nhập các tham chiếu bằng chứng riêng biệt.')
      const body: Omit<Schema<'FailureRequest'>, 'request_id'> = {
        evidence_refs, ...(region ? { region } : {}), ...(alpha_id ? { alpha_id } : {}),
      }
      saved.show(await evaluate<Schema<'FailureTaxonomyReport'>>('/diagnostics/failures', body))
    }))}>
      <fieldset className="qg-form qg-span" disabled={action.busy}>
        <legend>Phân loại bằng chứng đã lưu</legend>
        <RegionSelect all value={region} onChange={setRegion} />
        <label>Alpha ID (tùy chọn)<input name="alpha" pattern="[A-Za-z0-9_\-]{1,128}" /></label>
        <label className="qg-span">Bằng chứng lỗi hoặc kết quả kiểm tra (mỗi dòng LOẠI:ID)
          <textarea required name="evidence" rows={4} placeholder="CHECK_BUNDLE:…" />
        </label>
        <div><button>Phân loại lỗi</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} />
    <SavedPicker list={saved.list} selected={saved.selected} onSelect={saved.open} label="Báo cáo phân loại đã lưu"
      summarize={item => item.created_at + ' · ' + (item.alpha_id ?? item.region ?? 'Toàn tài khoản') + ' · ' + item.id} />
    <Feedback {...saved.detail} />
    {saved.report?.report_kind === 'FAILURE_TAXONOMY' && <FailureReport report={saved.report} />}
  </>
}

function FailureReport({ report }: { report: Schema<'FailureTaxonomyReport'> }) {
  const { bucket_counts: counts } = report.summary
  const { errors, fact_channel: facts, weak_signal_channel: signals } = report.payload
  return <article className="qg-stack">
    <h3>Báo cáo phân loại đã lưu</h3>
    <Facts values={{ 'Bằng chứng tính đến': report.as_of, 'Phạm vi': report.region ?? 'Toàn tài khoản', 'Alpha ID': report.alpha_id }} />
    <div className="qg-buckets">{buckets.map(bucket => <div className="qg-card" key={bucket}>
      <div><Pill status={bucket} /></div><strong className="qg-metric">{counts[bucket]}</strong>
    </div>)}</div>
    {counts.UNCLASSIFIED > 0 && <State kind="incomplete">
      <Pill status="UNCLASSIFIED" /> · {counts.UNCLASSIFIED} · <strong>Không dùng để nhận định nghiên cứu</strong>
    </State>}
    {errors.length > 0 && <Table caption="Phân loại từng lỗi" headers={['Lỗi', 'Nhóm', 'Lý do', 'Phạm vi / Nguồn', 'Phán quyết gốc', 'Trích đoạn']}>
      {errors.map((error, index) => <tr key={index}>
        <th scope="row">{error.code ?? formatEvidenceValue(error.error_id)}</th><td><Pill status={error.bucket} /></td>
        <td>{error.reason}{error.warning && <p><strong>{error.warning}</strong></p>}</td>
        <td>{[error.region, error.alpha_id, error.source].filter(Boolean).join(' · ') || 'Thiếu bằng chứng'}</td>
        <td>{formatEvidenceValue(error.original_verdict)}</td><td><FailureExcerpt error={error} /></td>
      </tr>)}
    </Table>}
    <section className="qg-card" aria-label="Kênh dữ kiện">
      <h3>Kênh dữ kiện (Fact Channel)</h3>
      {facts.length ? <Table caption="Số liệu kiểm tra đã xác minh" headers={['Mã kiểm tra', 'Số lần', 'Mẫu số', 'Nguồn', 'Phạm vi', 'Phán quyết gốc']}>
        {facts.map((fact, index) => <tr key={index}><th scope="row">{fact.check_code}</th><td>{fact.count}</td>
          <td className="numeric">{formatEvidenceValue(fact.denominator)}</td><td>{fact.source}</td>
          <td>{formatEvidenceValue(fact.scope)}</td><td>{formatEvidenceValue(fact.original_verdict)}</td></tr>)}
      </Table> : <State kind="empty">Chưa có dữ kiện đã xác minh.</State>}
    </section>
    <section className="qg-card" aria-label="Kênh tín hiệu yếu">
      <h3>Kênh tín hiệu yếu (Weak-Signal Channel)</h3>
      {signals.length > 0 ? <ul>{signals.map((signal, index) => <li key={index}>
        <strong>{sanitizeWeakSignalText(weakLabels[signal.check_code])}</strong> · {sanitizeWeakSignalText(signal.interpretation)}
      </li>)}</ul> : <State kind="empty">Chưa có diễn giải định tính.</State>}
    </section>
    <Evidence label="Nguồn bằng chứng đã lưu" value={report.payload.evidence} />
  </article>
}

function FailureExcerpt({ error }: { error: Schema<'ClassifiedError'> }) {
  if (error.original_excerpt === '[redacted]') return <strong>Thông tin đăng nhập đã được ẩn.</strong>
  if (error.original_excerpt === null) return <span>Không có trích đoạn hoặc máy chủ đã ẩn nội dung nhạy cảm.</span>
  return <><p className="qg-prose">{error.original_excerpt}</p>{error.truncated && <small>Trích đoạn đã rút gọn.</small>}</>
}
