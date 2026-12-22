import { ReviewTableRegion } from '../ReviewWorkspace'
import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { api } from '../../lib/api'
import type { ApiResult } from '../../lib/api'
import type { Schemas } from '../../lib/api.generated'
import { formText, onForm } from '../quality_guards/QualityGuardsShared'
import { path, query, record } from '../submission_hub/HubShared'
import {
  confirmationIssues, describeRescueStatus, executionAvailability, isUnexpired, rescueScopeKey, verifiedRescueLink,
} from './rescueTunerModel.mjs'
import type { RescueScope } from './rescueTunerModel.mjs'
import './rescueTuner.css'

export { formText, onForm, path, query }
export type Schema<K extends keyof Schemas> = Schemas[K]
export type CandidateRef = Schema<'Handoff'>['candidate_ref']
export type HandoffEvent = Schema<'app__modules__rescue_tuner__contracts__HistoryEvent'>
export type VerifiedScope = RescueScope & { account: string; verified: true }

const apiRoot = '/rescue-tuner'

export class RescueError extends Error {
  constructor(readonly status: number | undefined, error: unknown) {
    const { code, message, details } = record(error)
    const revision = record(details).current_revision
    super([
      code, typeof message === 'string' ? message : typeof error === 'string' ? error : 'Yêu cầu thất bại.',
      typeof revision === 'number' ? 'Revision hiện tại ' + revision + '. Tải lại bản đã lưu trước khi thử lại.' : null,
    ].filter(Boolean).join(' · '))
  }
}

function checked<T>(response: ApiResult<T>): T {
  if (response.error) throw new RescueError(response.httpStatus, response.error)
  return response
}

export async function postRescue<T>(url: string, body: object): Promise<T> {
  return checked(await api.post<T>(apiRoot + url, body))
}

export async function getRescue<T>(url: string): Promise<T> {
  return checked(await api.get<T>(apiRoot + url))
}

export type CommandBody = { region: string; expected_revision: number }
export function command(scope: VerifiedScope, revision = 0): CommandBody {
  return { region: scope.region, expected_revision: revision }
}

export function useRescueAction() {
  const running = useRef(false)
  const replay = useRef<{ key: string; id: string }>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [repeat, setRepeat] = useState<(() => void) | null>(null)

  async function send<T>(url: string, body: CommandBody & object) {
    const key = JSON.stringify([url, body])
    if (replay.current && replay.current.key !== key) throw new Error('Hãy kiểm tra lại yêu cầu đang chờ xác minh.')
    const id = replay.current?.id ?? crypto.randomUUID()
    try {
      const result = await postRescue<T>(url, { ...body, request_id: id })
      replay.current = undefined
      return result
    } catch (failure) {
      replay.current = failure instanceof RescueError && (!failure.status || failure.status >= 500) ? { key, id } : undefined
      throw failure
    }
  }

  async function perform(operation: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    setRepeat(null)
    try {
      await operation()
    } catch (failure) {
      setError(failure)
      if (replay.current) setRepeat(() => () => { void perform(operation) })
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return {
    run: (operation: () => Promise<void>) => replay.current ? undefined : perform(operation),
    send, busy, error, repeat, locked: busy || repeat !== null,
  }
}

export function useRescueQuery<T>(url: string | null) {
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<{ url: string; version: number; data?: T; error?: unknown }>()
  const reload = useCallback(() => setVersion(value => value + 1), [])
  useEffect(() => {
    if (!url) return
    let current = true
    void getRescue<T>(url).then(
      data => { if (current) setResult({ url, version, data }) },
      error => { if (current) setResult({ url, version, error }) },
    )
    return () => { current = false }
  }, [url, version])
  const matching = result?.url === url ? result : undefined
  return {
    data: matching?.data, error: matching?.error,
    loading: Boolean(url && matching?.version !== version), reload,
  }
}

export function ScopeBoundary({ scope, children }: {
  scope: RescueScope; children: (scope: VerifiedScope) => ReactNode
}) {
  if (!scope.verified || !scope.account?.trim() || !/^[A-Z]{2,12}$/.test(scope.region)) {
    return <section className="rescue-tuner review-workspace"><State kind="BLOCKED">Cần xác minh tài khoản và region.</State></section>
  }
  const verified = { ...scope, account: scope.account, verified: true } as const
  return <section className="rescue-tuner review-workspace" key={rescueScopeKey(verified)}>{children(verified)}</section>
}

export { formatEvidenceValue as value } from '../quality_guards/qualityGuardsModel.mjs'
import { formatEvidenceValue } from '../quality_guards/qualityGuardsModel.mjs'

export function Badge({ status }: { status?: string | null }) {
  const { label, tone } = describeRescueStatus(status)
  return <span className="rt-badge review-badge" data-tone={tone}>{label}</span>
}

export function State({ kind, children }: {
  kind: 'LOADING' | 'EMPTY' | 'INCOMPLETE' | 'EXPIRED' | 'BLOCKED' | 'ERROR'; children?: ReactNode
}) {
  return <div className="rt-state" data-state={kind} role={kind === 'ERROR' ? 'alert' : 'status'}>
    <Badge status={kind} /> {children}
  </div>
}

export function Feedback({ loading, error, reload, repeat }: {
  loading?: boolean; error?: unknown; reload?: () => void; repeat?: (() => void) | null
}) {
  if (loading) return <State kind="LOADING" />
  return error ? <State kind="ERROR">
    {error instanceof Error ? error.message : 'Yêu cầu thất bại.'}
    {reload && <button type="button" onClick={reload}>Tải lại</button>}
    {repeat && <button type="button" onClick={repeat}>Kiểm tra lại cùng request ID</button>}
  </State> : null
}

export function Facts({ values }: { values: Record<string, unknown> }) {
  return <dl className="rt-facts">{Object.entries(values).map(([label, entry]) =>
    <Fragment key={label}><dt>{label}</dt><dd>{formatEvidenceValue(entry)}</dd></Fragment>)}</dl>
}

export function Details({ label, data }: { label: string; data: unknown }) {
  return <details><summary>{label}</summary>
    {data == null ? <p>Chưa có bằng chứng.</p> : <pre>{JSON.stringify(data, null, 2)}</pre>}
  </details>
}

export function Reasons({ items }: { items: readonly string[] }) {
  return items.length > 0 ? <ul>{items.map((reason, i) => <li key={i}>{reason}</li>)}</ul> : null
}

export function Table({ caption, headers, children }: { caption: string; headers: string[]; children: ReactNode }) {
  return <ReviewTableRegion caption={caption}><table>
    <caption>{caption}</caption>
    <thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></ReviewTableRegion>
}

export function Coverage({ coverage }: { coverage: Schema<'Coverage'> }) {
  return <div>
    <p>Đã xác minh {coverage.verified} / {coverage.expected} · Thiếu {coverage.missing}</p>
    {coverage.period && <p>Kỳ bằng chứng [{coverage.period.join(', ')})</p>}
    <Reasons items={coverage.reasons} />
    {coverage.source_ids.length > 0 && <Details label="Tham chiếu nguồn" data={coverage.source_ids} />}
  </div>
}

export function Preflight({ basis }: { basis?: Schema<'PreflightBasis'> | null }) {
  if (!basis) return <p>Preflight 025 · <Badge status="MISSING" /></p>
  return <div>
    <p>Preflight 025 · <Badge status={basis.status} /> · {basis.blocking_checks_complete ? 'Đã đối chiếu các bước chặn' : 'Thiếu bước chặn bắt buộc'}</p>
    <Reasons items={basis.reasons.map(reason => reason.code + ' · ' + reason.message)} />
    <Reasons items={basis.warnings.map(warning => warning.id + ' · ' + warning.text)} />
  </div>
}

export function VerifiedLinks({ links, alphaId }: { links: Schema<'Links'>; alphaId?: string | null }) {
  const dossier = verifiedRescueLink(links.dossier_url, 'dossier', alphaId)
  const staging = verifiedRescueLink(links.staging_url, 'staging')
  const preflight = verifiedRescueLink(links.preflight_url, 'preflight')
  if (!dossier && !staging && !preflight) return null
  return <div className="rt-actions">
    {dossier && <a href={dossier}>Chi tiết alpha</a>}
    {staging && <a href={staging}>Staging</a>}
    {preflight && <a href={preflight}>Preflight</a>}
  </div>
}

export function HandoffButton({ scope, body, children }: {
  scope: VerifiedScope
  body: Omit<Schema<'Handoff'>, 'request_id' | 'region'>
  children: ReactNode
}) {
  const action = useRescueAction()
  const [handoff, setHandoff] = useState<HandoffEvent>()
  return <div className="rt-stack">
    <div><button type="button" disabled={action.locked || Boolean(handoff)} onClick={() => void action.run(async () => {
      setHandoff(await action.send<HandoffEvent>('/handoffs', { ...body, region: scope.region }))
    })}>{children}</button></div>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    {handoff && <div role="status"><Badge status={handoff.status} /> {handoff.reason}
      <VerifiedLinks links={handoff} alphaId={handoff.alpha_id} />
    </div>}
  </div>
}

export function CandidateFields() {
  return <>
    <label>Nguồn ứng viên<select name="candidateKind">
      <option value="ALPHA">Alpha đã xác minh</option>
      <option value="CLINIC_PROPOSAL">Đề xuất Clinic</option>
      <option value="COMBO_CHILD">Tổ hợp đã chọn</option>
      <option value="SETTINGS_RESULT">Kết quả tối ưu settings</option>
    </select></label>
    <label>ID nguồn<input name="candidateSource" required /></label>
    <label>ID ứng viên con (đối với Clinic, Combo, Settings)<input name="candidateId" /></label>
  </>
}

export function candidateFromForm(data: FormData): CandidateRef {
  const kind = formText(data, 'candidateKind')
  const id = formText(data, 'candidateSource')
  const candidate_id = formText(data, 'candidateId')
  if (id && kind === 'ALPHA') return { kind, id }
  if (id && candidate_id && (kind === 'CLINIC_PROPOSAL' || kind === 'COMBO_CHILD' || kind === 'SETTINGS_RESULT')) {
    return { kind, id, candidate_id }
  }
  throw new Error('Nhập tham chiếu ứng viên và ID con tương ứng.')
}

export function PeriodFields({ name, label }: { name: string; label: string }) {
  return <fieldset className="rt-form rt-span"><legend>{label}</legend>
    <label>Từ (giờ địa phương)<input name={name + 'From'} type="datetime-local" step="1" required /></label>
    <label>Đến, không gồm mốc này<input name={name + 'To'} type="datetime-local" step="1" required /></label>
    <label>Tham chiếu lịch đã xác minh<input name={name + 'Calendar'} required /></label>
  </fieldset>
}

export function periodFromForm(data: FormData, name: string): Schema<'Period'> {
  const start = new Date(formText(data, name + 'From'))
  const end = new Date(formText(data, name + 'To'))
  const calendar_ref = formText(data, name + 'Calendar')
  if (!Number.isFinite(+start) || !Number.isFinite(+end) || start >= end || !calendar_ref) {
    throw new Error('Nhập kỳ có hai mốc hợp lệ và tham chiếu lịch.')
  }
  const utc = (date: Date) => date.toISOString().replace('Z', '000Z')
  return { from: utc(start), to: utc(end), calendar_ref }
}

export function optionalCount(data: FormData, name: string): number | undefined {
  const input = formText(data, name)
  if (!input) return undefined
  const number = Number(input)
  if (!/^\d+$/.test(input) || !Number.isSafeInteger(number)) throw new Error('Nhập số nguyên không âm.')
  return number
}

export function SavedResource<T extends { id: string; created_at: string; status: string }>({
  list, label, selected, open, disabled,
}: {
  list: ReturnType<typeof useRescueQuery<{ items: T[] }>>
  label: string; selected: string; open: (id: string) => void; disabled?: boolean
}) {
  return <div className="rt-stack">
    <Feedback {...list} />
    {list.data?.items.length === 0 && !selected && <State kind="EMPTY">Chưa có bản đã lưu.</State>}
    <div className="rt-actions">
      <label>{label}<select value={selected} disabled={disabled} onChange={event => open(event.target.value)}>
        <option value="">Chọn bản đã lưu</option>
        {selected && !list.data?.items.some(item => item.id === selected) && <option value={selected}>{selected}</option>}
        {list.data?.items.map(item => <option key={item.id} value={item.id}>
          {item.created_at} · {item.status} · {item.id}
        </option>)}
      </select></label>
      <button type="button" disabled={disabled} onClick={list.reload}>Tải danh sách</button>
    </div>
  </div>
}

type Lifecycle = Schema<'SettingsStudy'> | Schema<'RobustnessAudit'>
type Preview = Schema<'SettingsPreview'> | Schema<'RobustnessPreview'>

export function useExpiry(expiresAt?: string | null) {
  const [tick, setTick] = useState(0)
  useEffect(() => {
    const left = expiresAt ? Date.parse(expiresAt) - Date.now() : 0
    if (left <= 0 || !Number.isFinite(left)) return
    const timer = window.setTimeout(() => setTick(value => value + 1), Math.min(left + 1, 2_147_483_647))
    return () => window.clearTimeout(timer)
  }, [expiresAt, tick])
  return isUnexpired(expiresAt)
}

export function useLifecycle<T extends Lifecycle>(resource: string, scope: VerifiedScope) {
  const [selected, setSelected] = useState('')
  const [receipt, setReceipt] = useState<Schema<'StepReceipt'>>()
  const url = selected ? path(resource, selected) : null
  const detail = useRescueQuery<T>(url ? query(url, { region: scope.region }) : null)
  const subject = detail.data
  const confirmed = useExpiry(subject?.confirmation?.expires_at)
  const newReceipt = receipt?.subject_id === selected && (subject?.revision ?? 0) < receipt.admitted_revision
  const waiting = detail.loading || newReceipt
  const active = confirmed && ['ADMITTED', 'RUNNING'].some(status => subject?.step?.status === status)
  const { reload } = detail
  useEffect(() => {
    if ((!active && !newReceipt) || detail.loading || detail.error) return
    const timer = window.setTimeout(reload, 1500)
    return () => window.clearTimeout(timer)
  }, [active, newReceipt, detail.loading, detail.error, reload])
  function open(id: string) {
    setSelected(id)
    setReceipt(undefined)
    if (id && id === selected) reload()
  }
  return {
    selected, open, url, subject, detail, waiting: waiting || Boolean(detail.error),
    accept: (saved: Schema<'StepReceipt'>) => { setReceipt(saved); reload() },
  }
}

export function FrozenExpression({ plan }: { plan: Preview | Lifecycle }) {
  return <div className="rt-stack">
    <h3>Biểu thức đã khóa</h3><pre className="rt-expression">{plan.expression}</pre>
    <Facts values={{ 'Dấu vân tay': plan.fingerprint, 'Bản xem trước': plan.preview_id, 'Hash': plan.preview_hash }} />
    <Details label="Settings đã khóa" data={plan.base_settings} />
  </div>
}

export function PreviewCost({ preview }: { preview: Preview }) {
  return <div className="rt-stack">
    <Facts values={{
      'Lượt dùng lại': preview.reuse_count,
      'Lượt mới cần': preview.required_new_sends ?? 'Thích nghi theo TPE',
      ...('max_new_sends' in preview ? { 'Lượt mới tối đa': preview.max_new_sends } : { 'Lượt tối đa mỗi bước': preview.batch_limit }),
      'Trần gửi gồm thử lại': preview.send_cap,
      'Thao tác được phép': preview.allowed_operations.join(', ') || 'Chưa có thao tác',
      'Revision chính sách': preview.policy_revision,
    }} />
    {preview.blockers.length > 0 && <State kind="BLOCKED"><Reasons items={preview.blockers} /></State>}
    {preview.warnings.length > 0 && <div><strong>Cảnh báo Preflight</strong>
      <Reasons items={preview.warnings.map(warning => warning.id + ' · ' + warning.text)} />
    </div>}
  </div>
}

export function Approval({ scope, preview, subject, disabled, onConfirm }: {
  scope: VerifiedScope; preview: Preview; subject: Lifecycle; disabled: boolean
  onConfirm: (cap: number, warnings: string[]) => void
}) {
  const [cap, setCap] = useState(String(preview.send_cap))
  const [warnings, setWarnings] = useState<string[]>([])
  const [approved, setApproved] = useState(false)
  const parsedCap = cap === '' ? NaN : Number(cap)
  const issues = confirmationIssues(preview, parsedCap, warnings, subject.budget.used)
  return <fieldset className="rt-card" disabled={disabled}>
    <legend>Xác nhận chi phí và phạm vi</legend>
    <p>{scope.account} · {scope.region} · Revision {subject.revision} · Đã dùng {subject.budget.used} lượt</p>
    <label>Trần gửi được duyệt<input type="number" min={subject.budget.used} max={preview.send_cap} step={1}
      value={cap} onChange={event => { setCap(event.target.value); setApproved(false) }} /></label>
    {preview.allowed_operations.includes('SIMULATE') && preview.warnings.map(warning =>
      <label className="rt-check" key={warning.id}>
        <input type="checkbox" checked={warnings.includes(warning.id)} onChange={event => {
          setApproved(false)
          setWarnings(event.target.checked ? [...warnings, warning.id] : warnings.filter(id => id !== warning.id))
        }} />
        {warning.id} · {warning.text}
      </label>)}
    <label className="rt-check"><input type="checkbox" checked={approved} onChange={event => setApproved(event.target.checked)} />
      Tôi duyệt biểu thức, settings, kế hoạch, phạm vi và trần lượt đã hiển thị.
    </label>
    <Reasons items={issues} />
    <div><button type="button" disabled={!approved || issues.length > 0} onClick={() => onConfirm(parsedCap, warnings)}>Confirm</button></div>
  </fieldset>
}

export function ExecutionProgress({ subject }: { subject: Lifecycle }) {
  const confirmation = subject.confirmation
  const current = useExpiry(confirmation?.expires_at)
  return <div className="rt-stack">
    <p><Badge status={subject.status} /> · Revision {subject.revision} · {subject.id}</p>
    <Facts values={{
      'Đã dùng / trần': subject.budget.used + ' / ' + subject.budget.cap,
      'Lượt còn lại': subject.budget.remaining,
      'Xác nhận hết hạn lúc': confirmation?.expires_at,
      'Hoạt động đã duyệt': confirmation?.allowed_operations.join(', '),
    }} />
    {confirmation && !current && !['SEALED', 'CANCELLED'].includes(subject.status) && <State kind="EXPIRED">Cần xác nhận mới.</State>}
    <ul className="rt-steps">{Object.entries(subject.progress).map(([status, amount]) =>
      <li key={status}><Badge status={status} /> <strong>{amount}</strong></li>)}</ul>
    {subject.step && <p>Bước {subject.step.mode} · <Badge status={subject.step.status} />
      {' · '}{subject.step.planned_item_ids.join(', ')}{subject.step.reason && ' · ' + subject.step.reason}
    </p>}
    <Reasons items={subject.reasons} />
  </div>
}

export function ExecutionControls({ subject, disabled, canReuse, onRefresh, onStep, reload }: {
  subject: Lifecycle; disabled: boolean; canReuse?: boolean; onRefresh: () => void; reload: () => void
  onStep: (mode: Schema<'RunStep'>['mode']) => void
}) {
  useExpiry(subject.confirmation?.expires_at)
  const allowed = executionAvailability(subject, canReuse)
  return <div className="rt-actions">
    <button type="button" disabled={disabled || !allowed.refresh} onClick={onRefresh}>Làm mới bản xem trước</button>
    <button type="button" disabled={disabled || !allowed.next} onClick={() => onStep('NEXT')}>Run Step</button>
    <button type="button" disabled={disabled || !allowed.reconcile} onClick={() => onStep('RECONCILE')}>Reconcile</button>
    <button type="button" onClick={reload}>Tải trạng thái</button>
  </div>
}

export function CloseExecution({ disabled, study, onClose }: {
  disabled: boolean; study?: boolean; onClose: (reason: string, action: Schema<'CloseStudy'>['action']) => void
}) {
  return <form onSubmit={onForm(data => {
    const reason = formText(data, 'reason')
    if (reason) onClose(reason, formText(data, 'disposition') === 'CANCEL' ? 'CANCEL' : 'SEAL')
  })}>
    <fieldset className="rt-actions" disabled={disabled}>
      <legend>Kết thúc</legend>
      {study && <label>Kết thúc nghiên cứu<select name="disposition">
        <option value="SEAL">Chốt</option><option value="CANCEL">Hủy</option>
      </select></label>}
      <label>Lý do<input name="reason" required pattern={String.raw`.*\S.*`} /></label>
      <button>Close</button>
    </fieldset>
  </form>
}
