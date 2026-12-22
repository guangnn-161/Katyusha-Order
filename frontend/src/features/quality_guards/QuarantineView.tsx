import { useState } from 'react'
import {
  Evidence, Feedback, Pill, QualityError, RegionSelect, State, Table, formText, onForm,
  parseEvidenceRef, patchPolicy, path, postQuality, query, useQualityAction, useQualityQuery, utcDate,
} from './QualityGuardsShared'
import type { Schema } from './QualityGuardsShared'
import { preserveCasDraft } from './qualityGuardsModel.mjs'

type Policy = Schema<'QualityPolicy'>
type DeadCore = Schema<'DeadCoreItem'>
type Field = Schema<'FieldItem'>
type RowAction = { kind: 'dead-cores' | 'field-blacklist'; id: string; operation: 'release' | 'extend' | 'override' }
type Mutate = (operation: () => Promise<void>) => Promise<void>

const numberInputs = [
  ['dedup_similarity_threshold', 'Ngưỡng tương đồng dedup', 0, 1, 'any'],
  ['dead_core_ttl_hours', 'TTL Dead-Core (giờ)', 1, undefined, 1],
  ['dead_core_exhaustion_threshold', 'Ngưỡng số lần tinh chỉnh Dead-Core', 1, undefined, 1],
  ['radar_sharpe_threshold', 'Ngưỡng Sharpe Radar', undefined, undefined, 'any'],
] as const
const fieldReasons = ['MISSING_DATA', 'LOW_COVERAGE', 'INACCESSIBLE', 'REPEATED_FIELD_FAILURE'] as const satisfies readonly Field['reason_code'][]

function reasonOf(data: FormData) {
  const reason = formText(data, 'reason')
  if (!reason) throw new Error('Nhập lý do thao tác.')
  return reason
}

export function QuarantineView() {
  const [region, setRegion] = useState('USA')
  return <>
    <h2>Cách ly và chính sách</h2>
    <RegionSelect value={region} onChange={setRegion} />
    <RegionQuarantine key={region} region={region} />
  </>
}

function RegionQuarantine({ region }: { region: string }) {
  const policy = useQualityQuery<Policy>(query('/policy', { region }))
  const cores = useQualityQuery<Schema<'DeadCoreList'>>(query('/dead-cores', { region }))
  const fields = useQualityQuery<Schema<'FieldList'>>(query('/field-blacklist', { region }))
  const [selected, setSelected] = useState<RowAction>()
  const [conflict, setConflict] = useState(false)
  const [notice, setNotice] = useState('')
  const action = useQualityAction()
  const reload = () => { policy.reload(); cores.reload(); fields.reload() }
  const mutate: Mutate = operation => action.run(async () => {
    setConflict(false)
    setNotice('')
    try {
      await operation()
      setNotice('Đã lưu thay đổi.')
      reload()
    } catch (error) {
      if (error instanceof QualityError && error.status === 409) {
        setConflict(true)
        reload()
        return
      }
      throw error
    }
  })

  const coreRows = cores.data?.items
  const fieldRows = fields.data?.items
  const row = selected?.kind === 'dead-cores'
    ? coreRows?.find(item => item.id === selected.id)
    : fieldRows?.find(item => item.id === selected?.id)
  const scopeLoading = policy.loading || cores.loading || fields.loading

  return <>
    <Feedback loading={action.busy} error={action.error} />
    {conflict && <State kind="incomplete">
      {scopeLoading ? 'Xung đột phiên bản. Đang tải trạng thái và revision mới nhất.' : 'Xung đột phiên bản. Kiểm tra trạng thái và revision hiện tại trước khi thử lại.'}
      {' Lý do đã nhập được giữ lại.'}
    </State>}
    {notice && <p role="status">{notice}</p>}
    <section className="qg-card">
      <h3>Chính sách {region}</h3>
      <Feedback {...policy} />
      <PolicyEditor policy={policy.data} busy={action.busy} mutate={mutate} />
    </section>

    <section className="qg-card">
      <h3>Dead-Core</h3>
      <Feedback {...cores} />
      {coreRows?.length === 0 && <State kind="empty">Chưa có mục Dead-Core.</State>}
      {Boolean(coreRows?.length) && <Table caption="Các mục Dead-Core" headers={['Core', 'Trạng thái', 'Số lần thử', 'Thời hạn', 'Lý do / Nguồn', 'Revision', 'Thao tác']}>
        {coreRows?.map(item => <tr key={item.id}>
          <th scope="row">{item.core_preview || item.core_hash}<details><summary>Core hash</summary><code>{item.core_hash}</code></details></th>
          <td><Pill status={item.status} /></td><td className="numeric">{item.attempt_count}</td>
          <td>Kích hoạt {item.activated_at ?? '—'}<br />Hết hạn {item.expires_at ?? '—'}</td>
          <td>{item.reason} · {item.source}</td><td className="numeric">{item.revision}</td>
          <td>{item.status === 'ACTIVE' && <div className="qg-actions">
            <button disabled={action.busy} onClick={() => setSelected({ kind: 'dead-cores', id: item.id, operation: 'extend' })}>Gia hạn</button>
            <button disabled={action.busy} onClick={() => setSelected({ kind: 'dead-cores', id: item.id, operation: 'release' })}>Gỡ cách ly</button>
          </div>}</td>
        </tr>)}
      </Table>}
      {selected?.kind === 'dead-cores' && <RowEditor key={selected.id + selected.operation} selection={selected}
        row={row} busy={action.busy} loading={cores.loading} mutate={mutate} close={() => setSelected(undefined)} />}
      <form className="qg-form" onSubmit={onForm(data => mutate(async () => {
        const core_hash = formText(data, 'core_hash')
        if (!coreRows) return
        const draft = preserveCasDraft({ reason: reasonOf(data) }, coreRows.find(entry => entry.core_hash === core_hash)?.revision ?? 0)
        if (draft.expected_revision === null) throw new Error('Revision không hợp lệ.')
        const ttl = formText(data, 'ttl')
        const body: Schema<'DeadCoreBanRequest'> = { region, core_hash, ...draft, expected_revision: draft.expected_revision,
          ...(ttl ? { ttl_hours: Number(ttl) } : {}) }
        await postQuality<DeadCore>('/dead-cores/ban', body)
      }))}>
        <fieldset className="qg-form qg-span" disabled={action.busy || !coreRows}>
          <legend>Cách ly core thủ công</legend>
          <label>Core hash<input name="core_hash" required pattern="[0-9a-f]{64}" /></label>
          <label>TTL (giờ, tùy chọn)<input name="ttl" type="number" min={1} step={1} /></label>
          <label>Lý do cách ly<input name="reason" required /></label>
          <div><button>Cách ly</button></div>
        </fieldset>
      </form>
    </section>

    <section className="qg-card">
      <h3>Field Blacklist</h3>
      <Feedback {...fields} />
      {fieldRows?.length === 0 && <State kind="empty">Chưa có trường bị chặn.</State>}
      {Boolean(fieldRows?.length) && <Table caption="Danh sách trường bị chặn" headers={['Trường', 'Scope', 'Trạng thái', 'Thời hạn', 'Ngoại lệ', 'Lý do / Nguồn', 'Revision', 'Thao tác']}>
        {fieldRows?.map(item => <tr key={item.id}>
          <th scope="row">{item.field_name}</th><td><Pill status={item.scope} /></td>
          <td><Pill status={item.status} /><br />{item.effective_blocked ? 'Đang chặn' : 'Không chặn'}</td>
          <td>Từ {item.blocked_at}<br />Đến {item.expires_at ?? (item.scope === 'SESSION' ? 'Kết thúc phiên' : 'Không đặt TTL')}</td>
          <td>{item.override ? <>{item.override.effective ? 'Đang hiệu lực' : 'Không hiệu lực'}<br />
            {item.override.starts_at} → {item.override.expires_at}<br />{item.override.reason} · {item.override.source}</> : 'Không có'}</td>
          <td>{item.reason_code} · {item.reason} · {item.source}<Evidence value={item.evidence} /></td><td className="numeric">{item.revision}</td>
          <td>{item.status === 'ACTIVE' && <div className="qg-actions">
            <button disabled={action.busy} onClick={() => setSelected({ kind: 'field-blacklist', id: item.id, operation: 'override' })}>Đặt ngoại lệ</button>
            <button disabled={action.busy} onClick={() => setSelected({ kind: 'field-blacklist', id: item.id, operation: 'release' })}>Gỡ chặn</button>
          </div>}</td>
        </tr>)}
      </Table>}
      {selected?.kind === 'field-blacklist' && <RowEditor key={selected.id + selected.operation} selection={selected}
        row={row} busy={action.busy} loading={fields.loading} mutate={mutate} close={() => setSelected(undefined)} />}
      <form className="qg-form" onSubmit={onForm(data => mutate(async () => {
        if (!fieldRows) return
        const field_name = formText(data, 'field')
        const scope = data.get('scope') === 'SESSION' ? 'SESSION' : 'PERSISTENT'
        const current = fieldRows.find(entry => entry.field_name === field_name && entry.scope === scope)
        const draft = preserveCasDraft({ reason: reasonOf(data) }, current?.revision ?? 0)
        if (draft.expected_revision === null) throw new Error('Revision không hợp lệ.')
        const expiry = formText(data, 'expiry')
        const body: Schema<'FieldAddRequest'> = {
          region, field_name, scope, reason_code: formText(data, 'reason_code') as Field['reason_code'],
          evidence_ref: parseEvidenceRef(formText(data, 'evidence')), reason: draft.reason,
          expected_revision: draft.expected_revision, ...(expiry ? { expires_at: utcDate(expiry) } : {}),
        }
        await postQuality<Field>('/field-blacklist', body)
      }))}>
        <fieldset className="qg-form qg-span" disabled={action.busy || !fieldRows}>
          <legend>Thêm trường bị chặn</legend>
          <label>Tên trường<input name="field" required /></label>
          <label>Scope<select name="scope"><option>SESSION</option><option>PERSISTENT</option></select></label>
          <label>Mã lý do<select name="reason_code">{fieldReasons.map(code => <option key={code}>{code}</option>)}</select></label>
          <label>Tham chiếu bằng chứng (LOẠI:ID)<input name="evidence" required placeholder="FIELD_CATALOG:…" /></label>
          <label>Hết hạn (giờ địa phương)<input name="expiry" type="datetime-local" /></label>
          <label>Lý do chặn<input name="reason" required /></label>
          <div><button>Chặn trường</button></div>
        </fieldset>
      </form>
    </section>
  </>
}

function PolicyEditor({ policy, busy, mutate }: { policy?: Policy; busy: boolean; mutate: Mutate }) {
  type NumberKey = typeof numberInputs[number][0]
  const [changes, setChanges] = useState<Partial<Record<NumberKey, string>>>({})
  const [strict, setStrict] = useState<boolean>()
  const [reason, setReason] = useState('')
  return <form className="qg-form" onSubmit={onForm(() => mutate(async () => {
    if (!policy) return
    const revision = preserveCasDraft({ reason }, policy.revision)
    if (!reason.trim()) throw new Error('Nhập lý do thay đổi chính sách.')
    if (revision.expected_revision === null) throw new Error('Revision không hợp lệ.')
    const body: Schema<'PolicyPatchRequest'> = {
      region: policy.region, expected_revision: revision.expected_revision, reason: revision.reason.trim(),
    }
    if (strict !== undefined && strict !== policy.strict_self_ratio) body.strict_self_ratio = strict
    for (const [key] of numberInputs) {
      const value = changes[key]
      if (value !== undefined && Number(value) !== policy[key]) body[key] = Number(value)
    }
    if (Object.keys(body).length === 3) throw new Error('Thay đổi ít nhất một giá trị chính sách.')
    await patchPolicy(body)
    setChanges({})
    setStrict(undefined)
    setReason('')
  }))}>
    <fieldset className="qg-form qg-span" disabled={!policy || busy}>
      <legend>Revision {policy?.revision ?? '—'}</legend>
      <label className="qg-check"><input type="checkbox" checked={strict ?? policy?.strict_self_ratio ?? false}
        onChange={event => setStrict(event.target.checked)} /> Chặn self-ratio nghiêm ngặt</label>
      {numberInputs.map(([key, label, min, max, step]) => <label key={key}>{label}
        <input type="number" required min={min} max={max} step={step} value={changes[key] ?? policy?.[key] ?? ''}
          onChange={event => setChanges({ ...changes, [key]: event.target.value })} />
      </label>)}
      <label>Lý do thay đổi<input required value={reason} onChange={event => setReason(event.target.value)} /></label>
      <div><button>Lưu chính sách</button></div>
    </fieldset>
  </form>
}

function RowEditor({ selection, row, busy, loading, mutate, close }: {
  selection: RowAction; row?: DeadCore | Field; busy: boolean; loading: boolean; mutate: Mutate; close: () => void
}) {
  const [reason, setReason] = useState('')
  const operation = selection.operation === 'extend' ? 'Gia hạn' : selection.operation === 'override' ? 'Đặt ngoại lệ' : 'Gỡ chặn'
  return <form className="qg-form" onSubmit={onForm(data => mutate(async () => {
    if (row?.status !== 'ACTIVE') return
    const draft = preserveCasDraft({ reason }, row.revision)
    if (draft.expected_revision === null) throw new Error('Revision không hợp lệ.')
    const body: Schema<'ChangeRequest'> = { expected_revision: draft.expected_revision, reason: reasonOf(data) }
    const url = path('/' + selection.kind, selection.id) + '/' + selection.operation
    if (selection.operation === 'release') await postQuality<DeadCore | Field>(url, body)
    else {
      const expiry: Schema<'ExpiryChangeRequest'> = { ...body, expires_at: utcDate(formText(data, 'expiry')) }
      await postQuality<DeadCore | Field>(url, expiry)
    }
    close()
  }))}>
    <fieldset className="qg-form qg-span" disabled={busy || row?.status !== 'ACTIVE'}>
      <legend>{operation} · {row ? 'core_hash' in row ? row.core_preview || row.core_hash : row.field_name : selection.id} · Revision {row?.revision ?? '—'}</legend>
      <label>Lý do<input name="reason" required value={reason} onChange={event => setReason(event.target.value)} /></label>
      {selection.operation !== 'release' && <label>Hết hạn mới (giờ địa phương)<input name="expiry" type="datetime-local" required /></label>}
      <div><button>{operation}</button></div>
    </fieldset>
    {!loading && row?.status !== 'ACTIVE' && <State kind="incomplete">Mục này hiện không còn hiệu lực hoặc chưa tải được.</State>}
    <div><button type="button" onClick={close} disabled={busy}>Hủy thao tác</button></div>
  </form>
}
