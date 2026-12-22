import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { useSearchParams } from 'react-router-dom'
import { api } from '../../lib/api'
import { DirectionLink } from '../ops_center/campaigns/SearchDirections'
import { useResearch } from '../../lib/store'
import { useSession } from '../../lib/session'
import {
  buildPreviewRequest, canConfirmLive, defaultHeuristicForm, HEURISTIC_LAB_TITLE, parseStudyIdFromSearch,
  preserveFormOnBack, summarizeStudyStatus, probeUrl, pathBlock, compatibleProfiles,
} from './heuristicsModel.mjs'
import type { HeuristicForm, Market, PhaseWindow, Preview, Probe, RegularMode, Study } from './heuristicsModel.mjs'
import { StudyDetail } from './StudyDetail'
import type { Gen1Draft } from '../ops_center/campaigns/api'
import { ExecutionFacts, ExecutionScope } from '../ExecutionWorkspace'
import './heuristics.css'

type StudyOption = Pick<Study, 'study_id' | 'status' | 'paused' | 'status_reason'>
type StudyList = { items: StudyOption[] }
type ProbeList = { items: Probe[]; term_snapshot_id: string; catalog_snapshot_id: string;
  warnings: string[]; excluded: Record<string, number>; live_blockers: string[] }
type Step = 'input' | 'preview' | 'confirm'
type NumericField = 'seed' | 'min_pnl_days' | 'local_eval_cap' | 'brain_sim_cap' | 'shortlist_cap' | 'shared_probe_cap'

const endpoint = '/heuristics/studies'
const modes: Record<RegularMode, string> = {
  vns: 'Tìm lân cận (VNS)',
  path_relinking: 'Nối đường (Path Relinking)',
  adaptive_allocation: 'Phân bổ thích nghi (Adaptive Allocation)',
  evolution: 'Evolution', memetic_legacy: 'Memetic Legacy', memetic_neworder: 'Memetic Neworder',
}
const windows = { train: 'Train', validation: 'Validation', final_is: 'Final IS' } as const
const phases = Object.keys(windows) as Array<keyof typeof windows>
const steps: Record<Step, string> = { input: 'Chọn đầu vào', preview: 'Xem trước', confirm: 'Xác nhận' }
const reasons: Record<string, string> = {
  not_gen1: 'Không phải Gen1', profile_mismatch: 'Khác profile', single_field_required: 'Cần đúng một field',
  unverified_source: 'Thiếu nguồn xác minh', missing_pnl: 'Thiếu PnL', flat_pnl: 'PnL không đổi',
  duplicate: 'Trùng term', unknown_operator: 'Operator ngoài catalog', unknown_field: 'Field ngoài catalog',
  BRAIN_SESSION_REQUIRED: 'Máy chủ chưa xác minh phiên BRAIN cho 022.',
  BRAIN_PROVIDER_REQUIRED: 'Máy chủ chưa có đầu nối gửi mô phỏng BRAIN cho 022.',
  INVALID_PROBE_SNAPSHOT: 'Snapshot term hoặc profile không khớp. Tải lại danh sách Gen1.',
  INVALID_CATALOG_SNAPSHOT: 'Catalog đã thay đổi. Tải lại danh sách Gen1.',
  INSUFFICIENT_TRAIN_PNL: 'Thiếu PnL hợp lệ trong khoảng Train.',
  NO_ELIGIBLE_PATH: 'Không có cặp Gen1 phù hợp để nối đường.',
  insufficient_pnl_overlap: 'Thiếu ngày PnL chung', below_quality_floor: 'Chất lượng Train dưới ngưỡng',
  same_family_similar_pnl: 'Hai đầu mút quá giống nhau', incompatible_expression: 'Cấu trúc không tương thích',
}
function errorMessage(data: {reason?: string; code?: string; error?: unknown; details?: Record<string, unknown>; httpStatus?: number}) {
  if (data.httpStatus === 401) return 'Cần đăng nhập lại để xác minh tài khoản.'
  const reason = reasons[data.code ?? ''] ?? data.reason ?? String(data.error)
  const detail = Object.entries(data.details ?? {}).map(([k, v]) => (reasons[k] ?? k) + ' ' + JSON.stringify(v))
  return [reason, ...detail].join(' · ')
}

function profileLabel(profile: Probe['profile']) {
  return [profile.instrument, profile.region, profile.universe, 'D' + profile.delay, profile.neutralization].filter(Boolean).join(' · ')
}

function ProbeEvidence({ probe }: { probe: Probe }) {
  const { coverage, provenance } = probe
  return <div>
    <code>{probe.expression}</code>
    <p>{probe.dataset} · {probe.field} · {profileLabel(probe.profile)}</p>
    <small>{coverage.days} ngày · {coverage.source}
      {coverage.start && coverage.end && ' · ' + coverage.start + ' → ' + coverage.end}
      {coverage.missing_reason && ' · ' + coverage.missing_reason}
      {' · '}{provenance.source} G{provenance.generation} · {provenance.source_run_id} / {provenance.source_ref}
      {provenance.evidence_window && ' · ' + provenance.evidence_window.start + ' → ' + provenance.evidence_window.end}
    </small>
    {probe.warnings.map((warning, index) => <p key={index}>{warning}</p>)}
  </div>
}

function PreviewReport({ preview }: { preview: Preview }) {
  const { budget, policies, inputs, source_terms } = preview
  const { vns, path_relinking: path, adaptive_allocation: allocation } = policies
  return <section className="heur-panel heur-stack">
    <h2>Bản xem trước đã niêm phong</h2>
    <p>Digest · <code>{preview.digest}</code></p>
    <p>Hiệu lực đến · {new Date(preview.expires_at).toLocaleString('vi-VN')}</p>
    <p>Profile · {profileLabel(inputs.profile)}</p>
    <p>{inputs.arms.map(arm => arm.arm_id + ' · ' + (modes[arm.mode as RegularMode] ?? arm.mode)
      + ' · seed ' + arm.seed + (arm.allocation ? ' · ' + arm.allocation.toUpperCase() : '')).join(' | ')}</p>
    <p>{phases.map(key =>
      windows[key] + ' ' + inputs.schedule[key].start + ' → ' + inputs.schedule[key].end).join(' · ')}</p>
    <dl className="heur-ledger">
      <div><dt>Lượt đánh giá cục bộ</dt><dd>{budget.local_eval_cap}</dd></div>
      <div><dt>Alpha BRAIN</dt><dd>{budget.brain_sim_cap}</dd></div>
      <div><dt>Alpha probe dùng chung</dt><dd>{budget.shared_probe_cap}</dd></div>
      <div><dt>Tổng trần alpha BRAIN</dt><dd>{budget.total_brain_sim_cap}</dd></div>
      <div><dt>Nhóm multi-sim</dt><dd>{budget.batch_count}</dd></div>
      <div><dt>Chạy đồng thời</dt><dd>{budget.account_concurrency_cap}</dd></div>
      <div><dt>Trần shortlist</dt><dd>{budget.shortlist_cap}</dd></div>
    </dl>
    {vns && <div>
      <h3>Tìm lân cận (VNS)</h3>
      <p>{vns.neighborhood_order.join(' → ')} · Trần nhóm {Object.entries(vns.group_caps).map(([key, cap]) => key + ' ' + cap).join(', ')}</p>
      <p>Chuyển nhóm · {vns.switch_criterion}</p><p>Khởi động lại · {vns.restart_rule}</p>
    </div>}
    {path && <div>
      <h3>Ghép theo đường</h3>
      <p>Chất lượng cặp · {path.quality_rule}</p><p>Đa dạng cặp · {path.diversity_rule}</p>
      <p>{path.cross_dataset ? 'Cho phép ghép khác dataset' : 'Ghép trong cùng dataset'}
        {' · '}{path.min_overlap_days} ngày PnL trùng tối thiểu · Trần {path.step_cap} bước</p>
    </div>}
    {allocation && <div>
      <h3>Phân bổ thích nghi</h3>
      <p>{allocation.objective} · {allocation.min_observations} quan sát tối thiểu · {allocation.exploration_share * 100}% thăm dò</p>
      <p>Trần theo hướng · {Object.entries(allocation.direction_caps).map(([key, cap]) => key + ' ' + cap).join(', ')}</p>
      <p>Phân bổ cố định · {allocation.fixed_fallback}</p>
    </div>}
    {source_terms.length > 0 && <details>
      <summary>Term nguồn · {source_terms.length}</summary>
      <ul>{source_terms.map(term => <li key={term.term_id}><ProbeEvidence probe={term} /></li>)}</ul>
    </details>}
    {(preview.exploratory || preview.warnings.length > 0) && <div className="heur-notice">
      {preview.exploratory && <strong>Exploratory</strong>}
      {preview.warnings.map((warning, index) => <p key={index}>{warning}</p>)}
    </div>}
  </section>
}

function campaignForm(market: Market, draft?: Gen1Draft): HeuristicForm {
  const initial = defaultHeuristicForm(market)
  if (!draft) return initial
  const window = (days: string[]) => ({ start: days[0] ?? '', end: days[days.length - 1] ?? '' })
  return { ...initial, execution: 'offline', profile: draft.profile,
    schedule: { train: window(draft.schedule.train), validation: window(draft.schedule.validation),
      final_is: window(draft.schedule.final), send_batches: [] },
    dataset: draft.datasets[0] ?? '', cross_dataset: false,
    min_pnl_days: draft.minimum_train_days, brain_sim_cap: 0, shared_probe_cap: 0,
    catalog_snapshot_id: draft.catalog_ref, term_snapshot_id: draft.id,
    term_ids: draft.terms.filter(term => term.dataset === draft.datasets[0]).map(term => term.term_id),
  }
}

export function HeuristicLab({ campaignDraft }: { campaignDraft?: Gen1Draft } = {}) {
  const research = useResearch()
  const {region, universe, delay, instrument} = research.ctx
  const neutralizations = [...new Set(research.options.filter(o => o.region === region && o.instrument === instrument &&
    Number(o.delay) === delay && o.universes.includes(universe)).flatMap(o => o.neutralizations))]
  const neutralization = neutralizations.includes('INDUSTRY') ? 'INDUSTRY' : neutralizations[0] ?? 'INDUSTRY'
  const key = JSON.stringify([research.accountKey, region, universe, delay, instrument, neutralization, campaignDraft?.id])
  return <HeuristicWorkspace key={key} market={{...research.ctx, neutralization}} neutralizations={neutralizations}
    campaignDraft={campaignDraft} />
}

function HeuristicWorkspace({market, neutralizations, campaignDraft}: {
  market: Market; neutralizations: string[]; campaignDraft?: Gen1Draft
}) {
  const research = useResearch()
  const { s: session, loading: sessionLoading } = useSession()
  const sessionOk = !sessionLoading && session?.ok === true
  const [search, setSearch] = useSearchParams()
  const studyId = parseStudyIdFromSearch(search.toString())
  const [form, setForm] = useState(() => campaignForm(market, campaignDraft))
  const [step, setStep] = useState<Step>('input')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [confirmedLive, confirmLive] = useState(false)
  const [studies, setStudies] = useState<StudyOption[]>([])
  const [probes, setProbes] = useState<Probe[] | null>(() => campaignDraft?.terms ?? null)
  const [listing, setListing] = useState<ProbeList | null>(null)
  const [reload, setReload] = useState(0)
  const [probeQuery, setProbeQuery] = useState('')
  const [studyError, setStudyError] = useState('')
  const [probeError, setProbeError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const [minObservations, setMinObservations] = useState('')
  const [explorationShare, setExplorationShare] = useState('')
  const [directionCaps, setDirectionCaps] = useState('')
  const [now, setNow] = useState(Date.now)

  const rememberStudy = useCallback(({ study_id, status, paused, status_reason }: StudyOption) => {
    setStudies(previous => {
      const item = { study_id, status, paused, status_reason }
      return previous.some(saved => saved.study_id === study_id)
        ? previous.map(saved => saved.study_id === study_id ? item : saved)
        : [item, ...previous]
    })
  }, [])

  useEffect(() => {
    let active = true
    void api.get<StudyList>(endpoint).then(data => {
      if (!active) return
      if (data.error) {
        setStudyError(errorMessage(data))
        return
      }
      const saved = data.items
      setStudies(previous => [...previous, ...(saved ?? []).filter(item =>
        !previous.some(current => current.study_id === item.study_id))])
    })
    return () => { active = false }
  }, [])

  const {instrument, region, delay, universe, neutralization} = form.profile
  useEffect(() => {
    if (studyId || campaignDraft) return
    let active = true
    let path: string
    try { path = probeUrl({instrument, region, delay, universe, neutralization, settings: {}}) }
    catch (issue) { setProbeError(String(issue)); return }
    setProbeError('')
    setListing(null)
    setProbes(null)
    setForm(current => ({ ...current, dataset: '', term_ids: [], term_snapshot_id: '', catalog_snapshot_id: '' }))
    void api.getTimed<ProbeList>(path, 60000).then(data => {
      if (!active) return
      if (data.error) {
        setProbeError(errorMessage(data))
        return
      }
      if (!Array.isArray(data.items) || !data.term_snapshot_id || !data.catalog_snapshot_id) {
        setProbeError('Phản hồi thiếu danh sách Gen1 hoặc snapshot đã xác minh.')
        return
      }
      setListing(data)
      setProbes(data.items)
      setForm(current => ({ ...current, term_snapshot_id: data.term_snapshot_id, catalog_snapshot_id: data.catalog_snapshot_id }))
    })
    return () => { active = false }
  }, [studyId, campaignDraft, instrument, region, delay, universe, neutralization, reload])

  useEffect(() => {
    if (!preview) return
    const expires = Date.parse(preview.expires_at)
    if (!Number.isFinite(expires)) return
    const timer = window.setTimeout(() => setNow(Date.now()), Math.max(0, expires - Date.now() + 1))
    return () => window.clearTimeout(timer)
  }, [preview])

  const selectableProbes = useMemo(() => {
    const query = probeQuery.trim().toLowerCase()
    return (probes ?? []).filter(probe => !query || [probe.term_id, probe.dataset, probe.field, probe.expression]
      .some(field => field.toLowerCase().includes(query)))
  }, [probes, probeQuery])

  function selectStudy(id: string) {
    setError('')
    if (!id) {
      setStep('input')
      setPreview(null)
      confirmLive(false)
    }
    setSearch(previous => {
      const next = new URLSearchParams(previous)
      if (id) {
        next.set('study', id)
        next.delete('lab')
      } else {
        next.delete('study')
        next.set('lab', 'heuristics')
      }
      return next
    })
  }

  function edit(patch: Partial<HeuristicForm>) {
    setError('')
    setForm(current => ({ ...current, ...patch }))
  }

  function backToInput() {
    setForm(current => preserveFormOnBack(current, preview))
    setPreview(null)
    confirmLive(false)
    setError('')
    setStep('input')
  }

  function toggleProbe(probe: Probe, checked: boolean) {
    const term_ids = checked ? [...form.term_ids, probe.term_id] : form.term_ids.filter(id => id !== probe.term_id)
    const anchor = probes?.find(term => term.term_id === term_ids[0])
    edit({ term_ids, dataset: anchor?.dataset ?? '', profile: anchor?.profile ?? form.profile })
  }

  function editWindow(phase: keyof typeof windows, boundary: keyof PhaseWindow, date: string) {
    setForm(current => ({
      ...current, schedule: { ...current.schedule, [phase]: { ...current.schedule[phase], [boundary]: date } },
    }))
  }

  async function run(task: () => Promise<void>) {
    if (working.current) return
    working.current = true
    setBusy(true)
    setError('')
    try {
      await task()
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem))
    } finally {
      working.current = false
      setBusy(false)
    }
  }

  function requestPreview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    void run(async () => {
      if (pathBlock(form)) throw new Error(pathBlock(form))
      if (!form.term_ids.length) throw new Error('Chọn ít nhất một term probe.')
      if (phases.some(phase => {
        const { start, end } = form.schedule[phase]
        return !start || !end || start > end
      })) throw new Error('Kiểm tra ngày bắt đầu và kết thúc của từng giai đoạn IS.')
      if (!form.cross_dataset && probes?.some(probe => form.term_ids.includes(probe.term_id) && probe.dataset !== form.dataset)) {
        throw new Error('Chọn term cùng dataset hoặc bật Ghép khác dataset.')
      }

      const caps = Object.fromEntries((adaptive ? directionCaps : '').split(',').map(item => item.trim()).filter(Boolean).map(item => {
        const match = /^([^=]+)=(\d+)$/.exec(item)
        if (!match || !match[1].trim() || !Number.isSafeInteger(Number(match[2]))) {
          throw new Error('Nhập trần theo dạng hướng=số, phân cách bằng dấu phẩy.')
        }
        return [match[1].trim(), Number(match[2])]
      }))
      const request = {
        ...buildPreviewRequest(form),
        ...(campaignDraft ? { campaign_probe_draft: campaignDraft.id } : {}),
        ...(!adaptive || minObservations === '' ? {} : { min_observations: Number(minObservations) }),
        ...(!adaptive || explorationShare === '' ? {} : { exploration_share: Number(explorationShare) }),
        ...(Object.keys(caps).length ? { direction_caps: caps } : {}),
      }
      const data = await api.post<Preview | { preview: Preview }>(endpoint + '/preview', request)
      if (data.error) throw new Error(errorMessage(data))
      const sealed = 'preview' in data ? data.preview : data
      if (!sealed?.preview_id || !sealed.digest) throw new Error('Phản hồi thiếu bản xem trước đã niêm phong.')
      setPreview(sealed)
      setNow(Date.now())
      confirmLive(false)
      setStep('preview')
    })
  }

  function confirm() {
    if (!preview) return
    void run(async () => {
      const permission = canConfirmLive(preview, confirmedLive, sessionOk)
      if (!permission.ok) throw new Error(permission.reason)
      const data = await api.post<Study | { study: Study }>(endpoint, {
        preview_id: preview.preview_id, digest: preview.digest, confirmed_live: confirmedLive,
      })
      if (data.error) throw new Error(errorMessage(data))
      const saved = 'study' in data ? data.study : data
      if (!saved?.study_id) throw new Error('Phản hồi thiếu mã ca nghiên cứu.')
      if (saved.status) rememberStudy(saved)
      setPreview(null)
      confirmLive(false)
      setStep('input')
      selectStudy(saved.study_id)
    })
  }

  const ab = form.study_type === 'ab'
  const pathIssue = pathBlock(form)
  const liveBlockers = listing?.live_blockers ?? []
  const liveBlocked = campaignDraft?.synthetic || (!campaignDraft && !listing) || liveBlockers.length > 0
  const adaptive = form.mode === 'adaptive_allocation' || (ab && form.baseline_mode === 'adaptive_allocation')
  const permission = canConfirmLive(preview, confirmedLive, sessionOk, now)
  const numberField = (key: NumericField, label: string) => <label>{label}
    <input type="number" min={0} step={1} required value={Number.isFinite(form[key]) ? form[key] : ''}
      onChange={event => edit({ [key]: event.currentTarget.valueAsNumber })} />
  </label>
  const modeOptions = Object.entries(modes).map(([id, label]) => <option key={id} value={id}>{label}</option>)

  return <main className="heuristics">
    <header className="heur-header">
      <div>
        <h1>{HEURISTIC_LAB_TITLE}</h1>
        <p>Tìm biến thể quanh các alpha tốt và khám phá các công thức trung gian giữa hai alpha đầu vào.</p>
        <small className="mut">Mã kỹ thuật 022</small>
        {!studyId && <ExecutionScope scope={form.profile}><span>{form.study_type === 'ab' ? 'Đối chứng A/B' : 'Ca đơn'}</span></ExecutionScope>}
      </div>
      <DirectionLink region={campaignDraft?.region ?? research.ctx.region} account={research.accountKey}
        hint={campaignDraft ? { kind: 'VNS', origin: 'GEN1', source_campaign: campaignDraft.campaign_id,
          gen1_draft: campaignDraft.id } : { kind: 'VNS', origin: 'PILOT' }} />
      <div className="heur-actions">
        <label>Ca đã lưu <select value={studyId ?? ''} disabled={busy} onChange={event => selectStudy(event.target.value)}>
          <option value="">Ca mới</option>
          {studyId && !studies.some(item => item.study_id === studyId) && <option value={studyId}>{studyId}</option>}
          {studies.map(item => <option value={item.study_id} key={item.study_id}>
            {item.study_id} · {summarizeStudyStatus(item).label}
          </option>)}
        </select></label>
        {studyId && <button type="button" onClick={() => selectStudy('')}>Tạo ca mới</button>}
      </div>
    </header>
    {studyError && <p className="heur-notice" role="alert">Không tải được danh sách ca · {studyError}</p>}
    {studyId ? <StudyDetail key={studyId} studyId={studyId} onLoaded={rememberStudy} /> : <div className="heur-stack">
      <nav className="heur-tabs" aria-label="Các bước thiết lập">
        {(Object.keys(steps) as Step[]).map(item => <span key={item} className="heur-badge"
          aria-current={item === step ? 'step' : undefined}>{item === step ? <strong>{steps[item]}</strong> : steps[item]}</span>)}
      </nav>
      {step === 'input' ? <form className="heur-panel heur-form" onSubmit={requestPreview}>
        <ExecutionFacts facts={[
          ['Lượt tính cục bộ', form.local_eval_cap], ['Ngân sách BRAIN', form.brain_sim_cap],
          ['Trần shortlist', form.shortlist_cap], ['Chế độ', form.execution],
        ]} />
        <fieldset disabled={busy} className="heur-form">
          <legend>Thiết lập ca nghiên cứu</legend>
          <div className="heur-fields">
            <label>Loại ca <select value={form.study_type} onChange={event => edit({ study_type: event.target.value as 'single' | 'ab' })}>
              <option value="single">Ca đơn Regular</option><option value="ab">So sánh A/B</option>
            </select></label>
            <label>Chạy <select value={form.execution} onChange={event => edit({
              execution: event.target.value as HeuristicForm['execution'],
              brain_sim_cap: event.target.value === 'live' ? 20 : 0, shared_probe_cap: 0,
            })}>
              <option value="offline">Offline</option><option value="live" disabled={liveBlocked}>Live BRAIN</option>
            </select></label>
            {!campaignDraft && <label>Neutralization <select value={neutralization}
              onChange={event => edit({profile: {...form.profile, settings: {}, neutralization: event.target.value}})}>
              {[...new Set([neutralization, ...neutralizations])].map(n => <option key={n}>{n}</option>)}
            </select></label>}
            <label>{ab ? 'Phương pháp nhánh A' : 'Phương pháp'} <select value={form.mode} onChange={event =>
              edit({ mode: event.target.value as RegularMode })}>{modeOptions}</select></label>
            {ab && <label>Phương pháp nhánh B (baseline) <select value={form.baseline_mode} onChange={event =>
              edit({ baseline_mode: event.target.value as RegularMode })}>{modeOptions}</select></label>}
            <label>Phân bổ {ab ? 'nhánh A' : ''} <select value={form.allocation} onChange={event =>
              edit({ allocation: event.target.value as HeuristicForm['allocation'] })}>
              <option value="adaptive">Phân bổ thích nghi</option><option value="fixed">Phân bổ cố định</option>
            </select></label>
            {ab && <label>Phân bổ nhánh B <select value={form.baseline_allocation} onChange={event =>
              edit({ baseline_allocation: event.target.value as HeuristicForm['baseline_allocation'] })}>
              <option value="adaptive">Phân bổ thích nghi</option><option value="fixed">Phân bổ cố định</option>
            </select></label>}
            {ab && <label>Yếu tố so sánh A/B <input required value={form.comparison_factor} onChange={event =>
              edit({ comparison_factor: event.target.value })} /></label>}
            {numberField('seed', 'Seed')}
            {adaptive && <>
              <label>Số quan sát tối thiểu <input type="number" min={0} step={1} value={minObservations}
                onChange={event => setMinObservations(event.target.value)} placeholder="Theo chính sách mặc định" /></label>
              <label>Tỷ lệ thăm dò (0–1) <input type="number" min={0} max={1} step="any" value={explorationShare}
                onChange={event => setExplorationShare(event.target.value)} placeholder="Theo chính sách mặc định" /></label>
              <label>Trần theo hướng <input value={directionCaps} onChange={event => setDirectionCaps(event.target.value)}
                placeholder="hướng=số" /></label>
            </>}
          </div>
          <fieldset className="heur-form">
            <legend>Term probe · đã chọn {form.term_ids.length}</legend>
            {liveBlockers.map(code => <small key={code}>{reasons[code] ?? code}</small>)}
            {pathIssue && <p role="status" className="heur-notice">{pathIssue}</p>}
            {listing && <p>Gen1 · {listing.items.length} term khả dụng. {Object.entries(listing.excluded ?? {})
              .map(([key, value]) => (reasons[key] ?? key) + ' ' + value).join(' · ')}</p>}
            {!!listing?.warnings?.length && <details><summary>Cảnh báo · {listing.warnings.length}</summary>
              {listing.warnings.map((warning, index) => <p key={index}>{warning}</p>)}</details>}
            {!campaignDraft && <button type="button" disabled={!probes && !probeError}
              onClick={() => setReload(value => value + 1)}>Tải lại danh sách Gen1</button>}
            <div className="heur-fields">
              <label>Tìm probe <input type="search" value={probeQuery} onChange={event => setProbeQuery(event.target.value)} /></label>
              {numberField('min_pnl_days', 'Số ngày PnL tối thiểu')}
              <label><input type="checkbox" checked={form.cross_dataset} onChange={event =>
                edit({ cross_dataset: event.target.checked })} />Ghép khác dataset (opt-in)</label>
            </div>
            {probeError && <p role="alert">{probeError}</p>}
            {!probes && !probeError && <p role="status">Đang tải term probe…</p>}
            {probes && !selectableProbes.length && <p className="heur-muted">Không có term probe khớp.</p>}
            <div className="heur-table-wrap" role="region" aria-label="Bằng chứng term probe" tabIndex={0}>
              {selectableProbes.map(probe => {
                const selected = form.term_ids.includes(probe.term_id)
                return <label key={probe.term_id}>
                  <input type="checkbox" checked={selected} disabled={!selected && !!form.term_ids.length &&
                    (!compatibleProfiles(form.profile, probe.profile) || (!form.cross_dataset && probe.dataset !== form.dataset))}
                    onChange={event => toggleProbe(probe, event.target.checked)} />
                  <ProbeEvidence probe={probe} />
                </label>
              })}
            </div>
            <div className="heur-fields">
              <label>Snapshot term <input value={form.term_snapshot_id} readOnly /></label>
              <label>Snapshot catalog <input value={form.catalog_snapshot_id} readOnly /></label>
            </div>
          </fieldset>
          <fieldset className="heur-form">
            <legend>Giai đoạn IS và giới hạn</legend>
            {phases.map(phase => <div key={phase} className="heur-fields">
              <label>{windows[phase]} · Từ ngày <input type="date" required value={form.schedule[phase].start}
                onChange={event => editWindow(phase, 'start', event.target.value)} /></label>
              <label>{windows[phase]} · Đến ngày <input type="date" required value={form.schedule[phase].end}
                onChange={event => editWindow(phase, 'end', event.target.value)} /></label>
            </div>)}
            <div className="heur-fields">
              {numberField('local_eval_cap', 'Trần đánh giá cục bộ')}
              {form.execution === 'live' && numberField('brain_sim_cap', 'Trần alpha mô phỏng BRAIN')}
              {numberField('shortlist_cap', 'Trần shortlist')}
              {form.execution === 'live' && numberField('shared_probe_cap', 'Trần alpha probe dùng chung')}
            </div>
          </fieldset>
          <div className="heur-actions"><button className="heur-primary" type="submit"
            disabled={!!pathIssue || !form.term_ids.length || !form.term_snapshot_id || !form.catalog_snapshot_id ||
              (form.execution === 'live' && liveBlocked)}>{busy ? 'Đang xem trước…' : 'Xem trước'}</button></div>
        </fieldset>
      </form> : preview && <>
        <PreviewReport preview={preview} />
        {step === 'confirm' && preview.inputs.execution === 'live' && <div className="heur-panel heur-form">
          <label><input type="checkbox" checked={confirmedLive} disabled={busy} onChange={event => confirmLive(event.target.checked)} />
            Tôi xác nhận chạy Live BRAIN với trần {preview.budget.total_brain_sim_cap} alpha theo bản xem trước này.
          </label>
        </div>}
        {step === 'confirm' && !permission.ok && <p className="heur-notice" role="status">{permission.reason}</p>}
        <div className="heur-actions">
          <button type="button" disabled={busy} onClick={backToInput}>Quay lại chỉnh sửa</button>
          {step === 'preview' ? <button type="button" className="heur-primary" onClick={() => setStep('confirm')}>Đến xác nhận</button>
            : <button type="button" className="heur-primary" disabled={busy || !permission.ok} onClick={confirm}>
              {busy ? 'Đang xác nhận…' : 'Xác nhận'}
            </button>}
        </div>
      </>}
      {error && <p className="heur-notice" role="alert">{error}</p>}
    </div>}
  </main>
}
