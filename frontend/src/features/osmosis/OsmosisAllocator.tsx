import { ReviewTableRegion, useReviewTabStrip, WorkspaceHeading } from '../ReviewWorkspace'
import { Fragment, useEffect, useRef, useState } from 'react'
import type { CSSProperties, FormEvent, KeyboardEvent, ReactNode } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { api } from '../../lib/api'
import type { ApiResult } from '../../lib/api'
import type { Schemas } from '../../lib/api.generated'
import { useSession } from '../../lib/session'
import { useMarketContext } from '../../lib/store'
import {
  OSMOSIS_TABS, OSMOSIS_METHODS, POINT_BUCKETS, CORRELATION_SOURCE_LABELS,
  normalizeScopeInput, computeSnapshotAgeLabel, formatNativePoints, describeApiError,
  canConfirmPlan, buildConfirmPayload, canReconcileJob, canReleaseJobLock,
  canPreviewResume, canPreviewRollback, buildHistoryQueryParams, buildHistoryExportUrl, resolveDossierLink,
} from './osmosisModel.mjs'
import type { OsmosisTab, OsmosisMethod, OsmosisHistoryFilters } from './osmosisModel.mjs'
import './osmosis.css'

type Snapshot = Schemas['SnapshotResponse']
type Plan = Schemas['PlanResponse']
type Job = Schemas['JobResponse']
type Policy = Schemas['PolicyResponse']
type HistoryRow = Schemas['HistoryItem']
type Evidence = Record<string, unknown>

const endpoint = '/osmosis'
const activeJobStatuses = ['QUEUED', 'RUNNING', 'VERIFYING']
const historyStatuses = [
  'SEALED', 'BLOCKED', ...activeJobStatuses, 'APPLIED', 'PARTIAL_APPLIED', 'NEEDS_RECONCILE',
  'ABORTED', 'PENDING', 'SENT', 'CONFIRMED', 'FAILED', 'AMBIGUOUS',
]
const ruleDefaults = { super_point_share: 0.22, super_max_alpha_count: 6, regular_min_point_share: 0.65 }
const groupFields = ['dataset', 'dataset_tags', 'neutralization', 'family', 'primary_field']
const sealFields = ['snapshot_hash', 'config_hash', 'plan_hash'] as const

function record(value: unknown): Evidence {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Evidence : {}
}

function list(value: unknown): readonly unknown[] {
  return Array.isArray(value) ? value : []
}

function show(value: unknown): string {
  if (value == null || value === '') return '—'
  if (typeof value === 'boolean') return value ? 'Có' : 'Không'
  if (Array.isArray(value)) return value.length ? value.map(show).join(', ') : '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function decimal(value: unknown) {
  return typeof value === 'number' ? value.toLocaleString('vi-VN', { maximumFractionDigits: 4 }) : '—'
}

function percent(value: unknown) {
  return typeof value === 'number' ? value.toLocaleString('vi-VN', { style: 'percent', maximumFractionDigits: 2 }) : '—'
}

function native(value: unknown, present = true) {
  return formatNativePoints(typeof value === 'number' || value === null ? value : undefined, present)
}

function clock(value?: string | null) {
  return value ? new Date(value).toLocaleString('vi-VN') : '—'
}

function route(resource: 'snapshots' | 'plans' | 'jobs', id: string) {
  return endpoint + '/' + resource + '/' + encodeURIComponent(id)
}

class OsmosisRequestError extends Error {
  readonly code: string | null
  readonly ambiguous: boolean

  constructor(result: { error: string; httpStatus?: number; error_code?: string; detail?: string; diagnostics?: unknown }) {
    const failure = describeApiError({
      error_code: result.error_code ?? ({ 401: 'AUTH_REQUIRED', 429: 'RATE_LIMITED' } as Record<number, string>)[result.httpStatus ?? 0],
      details: record(result.diagnostics),
    })
    const detail = typeof result.detail === 'string' ? result.detail : result.error
    super([failure.code, failure.message, detail, failure.actionHint].filter(Boolean).join(' · '))
    this.code = failure.code
    this.ambiguous = !result.httpStatus || result.httpStatus >= 500 || failure.code === 'AMBIGUOUS_WRITE'
  }
}

async function request<T>(pending: Promise<ApiResult<T>>): Promise<T> {
  const result = await pending
  if (result.error) throw new OsmosisRequestError({ ...result, error: result.error })
  return result
}

function message(error: unknown) {
  return error instanceof Error ? error.message : 'Không thể hoàn tất yêu cầu Osmosis.'
}

function Badge({ value, children }: { value: string; children?: ReactNode }) {
  return <span className="osmosis-badge review-badge" data-status={value}>{children ?? value}</span>
}

function Table({ caption, headers, children, className }: {
  caption: string; headers: string[]; children: ReactNode; className?: string
}) {
  return <ReviewTableRegion caption={caption}><table className={className}>
    <caption>{caption}</caption>
    <thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></ReviewTableRegion>
}

function Facts({ values }: { values: Evidence }) {
  return <dl className="osmosis-seal">{Object.entries(values).map(([key, value]) =>
    <Fragment key={key}><dt>{key}</dt><dd>{show(value)}</dd></Fragment>)}
  </dl>
}

function EvidenceDetails({ label, value }: { label: string; value: unknown }) {
  if (value == null) return null
  return <details><summary>{label}</summary>
    <pre>{JSON.stringify(value, null, 2)}</pre>
  </details>
}

function Diagnostics({ entries }: { entries: unknown }) {
  const diagnostics = list(entries)
  if (!diagnostics.length) return null
  return <ul>{diagnostics.map((value, index) => {
    const { code, stage, message: detail, ...evidence } = record(value)
    return <li key={index}>
      {typeof code === 'string' && <Badge value={code} />}
      {' '}{[stage, detail].filter(Boolean).map(show).join(' · ')}
      {Object.keys(evidence).length > 0 ? ' · ' + show(evidence) : typeof value === 'string' ? value : ''}
    </li>
  })}</ul>
}

function ruleEvidence(rules: Evidence): Evidence[] {
  if (Array.isArray(rules.observed)) return rules.observed.map(record)
  const provenance = record(rules.provenance)
  const source = rules.source ?? 'SNAPSHOT'
  return Object.entries(record(rules.normalized ?? rules.effective_rules ?? rules.bounds ?? rules))
    .filter(([key]) => ['total_points', 'min_alphas', 'max_alphas', 'alpha_bounds', 'type_bounds', 'group_caps', ...Object.keys(ruleDefaults)].includes(key))
    .map(([key, value]) => ({ key, value, provenance: provenance[key] ?? { source, as_of: rules.as_of, version: rules.version } }))
}

function SnapshotReport({ snapshot }: { snapshot: Snapshot }) {
  const { coverage_json: coverage, eligibility_json: eligibility, rules_json: rules, scope_state_json: state } = snapshot
  const observed = ruleEvidence(rules)
  return <>
    <section className="osmosis-card">
      <h2>Ảnh chụp {snapshot.scope_key}</h2>
      <div className="osmosis-actions"><Badge value={snapshot.status} /><Badge value={snapshot.source} />
        <time dateTime={snapshot.as_of}>{clock(snapshot.as_of)}</time> · {computeSnapshotAgeLabel(snapshot.as_of)}
      </div>
      <Facts values={{ snapshot_hash: snapshot.snapshot_hash, 'Số alpha': Object.keys(state).length }} />
      {snapshot.status === 'PARTIAL' && <p role="status"><Badge value="PARTIAL" /> Ảnh chụp dùng để chẩn đoán. Xác nhận ghi điểm bị khóa.</p>}
      {(coverage.has_conflicts === true || list(coverage.conflicts).length > 0 || list(coverage.group_conflict_ids).length > 0) &&
        <p role="status"><Badge value="PARTIAL">Xung đột khi quét</Badge> Xem chi tiết độ phủ để rà lại các alpha bị ảnh hưởng.</p>}
      <div className="osmosis-actions">{list(coverage.scans).map((item, index) => {
        const scan = record(item)
        return <span key={index}>{scan.hidden ? 'Alpha ẩn' : 'Alpha hiện'} · {scan.complete ? 'Hoàn tất' : 'Chưa đủ'} · {show(scan.pages)} trang {show(scan.error_code ?? scan.reason)}</span>
      })}</div>
      <EvidenceDetails label="Chi tiết độ phủ và xung đột" value={coverage} />
      <h3>Bằng chứng quy tắc</h3>
      <Table caption="Ngân sách, số lượng, tỷ trọng REGULAR/SUPER và nguồn" headers={['Quy tắc', 'Giá trị', 'Nguồn']}>
        {observed.map((rule, index) => <tr key={index}>
          <td>{show(rule.key)}</td><td>{show(rule.value)}</td>
          <td>{show(rule.provenance)}{rule.verified === false && ' · Chưa xác minh'}</td>
        </tr>)}
        {!observed.length && <tr><td colSpan={3}>Chưa có bằng chứng quy tắc. {show(rules.error_code)}</td></tr>}
      </Table>
    </section>
    <Table caption="Toàn bộ alpha trong phạm vi" className="osmosis-snapshot-table"
      headers={['Alpha', 'Loại', 'Nguồn quét', 'Điểm BRAIN', 'COMPENSATED_ALPHA', 'Có thể ghi', 'Nhóm', 'Lý do loại']}>
      {Object.entries(state).map(([id, row]) => {
        const entry = eligibility[id] ?? {}
        const groups = record(entry.groups)
        return <tr key={id}>
          <th scope="row">{id}</th><td>{show(row.type ?? row.alpha_type ?? entry.alpha_type)}</td>
          <td>{show(list(row.hidden_sources).map(hidden => hidden ? 'Ẩn' : 'Hiện'))}</td>
          <td className="osmosis-number">{native(row.osmosis_points, row.points_present === true)}</td>
          <td>{show(entry.compensated_check ?? row.compensated_check)}</td><td>{show(entry.writable ?? row.writable)}</td>
          <td>{show(Object.fromEntries(groupFields.flatMap(key => {
            const value = groups[key] ?? entry[key] ?? row[key]
            return value == null ? [] : [[key, value]]
          })))}</td>
          <td>{show(entry.eligibility_reasons ?? row.eligibility_reasons)}</td>
        </tr>
      })}
    </Table>
  </>
}

function PolicyManager({ scope, onChange }: { scope: string; onChange: (scope: string) => void }) {
  const [policy, setPolicy] = useState<Policy | null>(null)
  const [entryScope, setEntryScope] = useState(scope)
  const [kind, setKind] = useState<Schemas['PolicyEntry']['policy_kind']>('BLACKLIST')
  const [alpha, setAlpha] = useState('')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const query = endpoint + '/policies?' + new URLSearchParams({ scope_key: scope })

  useEffect(() => {
    let current = true
    void request(api.get<Policy>(query)).then(data => {
      if (current) setPolicy(data)
    }).catch(error => {
      if (current) setError(message(error))
    }).finally(() => {
      if (current) setBusy(false)
    })
    return () => { current = false }
  }, [query])

  async function save(scope_key: string, entry: Schemas['PolicyEntry']) {
    setBusy(true)
    setError('')
    try {
      const payload: Schemas['PolicyUpsertRequest'] = { scope_key, entries: [entry] }
      const saved = await request(api.put<Policy>(endpoint + '/policies', payload))
      onChange(scope_key)
      setPolicy(scope_key === scope ? saved : await request(api.get<Policy>(query)))
      return true
    } catch (error) {
      setError(message(error))
      return false
    } finally {
      setBusy(false)
    }
  }

  async function add(event: FormEvent) {
    event.preventDefault()
    if (busy || !alpha.trim()) return
    if (await save(entryScope, { policy_kind: kind, alpha_id: alpha.trim(), reason: reason.trim() || null, active: true })) {
      setAlpha('')
      setReason('')
    }
  }

  const conflicts = new Set([...(policy?.conflicts ?? []), ...(policy?.policy_conflicts ?? [])].map(entry => entry.alpha_id))
  return <section className="osmosis-card" aria-busy={busy}>
    <h2>Chính sách tài khoản · {scope}</h2>
    <form className="osmosis-filters" onSubmit={add}>
      <label>Phạm vi <select value={entryScope} onChange={event => setEntryScope(event.target.value)}>
        <option value={scope}>{scope}</option><option value="*">* (mọi phạm vi)</option>
      </select></label>
      <label>Loại <select value={kind} onChange={event => setKind(event.target.value as typeof kind)}>
        <option>BLACKLIST</option><option>PROTECT</option>
      </select></label>
      <label>Alpha <input required value={alpha} onChange={event => setAlpha(event.target.value)} /></label>
      <label>Lý do <input value={reason} onChange={event => setReason(event.target.value)} /></label>
      <button disabled={busy || !alpha.trim()}>Lưu chính sách</button>
    </form>
    {error && <p role="alert">{error}</p>}
    <Table caption="Chính sách toàn tài khoản và theo phạm vi" className="osmosis-policy-table"
      headers={['Alpha', 'Phạm vi', 'Loại', 'Lý do', 'Trạng thái', 'Thao tác']}>
      {policy?.entries.map(entry => <tr key={entry.id}>
        <th scope="row">{entry.alpha_id}</th><td>{entry.scope_key}</td><td>{entry.policy_kind}</td>
        <td>{show(entry.reason)}</td><td>{entry.active ? 'Đang bật' : 'Đã tắt'}{' '}
          {conflicts.has(entry.alpha_id) && <Badge value="POLICY_CONFLICT">POLICY_CONFLICT · PROTECT ưu tiên</Badge>}
        </td>
        <td><button disabled={busy} onClick={() => void save(entry.scope_key, {
          policy_kind: entry.policy_kind, alpha_id: entry.alpha_id, reason: entry.reason, active: !entry.active,
        })}>{entry.active ? 'Tắt' : 'Bật'}</button></td>
      </tr>)}
      {policy?.entries.length === 0 && <tr><td colSpan={6}>Chưa có chính sách.</td></tr>}
    </Table>
  </section>
}

const planParameters = [
  ['step', 'Bước tái cân bằng', 0.25],
  ['shrinkage', 'Hệ số co rút', 0.25],
  ['mean_median_blend', 'Pha trộn trung bình và trung vị', 0.25],
  ['reserve_share', 'Tỷ trọng dự phòng', 0.20],
] as const
const ruleParameters = [
  ['super_point_share', 'Tỷ trọng điểm SUPER'],
  ['super_max_alpha_count', 'Số alpha SUPER tối đa'],
  ['regular_min_point_share', 'Tỷ trọng điểm REGULAR tối thiểu'],
] as const

function PlanForm({ snapshot, busy, onPreview }: {
  snapshot: Snapshot; busy: boolean; onPreview: (body: Schemas['PlanPreviewRequest']) => void
}) {
  const [method, setMethod] = useState<OsmosisMethod>('equal_weight')
  const [params, setParams] = useState<Evidence>(Object.fromEntries(planParameters.map(([key, , value]) => [key, value])))
  const [fill, setFill] = useState(false)
  const [changes, setChanges] = useState<Evidence>({})
  const [extra, setExtra] = useState('')
  const [source, setSource] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [error, setError] = useState('')
  const observed = new Map(ruleEvidence(snapshot.rules_json).filter(rule => rule.verified !== false).map(rule => [rule.key, rule.value]))

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    setError('')
    const action = (event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'CLEAR' ? 'CLEAR' : 'APPLY'
    try {
      const entries = extra.trim() ? JSON.parse(extra) as unknown : []
      if (!Array.isArray(entries) || entries.some(entry => typeof record(entry).key !== 'string' || !Object.prototype.hasOwnProperty.call(record(entry), 'value'))) {
        throw new Error('Nhập danh sách JSON gồm các mục có key và value.')
      }
      const overrides = [...Object.entries(changes).map(([key, value]) => ({ key, value })), ...entries.map(record)]
      if (overrides.length && (!confirmed || !source.trim())) throw new Error('Điền nguồn và xác nhận các quy tắc điều chỉnh.')
      const config = {
        ...params, fill_to_min_alpha_count: fill,
        rule_overrides: overrides.map(entry => ({ key: entry.key, value: entry.value, confirmed: true, source: source.trim() })),
      }
      onPreview({ scope_key: snapshot.scope_key, snapshot_id: snapshot.id, action, method: action === 'APPLY' ? method : null, config })
    } catch (error) {
      setError(message(error))
    }
  }

  return <form className="osmosis-card" onSubmit={submit}>
    <h2>Lập phương án · {snapshot.scope_key}</h2>
    {snapshot.status === 'PARTIAL' && <p><Badge value="PARTIAL" /> Có thể xem chẩn đoán. Xác nhận ghi điểm bị khóa.</p>}
    <fieldset className="osmosis-method-grid"><legend>Phương pháp</legend>
      {OSMOSIS_METHODS.map(option => <label key={option.id} className="osmosis-method-card">
        <span><input type="radio" name="osmosis-method" checked={method === option.id} onChange={() => setMethod(option.id)} /> {option.label}</span>
        <small>{option.description}</small>
      </label>)}
    </fieldset>
    <div className="osmosis-filters">
      {planParameters.map(([key, label]) => <label key={key}>{label}{' '}
        <input type="number" required min="0" max="1" step="any" value={String(params[key])}
          onChange={event => setParams({ ...params, [key]: event.target.value === '' ? '' : event.target.valueAsNumber })} />
      </label>)}
      <label><input type="checkbox" checked={fill} onChange={event => setFill(event.target.checked)} /> Bổ sung alpha để đạt số lượng tối thiểu</label>
    </div>
    <fieldset className="osmosis-filters"><legend>Quy tắc và điều chỉnh có xác nhận</legend>
      {ruleParameters.map(([key, label]) => {
        const initial = observed.get(key) ?? ruleDefaults[key]
        return <label key={key}>{label}{' '}
          <input type="number" required min="0" max={key === 'super_max_alpha_count' ? undefined : 1}
            step={key === 'super_max_alpha_count' ? 1 : 'any'} value={String(changes[key] ?? initial)}
            onChange={event => {
              const next = { ...changes }
              const value = event.target.value === '' ? '' : event.target.valueAsNumber
              if (value === initial) delete next[key]
              else next[key] = value
              setChanges(next)
              setConfirmed(false)
            }} />
        </label>
      })}
      <label>Quy tắc bổ sung (JSON) <textarea value={extra} placeholder={'[{"key":"min_alphas","value":20}]'}
        onChange={event => { setExtra(event.target.value); setConfirmed(false) }} /></label>
      <label>Nguồn điều chỉnh <input value={source} onChange={event => { setSource(event.target.value); setConfirmed(false) }} /></label>
      <label><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} /> Tôi xác nhận nguồn và giá trị điều chỉnh</label>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    <div className="osmosis-actions">
      <button className="btn" value="APPLY" disabled={busy}>Xem trước phân bổ (APPLY)</button>
      <button value="CLEAR" disabled={busy}>Xem trước xóa điểm (CLEAR)</button>
    </div>
  </form>
}

function Seal({ plan }: { plan: Plan }) {
  return <Facts values={Object.fromEntries(sealFields.map(key => [key, plan[key]]))} />
}

function PlanDiff({ plan }: { plan: Plan }) {
  const changes = list(plan.allocation_json.changes).map(record)
  return <Table caption="Thay đổi chính xác theo alpha" className="osmosis-diff-table" headers={['Alpha', 'Trước', 'Đích']}>
    {changes.map(row => <tr key={show(row.alpha_id)}>
      <th scope="row">{show(row.alpha_id)}</th><td className="numeric">{native(row.before_points)}</td><td className="numeric">{native(row.target_points)}</td>
    </tr>)}
    {!changes.length && <tr><td colSpan={3}>Không có thay đổi điểm trong phương án.</td></tr>}
  </Table>
}

function PlanReport({ plan, onReview }: { plan: Plan; onReview: () => void }) {
  const allocation = plan.allocation_json
  const before = record(allocation.before)
  const target = record(allocation.continuous_target_by_id)
  const projected = record(plan.target_state_json ?? allocation.projected_integer_by_id)
  const ids = [...new Set([...Object.keys(before), ...Object.keys(target), ...Object.keys(projected)])].sort()
  const selection = record(record(allocation.train_evidence).selection)
  const strict = new Set(list(selection.strict_ids))
  const relaxed = new Set(list(selection.relaxed_ids))
  const shortlist = list(allocation.shortlist)
  const postChecks = list(allocation.post_checks)
  return <section className="osmosis-card">
    <h2>Bản xem trước · {plan.action} · {show(plan.method)}</h2>
    <div className="osmosis-actions"><Badge value={plan.status} /><Badge value={plan.feasibility} /></div>
    <Seal plan={plan} />
    <Diagnostics entries={allocation.diagnostics} />
    {plan.action === 'CLEAR' && <Facts values={{
      'Alpha PROTECT giữ nguyên': allocation.protected_ids, 'Tổng điểm giữ lại': allocation.remaining_points_total,
    }} />}
    {plan.action === 'CLEAR' ? <PlanDiff plan={plan} /> :
      <Table caption={'Phân bổ và shortlist · ' + shortlist.length + ' alpha được chọn'} className="osmosis-diff-table"
        headers={['Alpha', 'Tier', 'Trước', 'Đích liên tục', 'Chiếu về điểm nguyên', 'Δ điểm']}>
        {ids.map(id => {
          const from = before[id]
          const to = projected[id]
          const known = (value: unknown) => value === null || typeof value === 'number'
          return <tr key={id}>
            <th scope="row">{id}</th>
            <td>{strict.has(id) ? <Badge value="strict" /> : relaxed.has(id) ? <Badge value="relaxed" /> : '—'}</td>
            <td className="numeric">{native(from)}</td><td className="numeric">{decimal(target[id])}</td><td className="numeric">{native(to)}</td>
            <td className="numeric">{known(from) && known(to) ? decimal(Number(to) - Number(from)) : '—'}</td>
          </tr>
        })}
      </Table>}
    <EvidenceDetails label="Ngân sách REGULAR/SUPER" value={allocation.budget_split} />
    <EvidenceDetails label="Trần tỷ trọng nhóm" value={record(plan.config_json.effective_rules).group_caps} />
    <EvidenceDetails label="Tỷ trọng các nhóm" value={allocation.groups} />
    {plan.action === 'APPLY' && <div><h3>Kiểm tra sau làm tròn</h3>
      {postChecks.length ? <Diagnostics entries={postChecks} /> :
        <p>{plan.status === 'SEALED' ? 'Đạt các kiểm tra điểm nguyên.' : 'Chưa có kết quả kiểm tra điểm nguyên.'}</p>}
    </div>}
    <div><button onClick={onReview}>Mở Áp dụng &amp; đối soát</button></div>
  </section>
}

const comparisonLabels = {
  equal_weight: 'Chia đều lý thuyết',
  feasible_equal_weight: 'Chia đều thỏa ràng buộc',
  current: 'Phân bổ hiện tại',
} as const

function Concentration({ value, label }: { value: Evidence; label: string }) {
  const buckets = record(value.buckets)
  const max = Math.max(1, ...POINT_BUCKETS.map(key => Number(buckets[key] ?? 0)))
  const groups = Object.entries(record(value.groups)).flatMap(([dimension, entries]) =>
    Object.entries(record(entries)).map(([key, detail]) => ({ dimension, key, ...record(detail) })))
  return <section className="osmosis-card">
    <h3>{label}</h3>
    <Facts values={{ HHI: decimal(value.hhi), effective_n: decimal(value.effective_n),
      one_way_points_moved: decimal(value.one_way_points_moved), '0': value.zero_count, null: value.null_count, missing: value.missing_count }} />
    <ul className="osmosis-bucket-grid" aria-label="Phân bố theo điểm">
      {POINT_BUCKETS.map(key => <li key={key} className="osmosis-bucket">
        <span className="osmosis-bucket-track" aria-hidden="true"><span className="osmosis-bucket-bar"
          style={{ '--bucket-height': (Number(buckets[key] ?? 0) * 100 / max) + '%' } as CSSProperties} /></span>
        <span>{key}</span><strong>{show(buckets[key])}</strong>
      </li>)}
    </ul>
    <details><summary>Tỷ trọng nhóm</summary>
      <Table caption={label} headers={['Chiều', 'Nhóm', 'Điểm', 'Tỷ trọng']}>
        {groups.map(group => <tr key={group.dimension + '/' + group.key}>
          <td>{group.dimension}</td><td>{group.key}</td><td className="numeric">{decimal(record(group).points)}</td><td className="numeric">{percent(record(group).share)}</td>
        </tr>)}
      </Table>
    </details>
  </section>
}

function CompareReport({ plan, snapshot }: { plan: Plan | null; snapshot: Snapshot | null }) {
  const report = record(plan?.comparison_report_json)
  const manifest = record(record(report.provenance).manifest ?? plan?.config_json.manifest)
  const comparisons = record(report.comparisons)
  const match = plan?.snapshot_id === snapshot?.id
  const metrics = record(record(report.official_metrics).metrics ?? (match || !plan ? snapshot?.official_metrics_json : null))
  const concentration = record(report.concentration)
  const cells = list(report.sensitivity).map(record)
  const correlation = record(report.correlation_provenance)
  const baselines = Object.entries(comparisonLabels)
  const equivalentEqual = report.feasible_equal_weight == null &&
    Object.keys(record(record(plan?.allocation_json.train_evidence).feasible_equal_target)).length > 0

  return <>
    <section className="osmosis-card">
      <div className="osmosis-actions"><Badge value="historical_pnl_estimate">Ước tính từ PnL lịch sử</Badge>
        {report.exploratory === true && <Badge value="exploratory">Khám phá</Badge>}
      </div>
      <Diagnostics entries={report.exploratory_reasons} />
      <Diagnostics entries={report.blockers} />
      <Diagnostics entries={report.missing_reasons} />
      {!plan?.comparison_report_json && <p>Lập phương án APPLY để xem so sánh PnL.</p>}
      {Object.keys(manifest).length > 0 && <>
        <h2>Cohort và lịch Train/Test 75/25</h2>
        <Facts values={{
          'Cửa sổ PnL': [manifest.window_start, manifest.window_end].map(show).join(' → '),
          'Ngày chung': list(manifest.common_dates).length,
          'Train': show(manifest.n_train) + ' ngày · ' + show(list(manifest.train_dates)[0]) + ' → ' + show(manifest.train_end_date),
          'Test': show(manifest.n_test) + ' ngày · ' + show(list(manifest.test_dates)[0]) + ' → ' + show(list(manifest.test_dates).slice(-1)[0]),
        }} />
        <EvidenceDetails label={'Cohort · ' + list(manifest.cohort_ids).length + ' alpha'} value={manifest.cohort_ids} />
      </>}
    </section>
    {plan?.comparison_report_json && <>
      <div className="osmosis-comparison-grid">{[['proposed', 'Phương án đề xuất'], ...baselines].map(([key, label]) => {
        const equivalent = key === 'feasible_equal_weight' && equivalentEqual
        const portfolio = record(equivalent ? report.equal_weight : report[key])
        const train = record(portfolio.train)
        const test = record(portfolio.test)
        const comparisonKey = key === 'proposed' ? 'current' : equivalent ? 'equal_weight' : key
        const delta = record(comparisons[comparisonKey]).test_sharpe_diff
        return <section key={key} className="osmosis-comparison-card">
          <h3>{label}</h3>
          <Facts values={{ 'Train Sharpe': decimal(train.sharpe), 'Test Sharpe': decimal(test.sharpe),
            [key === 'proposed' ? 'Δ Test Sharpe so với hiện tại' : 'Δ Test Sharpe (đề xuất − đối chiếu)']: decimal(delta) }} />
          {(train.reason || test.reason) ? <p>{show(train.reason ?? test.reason)}</p> : null}
          {equivalent && <p>Cùng trọng số với chia đều lý thuyết.</p>}
          {list(portfolio.cap_violations).length > 0 && <EvidenceDetails label="Vi phạm trần phân bổ" value={portfolio.cap_violations} />}
        </section>
      })}</div>
      <section className="osmosis-bootstrap-card">
        <h2>Paired 5-day Block Bootstrap · Test</h2>
        {baselines.map(([key, label]) => {
          const data = record(record(comparisons[key === 'feasible_equal_weight' && equivalentEqual ? 'equal_weight' : key]).bootstrap)
          if (!Object.keys(data).length) return <p key={key}>{label} · Chưa đủ dữ liệu bootstrap.</p>
          return <div key={key}><h3>{label}</h3>
            <Facts values={{ 'CI 95%': '[' + decimal(data.ci_95_low) + ', ' + decimal(data.ci_95_high) + ']',
              'CI chứa 0': data.ci_contains_zero, positive_diff_rate: percent(data.positive_diff_rate),
              'Mẫu hữu hạn / tổng số': show(data.finite_resamples) + ' / ' + (data.total_resamples ?? '1.000'),
              seed: data.seed, 'Độ dài khối (ngày)': data.block_size }} />
            {data.reason ? <p>{show(data.reason)}</p> : null}
          </div>
        })}
      </section>
      <section className="osmosis-card"><h2>Mức tập trung và phân bố điểm</h2>
        <div className="osmosis-comparison-grid">
          {[['before', 'Hiện tại'], ['target', 'Đích liên tục'], ['projected', 'Điểm nguyên dự kiến']].map(([key, label]) =>
            concentration[key] ? <Concentration key={key} label={label} value={record(concentration[key])} /> : null)}
        </div>
      </section>
      <section className="osmosis-card">
        <h2>Ma trận độ nhạy 3×3</h2>
        <Table caption="Thống kê mô tả theo bước tái cân bằng và hệ số co rút" className="osmosis-sensitivity-table"
          headers={['Bước / co rút', '0%', '25%', '50%']}>
          {[0.10, 0.25, 0.50].map(step => <tr key={step}><th scope="row">{percent(step)}</th>
            {[0, 0.25, 0.50].map(shrinkage => {
              const cell = cells.find(item => item.step === step && item.shrinkage === shrinkage)
              return <td key={shrinkage} data-selected={plan.config_json.step === step && plan.config_json.shrinkage === shrinkage}>
                {cell && <><Badge value={show(cell.feasibility)} /><br />Train {decimal(record(cell.train).sharpe)} · Test {decimal(record(cell.test).sharpe)}
                  <br />HHI {decimal(cell.hhi)} · Điểm dịch chuyển {decimal(cell.one_way_points_moved)}
                  <Diagnostics entries={cell.diagnostics} /></>}
                {!cell && '—'}
              </td>
            })}
          </tr>)}
        </Table>
      </section>
      <section className="osmosis-card"><h2>Nguồn tương quan</h2>
        <Facts values={Object.fromEntries(Object.entries(CORRELATION_SOURCE_LABELS).map(([key, label]) => [label, correlation[key]]))} />
      </section>
    </>}
    <section className="osmosis-card"><h2>Số liệu BRAIN chính thức</h2>
      <Facts values={{ Genius: metrics.genius, 'Daily Osmosis Rank': metrics.daily_osmosis_rank, COP: metrics.cop }} />
      <EvidenceDetails label="Bằng chứng chỉ số BRAIN" value={Object.keys(metrics).length > 0 ? metrics : null} />
    </section>
  </>
}

function JobReport({ job, busy, refresh, recover }: {
  job: Job; busy: boolean; refresh: () => void
  recover: (action: 'reconcile' | 'resume/preview' | 'rollback/preview' | 'release-lock') => void
}) {
  const retryUntil = job.retry_not_before ? Date.parse(job.retry_not_before) : 0
  const waiting = retryUntil > Date.now()
  return <section className="osmosis-card">
    <h2>Tác vụ {job.id}</h2>
    <div className="osmosis-actions"><Badge value={job.status} /> {job.action} · {job.scope_key}</div>
    <Facts values={{ 'Giữ khóa phạm vi': job.holds_scope_lock, 'Đối soát lúc': clock(job.reconciled_at),
      'Thử lại từ': clock(job.retry_not_before), 'Mã lỗi': job.error_code }} />
    {job.error_code && <p>{describeApiError(job.error_code).message} {describeApiError(job.error_code).actionHint}</p>}
    <div className="osmosis-actions">
      <button disabled={busy} onClick={refresh}>Tải lại tác vụ</button>
      <button disabled={busy || waiting || !canReconcileJob(job)} onClick={() => recover('reconcile')}>Đối soát BRAIN (chỉ đọc)</button>
      <button disabled={busy || !canPreviewResume(job)} onClick={() => recover('resume/preview')}>Xem trước Tiếp tục (Resume)</button>
      <button disabled={busy || !canPreviewRollback(job)} onClick={() => recover('rollback/preview')}>Xem trước Khôi phục (Rollback)</button>
      <button disabled={busy || !canReleaseJobLock(job)} onClick={() => recover('release-lock')}>Nhả khóa phạm vi</button>
    </div>
    <Table caption="Đối chiếu toàn phạm vi" className="osmosis-diff-table osmosis-readback-table"
      headers={['Alpha', 'Trước', 'Đích', 'Đọc lại', 'Trạng thái', 'Lý do']}>
      {job.diff.map(row => <tr key={row.alpha_id} data-status={row.status === 'OUTSIDE_JOB' ? 'MISMATCH' : row.status}>
        <th scope="row">{row.alpha_id}</th><td className="numeric">{native(row.before_points, row.before_present)}</td>
        <td className="numeric">{native(row.target_points, row.target_present)}</td><td className="numeric">{native(row.readback_points, row.readback_present)}</td>
        <td><Badge value={row.status}>{row.status === 'OUTSIDE_JOB' ? 'OUTSIDE_JOB · Ngoài tác vụ' : row.status}</Badge></td><td>{show(row.reason)}</td>
      </tr>)}
    </Table>
    <Table caption="Biên nhận ghi điểm theo alpha" className="osmosis-receipt-table"
      headers={['Alpha', 'Trạng thái', 'HTTP', 'Điểm đã gửi', 'Điểm đọc lại', 'Mã lỗi', 'Chờ (giây)']}>
      {job.receipts.map(receipt => <tr key={receipt.id}>
        <th scope="row">{receipt.alpha_id}</th><td><Badge value={receipt.status} /></td><td>{show(receipt.http_status)}</td>
        <td className="numeric">{native(receipt.sent_points, !!receipt.sent_at)}</td>
        <td className="numeric">{native(receipt.readback_points, !!receipt.readback_at && job.readback_state_json?.missing_ids.includes(receipt.alpha_id) !== true)}</td>
        <td>{show(receipt.error_code)}</td><td className="numeric">{show(receipt.retry_after_seconds)}</td>
      </tr>)}
    </Table>
  </section>
}

function History({ account, onPlan, onJob, busy }: {
  account?: string; onPlan: (id: string) => void; onJob: (id: string) => void; busy: boolean
}) {
  const [draft, setDraft] = useState<OsmosisHistoryFilters>({})
  const [filters, setFilters] = useState<OsmosisHistoryFilters>({})
  const [rows, setRows] = useState<HistoryRow[]>([])
  const [cursor, setCursor] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [filterError, setFilterError] = useState('')

  useEffect(() => {
    let current = true
    setLoading(true)
    setRows([])
    setCursor(null)
    setError('')
    void request(api.get<Schemas['HistoryResponse']>(endpoint + '/history?' + buildHistoryQueryParams(filters, { limit: 50 })))
      .then(page => {
        if (!current) return
        setRows(page.items)
        setCursor(page.next_cursor)
      })
      .catch(error => { if (current) setError(message(error)) })
      .finally(() => { if (current) setLoading(false) })
    return () => { current = false }
  }, [filters])

  async function loadMore() {
    if (!cursor || loading) return
    setLoading(true)
    setError('')
    try {
      const page = await request(api.get<Schemas['HistoryResponse']>(endpoint + '/history?' + buildHistoryQueryParams(filters, { cursor, limit: 50 })))
      setRows(previous => [...previous, ...page.items])
      setCursor(page.next_cursor)
    } catch (error) {
      setError(message(error))
    } finally {
      setLoading(false)
    }
  }

  function applyFilters(event: FormEvent) {
    event.preventDefault()
    if (loading) return
    const parsed = normalizeScopeInput(draft.scope_key)
    if (draft.scope_key?.trim() && !parsed.valid) {
      setFilterError(parsed.error)
      return
    }
    if (draft.date_from && draft.date_to && draft.date_from > draft.date_to) {
      setFilterError('Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.')
      return
    }
    setFilterError('')
    setFilters({
      ...draft, scope_key: parsed.scopeKey,
      date_from: draft.date_from ? draft.date_from + 'T00:00:00Z' : null,
      date_to: draft.date_to ? draft.date_to + 'T23:59:59.999999Z' : null,
    })
  }

  return <section className="osmosis-card" aria-busy={loading}>
    <h2>Lịch sử Osmosis</h2>
    <form className="osmosis-filters" onSubmit={applyFilters}>
      <label>Phạm vi <input value={draft.scope_key ?? ''} placeholder="USA/D1"
        onChange={event => setDraft({ ...draft, scope_key: event.target.value })} /></label>
      <label>Phương pháp <select value={draft.method ?? ''} onChange={event => setDraft({ ...draft, method: event.target.value as OsmosisHistoryFilters['method'] })}>
        <option value="">Tất cả</option>{OSMOSIS_METHODS.map(method => <option key={method.id} value={method.id}>{method.label}</option>)}
      </select></label>
      <label>Hành động <select value={draft.action ?? ''} onChange={event => setDraft({ ...draft, action: event.target.value as OsmosisHistoryFilters['action'] })}>
        <option value="">Tất cả</option>{['APPLY', 'CLEAR', 'RESUME', 'ROLLBACK'].map(action => <option key={action}>{action}</option>)}
      </select></label>
      <label>Trạng thái <select value={draft.status ?? ''} onChange={event => setDraft({ ...draft, status: event.target.value as OsmosisHistoryFilters['status'] })}>
        <option value="">Tất cả</option>{historyStatuses.map(status => <option key={status}>{status}</option>)}
      </select></label>
      <label>Từ ngày (UTC) <input type="date" value={draft.date_from ?? ''} onChange={event => setDraft({ ...draft, date_from: event.target.value })} /></label>
      <label>Đến ngày (UTC) <input type="date" value={draft.date_to ?? ''} onChange={event => setDraft({ ...draft, date_to: event.target.value })} /></label>
      <button disabled={loading}>Áp dụng bộ lọc</button>
    </form>
    <div className="osmosis-actions" aria-label="Xuất theo bộ lọc đang áp dụng">
      <a href={buildHistoryExportUrl(filters, 'csv')} download>Tải CSV</a>
      <a href={buildHistoryExportUrl(filters, 'json')} download>Tải JSON</a>
    </div>
    {(filterError || error) && <p role="alert">{filterError || error}</p>}
    {loading && <p role="status">Đang tải lịch sử…</p>}
    <Table caption="Phương án, tác vụ và biên nhận đã lưu"
      headers={['Thời điểm', 'Phạm vi', 'Hành động', 'Phương pháp', 'Trạng thái', 'Alpha', 'Trước', 'Đích', 'Đọc lại', 'Lý do', 'Mở chi tiết']}>
      {rows.map(row => {
        const link = row.alpha_id && (!account || row.account_id === account) ? resolveDossierLink(row) : null
        const verifiedLink = link && new URLSearchParams(link.split('?')[1]).get('alpha') === row.alpha_id ? link : null
        return <tr key={row.id}>
          <td>{clock(row.created_at)}</td><td>{row.scope_key}</td><td>{row.action}</td><td>{show(row.method)}</td>
          <td><Badge value={row.status} /></td><td>{show(row.alpha_id)}</td>
          <td className="numeric">{native(row.before_points, row.before_present)}</td><td className="numeric">{native(row.target_points, row.target_present)}</td>
          <td className="numeric">{native(row.readback_points, row.readback_present)}</td><td>{show(row.reason)}</td>
          <td><div className="osmosis-actions">
            <button disabled={busy} onClick={() => onPlan(row.plan_id)}>Phương án</button>
            {row.job_id && <button disabled={busy} onClick={() => onJob(row.job_id!)}>Tác vụ</button>}
            {verifiedLink && <Link to={verifiedLink}>Chi tiết alpha</Link>}
          </div></td>
        </tr>
      })}
      {!loading && !rows.length && <tr><td colSpan={11}>Chưa có mục lịch sử phù hợp.</td></tr>}
    </Table>
    {cursor && <div><button disabled={loading} onClick={() => void loadMore()}>Tải thêm</button></div>}
  </section>
}

export function OsmosisAllocator() {
  const { s } = useSession()
  const { ctx } = useMarketContext()
  const { state } = useLocation()
  const handoff = state as { osmosis_scope_key?: unknown; osmosis_account?: unknown } | null
  if (handoff && handoff.osmosis_scope_key !== undefined) {
    const key = normalizeScopeInput(handoff.osmosis_scope_key).scopeKey
    if (!key || key !== handoff.osmosis_scope_key || !s.ok || s.state !== 'valid' ||
      !s.user_id || handoff.osmosis_account !== s.user_id.trim() || key.split('/')[0] !== ctx.region.trim().toUpperCase()) {
      return <div className="osmosis review-workspace"><p role="alert">SCOPE_CHANGED · Phạm vi Osmosis cần được xác minh lại.</p>
        <Link to="/osmosis" replace>Mở Osmosis</Link></div>
    }
    return <ScopedAllocator key={key} initialScope={key} />
  }
  return <ScopedAllocator initialScope="USA/D1" />
}

function ScopedAllocator({ initialScope }: { initialScope: string }) {
  const { s } = useSession()
  const [search, setSearch] = useSearchParams()
  const urlJobId = search.get('job')
  const [tab, setTab] = useState<OsmosisTab>(urlJobId ? 'apply' : 'status')
  const tabStrip = useReviewTabStrip(tab)
  const [scope, setScope] = useState(initialScope)
  const normalized = normalizeScopeInput(scope)
  const scopeKey = normalized.scopeKey
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [saved, setSaved] = useState<Schemas['SnapshotSummary'][] | null>(null)
  const [savedId, setSavedId] = useState('')
  const [plan, setPlan] = useState<Plan | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const [jobId, setJobId] = useState(urlJobId ?? '')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [error, setError] = useState('')
  const [review, setReview] = useState<Plan | null>(null)
  const [reviewed, setReviewed] = useState(false)
  const [lock, setLock] = useState<Job | null>(null)
  const [rejectedPlans, setRejectedPlans] = useState<Record<string, string>>({})
  const inFlight = useRef(false)
  const dialog = useRef<HTMLDialogElement>(null)
  const reviewOpener = useRef<HTMLButtonElement>(null)
  const file = useRef<HTMLInputElement>(null)
  const activeSnapshot = snapshot?.scope_key === scopeKey ? snapshot : null
  const activeLockJob = job?.holds_scope_lock && job.scope_key === plan?.scope_key ? job :
    lock?.scope_key === plan?.scope_key && lock?.id !== job?.id ? lock : null
  const rejected = plan ? rejectedPlans[plan.id] : null
  const allowed = canConfirmPlan(plan, { activeLockJob, staleError: rejected })
  const partial = plan?.snapshot_id === snapshot?.id && snapshot?.status === 'PARTIAL'
  const accountMatches = !plan || !s.user_id || plan.account_id === s.user_id
  const available = allowed.allowed && !partial && !rejected && accountMatches && s.ok

  async function run(label: string, work: () => Promise<void>) {
    if (inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setStatus(label)
    setError('')
    try {
      await work()
    } catch (error) {
      setError(message(error))
    } finally {
      inFlight.current = false
      setBusy(false)
      setStatus('')
    }
  }

  function showSnapshot(data: Snapshot) {
    setSnapshot(data)
    setScope(data.scope_key)
    setPlan(null)
    setLock(null)
  }

  function showPlan(data: Plan, next: OsmosisTab) {
    setPlan(data)
    setScope(data.scope_key)
    setTab(next)
  }

  function showJob(data: Job) {
    setJob(data)
    setJobId(data.id)
    setSearch(previous => {
      const next = new URLSearchParams(previous)
      next.set('job', data.id)
      return next
    }, { replace: true })
    setTab('apply')
  }

  useEffect(() => {
    if (!urlJobId || urlJobId === job?.id) return
    let current = true
    void request(api.get<Job>(route('jobs', urlJobId))).then(data => {
      if (current) { setJob(data); setJobId(data.id) }
    }).catch(error => { if (current) setError(message(error)) })
    return () => { current = false }
  }, [urlJobId, job?.id])

  useEffect(() => {
    if (!job || busy || tab !== 'apply' || !activeJobStatuses.includes(job.status)) return
    let current = true
    const timer = window.setTimeout(() => {
      void request(api.get<Job>(route('jobs', job.id)))
        .then(data => { if (current) setJob(data) })
        .catch(error => { if (current) setError(message(error)) })
    }, 2500)
    return () => { current = false; window.clearTimeout(timer) }
  }, [job, busy, tab])

  useEffect(() => {
    if (review && !dialog.current?.open) dialog.current?.showModal()
  }, [review])

  function closeReview() {
    dialog.current?.close()
    setReview(null)
    setReviewed(false)
  }

  function tabKeys(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const count = OSMOSIS_TABS.length
    const nextIndex = { ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count, Home: 0, End: count - 1 }[event.key]
    if (nextIndex === undefined) return
    event.preventDefault()
    const next = OSMOSIS_TABS[nextIndex].id
    setTab(next)
    document.getElementById('osmosis-tab-' + next)?.focus()
  }

  async function importSnapshot(selected: File) {
    await run('Đang nhập ảnh chụp…', async () => {
      const data = JSON.parse(await selected.text()) as unknown
      if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('Ảnh chụp phải là một đối tượng JSON.')
      const { id: _id, created_at: _created, ...payload } = record(data)
      showSnapshot(await request(api.post<Snapshot>(endpoint + '/snapshots/import', payload)))
    })
  }

  function openPlan(id: string) {
    void run('Đang tải phương án…', async () => showPlan(await request(api.get<Plan>(route('plans', id))), 'apply'))
  }

  function openJob(id: string) {
    if (!id.trim()) return
    void run('Đang tải tác vụ…', async () => showJob(await request(api.get<Job>(route('jobs', id.trim())))))
  }

  function prepareReview() {
    if (!plan || !available) return
    void run('Đang kiểm tra khóa phạm vi…', async () => {
      const query = new URLSearchParams({ scope_key: plan.scope_key })
      const { items } = await request(api.get<Schemas['JobListResponse']>(endpoint + '/jobs?' + query))
      const existing = items.find(item => item.plan_id === plan.id)
      if (existing) {
        setRejectedPlans(previous => ({ ...previous, [plan.id]: 'Phương án đã có tác vụ.' }))
        showJob(existing)
        return
      }
      const holding = items.find(item => item.holds_scope_lock) ?? null
      setLock(holding)
      if (job?.id === holding?.id && holding) setJob(holding)
      const eligibility = canConfirmPlan(plan, { activeLockJob: holding })
      if (!eligibility.allowed) throw new Error(eligibility.reasons.join(' '))
      setReviewed(false)
      setReview(plan)
      setTab('apply')
    })
  }

  function confirm() {
    if (!review || review.id !== plan?.id || !dialog.current?.open || !reviewed || !available || inFlight.current) return
    const payload = buildConfirmPayload(review, crypto.randomUUID())
    if (!payload) return
    closeReview()
    void run('Đang gửi xác nhận…', async () => {
      try {
        const result = await request(api.post<Job>(route('plans', review.id) + '/confirm', payload))
        setRejectedPlans(previous => ({ ...previous, [review.id]: 'Phương án đã có tác vụ.' }))
        showJob(result)
      } catch (error) {
        if (error instanceof OsmosisRequestError && error.code === 'SNAPSHOT_CHANGED') {
          setRejectedPlans(previous => ({ ...previous, [review.id]: 'SNAPSHOT_CHANGED' }))
        }
        if (error instanceof OsmosisRequestError && error.ambiguous) {
          setRejectedPlans(previous => ({ ...previous, [review.id]: 'Chưa rõ kết quả xác nhận. Mở tác vụ đã lưu để đối soát.' }))
        }
        throw error
      }
    })
  }

  function recover(action: 'reconcile' | 'resume/preview' | 'rollback/preview' | 'release-lock') {
    if (!job) return
    const endpoint = route('jobs', job.id) + '/' + action
    if (action === 'resume/preview' || action === 'rollback/preview') {
      if (action === 'resume/preview' ? !canPreviewResume(job) : !canPreviewRollback(job)) return
      void run('Đang lập phương án phục hồi…', async () => showPlan(await request(api.post<Plan>(endpoint)), 'apply'))
      return
    }
    if (action === 'reconcile' ? !canReconcileJob(job) : !canReleaseJobLock(job)) return
    void run('Đang cập nhật tác vụ…', async () => showJob(await request(api.post<Job>(endpoint))))
  }

  function invalidatePolicyPlans(changedScope: string) {
    setPlan(current => changedScope === '*' || current?.scope_key === changedScope ? null : current)
  }

  return <div className="osmosis review-workspace">
    <WorkspaceHeading title="Osmosis Allocator"
      description="Xem điểm theo thị trường, đối chiếu bằng chứng và xem trước phương án phân bổ." />
    <div ref={tabStrip} className="review-tabs" role="tablist" aria-label="Osmosis">
      {OSMOSIS_TABS.map(({ id, label }, index) => <button type="button" key={id} id={'osmosis-tab-' + id} role="tab"
        aria-selected={tab === id} aria-controls={'osmosis-panel-' + id} tabIndex={tab === id ? 0 : -1}
        onKeyDown={event => tabKeys(event, index)} onClick={() => setTab(id)}>{label}</button>)}
    </div>
    {status && <p role="status">{status}</p>}
    {error && <p role="alert">{error}</p>}
    {OSMOSIS_TABS.map(({ id }) => <div key={id} className="osmosis-panel" role="tabpanel"
      id={'osmosis-panel-' + id} aria-labelledby={'osmosis-tab-' + id} tabIndex={0} hidden={tab !== id}>
      {id === tab && <>
        {id === 'status' && <>
          <p>Tài khoản BRAIN · {s.display_name || s.user_id || 'Tài khoản đã xác minh'}{s.display_name && s.user_id ? ' · ' + s.user_id : ''}</p>
          <div className="osmosis-actions">
            <label>Phạm vi <input value={scope} placeholder="USA/D1" disabled={busy} aria-invalid={!normalized.valid}
              onChange={event => setScope(event.target.value)} /></label>
            <button className="btn" disabled={busy || !scopeKey} onClick={() => {
              if (!scopeKey) return
              void run('Đang quét BRAIN…', async () => showSnapshot(await request(api.post<Snapshot>(
                endpoint + '/snapshots/capture', { scope_key: scopeKey },
              ))))
            }}>Quét live BRAIN</button>
            <input ref={file} type="file" accept=".json,application/json" hidden onChange={event => {
              const selected = event.target.files?.[0]
              event.target.value = ''
              if (selected) void importSnapshot(selected)
            }} />
            <button disabled={busy} onClick={() => file.current?.click()}>Nhập snapshot JSON (offline)</button>
            <button disabled={busy} onClick={() => void run('Đang tải danh sách ảnh chụp…', async () => {
              const data = await request(api.get<Schemas['SnapshotListResponse']>(endpoint + '/snapshots'))
              setSaved(data.items)
              setSavedId(data.items[0]?.id ?? '')
            })}>Mở ảnh chụp đã lưu</button>
          </div>
          {normalized.error && <p role="alert">{normalized.error}</p>}
          {saved && <div className="osmosis-actions">
            {!saved.length ? <p>Chưa có ảnh chụp đã lưu.</p> : <>
              <label>Ảnh đã lưu <select value={savedId} onChange={event => setSavedId(event.target.value)}>
                {saved.map(item => <option key={item.id} value={item.id}>{item.scope_key} · {clock(item.as_of)} · {item.status} · {item.source}</option>)}
              </select></label>
              <button disabled={busy || !savedId} onClick={() => void run('Đang mở ảnh chụp…', async () =>
                showSnapshot(await request(api.get<Snapshot>(route('snapshots', savedId)))))}>Mở ảnh đã chọn</button>
            </>}
          </div>}
          {activeSnapshot && <SnapshotReport snapshot={activeSnapshot} />}
          {scopeKey && <PolicyManager key={scopeKey} scope={scopeKey} onChange={invalidatePolicyPlans} />}
        </>}
        {id === 'plan' && <>
          {activeSnapshot ? <PlanForm key={activeSnapshot.id} snapshot={activeSnapshot} busy={busy} onPreview={body =>
            void run('Đang lập bản xem trước…', async () => showPlan(
              await request(api.post<Plan>(endpoint + '/plans/preview', body)), 'plan',
            ))} /> : <p>Chọn ảnh chụp trong tab Hiện trạng để lập phương án.</p>}
          {plan && <PlanReport plan={plan} onReview={() => setTab('apply')} />}
        </>}
        {id === 'compare' && <CompareReport plan={plan} snapshot={activeSnapshot} />}
        {id === 'apply' && <>
          {plan ? <section className="osmosis-card">
            <h2>Phương án · {plan.action} · {plan.scope_key} · {show(plan.method)}</h2>
            <div className="osmosis-actions"><Badge value={plan.status} /><Badge value={plan.feasibility} /></div>
            <Seal plan={plan} />
            <PlanDiff plan={plan} />
            {plan.rollback_plan_json && <EvidenceDetails label="Rollback Payload" value={plan.rollback_plan_json} />}
            <Diagnostics entries={plan.allocation_json.diagnostics} />
            {!available && <ul>
              {[...allowed.reasons, ...(partial ? ['Ảnh chụp PARTIAL chặn xác nhận.'] : []),
                ...(rejected && rejected !== 'SNAPSHOT_CHANGED' ? [rejected] : []),
                ...(!accountMatches || !s.ok ? ['Cần phiên BRAIN đã xác minh cho tài khoản của phương án.'] : [])]
                .map(reason => <li key={reason}>{reason}</li>)}
            </ul>}
            <div className="osmosis-actions">
              <button ref={reviewOpener} className="btn" disabled={!available || busy} onClick={prepareReview}>Xem lại và mở xác nhận</button>
              {activeLockJob && activeLockJob.id !== job?.id && <button disabled={busy} onClick={() => openJob(activeLockJob.id)}>Mở tác vụ giữ khóa</button>}
            </div>
          </section> : <p>Mở phương án đã lưu hoặc tạo bản xem trước để xác nhận.</p>}
          <form className="osmosis-actions" onSubmit={event => { event.preventDefault(); openJob(jobId) }}>
            <label>ID tác vụ <input value={jobId} onChange={event => setJobId(event.target.value)} /></label>
            <button disabled={busy || !jobId.trim()}>Mở tác vụ đã lưu</button>
            {plan && <button type="button" disabled={busy} onClick={() => void run('Đang tìm tác vụ…', async () => {
              const query = new URLSearchParams({ scope_key: plan.scope_key })
              const { items } = await request(api.get<Schemas['JobListResponse']>(endpoint + '/jobs?' + query))
              const found = items.find(item => item.plan_id === plan.id)
              if (!found) throw new Error('Chưa tìm thấy tác vụ đã lưu cho phương án này.')
              showJob(found)
            })}>Tìm tác vụ của phương án</button>}
          </form>
          {job && <JobReport job={job} busy={busy} refresh={() => openJob(job.id)} recover={recover} />}
        </>}
        {id === 'history' && <History account={s.user_id} onPlan={openPlan} onJob={openJob} busy={busy} />}
      </>}
    </div>)}
    <dialog ref={dialog} className="osmosis-confirm-dialog review-dialog" aria-labelledby="osmosis-confirm-title"
      onClose={() => {
        setReview(null)
        setReviewed(false)
        if (reviewOpener.current && !reviewOpener.current.disabled) reviewOpener.current.focus()
        else document.getElementById('osmosis-panel-apply')?.focus()
      }} onCancel={event => { event.preventDefault(); closeReview() }}>
      {review && <>
        <h2 id="osmosis-confirm-title">Xác nhận ghi điểm BRAIN</h2>
        <div className="review-dialog-body">
          <p>{review.account_id} · {review.scope_key} · {review.action} · {show(review.method)}</p>
          <Seal plan={review} />
          <PlanDiff plan={review} />
        </div>
        <div className="osmosis-confirm-actions">
          <label><input type="checkbox" checked={reviewed} onChange={event => setReviewed(event.target.checked)} />
            {' '}Tôi đã đối chiếu cả ba mã băm và các thay đổi điểm.</label>
          <div className="osmosis-actions">
            <button autoFocus onClick={closeReview}>Hủy</button>
            <button className="btn danger" disabled={!reviewed || !available || busy} onClick={confirm}>Xác nhận ghi điểm</button>
          </div>
        </div>
      </>}
    </dialog>
  </div>
}
