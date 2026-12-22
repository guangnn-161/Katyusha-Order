import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { canStart, reviseDraft } from './draftModel.mjs'
import { write } from './api'
import type { Bootstrap, View } from './api'
import { SourceBuilder, type Pool } from './SourceBuilder'
import { initDirectionPlan, SearchDirections, type DirectionHint, type DirectionPlan } from './SearchDirections'
import { mergeTransfers, sourceEdit, sourceWrite, type PendingWrite, type Plan, type ScopedSource } from './sourceModel.mjs'
import { ActionDialog, ExecutionFacts, ExecutionScope } from '../../ExecutionWorkspace'

export function CampaignDraft({ source, resume, incoming, direction, onSave, onRun }: {
  source: Bootstrap; resume?: View | null; incoming?: ScopedSource; direction?: DirectionHint
  onSave: (view: View) => void; onRun: (view: View) => void
}) {
  const [form, setForm] = useState(() => {
    const draft = resume?.draft
    const directions = initDirectionPlan((draft?.direction_plan as DirectionPlan | undefined) ?? null, direction)
    const match = source.profiles.find(profile => incoming && profile.universe === incoming.universe &&
      profile.delay === incoming.delay && profile.instrument === incoming.instrument)
    const profile = source.profiles.find(item => item.ref === draft?.profile_ref) ?? match ?? source.profiles[0]
    const saved = draft?.proposal_pool as Pool | undefined
    const previousSources = saved?.plan.sources ?? []
    const transferred = mergeTransfers(previousSources, match ? incoming : null)
    const proposal: Plan | null = profile?.catalog_version && transferred !== previousSources
      ? { ...saved?.plan, catalog_version: profile.catalog_version, clear: false, sources: transferred }
      : saved?.plan ?? null
    return {
      profile: profile?.ref ?? '', pool: typeof draft?.pool_ref === 'string' ? draft.pool_ref : source.pools[0]?.ref ?? '',
      mode: (draft?.mode === 'AB' && !directions.directions.length ? 'AB' : 'SINGLE') as 'SINGLE' | 'AB',
      directions, playbookVersion: typeof draft?.playbook_version === 'number' ? String(draft.playbook_version) : '',
      overfit: draft?.overfit === true,
      budget: Number(draft?.budget ?? 30), pilot: Number(draft?.pilot ?? 6), rescue: Number(draft?.rescue ?? 1),
      robustness: Number(draft?.robustness ?? 20), preview: null as View['preview'], proposal,
    }
  })
  const [row, setRow] = useState<View | null>(resume ?? null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [review, setReview] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const active = useRef<AbortController | null>(null)
  const lastDraft = useRef<PendingWrite | null>(null)
  const nextPreview = useRef<{ row: View; requestId: string } | null>(null)
  useEffect(() => () => active.current?.abort(), [])
  const profile = source.profiles.find(item => item.ref === form.profile)
  const saved = row?.draft.profile_ref === form.profile && row?.draft.pool_ref === form.pool
    ? row.draft.proposal_pool as Pool | undefined : undefined
  const configured = Boolean(form.profile && form.pool)
  const edit = (patch: Partial<typeof form>) => {
    nextPreview.current = null
    setNotice('')
    setForm(before => reviseDraft(before, patch))
  }

  function changeProfile(ref: string) {
    const next = source.profiles.find(item => item.ref === ref)
    const version = next?.catalog_version
    const sources = form.proposal?.sources.filter(item => item.universe === next?.universe &&
      item.delay === next?.delay && item.instrument === next?.instrument)
    edit({ profile: ref, proposal: version && form.proposal
      ? { ...form.proposal, catalog_version: version, sources: sources ?? [], clear: !sources?.length } : null })
  }

  async function save(showPreview: boolean) {
    if (!configured || active.current) return
    const controller = new AbortController()
    active.current = controller
    setPending(true)
    setError('')
    setNotice('')
    try {
      if (!nextPreview.current) {
        const path = row ? '/' + row.id + '/draft' : '/drafts'
        const revision = row?.revision ?? 0
        const body = {
          profile_ref: form.profile, pool_ref: form.pool, mode: form.mode,
          budget: form.budget, pilot: form.pilot, rescue: form.rescue, robustness: form.robustness,
          playbook_version: form.playbookVersion ? Number(form.playbookVersion) : null, overfit: form.overfit,
          ...(form.directions.directions.length || row?.draft.direction_plan ? { direction_plan: form.directions } : {}),
          ...(form.proposal && JSON.stringify(form.proposal) !== JSON.stringify(saved?.plan)
            ? { proposal_plan: form.proposal } : {}),
        }
        const request = sourceWrite(lastDraft.current, { path, revision, body }, () => crypto.randomUUID())
        lastDraft.current = request
        const selected = await write(path, source.region, revision, body, controller.signal, request.requestId)
        setRow(selected)
        setForm(before => ({ ...before, proposal: (selected.draft.proposal_pool as Pool | undefined)?.plan ?? null }))
        onSave(selected)
        lastDraft.current = null
        nextPreview.current = { row: selected, requestId: crypto.randomUUID() }
      }
      if (showPreview) {
        const { row: savedRow, requestId } = nextPreview.current
        const next = await write('/' + savedRow.id + '/preview', source.region, savedRow.revision, {}, controller.signal, requestId)
        nextPreview.current = null
        setRow(next)
        onSave(next)
        setForm(prev => ({ ...prev, preview: next.preview }))
        setReview(true)
      } else {
        setNotice('Đã lưu bản nháp. Có thể mở lại từ danh sách ca.')
      }
    } catch (error) {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : 'Không lưu được bản nháp.')
    } finally {
      active.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    void save(true)
  }

  async function start() {
    if (!source.admission_enabled || !row || !form.preview || !canStart(form, source.offline_available) || active.current) return
    const controller = new AbortController()
    active.current = controller
    setPending(true)
    setError('')
    try {
      const response = await write('/' + row.id + '/start', source.region, row.revision,
        { digest: form.preview.digest, mode: source.durable_available ? 'DURABLE_OFFLINE' : 'OFFLINE' }, controller.signal)
      onRun(response)
    } catch (error) {
      if (!controller.signal.aborted) setError(error instanceof Error ? error.message : 'Fixture không chạy được.')
    } finally {
      active.current = null
      if (!controller.signal.aborted) { setPending(false); setConfirming(false) }
    }
  }

  return <section className="campaign029-pane">
    <h2>{review ? 'Xem trước chiến dịch' : resume ? 'Tiếp tục bản nháp Regular' : 'Tạo chiến dịch Regular'}</h2>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {row && <ExecutionScope scope={{ ...form.preview?.settings, region: source.region }}>
      <code>{row.id.slice(0, 8)}</code><span>Phiên bản {row.revision}</span>
    </ExecutionScope>}
    {!configured && <p>Chưa có profile và pool đã xác minh cho phạm vi này.</p>}
    {incoming && (!profile?.catalog_version || profile.universe !== incoming.universe ||
      profile.delay !== incoming.delay || profile.instrument !== incoming.instrument) &&
      <p role="status">Nguồn từ Lab cần hồ sơ catalog đã xác minh cùng phạm vi.</p>}
    {!review && <form onSubmit={submit} className="campaign029-form campaign029-draft-form">
      <label>Profile<select value={form.profile} disabled={pending} onChange={e => changeProfile(e.target.value)}>
        {!source.profiles.length && <option value="">Chưa có profile</option>}
        {source.profiles.map(item => <option key={item.ref} value={item.ref}>{item.label}</option>)}
      </select></label>
      <label>Pool<select value={form.pool} disabled={pending} onChange={e => edit({ pool: e.target.value })}>
        {!source.pools.length && <option value="">Chưa có pool</option>}
        {source.pools.map(item => <option key={item.ref} value={item.ref}>{item.label}</option>)}
      </select></label>
      <label>Quy trình<select value={form.mode} disabled={pending}
        onChange={e => edit(e.target.value === 'AB'
          ? { mode: 'AB', budget: 40, pilot: 32, rescue: 0, robustness: 8 }
          : { mode: 'SINGLE', budget: 30, pilot: 6, rescue: 1, robustness: 20 })}>
        <option value="SINGLE">Ca đơn</option><option value="AB" disabled={!source.durable_available || source.region !== 'TWN' || form.directions.directions.length > 0}>
          A/B · TWN · 40 mỗi nhánh
        </option>
      </select></label>
      {([['budget','Tổng suất'],['pilot','Pilot'],['rescue','Rescue'],['robustness','Robustness']] as const).map(([key, label]) =>
        <label key={key}>{label}<input type="number" min={key==='budget' || key==='pilot' ? 1 : 0} max={300}
          required value={form[key]} disabled={pending || (form.mode === 'AB' && key === 'budget')} onChange={e => edit({[key]:Number(e.target.value)})}/></label>)}
      {profile?.catalog_version && <SourceBuilder key={form.profile} profile={profile} plan={form.proposal} saved={saved}
        disabled={pending} update={plan => {
          nextPreview.current = null
          setForm(before => sourceEdit(before, plan))
        }}/>}
      <label>Phiên bản Playbook 027 <input type="number" min={1} step={1} value={form.playbookVersion}
        onChange={e => edit({ playbookVersion: e.target.value })} disabled={pending} /></label>
      <label className="campaign029-overfit"><input type="checkbox" checked={form.overfit} onChange={e => edit({ overfit: e.target.checked })}
        disabled={pending} /> Kiểm định overfit sau khóa</label>
      <SearchDirections plan={form.directions} enabled={!!source.durable_available && !pending && form.mode === 'SINGLE'}
        shared={form.budget - form.pilot - form.rescue - form.robustness} update={directions => edit({ directions })}/>
      <div className="campaign029-draft-actions workspace-controls">
        <button type="button" disabled={!configured || pending} onClick={() => void save(false)}>Lưu nháp</button>
        <button type="submit" disabled={!configured || pending}>Xem trước</button>
      </div>
    </form>}
    {review && form.preview && <>
      <dl className="campaign029-metrics">
        <div><dt>Phạm vi</dt><dd>{source.region} · {form.preview.settings.universe} · D{form.preview.settings.delay} · {form.preview.settings.neutralization}</dd></div>
        <div><dt>Đề xuất</dt><dd>{form.preview.candidate_count}</dd></div>
        <div><dt>Tổng suất</dt><dd>{form.preview.budget}</dd></div>
        <div><dt>Giữ cho Rescue và Robustness</dt><dd>{form.preview.reserved}</dd></div>
        <div><dt>Nhóm đồng thời</dt><dd>{form.preview.max_groups}</dd></div>
      </dl>
      {form.preview.playbook && <p>Playbook v{form.preview.playbook.version} · {form.preview.playbook.matches} mồi Train hợp lệ
        {form.preview.playbook.reason && ' · ' + form.preview.playbook.reason}</p>}
      {form.overfit && <p>Kiểm định 027 sau khóa shortlist.</p>}
      {form.preview.allocation && <p>
        {form.preview.allocation.mode === 'ADAPTIVE' ? 'Thích nghi theo Train' : 'Cố định theo trọng số'}
        {' · '}{form.preview.allocation.rounds} vòng · Tối đa {form.preview.allocation.round_cap} sim mỗi vòng
        {form.preview.allocation.mode === 'ADAPTIVE' && ' · ' + form.preview.allocation.exploration_pct + '% suất khám phá'}
      </p>}
      {form.preview.directions && <ul>{form.preview.directions.map(item =>
        <li key={item.direction}>{item.kind} · Tối đa {item.sim_cap} sim · {item.generations} đời
          {item.reasons.length ? ' · ' + item.reasons.join(' · ') : ''}</li>)}</ul>}
      {form.preview.proposal_pool && <p>{form.preview.proposal_pool.accepted} đề xuất hợp lệ · {form.preview.proposal_pool.rejected} bị loại · {form.preview.proposal_pool.reserves} dự phòng</p>}
      {form.preview.blocked.length > 0 && <p role="status">{form.preview.blocked.join(' · ')}</p>}
      {form.preview.comparison && <p>Chốt thứ tự A từ pool lưu, xếp B theo ưu tiên Train. Hai nhánh dùng cùng trần từng bước.
        Toàn ca tối đa {form.preview.comparison.physical_cap} sim vật lý.</p>}
      <p>Guard → Staged Simulation → Ladder → Rescue → Robustness → BRAIN Check → xét Kho Chờ Nộp.</p>
      <button type="button" disabled={pending} onClick={() => setReview(false)}>Sửa cấu hình</button>{' '}
      <button type="button" disabled={pending || !source.admission_enabled || !canStart(form, source.offline_available)} onClick={() => setConfirming(true)}>
        {pending ? 'Đang chạy fixture…' : 'Chạy TWN giả lập'}
      </button>
    </>}
    {confirming && row && form.preview && <ActionDialog title="Xác nhận chạy chiến dịch"
      pending={pending} blocked={!source.admission_enabled || !canStart(form, source.offline_available)}
      close={() => setConfirming(false)} confirm={() => void start()}>
      <ExecutionScope scope={{ ...form.preview.settings, region: source.region }}><code>{row.id}</code></ExecutionScope>
      <ExecutionFacts facts={[
        ['Loại ca', form.mode === 'AB' ? 'Đối chứng A/B' : 'Ca đơn'],
        ['Trần mô phỏng', form.preview.comparison?.physical_cap ?? form.preview.budget],
        ['Số ứng viên', form.preview.candidate_count],
        ['Nhóm đồng thời', form.preview.max_groups],
      ]} />
      <p>Runner sẽ sử dụng cấu hình đã xem trước ở phiên bản {row.revision}.</p>
    </ActionDialog>}
  </section>
}
