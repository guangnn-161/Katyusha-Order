import {
  Evidence, Facts, Feedback, Pill, QualityRegionSelect, SavedPicker, State, formText, onForm, parseEvidenceRef, useQualityRegion,
  useDiagnostics, useEvaluation, useQualityAction,
} from './QualityGuardsShared'
import type { Schema } from './QualityGuardsShared'
import { formatEvidenceValue, formatSignedMargin } from './qualityGuardsModel.mjs'

const rungLabels = {
  max_weight: 'Trọng số tối đa', self_corr: 'Tự tương quan', sharpe_075: 'Sharpe 0.75', sharpe_085: 'Sharpe 0.85',
  sharpe_100: 'Sharpe 1.00', fitness: 'Fitness', delay1_sharpe: 'Sharpe Delay 1',
  subuniverse_sharpe: 'Sharpe sub-universe', illiquid_after_cost_sharpe: 'Sharpe kém thanh khoản sau chi phí',
} satisfies Record<Schema<'LadderStep'>['key'], string>

export function LadderView() {
  const scope = useQualityRegion()
  const { region } = scope
  const action = useQualityAction()
  const evaluate = useEvaluation()
  const saved = useDiagnostics('IS_LADDER', region)
  return <>
    <h2>IS-Status Ladder</h2>
    <form className="qg-form" onSubmit={onForm(data => action.run(async () => {
      const alpha_id = formText(data, 'alpha')
      const body: Omit<Schema<'IsLadderRequest'>, 'request_id'> = {
        region, evidence_ref: parseEvidenceRef(formText(data, 'evidence')), ...(alpha_id ? { alpha_id } : {}),
      }
      saved.show(await evaluate<Schema<'IsLadderReport'>>('/diagnostics/is-ladder', body))
    }))}>
      <fieldset className="qg-form qg-span" disabled={action.busy}>
        <legend>Đánh giá căn cứ đã lưu</legend>
        <QualityRegionSelect {...scope} />
        <label>Kết quả mô phỏng / bộ kiểm tra (LOẠI:ID)<input required name="evidence" placeholder="SIM_RESULT:…" /></label>
        <label>Alpha ID (tùy chọn)<input name="alpha" pattern="[A-Za-z0-9_\-]{1,128}" /></label>
        <div><button>Đánh giá IS-Status</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} />
    <SavedPicker list={saved.list} selected={saved.selected} onSelect={saved.open} label="Báo cáo Ladder đã lưu"
      summarize={item => item.created_at + ' · ' + (item.alpha_id ?? item.region ?? '') + ' · ' + item.id} />
    <Feedback {...saved.detail} />
    {saved.report?.report_kind === 'IS_LADDER' && saved.report.region === region && <LadderReport report={saved.report} />}
  </>
}

function LadderReport({ report }: { report: Schema<'IsLadderReport'> }) {
  const { first_failed_step, highest_sharpe_grade, next_requirement } = report.summary
  const { steps, evidence, rule_version } = report.payload
  return <article className="qg-stack">
    <h3>Báo cáo IS-Status đã lưu</h3>
    <Facts values={{
      'Region': report.region, 'Alpha ID': report.alpha_id, 'Bằng chứng tính đến': report.as_of,
      'Bậc Sharpe cao nhất': highest_sharpe_grade ?? 'Chưa xác nhận bậc đạt',
      'Bậc không đạt đầu tiên': first_failed_step ?? 'Không ghi nhận bậc không đạt',
    }} />
    <div className="qg-card">
      <div className="qg-actions"><strong>Yêu cầu tiếp theo</strong><Pill status={next_requirement.status} /></div>
      {next_requirement.step !== null && <p>Bậc {next_requirement.step} · Biên {formatSignedMargin(next_requirement.margin)}</p>}
      {next_requirement.reason && <p>{next_requirement.reason}</p>}
    </div>
    {steps.some(step => step.verdict === 'NOT_EVALUATED') && <State kind="incomplete">Một số bậc chưa được đánh giá. Xem lý do từng bậc.</State>}
    <ol className="qg-rungs" aria-label="Chín bậc IS-Status">{steps.map(step => <li className="qg-card" key={step.step} value={step.step}>
      <h4>{rungLabels[step.key]}</h4><Pill status={step.verdict} />
      <Facts values={{
        'Điều kiện': step.condition, 'Giá trị gốc': step.observed,
        'Yêu cầu': step.comparator !== null ? step.comparator + ' ' + formatEvidenceValue(step.threshold) : step.threshold,
        'Biên': formatSignedMargin(step.margin), 'Ngưỡng trọng số': step.weight_band, 'Nguồn': step.source,
      }} />
      <p>{step.reason_code} · {step.reason}</p>
      {step.verdict === 'FAIL' && step.remedy && <p><strong>Cách khắc phục</strong> {step.remedy}</p>}
    </li>)}</ol>
    <Evidence label="Bằng chứng so sánh đã lưu" value={{ rule_version, evidence }} />
  </article>
}
