import { WorkspaceHeading } from '../ReviewWorkspace'
import { useCallback, useState } from 'react'
import {
  Badge, Evidence, Facts, Feedback, Reasons, ScopeBoundary, State, Table, VerifiedLinks,
  formText, onForm, useOpsAction, useOpsQuery,
} from './OpsCenterShared'
import type { Schema } from './OpsCenterShared'
import { describeMetric, describePbo, formatEvidenceValue, opsClient, opsCommand } from './opsCenterModel.mjs'
import type { OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'

type Report = Schema<'OverfitReport'>
const pageSize = 20

export function OverfitRegimeView({ scope }: { scope: OpsScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedOverfit scope={verified} />}</ScopeBoundary>
}

function ScopedOverfit({ scope }: { scope: VerifiedOpsScope }) {
  const { region } = scope
  const [selected, setSelected] = useState('')
  const [offset, setOffset] = useState(0)
  const list = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/overfit/reports', {
    query: { region, offset, limit: pageSize }, signal,
  }), [region, offset]))
  const loadReport = useCallback((signal: AbortSignal) => opsClient.get('/overfit/reports/{report_id}', {
    params: { report_id: selected }, query: { region }, signal,
  }), [region, selected])
  const detail = useOpsQuery(selected ? loadReport : null)
  const action = useOpsAction(() => { list.reload(); detail.reload() })
  const recheck = useCallback(async (signal: AbortSignal) => {
    const fresh = await loadReport(signal)
    return { links: fresh.links, region: fresh.region, alphaId: fresh.alpha_id }
  }, [loadReport])

  function evaluate(data: FormData) {
    const campaign_ref = formText(data, 'campaign')
    const candidate_ref = formText(data, 'candidate')
    const benchmark_ref = formText(data, 'benchmark')
    const from = new Date(formText(data, 'from') + 'Z')
    const to = new Date(formText(data, 'to') + 'Z')
    const cscv_seed = Number(formText(data, 'seed') || '0')
    action.run(async requestId => {
      if (!campaign_ref || !candidate_ref || !Number.isFinite(from.getTime()) || !(from < to)
          || !Number.isSafeInteger(cscv_seed) || cscv_seed < 0) {
        throw new Error('Kiểm tra chiến dịch, ứng viên, kỳ UTC và seed CSCV.')
      }
      const report = await opsClient.post('/overfit/evaluate', {
        ...opsCommand(scope, 0, requestId), campaign_ref, candidate_ref,
        period: { from: from.toISOString(), to: to.toISOString() }, cscv_seed,
        ...(benchmark_ref ? { benchmark_ref } : {}),
      })
      setSelected(report.id)
      setOffset(0)
      return 'Đã lưu báo cáo · ' + report.status
    })
  }

  return <>
    <WorkspaceHeading level={2} title="Overfit và chế độ thị trường"
      description={`Kiểm định theo cửa sổ UTC và bằng chứng của chiến dịch tại ${scope.region}.`} />
    <form onSubmit={onForm(evaluate)}>
      <fieldset className="ops-form" disabled={action.locked}>
        <legend>Đánh giá bằng dữ liệu đã xác minh</legend>
        <label>Tham chiếu chiến dịch<input name="campaign" required /></label>
        <label>Tham chiếu ứng viên<input name="candidate" required /></label>
        <label>Tham chiếu benchmark (tùy chọn)<input name="benchmark" /></label>
        <label>Từ (UTC)<input name="from" type="datetime-local" required /></label>
        <label>Đến (UTC, không gồm mốc cuối)<input name="to" type="datetime-local" required /></label>
        <label>Seed CSCV<input name="seed" type="number" min={0} max={Number.MAX_SAFE_INTEGER} defaultValue={0} /></label>
        <div><button>Lưu báo cáo đánh giá</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {action.notice && <p role="status">{action.notice}</p>}
    <section className="ops-card">
      <h3>Báo cáo đã lưu</h3>
      <Feedback {...list} />
      {list.data && (list.data.items.length ? <Table caption="Kiểm định đã chốt theo chiến dịch"
        headers={['Chiến dịch', 'Ứng viên', 'Kỳ UTC', 'Trạng thái']}>
        {list.data.items.map(report => <tr key={report.id}>
          <td><button type="button" aria-pressed={selected === report.id} disabled={action.locked}
            onClick={() => setSelected(report.id)}>{report.campaign_ref} · {report.as_of}</button></td>
          <td>{formatEvidenceValue(report.alpha_id)}</td><td>{report.period.from} → {report.period.to}</td>
          <td><Badge status={report.status} /></td>
        </tr>)}
      </Table> : <State kind="EMPTY">Chưa có báo cáo trong {region}.</State>)}
      {list.data && (offset > 0 || list.data.next_offset !== null) && <div className="ops-actions">
        <button type="button" disabled={!offset || list.loading || action.locked}
          onClick={() => setOffset(Math.max(0, offset - pageSize))}>Trang trước</button>
        <button type="button" disabled={list.data.next_offset === null || list.loading || action.locked}
          onClick={() => setOffset(list.data?.next_offset ?? offset)}>Trang sau</button>
      </div>}
    </section>
    <Feedback {...detail} />
    {!selected && <State kind="EMPTY">Chọn báo cáo để xem bằng chứng đã chốt.</State>}
    {detail.data?.region === region && <>
      <ReportEvidence report={detail.data} />
      <VerifiedLinks links={detail.data.links} scope={scope} alphaId={detail.data.alpha_id}
        recheck={recheck} disabled={action.locked || detail.loading || Boolean(detail.error)} />
    </>}
  </>
}

function ReportEvidence({ report }: { report: Report }) {
  const { dsr, pbo, kfold, regime } = report.results
  const { inputs } = report
  return <section className="ops-stack">
    <div className="ops-card">
      <h3>Bằng chứng đã chốt</h3>
      <Badge status={report.status} />
      {report.status === 'INCOMPLETE' && <State kind="INCOMPLETE">Một hoặc nhiều phép đo thiếu bằng chứng.</State>}
      <Facts values={{
        'Báo cáo': report.id, 'Kỳ UTC': report.period.from + ' → ' + report.period.to,
        'Chốt dữ liệu': report.as_of, Region: report.region, 'Phương pháp': report.method_version,
        'Revision báo cáo': report.revision, 'Revision chính sách': report.policy_revision, 'Hash đầu vào': report.input_hash,
        'Chiến dịch': inputs.campaign_ref.kind + ' · ' + inputs.campaign_ref.id,
        'Ứng viên': inputs.candidate_ref.kind + ' · ' + inputs.candidate_ref.id, 'Seed CSCV': inputs.cscv_seed,
        ...inputs.options,
      }} />
      <Coverage data={report.coverage} />
      <p>Phán quyết nghiên cứu chỉ áp dụng cho báo cáo này. Gate BRAIN và điều kiện nộp do luồng nguồn xác định.</p>
    </div>
    <div className="ops-grid">
      <section className="ops-card">
        <h4>Deflated Sharpe Ratio (DSR)</h4>
        <Evidence evidence={{ text: formatEvidenceValue(dsr.value), status: dsr.verdict, reason: dsr.reason }} />
        <Facts values={{
          'Ngưỡng ≥': dsr.threshold, SR: dsr.sr, T: dsr.t, Skewness: dsr.skewness, Kurtosis: dsr.kurtosis,
          'Lượt thử N': dsr.n, 'Độ lệch chuẩn SR': dsr.trial_sr_sd, 'SR tối đa kỳ vọng': dsr.expected_max_sr,
          'Giả định': dsr.assumption, 'Phương pháp': dsr.method_version,
        }} />
        {dsr.trial_refs.length > 0 && <details><summary>Lượt thử đã xác minh</summary><Reasons items={dsr.trial_refs} /></details>}
        <Coverage data={dsr.coverage} /><Sources refs={dsr.source_refs} />
      </section>
      <PboEvidence pbo={pbo} />
    </div>
    <FoldEvidence result={kfold} observations={inputs.candidate.observations} />
    <RegimeEvidence result={regime} />
  </section>
}

function Coverage({ data }: { data: Schema<'OpsCoverage'> }) {
  return <details>
    <summary>Độ phủ bằng chứng</summary>
    <Facts values={{
      'Dự kiến': data.expected, 'Đã xác minh': data.verified, 'Thiếu': data.missing,
      'Loại': data.excluded, 'Mốc dữ liệu': data.as_of,
    }} />
    <Reasons items={data.reasons} /><Sources refs={data.source_refs} />
  </details>
}

function Sources({ refs }: { refs: Schema<'OpsCoverage'>['source_refs'] }) {
  return refs.length ? <details><summary>Tham chiếu nguồn ({refs.length})</summary>
    <Reasons items={refs.map(ref => typeof ref === 'string' ? ref
      : [ref.kind, ref.id, ref.as_of, ref.status, ref.reason].filter(Boolean).join(' · '))} />
  </details> : null
}

function PboEvidence({ pbo }: { pbo: Schema<'PboResult'> }) {
  const display = describePbo(pbo)
  return <section className="ops-card">
    <h4>CSCV PBO</h4>
    {display.estimate ? <p><span className="ops-badge review-badge" data-tone="warn">Ước lượng lấy mẫu · SAMPLED</span></p>
      : <p>{pbo.mode === 'EXACT' ? 'Toàn bộ lượt chia · EXACT' : 'Chưa xác định chế độ chia mẫu'}</p>}
    <Evidence evidence={display} />
    <Facts values={{
      'Ngưỡng ≤': pbo.threshold, 'Lượt chia đã đánh giá': display.evaluatedSplits,
      'Lượt chia có thể': display.possibleSplits, ...(display.estimate ? { 'Cặp lấy mẫu': display.sampledPairs } : {}),
      'Số cấu hình': pbo.configuration_count, 'Số khối': pbo.blocks, Seed: pbo.seed,
      'Logit ≤ 0': pbo.nonpositive_logits, 'Quan sát bị loại': pbo.dropped_observations, 'Phương pháp': pbo.method_version,
    }} />
    <Coverage data={pbo.coverage} /><Sources refs={pbo.source_refs} />
    {pbo.splits.length > 0 && <details>
      <summary>Bằng chứng từng lượt chia ({pbo.splits.length})</summary>
      <Table caption="Lượt chia CSCV" headers={['ID / Khối IS–OOS', 'Cấu hình thắng', 'Hạng / Percentile / Logit', 'Điểm và lý do']}>
        {pbo.splits.map(split => <tr key={split.rank_id}>
          <th scope="row">{split.rank_id} · {split.is_blocks.join(', ')} / {split.oos_blocks.join(', ')}</th>
          <td>{formatEvidenceValue(split.winner_id)}</td>
          <td className="numeric">{[split.oos_rank, split.percentile, split.logit].map(value => formatEvidenceValue(value)).join(' / ')}</td>
          <td>{split.reason && <p>{split.reason}</p>}
            <details><summary>Điểm IS và OOS</summary><Facts values={split.is_scores} /><Facts values={split.oos_scores} /></details>
          </td>
        </tr>)}
      </Table>
    </details>}
  </section>
}

function interval(value: unknown) {
  return Array.isArray(value) && value.length === 2
    ? value.map(point => formatEvidenceValue(point)).join(' → ') : '—'
}

function FoldEvidence({ result, observations }: { result: Schema<'KFoldResult'>; observations: unknown }) {
  const rows = Array.isArray(observations) ? observations as unknown[] : []
  return <section className="ops-card">
    <h4>Purged &amp; Embargoed K-Fold</h4>
    <Badge status={result.verdict} />
    <Facts values={{ 'Số fold': result.n_splits, Purge: result.purge, Embargo: result.embargo, 'Lý do': result.reason }} />
    <Coverage data={result.coverage} /><Sources refs={result.source_refs} />
    {result.folds.length ? result.folds.map((fold, index) => <details className="ops-card" key={index}>
      <summary>Fold {index + 1} · <Badge status={fold.verdict} /></summary>
      <Facts values={{
        'Train / Test / Loại': [fold.coverage.train, fold.coverage.test, fold.coverage.excluded].join(' / '),
        'Giao chỉ số': fold.violations.indices, 'Giao khoảng ảnh hưởng': fold.violations.influence,
        'Vi phạm vùng đệm': fold.violations.buffer, 'Lý do': fold.reason,
      }} />
      <Table caption={'Tập chỉ số của fold ' + (index + 1)}
        headers={['Tập', 'Chỉ số', 'ID quan sát', 'Số mẫu', 'Lợi suất TB', 'Sharpe', 'Lý do']}>
        {(['train', 'test'] as const).map(part => {
          const metrics = part === 'train' ? fold.train_metrics : fold.test_metrics
          const indices = part === 'train' ? fold.train_indices : fold.test_indices
          const ids = part === 'train' ? fold.train_ids : fold.test_ids
          return <tr key={part}>
            <th scope="row">{part}</th><td>{formatEvidenceValue(indices.join(', '))}</td><td>{formatEvidenceValue(ids.join(', '))}</td>
            <td className="numeric">{metrics.sample_size}</td><td className="numeric">{formatEvidenceValue(metrics.mean_return)}</td>
            <td className="numeric">{formatEvidenceValue(metrics.sharpe)}</td><td>{formatEvidenceValue(metrics.reason)}</td>
          </tr>
        })}
      </Table>
      <Reasons items={fold.excluded.map(item => item.index + ' · ' + item.reasons.join(', '))} />
    </details>) : <State kind="INCOMPLETE">{result.reason ?? 'Chưa có fold đã xác minh.'}</State>}
    {rows.length > 0 && <details><summary>Khoảng ảnh hưởng tại thời điểm chốt ({rows.length})</summary>
      <Table caption="Khoảng ảnh hưởng theo chỉ số vị trí của fold" headers={['Vị trí', 'ID quan sát', 'Khoảng dữ liệu', 'Khoảng nhãn', 'Xác minh']}>
        {rows.map((row, index) => {
          const saved = row && typeof row === 'object' ? row as Record<string, unknown> : {}
          return <tr key={index}><th scope="row">{index}</th><td>{formatEvidenceValue(saved.id)}</td>
            <td>{interval(saved.data_interval)}</td><td>{interval(saved.label_interval)}</td>
            <td>{formatEvidenceValue(saved.verified)}</td></tr>
        })}
      </Table>
    </details>}
  </section>
}

function RegimeEvidence({ result }: { result: Schema<'RegimeResult'> }) {
  const labelled = result.groups.flatMap(group => group.signed_contribution.value === null
    ? [] : [group.signed_contribution.value])
  const signedLabelled = labelled.length ? labelled.reduce((sum, value) => sum + value, 0) : null
  const signedUnlabelled = result.unlabelled?.signed_contribution.value ?? null
  return <section className="ops-card">
    <h4>Chế độ benchmark · Cửa sổ 21 phiên</h4>
    {result.reason && <State kind="INCOMPLETE">{result.reason}</State>}
    <p>Chiều thị trường theo lợi suất tích lũy ±5%. Biến động năm hóa cao từ 30%, thấp đến 12%.</p>
    <Facts values={{ 'Phương pháp': result.method_version }} />
    <Sources refs={result.source_refs} />
    {result.benchmark != null && <details><summary>Nguồn benchmark đã chốt</summary>
      <pre>{JSON.stringify(result.benchmark, null, 2)}</pre>
    </details>}
    {result.windows.length > 0 && <Table caption="Cửa sổ benchmark đã chốt"
      headers={['Phiên đầu → cuối', 'Lợi suất tích lũy', 'Biến động năm hóa', 'Chiều / Biến động', 'Lý do']}>
      {result.windows.map(window => <tr key={window.start}>
        <th scope="row">{window.start} → {window.end}</th>
        <td className="numeric">{formatEvidenceValue(window.cumulative_return, 'fraction')}</td>
        <td className="numeric">{formatEvidenceValue(window.annualized_volatility, 'fraction')}</td>
        <td>{formatEvidenceValue(window.direction)} / {formatEvidenceValue(window.volatility)}</td>
        <td>{formatEvidenceValue(window.reason)}</td>
      </tr>)}
    </Table>}
    <div className="ops-card">
      <h4>Đối chiếu đóng góp PnL</h4>
      <Facts values={{
        'Đã gán nhãn': signedLabelled, 'Chưa gán nhãn': signedUnlabelled,
        'Tổng quan sát': result.signed_total, 'Tổng dương đã gán nhãn': result.positive_labelled_total,
        'Phiên dự kiến': result.coverage?.expected, 'Phiên quan sát': result.coverage?.observed,
        'Phiên PnL khác 0': result.coverage?.nonzero, 'Phiên thiếu': result.coverage?.missing,
        'Quan sát chưa gán nhãn': result.coverage?.unlabelled, 'Phiên chưa gán nhãn': result.coverage?.unlabelled_sessions,
      }} />
      {result.dominance_warnings.map(warning => <State key={warning.direction + warning.volatility} kind="INCOMPLETE">
        Cảnh báo tập trung &gt;70% · {warning.direction} / {warning.volatility} · {(warning.share * 100).toFixed(2)}%
        {' · '}{warning.numerator} / {warning.denominator}
      </State>)}
    </div>
    {(result.groups.length > 0 || result.unlabelled) && <Table caption="Đóng góp theo nhóm và phần chưa gán nhãn"
      headers={['Nhóm', 'Quan sát / Khác 0 / Thiếu', 'Đóng góp có dấu', 'Đóng góp dương', 'Sharpe năm hóa', 'Tỷ trọng dương']}>
      {result.groups.map(group => <ContributionRow key={group.direction + group.volatility}
        label={group.direction + ' / ' + group.volatility} data={group} share={group.positive_share} />)}
      {result.unlabelled && <ContributionRow label="Chưa gán nhãn" data={result.unlabelled} />}
    </Table>}
  </section>
}

function ContributionRow({ label, data, share }: {
  label: string; data: Schema<'Contribution'>; share?: Schema<'Metric'>
}) {
  return <tr>
    <th scope="row">{label}</th><td>{data.observed} / {data.nonzero} / {data.missing}</td>
    {[data.signed_contribution, data.positive_contribution, data.annualized_sharpe, share].map((metric, index) =>
      <td key={index}>{metric ? <Evidence evidence={describeMetric(metric)} /> : '—'}</td>)}
  </tr>
}
