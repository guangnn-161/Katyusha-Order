import { useState } from 'react'
import {
  Approval, Badge, CandidateFields, CloseExecution, Details, ExecutionControls, ExecutionProgress, Facts, Feedback,
  FrozenExpression, PeriodFields, Preflight, PreviewCost, Reasons, SavedResource, State, Table, VerifiedLinks,
  candidateFromForm, command, formText, onForm, optionalCount, periodFromForm, query, useExpiry, useLifecycle,
  useRescueAction, useRescueQuery, value,
} from './RescueTunerShared'
import type { HandoffEvent, Schema, VerifiedScope } from './RescueTunerShared'
import { executionAvailability, isRetryableItem, isValidRationale } from './rescueTunerModel.mjs'

const resource = '/robustness/audits'
const previewRoute = '/robustness/params'
const batchLimit = 8
type Audit = Schema<'RobustnessAudit'>
type Preview = Schema<'RobustnessPreview'>
type PreviewInput = Omit<Schema<'RobustnessPreviewRequest'>, 'request_id' | 'rationales'>
type SavedPreview = { plan: Preview; auditId?: string; revision?: number }

export function RobustnessView({ scope }: { scope: VerifiedScope }) {
  const [preview, setPreview] = useState<SavedPreview>()
  const [input, setInput] = useState<PreviewInput>()
  const [rationales, setRationales] = useState<Record<string, string>>({})
  const [validated, setValidated] = useState(false)
  const action = useRescueAction()
  const list = useRescueQuery<Schema<'ResourcePage_AuditSummary_'>>(query(resource, { region: scope.region }))
  const lifecycle = useLifecycle<Audit>(resource, scope)
  const { subject, url, waiting, detail } = lifecycle
  const plan = preview?.plan
  const availability = subject && executionAvailability(subject)
  const disabled = action.locked || waiting
  const required = plan?.parameters.filter(parameter => parameter.rationale_required) ?? []
  const allValid = required.every(parameter => isValidRationale(rationales[parameter.id]))

  function requestPreview(data: FormData) {
    return action.run(async () => {
      const body: PreviewInput = {
        ...command(scope), candidate_ref: candidateFromForm(data),
        holdout_period: periodFromForm(data, 'holdout'), allow_none: data.has('allowNone'),
        seed: optionalCount(data, 'seed'), send_cap: optionalCount(data, 'cap'),
      }
      const saved = await action.send<Preview>(previewRoute, body)
      lifecycle.open('')
      setInput(body)
      setRationales({})
      setValidated(saved.rationale_validation.valid)
      setPreview({ plan: saved })
    })
  }

  function validateRationales() {
    if (!input || !plan || !allValid) return
    const body: Omit<Schema<'RobustnessPreviewRequest'>, 'request_id'> = { ...input, rationales }
    return action.run(async () => {
      const saved = await action.send<Preview>(previewRoute, body)
      setPreview({ plan: saved })
      if (saved.fingerprint !== plan.fingerprint) {
        setRationales({})
        setValidated(false)
        throw new Error('Dấu vân tay đã đổi. Nhập lại lý do cho các vị trí hiện tại.')
      }
      setValidated(saved.rationale_validation.valid)
    })
  }

  function create() {
    if (!plan || preview?.auditId || !validated || !allValid || !plan.can_confirm) return
    return action.run(async () => {
      const body: Omit<Schema<'CreateAudit'>, 'request_id'> = {
        ...command(scope), preview_id: plan.preview_id, preview_hash: plan.preview_hash, rationales,
      }
      const saved = await action.send<Audit>(resource, body)
      setPreview({ plan, auditId: saved.id, revision: saved.revision })
      lifecycle.open(saved.id)
      list.reload()
    })
  }

  function refreshPreview() {
    if (!subject) return
    return action.run(async () => {
      const body: Omit<Schema<'RefreshAudit'>, 'request_id'> = { ...command(scope, subject.revision), audit_id: subject.id }
      const saved = await action.send<Preview>(previewRoute, body)
      setPreview({ plan: saved, auditId: subject.id, revision: saved.subject_revision })
      detail.reload()
    })
  }

  function confirm(cap: number, warnings: string[]) {
    if (!subject || !url || !plan || preview.revision !== subject.revision) return
    return action.run(async () => {
      const body: Omit<Schema<'Confirm'>, 'request_id'> = {
        ...command(scope, subject.revision), preview_id: plan.preview_id, preview_hash: plan.preview_hash,
        approved_send_cap: cap, acknowledged_warning_ids: warnings,
      }
      await action.send<Audit>(url + '/confirm', body)
      detail.reload()
      list.reload()
    })
  }

  function runStep(mode: Schema<'RunStep'>['mode'] | 'RETRY', variant?: Schema<'Variant'>) {
    if (!subject?.confirmation || !url) return
    const base = { ...command(scope, subject.revision), confirmation_id: subject.confirmation.confirmation_id }
    let body: Omit<Schema<'RunStep'>, 'request_id'> | Omit<Schema<'RetryAuditStep'>, 'request_id'>
    if (mode === 'RETRY') {
      if (!availability?.retry || !variant?.variant_id || !isRetryableItem(variant.state, variant.attempts)) return
      body = { ...base, mode, variant_ids: [variant.variant_id] }
    } else {
      body = { ...base, mode }
    }
    return action.run(async () => lifecycle.accept(await action.send<Schema<'StepReceipt'>>(url + '/run-step', body)))
  }

  function close(reason: string) {
    if (!subject || !url || !availability?.close) return
    return action.run(async () => {
      const body: Omit<Schema<'CloseAudit'>, 'request_id'> = { ...command(scope, subject.revision), reason }
      await action.send<Audit>(url + '/close', body)
      detail.reload()
      list.reload()
    })
  }

  return <>
    <h2>Kiểm định độ bền</h2>
    <form onSubmit={onForm(requestPreview)}>
      <fieldset className="rt-form" disabled={action.locked}>
        <legend>Bản xem trước kiểm định</legend>
        <CandidateFields />
        <label>Seed<input name="seed" type="number" min={0} max={2147483647} /></label>
        <label>Trần lượt gửi<input name="cap" type="number" min={0} /></label>
        <label className="rt-check"><input type="checkbox" name="allowNone" />Cho phép neutralization NONE khi được hỗ trợ</label>
        <PeriodFields name="holdout" label="Kỳ holdout" />
        <div><button>Xem trước tham số</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    <SavedResource list={list} selected={lifecycle.selected} disabled={action.locked} label="Kiểm định đã lưu"
      open={id => { setPreview(undefined); setInput(undefined); setRationales({}); setValidated(false); lifecycle.open(id) }} />
    <Feedback {...detail} />
    {plan && <section className="rt-card">
      <FrozenExpression plan={plan} />
      <Facts values={{ 'Kỳ holdout': plan.holdout_period, Seed: plan.seed, 'Lượt tối đa mỗi bước': plan.batch_limit }} />
      <ParameterRationales preview={plan} rationales={preview.auditId ? subject?.rationales ?? rationales : rationales}
        readOnly={Boolean(preview.auditId)} disabled={action.locked}
        update={(id, text) => { setRationales(current => ({ ...current, [id]: text })); setValidated(false) }} />
      <VariantTable variants={plan.variants} obligations={plan.obligations} />
      <PreviewCost preview={plan} />
      {!preview.auditId && <div className="rt-actions">
        <button type="button" disabled={action.locked || !allValid || validated}
          onClick={() => void validateRationales()}>Kiểm tra lý do và cập nhật chi phí</button>
        <button type="button" disabled={action.locked || !allValid || !validated || !plan.can_confirm}
          onClick={() => void create()}>Lưu bản nháp</button>
      </div>}
    </section>}
    {subject && <section className="rt-card">
      {!plan && <><FrozenExpression plan={subject} /><Details label="Lý do đã khóa theo vị trí" data={subject.rationales} /></>}
      <p>Mỗi bước tối đa {batchLimit} lượt mới.</p>
      <ExecutionProgress subject={subject} />
      <ExecutionControls subject={subject} disabled={disabled}
        onRefresh={() => void refreshPreview()} onStep={step => void runStep(step)} reload={detail.reload} />
      {plan && preview.auditId === subject.id && preview.revision === subject.revision &&
        plan.preview_hash === subject.preview_hash && availability?.refresh &&
        <Approval key={subject.preview_id + ':' + subject.revision} scope={scope} preview={plan} subject={subject}
          disabled={disabled} onConfirm={(cap, warnings) => void confirm(cap, warnings)} />}
      {availability?.close && <CloseExecution key={subject.id} disabled={disabled} onClose={reason => void close(reason)} />}
      <VariantTable variants={subject.variants} obligations={subject.obligations} live
        retry={variant => void runStep('RETRY', variant)} canRetry={!disabled && Boolean(availability?.retry)} />
      <AuditReport key={subject.id} scope={scope} audit={subject}
        initialAlpha={input?.candidate_ref.kind === 'ALPHA' ? input.candidate_ref.id : ''} />
    </section>}
  </>
}

function ParameterRationales({ preview, rationales, readOnly, disabled, update }: {
  preview: Preview; rationales: Readonly<Record<string, string>>; readOnly: boolean; disabled: boolean
  update: (id: string, text: string) => void
}) {
  return <fieldset className="rt-stack" disabled={disabled}>
    <legend>Lý do cho từng vị trí tham số</legend>
    <p>Mỗi lý do bắt buộc cần ít nhất 15 ký tự ngoài khoảng trắng.</p>
    {preview.parameters.map(parameter => {
      const rationale = rationales[parameter.id] ?? ''
      const invalid = parameter.rationale_required && !isValidRationale(rationale)
      return <div className="rt-card" key={parameter.id}>
        <label>
          {parameter.id} · {parameter.role} · {value(parameter.original_value)}
          {parameter.token_start === null ? ' · Settings' : ' · Vị trí [' + parameter.token_start + ', ' + parameter.token_end + ')'}
          {parameter.rationale_required && <textarea value={rationale} aria-invalid={invalid} rows={2} readOnly={readOnly}
            onChange={event => update(parameter.id, event.target.value)} />}
        </label>
        {invalid && <State kind="INCOMPLETE">{rationale ? 'Lý do dưới 15 ký tự.' : 'Cần lý do cho vị trí này.'}</State>}
        {parameter.reason && <p>{parameter.reason}</p>}
        <Facts values={{ 'Miền': parameter.domain }} />
      </div>
    })}
  </fieldset>
}

function VariantTable({ variants, obligations, live, canRetry, retry }: {
  variants: Schema<'Variant'>[]; obligations: Schema<'Obligation'>[]; live?: boolean; canRetry?: boolean
  retry?: (variant: Schema<'Variant'>) => void
}) {
  return <>
    {variants.length > 0 && <Table caption={(live ? 'Tiến độ biến thể' : 'Biến thể xem trước') + ' · ' +
      new Set(variants.flatMap(variant => variant.variant_id ? [variant.variant_id] : [])).size + ' biến thể duy nhất'}
      headers={['Loại / vị trí', 'Biểu thức và thay đổi', 'Trạng thái và căn cứ', ...(live ? ['Thao tác'] : [])]}>
      {variants.map((variant, index) => <tr key={variant.variant_id ?? index}>
        <th scope="row">{variant.kind}<br />{value(variant.parameter_id)}<br />{value(variant.variant_id)}</th>
        <td><pre>{variant.expression}</pre><Facts values={{ 'Thay đổi': variant.changes }} />
          <Details label="Settings biến thể" data={variant.settings} />
        </td>
        <td><Badge status={variant.state} /><p>{variant.reason}</p><Reasons items={variant.reasons} />
          <Preflight basis={variant.preflight} />
          {variant.reuse_ref !== null && <Details label="Nguồn dùng lại" data={variant.reuse_ref} />}
          {Boolean(variant.attempts?.length) && <Details label="Các lần thực hiện" data={variant.attempts} />}
        </td>
        {live && <td>{variant.variant_id && isRetryableItem(variant.state, variant.attempts) &&
          <button type="button" disabled={!canRetry} onClick={() => retry?.(variant)}>Retry</button>}
        </td>}
      </tr>)}
    </Table>}
    {obligations.length > 0 && <Details label="Đối chứng bắt buộc và căn cứ" data={obligations} />}
  </>
}

function AuditReport({ scope, audit, initialAlpha }: { scope: VerifiedScope; audit: Audit; initialAlpha: string }) {
  const current = useExpiry(audit.expires_at)
  const eligible = audit.status === 'SEALED' && audit.verdict === 'PASS' && audit.valid_for_handoff && current
  const action = useRescueAction()
  const [handoff, setHandoff] = useState<HandoffEvent>()

  function recordHandoff(data: FormData) {
    if (!eligible || !audit.expires_at || Date.parse(audit.expires_at) <= Date.now()) return
    return action.run(async () => {
      const id = formText(data, 'alpha')
      if (!id) throw new Error('Nhập Alpha ID đã xác minh cho dấu vân tay này.')
      // ALPHA is an immutable reference. The server checks its fingerprint and current Preflight.
      const body: Omit<Schema<'Handoff'>, 'request_id'> = {
        ...command(scope, 1), candidate_ref: { kind: 'ALPHA', id }, audit_id: audit.id, purpose: 'STAGING_REVIEW',
      }
      setHandoff(await action.send<HandoffEvent>('/handoffs', body))
    })
  }

  return <>
    <h3>Kết quả kiểm định</h3>
    <p>{audit.verdict ? <Badge status={audit.verdict} /> : 'Đang đánh giá'}</p>
    <Facts values={{ 'Chốt lúc': audit.sealed_at, 'Hết hạn (TTL 30 ngày)': audit.expires_at }} />
    {audit.expires_at && !current && <State kind="EXPIRED">Báo cáo đã hết hạn dùng cho Staging.</State>}
    {audit.rules.length ? <Table caption="Kết quả từng quy tắc"
      headers={['Quy tắc', 'Kết quả', 'Số đo', 'Điều kiện', 'Bằng chứng']}>
      {audit.rules.map((rule, index) => <tr key={rule.code + ':' + index}>
        <th scope="row">{rule.code}{rule.parameter_id && <><br />{rule.parameter_id}</>}</th>
        <td><Badge status={rule.status} />{rule.provisional && ' · Tạm thời'}</td>
        <td className="numeric">{value(rule.observed)}</td><td className="numeric">{rule.comparator} {rule.threshold}</td>
        <td>{rule.reason}<Details label="Độ phủ và bằng chứng" data={{
          coverage: rule.coverage, evidence: rule.evidence, obligation_id: rule.obligation_id, variant_ids: rule.variant_ids,
        }} /></td>
      </tr>)}
    </Table> : <State kind="INCOMPLETE">Chưa có kết quả quy tắc.</State>}
    <VerifiedLinks links={audit.links} />
    {eligible && !handoff && <form onSubmit={onForm(recordHandoff)}>
      <fieldset className="rt-actions" disabled={action.locked}>
        <legend>Bàn giao xét Staging</legend>
        <label>Alpha ID khớp dấu vân tay<input name="alpha" required defaultValue={initialAlpha} /></label>
        <button>STAGING_REVIEW</button>
      </fieldset>
    </form>}
    <Feedback loading={action.busy} error={action.error} repeat={eligible ? action.repeat : null} />
    {handoff && <div role="status"><Badge status={handoff.status} /> {handoff.reason}
      <VerifiedLinks links={handoff} alphaId={handoff.alpha_id} />
    </div>}
  </>
}
