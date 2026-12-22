import { WorkspaceHeading } from '../ReviewWorkspace'
import { useCallback, useState } from 'react'
import {
  Badge, Evidence, Facts, Feedback, Reasons, ScopeBoundary, State, Table, VerifiedLinks,
  formText, onForm, useOpsAction, useOpsQuery,
} from './OpsCenterShared'
import type { Schema } from './OpsCenterShared'
import { describeCost, describeMetric, formatEvidenceValue, opsClient, opsCommand } from './opsCenterModel.mjs'
import type { OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'
import { CampaignAuditReturn } from './campaigns/HistoryAudit'

type SnapshotPage = Schema<'Page_Union_Distillation__Playbook__RoiSnapshot__'>
type Snapshot = SnapshotPage['items'][number]
type SnapshotKind = Snapshot['kind']
type Period = Schema<'OpsPeriod'>
type Playbook = Schema<'Playbook'>
const pageSize = 20
const kinds = ['DISTILL', 'PLAYBOOK', 'COST_ROI'] as const
const branchOrder = ['memetic', 'evolution', 'heuristics', 'osmosis', 'forge', 'rescue_tuner', 'submission_hub'] as const
type BranchName = typeof branchOrder[number]

export function KnowledgeRoiView({ scope }: { scope: OpsScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedKnowledge scope={verified} />}</ScopeBoundary>
}

function ScopedKnowledge({ scope }: { scope: VerifiedOpsScope }) {
  const { region } = scope
  const [distillation, setDistillation] = useState<Schema<'DistillResult'>>()
  const [version, setVersion] = useState<number>()
  const [playbookOffset, setPlaybookOffset] = useState(0)
  const [period, setPeriod] = useState<Period>()
  const [kind, setKind] = useState<SnapshotKind>('DISTILL')
  const [snapshotOffset, setSnapshotOffset] = useState(0)
  const [selected, setSelected] = useState('')
  const playbook = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/knowledge/playbook', {
    query: { region, version, offset: playbookOffset, limit: pageSize }, signal,
  }), [region, version, playbookOffset]))
  const loadRoi = useCallback((signal: AbortSignal) => {
    if (!period) throw new Error('Chọn kỳ UTC.')
    return opsClient.get('/knowledge/cost-roi', { query: { region, ...period }, signal })
  }, [region, period])
  const roi = useOpsQuery(period ? loadRoi : null)
  const snapshots = useOpsQuery(useCallback((signal: AbortSignal) => opsClient.get('/knowledge/snapshots', {
    query: { kind, ...(kind === 'COST_ROI' ? {} : { region }), offset: snapshotOffset, limit: pageSize }, signal,
  }), [kind, region, snapshotOffset]))
  const loadSnapshot = useCallback((signal: AbortSignal) => opsClient.get('/knowledge/snapshots/{snapshot_id}', {
    params: { snapshot_id: selected }, query: { kind, ...(kind === 'COST_ROI' ? {} : { region }) }, signal,
  }), [kind, region, selected])
  const snapshot = useOpsQuery(selected ? loadSnapshot : null)
  const action = useOpsAction(() => { playbook.reload(); snapshots.reload(); snapshot.reload() })

  function showVersion(next?: number, offset = 0) {
    setVersion(next)
    setPlaybookOffset(offset)
  }

  function openSnapshot(nextKind: SnapshotKind, id = '') {
    setKind(nextKind)
    setSelected(id)
    setSnapshotOffset(0)
  }

  function distill(data: FormData) {
    const cohort_ref = formText(data, 'cohort')
    action.run(async requestId => {
      const result = await opsClient.post('/knowledge/distill', {
        ...opsCommand(scope, 0, requestId), ...(cohort_ref ? { cohort_ref } : {}),
      })
      setDistillation(result)
      return 'DISTILL · ' + result.status
    })
  }

  function publish() {
    action.run(async request_id => {
      const result = await opsClient.post('/knowledge/playbook', { request_id, expected_revision: 0 })
      showVersion(result.version)
      return 'Đã lưu Playbook v' + result.version
    })
  }

  function queryRoi(data: FormData) {
    const from = new Date(formText(data, 'from') + 'Z')
    const to = new Date(formText(data, 'to') + 'Z')
    if (!Number.isFinite(from.getTime()) || !(from < to)) {
      action.run(async () => { throw new Error('Nhập kỳ UTC có mốc bắt đầu trước mốc kết thúc.') })
      return
    }
    setPeriod({ from: from.toISOString(), to: to.toISOString() })
  }

  function saveRoi() {
    if (!period) return
    action.run(async request_id => {
      const saved = await opsClient.post('/knowledge/cost-roi', { ...period, request_id, expected_revision: 0 })
      openSnapshot('COST_ROI', saved.id)
      return 'Đã lưu snapshot Cost/ROI cấp tài khoản · ' + saved.status
    })
  }

  return <>
    <WorkspaceHeading level={2} title="Tri thức và ROI"
      description={`Playbook và kết quả theo ${region}. Sổ chi phí hiển thị riêng phạm vi tài khoản.`}
      actions={<CampaignAuditReturn region={region} account={scope.account} />} />
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {action.notice && <p role="status">{action.notice}</p>}
    <section className="ops-card">
      <h3>Chưng cất nghiên cứu</h3>
      <form onSubmit={onForm(distill)}>
        <fieldset className="ops-actions" disabled={action.locked}>
          <legend>Dữ liệu nghiên cứu đã xác minh · {region}</legend>
          <label>Tham chiếu cohort (tùy chọn)<input name="cohort" /></label>
          <button>Chưng cất và lưu</button>
        </fieldset>
      </form>
      {distillation && <>
        <Facts values={{
          'Công bố Playbook': distillation.playbook_publication.status,
          'Phiên bản': distillation.playbook_publication.version, 'ID': distillation.playbook_publication.id,
        }} />
        <DistillEvidence result={distillation} />
      </>}
    </section>
    <section className="ops-card">
      <h3>Research Playbook</h3>
      <form onSubmit={onForm(data => {
        const input = formText(data, 'version')
        if (!input) return showVersion()
        const next = Number(input)
        if (Number.isSafeInteger(next) && next >= 1) showVersion(next)
      })}>
        <fieldset className="ops-actions" disabled={action.locked}>
          <legend>Tra cứu exemplars theo region · {region}</legend>
          <label>Phiên bản<input name="version" type="number" min={1} step={1} max={Number.MAX_SAFE_INTEGER}
            placeholder="Mới nhất" /></label>
          <button>Tra cứu</button>
          <button type="button" onClick={() => { showVersion(); playbook.reload() }}>Mới nhất</button>
          <button type="button" onClick={publish}>Công bố Playbook cấp tài khoản</button>
        </fieldset>
      </form>
      <Feedback {...playbook} />
      {playbook.data && (playbook.data.publication_status === 'EMPTY'
        ? <State kind="EMPTY">Chưa có Playbook được công bố.</State>
        : <PlaybookEvidence data={playbook.data} scope={scope} offset={playbookOffset} limit={pageSize}
          disabled={action.locked || playbook.loading || Boolean(playbook.error)} showVersion={showVersion} />)}
    </section>
    <section className="ops-card">
      <h3>Sổ Chi phí và ROI</h3>
      <form onSubmit={onForm(queryRoi)}>
        <fieldset className="ops-actions" disabled={action.locked}>
          <legend>Tra cứu theo kỳ UTC · {region}</legend>
          <label>Từ (UTC)<input type="datetime-local" name="from" required /></label>
          <label>Đến (UTC, không gồm mốc cuối)<input type="datetime-local" name="to" required /></label>
          <button>Tính Chi phí và ROI</button>
        </fieldset>
      </form>
      <Feedback {...roi} />
      {roi.data && <RoiEvidence data={roi.data} />}
      {period && <div className="ops-actions"><button type="button" disabled={action.locked}
        onClick={saveRoi}>Lưu snapshot cấp tài khoản cho kỳ này</button></div>}
    </section>
    <section className="ops-card">
      <h3>Snapshot bất biến</h3>
      <label>Loại snapshot<select value={kind} disabled={action.locked} onChange={event => {
        const next = kinds.find(value => value === event.target.value)
        if (next) openSnapshot(next)
      }}>
        <option value="DISTILL">Chưng cất · {region}</option>
        <option value="PLAYBOOK">Playbook · {region}</option>
        <option value="COST_ROI">Chi phí và ROI · Cấp tài khoản</option>
      </select></label>
      <Feedback {...snapshots} />
      {snapshots.data && (snapshots.data.items.length
        ? <Table caption="Các bản đã chốt" headers={['Snapshot', 'Chốt dữ liệu', 'Chính sách / Quy tắc', 'Trạng thái']}>
          {snapshots.data.items.map(row => <tr key={row.id}>
            <td><button type="button" disabled={action.locked} aria-pressed={selected === row.id}
              onClick={() => setSelected(row.id)}>{row.id}</button></td>
            <td>{row.as_of}</td><td>{row.policy_revision} / {row.rules_version}</td><td><Badge status={row.status} /></td>
          </tr>)}
        </Table> : <State kind="EMPTY">Chưa có snapshot của loại này.</State>)}
      {snapshots.data && (snapshotOffset > 0 || snapshots.data.next_offset !== null) && <div className="ops-actions">
        <button type="button" disabled={!snapshotOffset || snapshots.loading || action.locked}
          onClick={() => setSnapshotOffset(Math.max(0, snapshotOffset - pageSize))}>Trang trước</button>
        <button type="button" disabled={snapshots.data.next_offset === null || snapshots.loading || action.locked}
          onClick={() => setSnapshotOffset(snapshots.data?.next_offset ?? snapshotOffset)}>Trang sau</button>
      </div>}
      <Feedback {...snapshot} />
      {snapshot.data?.kind === 'DISTILL' && snapshot.data.region === region && <DistillEvidence result={snapshot.data} />}
      {snapshot.data?.kind === 'PLAYBOOK' && <PlaybookEvidence data={snapshot.data} scope={scope}
        offset={0} limit={50} fromSnapshot disabled={action.locked || snapshot.loading || Boolean(snapshot.error)} showVersion={showVersion} />}
      {snapshot.data?.kind === 'COST_ROI' && <>
        <SnapshotBasis data={snapshot.data} />
        <RoiEvidence data={snapshot.data} />
      </>}
    </section>
  </>
}

function SnapshotBasis({ data }: { data: Snapshot }) {
  return <div className="ops-card">
    <Badge status={data.status} />
    <Facts values={{
      Snapshot: data.id, Region: data.region ?? 'Cấp tài khoản', Revision: data.revision,
      'Ngày tạo': data.created_at, 'Chốt dữ liệu': data.as_of, 'Revision chính sách': data.policy_revision,
      'Quy tắc': data.rules_version, 'Hash đầu vào': data.input_hash,
    }} />
    {data.source_refs.length > 0 && <details><summary>Hồ sơ nguồn</summary><Reasons items={data.source_refs.map(ref =>
      typeof ref === 'string' ? ref : [ref.kind, ref.id, ref.as_of, ref.status, ref.reason].filter(Boolean).join(' · '))} /></details>}
  </div>
}

function DistillEvidence({ result }: { result: Schema<'Distillation'> }) {
  return <>
    <SnapshotBasis data={result} />
    <Facts values={{ 'Đã xác minh': result.coverage.verified, 'Bị loại': result.coverage.excluded, 'Mốc dữ liệu': result.coverage.as_of }} />
    {result.coverage.unresolved_fields.length > 0 && <State kind="INCOMPLETE">
      Trường chưa xác minh <Reasons items={result.coverage.unresolved_fields} />
    </State>}
    {result.coverage.exclusions.length > 0 && <details><summary>Mẫu bị loại và lý do</summary>
      <Reasons items={result.coverage.exclusions.map(entry =>
        [entry.alpha_id, entry.source_id, entry.reason].filter(Boolean).join(' · '))} />
    </details>}
    <Groups label="Nhóm khung AST" groups={result.skeleton_groups} />
    <Groups label="Toán tử × dataset" groups={result.operator_dataset_groups} />
    <Groups label="Toán tử × category" groups={result.operator_category_groups} />
    {result.failure_patterns.length ? <Table caption="Mẫu trượt gate và đề xuất nghiên cứu"
      headers={['Gate / Nhóm', 'Số ca / Quy tắc', 'Gợi ý', 'Hiệu quả sửa', 'Bằng chứng']}>
      {result.failure_patterns.map((pattern, index) => <tr key={pattern.gate_code + ':' + index}>
        <th scope="row">{pattern.gate_code}<br />{pattern.group_key.join(' × ')}</th>
        <td className="numeric">{pattern.count} / {pattern.rules_version}</td>
        <td><Badge status={pattern.status} /><p>{pattern.suggestion ?? 'Chưa có quy tắc gợi ý cho mã gate này.'}</p></td>
        <td>{pattern.effectiveness ? <MetricBasis metric={pattern.effectiveness} />
          : '— · Chưa có hiệu quả từ các cặp trước/sau đã xác minh.'}</td>
        <td><Provenance refs={pattern.source_refs} entries={pattern.evidence} /></td>
      </tr>)}
    </Table> : <State kind="EMPTY">Chưa có mẫu trượt gate đã xác minh.</State>}
  </>
}

function Groups({ label, groups }: { label: string; groups: Schema<'DistillGroup'>[] }) {
  return groups.length ? <Table caption={label} headers={['Nhóm', 'PASS / FAIL / Chưa rõ / Loại', 'PASS rate', 'Nguồn và AST']}>
    {groups.map(group => <tr key={JSON.stringify(group.key)}>
      <th scope="row">{typeof group.key === 'string' ? group.key : group.key.join(' × ')}</th>
      <td className="numeric">{group.pass_count} / {group.fail_count} / {group.unknown_count} / {group.excluded_count}</td>
      <td className="numeric">{formatEvidenceValue(group.rate)} · {group.pass_count} / {group.denominator}{group.reason && <p>{group.reason}</p>}</td>
      <td><Provenance refs={group.source_refs} entries={group.provenance} /></td>
    </tr>)}
  </Table> : <State kind="EMPTY">{label} · Chưa có nhóm đã xác minh.</State>
}

function Provenance({ refs, entries }: { refs: string[]; entries: Schema<'DistillEvidence'>[] }) {
  if (!refs.length && !entries.length) return <span>—</span>
  return <details><summary>Hồ sơ nguồn ({refs.length})</summary>
    <Reasons items={refs} />
    {entries.map((entry, index) => <div className="ops-stack" key={entry.source_id + ':' + index}>
      <p>{entry.alpha_id} · {entry.region} · {entry.as_of} · <Badge status={entry.verdict} /></p>
      <p>{entry.source_id}</p><pre>{entry.expression}</pre>
      {entry.skeleton != null && <pre>{JSON.stringify(entry.skeleton, null, 2)}</pre>}
    </div>)}
  </details>
}

function PlaybookEvidence({ data, scope, offset, limit, disabled, showVersion, fromSnapshot }: {
  data: Playbook; scope: VerifiedOpsScope; offset: number; limit: number; disabled: boolean; fromSnapshot?: boolean
  showVersion: (version: number, offset?: number) => void
}) {
  const items = data.items.filter(entry => entry.region === scope.region)
  return <>
    <SnapshotBasis data={data} />
    <Facts values={{ 'Phiên bản': data.version, 'Phiên bản trước': data.previous_version, 'ID bản trước': data.previous_id }} />
    <div className="ops-actions">
      {data.previous_version !== null && <button type="button" disabled={disabled}
        onClick={() => { if (data.previous_version !== null) showVersion(data.previous_version) }}>Tra cứu phiên bản trước</button>}
      {offset > 0 && <button type="button" disabled={disabled}
        onClick={() => showVersion(data.version, Math.max(0, offset - limit))}>Trang trước</button>}
      {fromSnapshot ? <button type="button" disabled={disabled}
        onClick={() => showVersion(data.version)}>Mở phiên bản trong Research Playbook</button>
        : data.next_offset !== null && <button type="button" disabled={disabled}
          onClick={() => { if (data.next_offset !== null) showVersion(data.version, data.next_offset) }}>Tra cứu trang sau</button>}
    </div>
    {items.length ? <Table caption={'Exemplars đã xác minh · v' + data.version}
      headers={['Alpha / Region', 'Sharpe / Gate', 'Quan sát / Chiến dịch', 'Nguồn / Quy tắc / AST', 'Dossier']}>
      {items.map((entry, index) => <tr key={entry.alpha_id + ':' + entry.source_id}>
        <th scope="row">{entry.alpha_id}<br />{entry.region}</th><td>{entry.sharpe} · <Badge status={entry.verdict} /></td>
        <td>{entry.observation_date}<br />{entry.campaign}</td>
        <td>{entry.source_id}<br />{entry.rule_version}
          <details><summary>Biểu thức và khung AST</summary><pre>{entry.expression}</pre>
            <pre>{JSON.stringify(entry.skeleton, null, 2)}</pre>
          </details>
        </td>
        <td><ExemplarLink entry={entry} scope={scope} version={data.version} playbookId={data.id}
          offset={offset + index} disabled={disabled} /></td>
      </tr>)}
    </Table> : <State kind="EMPTY">Chưa có exemplar đã xác minh trong {scope.region} ở trang này.</State>}
  </>
}

function ExemplarLink({ entry, scope, version, playbookId, offset, disabled }: {
  entry: Schema<'Exemplar'>; scope: VerifiedOpsScope; version: number; playbookId: string; offset: number; disabled: boolean
}) {
  const recheck = useCallback(async (signal: AbortSignal) => {
    const book = await opsClient.get('/knowledge/playbook', {
      query: { region: scope.region, version, offset, limit: 1 }, signal,
    })
    const fresh = book.publication_status === 'PUBLISHED' && book.id === playbookId
      ? book.items.find(item => item.alpha_id === entry.alpha_id && item.source_id === entry.source_id && item.region === scope.region)
      : undefined
    if (!fresh) throw new Error('EXEMPLAR_UNVERIFIED')
    return { links: fresh.links, region: fresh.region, alphaId: fresh.alpha_id }
  }, [scope.region, version, playbookId, offset, entry.alpha_id, entry.source_id])
  return <VerifiedLinks links={entry.links} scope={scope} alphaId={entry.alpha_id} recheck={recheck} disabled={disabled} />
}

function RoiEvidence({ data }: { data: Schema<'CostRoi'> }) {
  const entries = (Object.entries(data.branches) as Array<[BranchName, Schema<'RoiBranch'>]>)
    .sort((a, b) => branchOrder.indexOf(a[0]) - branchOrder.indexOf(b[0]))
  return <>
    <Facts values={{ 'Từ UTC': data.period.from, 'Đến UTC': data.period.to, 'Mục chưa gán nhánh': data.unattributed.count }} />
    <RoiCoverage coverage={data.coverage} />
    {data.unattributed.count > 0 && <details><summary>Sự kiện chưa gán nhánh</summary>
      <Reasons items={data.unattributed.records.map(record =>
        [record.kind, record.source, record.id, record.reason].filter(Boolean).join(' · '))} />
    </details>}
    <div className="ops-metrics">{entries.map(([name, branch]) => <RoiBranch key={name} name={name} branch={branch} />)}</div>
  </>
}

function RoiCoverage({ coverage }: { coverage: Schema<'RoiCoverage'> }) {
  return <Facts values={{
    'Đủ dữ liệu mô phỏng': coverage.simulator, 'Đủ dữ liệu sử dụng': coverage.usage, 'Đủ dữ liệu kết cục': coverage.outcomes,
  }} />
}

function RoiBranch({ name, branch }: { name: BranchName; branch: Schema<'RoiBranch'> }) {
  return <article className="ops-card">
    <h4>{name}</h4>
    <Facts values={{
      'Lượt mô phỏng đã đối soát': branch.simulation_count, 'Lượt quan sát được': branch.observed_simulation_count,
      'Sự kiện sử dụng đã liên kết': branch.usage_event_count, 'Token': branch.tokens, 'Token quan sát được': branch.observed_tokens,
      events_missing_tokens: branch.events_missing_tokens, events_missing_cost: branch.events_missing_cost,
      expected_usage_ids_missing: branch.expected_usage_ids_missing, pending_count: branch.pending_count,
      unreconciled_count: branch.unreconciled_count, 'Survivor': branch.survivor_count,
      'Alpha đã nộp': branch.submitted_alpha_count, 'Alpha được chấp nhận': branch.accepted_alpha_count,
    }} />
    <RoiCoverage coverage={branch.coverage} />
    <Reasons items={branch.reasons} />
    {branch.monetary_totals === null ? <State kind="INCOMPLETE">Tổng chi · — · Thiếu dữ liệu chi phí đã đối soát.</State>
      : <Facts values={{ 'Tổng chi theo tiền tệ': branch.monetary_totals.map(total => total.amount + ' ' + total.currency).join(', ') }} />}
    {branch.observed_cost_subtotals.length > 0 && <div>
      <h4>Chi phí đã ghi nhận</h4>
      <ul>{branch.observed_cost_subtotals.map(total => <li key={total.currency}>{total.amount} {total.currency} · <Badge status={total.status} /></li>)}</ul>
    </div>}
    <details><summary>Kết cục quan sát được</summary><Facts values={{ ...branch.observed_outcomes }} /></details>
    <dl className="ops-stack">{Object.entries(branch.metrics).map(([name, metric]) => <div key={name}>
      <dt><strong>{name}</strong></dt><dd><MetricBasis metric={metric} /></dd>
    </div>)}</dl>
  </article>
}

function MetricBasis({ metric }: { metric: Schema<'Metric'> | Schema<'MonetaryMetric'> }) {
  const { value, status, reason, unit } = metric
  const display = typeof value === 'string'
    ? describeCost({ value, status, reason, unit })
    : describeMetric({ value, status, reason, unit })
  return <>
    <Evidence evidence={display} />
    <p>Tử số / mẫu số {formatEvidenceValue(metric.numerator, metric.unit)} / {formatEvidenceValue(metric.denominator)}</p>
  </>
}
