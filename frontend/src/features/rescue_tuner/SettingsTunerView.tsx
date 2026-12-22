import { useState } from 'react'
import {
  Approval, Badge, CandidateFields, CloseExecution, Details, ExecutionControls, ExecutionProgress, Facts, Feedback,
  FrozenExpression, PeriodFields, Preflight, PreviewCost, Reasons, SavedResource, State, Table, VerifiedLinks,
  candidateFromForm, command, formText, onForm, optionalCount, periodFromForm, query, useLifecycle, useRescueAction, useRescueQuery, value,
} from './RescueTunerShared'
import type { Schema, VerifiedScope } from './RescueTunerShared'
import { executionAvailability, isRetryableItem } from './rescueTunerModel.mjs'

const resource = '/settings-tuner/studies'
const previewRoute = '/settings-tuner/preview'
const modes = ['TURNOVER_RESCUE_PRESET', 'BRUTE_FORCE', 'TPE'] as const
const levelNames = ['delay', 'universe', 'neutralization', 'decay', 'truncation', 'maxTrade'] as const
type Study = Schema<'SettingsStudy'>
type Preview = Schema<'SettingsPreview'>
type Levels = Schema<'SettingsLevels'>

function levelsFromForm(data: FormData): Levels {
  const values = (name: keyof Levels) => formText(data, name).split(/[\s,]+/).filter(Boolean)
  const numbers = (name: keyof Levels) => {
    const entries = values(name).map(Number)
    if (!entries.length || entries.some(entry => !Number.isFinite(entry))) {
      throw new Error('Nhập các giá trị số hợp lệ cho ' + name + '.')
    }
    return entries
  }
  const maxTrade = values('maxTrade').map(entry => entry.toUpperCase())
  if (!maxTrade.every((entry): entry is 'ON' | 'OFF' => entry === 'ON' || entry === 'OFF')) {
    throw new Error('Nhập ON hoặc OFF cho maxTrade.')
  }
  return {
    delay: numbers('delay'), universe: values('universe'), neutralization: values('neutralization'),
    decay: numbers('decay'), truncation: numbers('truncation'), maxTrade,
  }
}

export function SettingsTunerView({ scope }: { scope: VerifiedScope }) {
  const [mode, setMode] = useState<Study['mode']>(modes[0])
  const [preview, setPreview] = useState<{ plan: Preview; studyId?: string; revision?: number }>()
  const action = useRescueAction()
  const list = useRescueQuery<Schema<'ResourcePage_SettingsStudySummary_'>>(query(resource, { region: scope.region }))
  const lifecycle = useLifecycle<Study>(resource, scope)
  const { subject, url, waiting, detail } = lifecycle
  const plan = preview?.plan
  const availability = subject && executionAvailability(subject)
  const disabled = action.locked || waiting

  function requestPreview(data: FormData) {
    return action.run(async () => {
      const body: Omit<Schema<'SettingsPreviewRequest'>, 'request_id'> = {
        ...command(scope), candidate_ref: candidateFromForm(data), mode,
        study_period: periodFromForm(data, 'study'), holdout_period: periodFromForm(data, 'holdout'),
        objective: formText(data, 'objective') === 'FITNESS' ? 'FITNESS' : 'NET_CALMAR',
        seed: optionalCount(data, 'seed'), send_cap: optionalCount(data, 'cap'),
        allow_none: data.has('allowNone'), ...(mode !== modes[0] && { levels: levelsFromForm(data) }),
      }
      const saved = await action.send<Preview>(previewRoute, body)
      lifecycle.open('')
      setPreview({ plan: saved })
    })
  }

  function create() {
    if (!preview || preview.studyId) return
    const { plan } = preview
    return action.run(async () => {
      const body: Omit<Schema<'CreateStudy'>, 'request_id'> = {
        ...command(scope), preview_id: plan.preview_id, preview_hash: plan.preview_hash,
      }
      const saved = await action.send<Study>(resource, body)
      setPreview({ plan, studyId: saved.id, revision: saved.revision })
      lifecycle.open(saved.id)
      list.reload()
    })
  }

  function refreshPreview() {
    if (!subject) return
    return action.run(async () => {
      const body: Omit<Schema<'RefreshStudy'>, 'request_id'> = { ...command(scope, subject.revision), study_id: subject.id }
      const saved = await action.send<Preview>(previewRoute, body)
      setPreview({ plan: saved, studyId: subject.id, revision: saved.subject_revision })
      detail.reload()
    })
  }

  function confirm(cap: number, warnings: string[]) {
    if (!subject || !url || !plan || preview.revision !== subject.revision) return
    return action.run(async () => {
      const body: Omit<Schema<'ConfirmStudy'>, 'request_id'> = {
        ...command(scope, subject.revision), preview_id: plan.preview_id, preview_hash: plan.preview_hash,
        approved_send_cap: cap, acknowledged_warning_ids: warnings,
      }
      await action.send<Study>(url + '/confirm', body)
      detail.reload()
      list.reload()
    })
  }

  function runStep(mode: Schema<'RunStep'>['mode']) {
    if (!subject?.confirmation || !url) return
    const body: Omit<Schema<'RunStep'>, 'request_id'> = {
      ...command(scope, subject.revision), confirmation_id: subject.confirmation.confirmation_id, mode,
    }
    return action.run(async () => lifecycle.accept(await action.send<Schema<'StepReceipt'>>(url + '/run-step', body)))
  }

  function retry(trial: Schema<'Trial'>) {
    if (!subject?.confirmation || !url || !availability?.retry || !isRetryableItem(trial.state, trial.attempts)) return
    const body: Omit<Schema<'RetryTrial'>, 'request_id'> = {
      ...command(scope, subject.revision), confirmation_id: subject.confirmation.confirmation_id, trial_id: trial.trial_id,
    }
    return action.run(async () => lifecycle.accept(await action.send<Schema<'StepReceipt'>>(url + '/retry-failed', body)))
  }

  function close(reason: string, disposition: Schema<'CloseStudy'>['action']) {
    if (!subject || !url || !availability?.close) return
    return action.run(async () => {
      const body: Omit<Schema<'CloseStudy'>, 'request_id'> = { ...command(scope, subject.revision), reason, action: disposition }
      await action.send<Study>(url + '/close', body)
      detail.reload()
      list.reload()
    })
  }

  return <>
    <h2>Tối ưu settings</h2>
    <form onSubmit={onForm(requestPreview)}>
      <fieldset className="rt-form" disabled={action.locked}>
        <legend>Bản xem trước tối ưu settings</legend>
        <CandidateFields />
        <label>Chế độ<select value={mode} onChange={event => setMode(event.target.value as Study['mode'])}>
          {modes.map(item => <option key={item}>{item}</option>)}
        </select></label>
        <label>Mục tiêu<select name="objective"><option value="NET_CALMAR">Net Calmar</option><option value="FITNESS">Fitness</option></select></label>
        <label>Seed<input name="seed" type="number" min={0} max={2147483647} /></label>
        <label>Trần lượt gửi<input name="cap" type="number" min={0} /></label>
        <label className="rt-check"><input type="checkbox" name="allowNone" />Cho phép neutralization NONE khi được hỗ trợ</label>
        {mode !== modes[0] && <fieldset className="rt-form rt-span">
          <legend>Miền settings (phân cách bằng dấu phẩy)</legend>
          {levelNames.map(name => <label key={name}>{name}<input name={name} required placeholder={name === 'maxTrade' ? 'ON, OFF' : undefined} /></label>)}
        </fieldset>}
        <PeriodFields name="study" label="Kỳ nghiên cứu" />
        <PeriodFields name="holdout" label="Kỳ holdout" />
        <div><button>Xem trước settings</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    <SavedResource list={list} selected={lifecycle.selected} disabled={action.locked} label="Nghiên cứu đã lưu"
      open={id => { setPreview(undefined); lifecycle.open(id) }} />
    <Feedback {...detail} />
    {plan && <section className="rt-card">
      <FrozenExpression plan={plan} />
      <SettingsPreviewDetails preview={plan} />
      <PreviewCost preview={plan} />
      {!preview.studyId && <div><button type="button" disabled={action.locked || !plan.can_confirm}
        onClick={() => void create()}>Lưu bản nháp</button></div>}
    </section>}
    {subject && <section className="rt-card">
      {!plan && <FrozenExpression plan={subject} />}
      <Facts values={{ 'Chế độ': subject.mode, 'Mục tiêu': subject.objective, Seed: subject.seed }} />
      <ExecutionProgress subject={subject} />
      <ExecutionControls subject={subject} disabled={disabled}
        canReuse={subject.tuples.some(tuple => tuple.status === 'REUSE' && !subject.trials.some(trial =>
          trial.tuple_id === tuple.tuple_id && trial.state !== 'PENDING'))}
        onRefresh={() => void refreshPreview()} onStep={step => void runStep(step)} reload={detail.reload} />
      {plan && preview.studyId === subject.id && preview.revision === subject.revision &&
        plan.preview_hash === subject.preview_hash && availability?.refresh &&
        <Approval key={subject.preview_id + ':' + subject.revision} scope={scope} preview={plan} subject={subject}
          disabled={disabled} onConfirm={(cap, warnings) => void confirm(cap, warnings)} />}
      {availability?.close && <CloseExecution key={subject.id} disabled={disabled} study
        onClose={(reason, disposition) => void close(reason, disposition)} />}
      <TrialResults study={subject} canRetry={!disabled && Boolean(availability?.retry)} retry={trial => void retry(trial)} />
      <VerifiedLinks links={subject.links} />
    </section>}
  </>
}

function SettingsPreviewDetails({ preview }: { preview: Preview }) {
  const { contexts, field_metadata, levels, tuples, excluded, planned_order } = preview
  return <>
    <p><Badge status={preview.status} /> · {preview.mode} · {preview.objective} · Seed {preview.seed}</p>
    <Facts values={{ 'Kỳ nghiên cứu': preview.study_period, 'Kỳ holdout': preview.holdout_period }} />
    <h3>Giao bối cảnh metadata đã xác minh</h3>
    {contexts.length > 0
      ? <ul>{contexts.map(([region, delay, universe]) => <li key={JSON.stringify([region, delay, universe])}>
        {region} · D{delay} · {universe}
      </li>)}</ul>
      : <State kind="INCOMPLETE">Chưa có bối cảnh hợp lệ.</State>}
    {field_metadata.length > 0 && <Table caption="Căn cứ metadata theo trường" headers={['Trường', 'Trạng thái', 'Bối cảnh và căn cứ']}>
      {field_metadata.map(field => <tr key={field.field}>
        <th scope="row">{field.field}</th><td><Badge status={field.status} /></td>
        <td>{field.reason}<Facts values={{ 'Bối cảnh': field.triples }} /><Details label="Bằng chứng" data={field.evidence} /></td>
      </tr>)}
    </Table>}
    <Facts values={levels} />
    {tuples.length > 0 && <Table caption={'Tuple đã xem xét · ' + tuples.length} headers={['ID', 'Settings', 'Kết quả và căn cứ']}>
      {tuples.map(tuple => <tr key={tuple.tuple_id}>
        <th scope="row">{tuple.ordinal} · {tuple.tuple_id}</th><td>{tuple.values.join(' · ')}</td>
        <td><Badge status={tuple.status} /><Reasons items={tuple.reasons} /><Preflight basis={tuple.preflight} />
          {tuple.reuse_ref !== null && <Details label="Nguồn dùng lại" data={tuple.reuse_ref} />}
        </td>
      </tr>)}
    </Table>}
    {excluded.length > 0 && <Details label="Tuple bị loại và lý do" data={excluded} />}
    {planned_order !== null ? <Details label="Thứ tự cố định" data={planned_order} />
      : <Details label="Quy tắc và thứ tự TPE đã chọn" data={{
        selector_version: preview.selector_version, selection_rules: preview.selection_rules, chosen_prefix: preview.chosen_prefix,
      }} />}
  </>
}

function TrialResults({ study, canRetry, retry }: {
  study: Study; canRetry: boolean; retry: (trial: Schema<'Trial'>) => void
}) {
  const ranks = new Map(study.ranking.map(row => [row.trial_id, row]))
  const tuples = new Map(study.tuples.map(tuple => [tuple.tuple_id, tuple]))
  const trials = [...study.trials].sort((a, b) =>
    (ranks.get(a.trial_id)?.rank ?? Infinity) - (ranks.get(b.trial_id)?.rank ?? Infinity) || a.selection_ordinal - b.selection_ordinal)
  return <>
    {study.mode === 'TPE' && <Details label="Thứ tự TPE đã chọn" data={study.chosen_prefix} />}
    {trials.length ? <Table caption={'Điểm và xếp hạng · ' + study.objective}
      headers={['Hạng', 'Điểm', 'Lượt / tuple', 'Trạng thái', 'Căn cứ', 'Thao tác']}>
      {trials.map(trial => <tr key={trial.trial_id}>
        <td className="numeric">{ranks.get(trial.trial_id)?.rank ?? 'Chưa xếp hạng'}</td>
        <td className="numeric">{value(ranks.get(trial.trial_id)?.score ?? trial.score)}</td>
        <th scope="row">{trial.selection_ordinal} · {trial.trial_id}<br />{tuples.get(trial.tuple_id)?.values.join(' · ')}</th>
        <td><Badge status={trial.state} />{trial.reused && ' · Đã dùng lại'}</td>
        <td>{trial.reason}{trial.source !== null && <Details label="Nguồn kết quả" data={trial.source} />}
          {trial.attempts.length > 0 && <Details label="Các lần thực hiện" data={trial.attempts} />}
        </td>
        <td>{isRetryableItem(trial.state, trial.attempts) &&
          <button type="button" disabled={!canRetry} onClick={() => retry(trial)}>Retry</button>}
        </td>
      </tr>)}
    </Table> : <State kind="EMPTY">Chưa có lượt được ghi nhận.</State>}
  </>
}
