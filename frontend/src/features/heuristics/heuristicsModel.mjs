export const HEURISTIC_LAB_TITLE = 'Tìm kiếm lân cận & nối đường (VNS / Path Relinking)'

export const HEURISTIC_MODES = Object.freeze([
  Object.freeze({ id: 'vns', label: 'Tìm kiếm lân cận biến đổi (VNS)', baseline: false, active: true }),
  Object.freeze({ id: 'path_relinking', label: 'Nối đường giữa hai ứng viên', baseline: false, active: true }),
  Object.freeze({ id: 'adaptive_allocation', label: 'Phân bổ thích nghi', baseline: false, active: true }),
  Object.freeze({ id: 'evolution', label: 'Tiến hóa', baseline: true, active: false }),
  Object.freeze({ id: 'memetic_legacy', label: 'Memetic đời đầu', baseline: true, active: false }),
  Object.freeze({ id: 'memetic_neworder', label: 'Memetic New Order', baseline: true, active: false }),
  Object.freeze({ id: 'super_grid', label: 'SuperAlpha · Tìm kiếm lưới', baseline: true, active: false }),
  Object.freeze({ id: 'super_adaptive', label: 'SuperAlpha · Tìm kiếm thích nghi', baseline: false, active: true }),
])

const number = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 2 })
const isRegularMode = (mode) => HEURISTIC_MODES.some(({ id }) => id === mode && !id.startsWith('super_'))

export function defaultHeuristicForm(market) {
  const profile = typeof market === 'string' ? { region: market } : market
  return {
    study_type: 'single',
    execution: 'offline',
    profile: {
      instrument: profile.instrument ?? 'EQUITY',
      region: profile.region,
      universe: profile.universe ?? '',
      delay: profile.delay ?? 1,
      neutralization: profile.neutralization ?? '',
      settings: { ...profile.settings },
    },
    schedule: {
      train: { start: '', end: '' },
      validation: { start: '', end: '' },
      final_is: { start: '', end: '' },
      send_batches: [],
    },
    mode: 'vns',
    arm_id: 'active',
    baseline_mode: 'evolution',
    baseline_arm_id: 'baseline',
    seed: 0,
    allocation: 'adaptive',
    baseline_allocation: 'fixed',
    comparison_factor: '',
    catalog_snapshot_id: '',
    term_snapshot_id: '',
    term_ids: [],
    dataset: '',
    cross_dataset: false,
    min_pnl_days: 20,
    selection_rule: 'validation_sharpe',
    local_eval_cap: 100,
    brain_sim_cap: 0,
    shortlist_cap: 10,
    shared_probe_cap: 0,
    super_control: {
      factor: 'selection',
      fixed_expression: '',
      component_scope_id: '',
      expected_component_count: 0,
      cohort_rule: '',
      trial_cap: 20,
    },
  }
}

export function preserveFormOnBack(form, _preview) {
  return form
}

function requiredId(value, field) {
  if (typeof value !== 'string' || !value.trim()) throw new TypeError('Thiếu ' + field)
  return value
}

function count(value, field, minimum = 0) {
  if (!Number.isSafeInteger(value) || value < minimum) throw new RangeError(field + ' phải là số nguyên từ ' + minimum)
  return value
}

function phaseWindow({ start, end }, phase) {
  for (const date of [start, end]) {
    const parsed = new Date(date + 'T00:00:00Z')
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !Number.isFinite(parsed.getTime()) ||
        parsed.toISOString().slice(0, 10) !== date) {
      throw new TypeError('Ngày không hợp lệ trong ' + phase)
    }
  }
  if (start > end) throw new RangeError('Ngày bắt đầu sau ngày kết thúc trong ' + phase)
  return { start, end }
}

export function probeUrl({ instrument, region, universe, delay, neutralization }) {
  const params = new URLSearchParams({
    instrument: requiredId(instrument, 'instrument'),
    region: requiredId(region, 'region'),
    universe: requiredId(universe, 'universe'),
    delay: String(count(delay, 'delay')),
    neutralization: requiredId(neutralization, 'neutralization'),
  })
  return '/heuristics/probes?' + params
}

export function compatibleProfiles(a, b) {
  const settings = profile => JSON.stringify(Object.entries(profile.settings).sort(([k], [l]) => k.localeCompare(l)))
  return probeUrl(a) === probeUrl(b) && settings(a) === settings(b)
}

export function pathBlock(form) {
  const path = form.mode === 'path_relinking' || (form.study_type === 'ab' && form.baseline_mode === 'path_relinking')
  if (path && new Set(form.term_ids).size < 2) return 'Path Relinking cần hai đầu mút Gen1 khác nhau cùng profile.'
  return ''
}

export function buildPreviewRequest(form) {
  const {
    study_type, execution, profile, schedule, seed, mode, baseline_mode,
    allocation, baseline_allocation, comparison_factor,
  } = form
  if (!['single', 'ab', 'super_ab'].includes(study_type)) throw new TypeError('Loại ca không hợp lệ')
  if (!['offline', 'live'].includes(execution)) throw new TypeError('Cách thực thi không hợp lệ')
  if (!Number.isSafeInteger(seed)) throw new TypeError('seed phải là số nguyên')
  const tolerance = form.pilot_sharpe_tolerance
  if (tolerance !== undefined && (!Number.isFinite(tolerance) || tolerance < 0)) {
    throw new RangeError('pilot_sharpe_tolerance phải là số không âm')
  }

  const live = execution === 'live'
  const superStudy = study_type === 'super_ab'
  if (!superStudy && pathBlock(form)) throw new TypeError(pathBlock(form))
  const arm = {
    arm_id: requiredId(form.arm_id, 'arm_id'),
    mode: superStudy ? 'super_adaptive' : mode,
    seed,
    ...(mode === 'adaptive_allocation' && !superStudy ? { allocation } : {}),
  }
  const arms = [arm]
  if (!superStudy && !isRegularMode(mode)) throw new TypeError('Nhánh chính phải dùng chế độ Regular')

  if (study_type !== 'single') {
    if (!superStudy && !isRegularMode(baseline_mode)) throw new TypeError('Nhánh đối chứng phải dùng chế độ Regular')
    const baselineId = requiredId(form.baseline_arm_id, 'baseline_arm_id')
    if (baselineId === arm.arm_id) throw new TypeError('Hai nhánh phải có ID riêng')
    arms.unshift({
      arm_id: baselineId,
      mode: superStudy ? 'super_grid' : baseline_mode,
      seed,
      ...(baseline_mode === 'adaptive_allocation' && !superStudy ? { allocation: baseline_allocation } : {}),
    })
  }

  const send_batches = live ? schedule.send_batches.map(({ arm_id, batch, max_alphas }) => {
    if (!arms.some((item) => item.arm_id === arm_id)) throw new TypeError('Lịch gửi có nhánh ngoài ca')
    return { arm_id, batch: count(batch, 'batch', 1), max_alphas: count(max_alphas, 'max_alphas', 1) }
  }) : []
  const request = {
    study_type,
    execution,
    profile: {
      instrument: profile.instrument,
      region: profile.region,
      universe: profile.universe,
      delay: count(profile.delay, 'delay'),
      neutralization: profile.neutralization,
      settings: { ...profile.settings },
    },
    schedule: {
      train: phaseWindow(schedule.train, 'Train'),
      validation: phaseWindow(schedule.validation, 'Validation'),
      final_is: phaseWindow(schedule.final_is, 'Final IS'),
      send_batches,
    },
    arms,
    catalog_snapshot_id: requiredId(form.catalog_snapshot_id, 'catalog_snapshot_id'),
    selection_rule: form.selection_rule,
    cross_dataset: form.cross_dataset,
    min_pnl_days: count(form.min_pnl_days, 'min_pnl_days'),
    local_eval_cap: count(form.local_eval_cap, 'local_eval_cap'),
    brain_sim_cap: live ? count(form.brain_sim_cap, 'brain_sim_cap') : 0,
    shortlist_cap: count(form.shortlist_cap, 'shortlist_cap'),
    shared_probe_cap: live ? count(form.shared_probe_cap, 'shared_probe_cap') : 0,
    ...(tolerance === undefined ? {} : { pilot_sharpe_tolerance: tolerance }),
    ...(form.dataset ? { dataset: form.dataset } : {}),
  }

  if (superStudy) {
    const control = form.super_control
    if (!['selection', 'combo'].includes(control.factor)) throw new TypeError('Yếu tố SuperAlpha không hợp lệ')
    return {
      ...request,
      baseline_arm_id: form.baseline_arm_id,
      comparison_factor: control.factor,
      super_control: {
        factor: control.factor,
        fixed_expression: control.fixed_expression,
        component_scope_id: requiredId(control.component_scope_id, 'component_scope_id'),
        expected_component_count: count(control.expected_component_count, 'expected_component_count'),
        cohort_rule: control.cohort_rule,
        trial_cap: count(control.trial_cap, 'trial_cap'),
      },
    }
  }

  const regularRequest = {
    ...request,
    term_snapshot_id: requiredId(form.term_snapshot_id, 'term_snapshot_id'),
    term_ids: form.term_ids.map((id) => requiredId(id, 'term_ids')),
  }
  if (study_type === 'single') return regularRequest
  const comparesAllocation = mode === 'adaptive_allocation' && mode === baseline_mode && allocation !== baseline_allocation
  return {
    ...regularRequest,
    baseline_arm_id: form.baseline_arm_id,
    comparison_factor: comparison_factor.trim() || (comparesAllocation ? 'allocation' : 'mode'),
  }
}

export function canConfirmLive(preview, confirmedLive, sessionOk, now = Date.now()) {
  if (!preview) return { ok: false, reason: 'Hãy tạo bản xem trước' }
  if (!preview.preview_id || !preview.digest || !['offline', 'live'].includes(preview.inputs?.execution)) {
    return { ok: false, reason: 'Thiếu ID, digest hoặc chế độ của bản xem trước' }
  }
  const expiresAt = Date.parse(preview.expires_at)
  if (!Number.isFinite(expiresAt) || !Number.isFinite(now) || expiresAt <= now) {
    return { ok: false, reason: 'Bản xem trước đã hết hạn' }
  }
  if (preview.inputs.execution === 'offline') {
    const { brain_sim_cap, shared_probe_cap, total_brain_sim_cap } = preview.budget ?? {}
    if (brain_sim_cap !== 0 || shared_probe_cap !== 0 || total_brain_sim_cap !== 0) {
      return { ok: false, reason: 'Ca offline cần ngân sách BRAIN bằng 0' }
    }
    return { ok: true, reason: null }
  }
  if (confirmedLive !== true) return { ok: false, reason: 'Hãy xác nhận chạy live trên BRAIN' }
  if (sessionOk !== true) return { ok: false, reason: 'Cần phiên BRAIN còn hiệu lực' }
  return { ok: true, reason: null }
}

export function studyQueryUrl(studyId) {
  return '/evolution?' + new URLSearchParams({ study: studyId })
}

export function parseStudyIdFromSearch(search) {
  return new URLSearchParams(search).get('study') || null
}

export function dossierLinkUrl(ref, studyId) {
  const params = new URLSearchParams({ source: 'all', alpha: ref })
  if (studyId) params.set('study', studyId)
  return '/results?' + params
}

export function summarizeLedger(ledger) {
  const { caps } = ledger
  return {
    local_evals: number.format(ledger.local_evals),
    alpha_slots_allocated: number.format(ledger.alpha_slots_allocated),
    batches_sent: number.format(ledger.batches_sent),
    fresh_received: number.format(ledger.fresh_received),
    shared: number.format(ledger.shared),
    reused: number.format(ledger.reused),
    pending: number.format(ledger.pending),
    reconciling: number.format(ledger.reconciling),
    caps: {
      local_eval_cap: number.format(caps.local_eval_cap),
      brain_sim_cap: number.format(caps.brain_sim_cap),
      batch_count: number.format(caps.batch_count),
      shortlist_cap: number.format(caps.shortlist_cap),
      shared_probe_cap: number.format(caps.shared_probe_cap),
      total_brain_sim_cap: number.format(caps.total_brain_sim_cap),
      account_concurrency_cap: number.format(caps.account_concurrency_cap),
    },
  }
}

export function formatCompareRow(row, comparison) {
  const { final_is, pass_per_100_fresh, ...fields } = row
  const badges = []
  if (comparison?.provisional) badges.push('Tạm tính — còn check bắt buộc')
  if (comparison?.exploratory) badges.push('Thăm dò — chỉ báo cáo mô tả')
  return {
    ...fields,
    badges,
    pass_per_100_fresh: row.fresh_credit > 0 && Number.isFinite(pass_per_100_fresh)
      ? number.format(pass_per_100_fresh)
      : 'Chưa đủ mẫu số (0 lượt mới)',
    shared_credit_label: row.shared > 0 ? '0.5 lượt mới/nhánh cho mỗi lượt dùng chung' : null,
    ...(comparison?.shortlist_locked === true && final_is ? {
      final_is: {
        ...final_is,
        coverage_label: number.format(final_is.covered) + ' có dữ liệu · ' + number.format(final_is.missing) + ' thiếu',
      },
    } : {}),
  }
}

const statusPresentation = {
  preview: ['Bản xem trước', 'neutral'],
  queued: ['Đang xếp hàng', 'neutral'],
  running: ['Đang chạy', 'running'],
  waiting_auth: ['Chờ xác thực BRAIN', 'waiting-auth'],
  waiting_brain: ['Chờ BRAIN', 'waiting-brain'],
  reconciling: ['Đang đối soát lượt nhận', 'reconciling'],
  completed: ['Hoàn tất', 'success'],
  failed: ['Thất bại', 'error'],
  cancelled: ['Đã hủy', 'neutral'],
}

export function summarizeStudyStatus({ status, paused, status_reason }) {
  let [label, tone] = statusPresentation[status]
  if (paused && !['completed', 'failed', 'cancelled'].includes(status)) {
    if (['waiting_auth', 'waiting_brain', 'reconciling'].includes(status)) {
      label = 'Tạm dừng · ' + label
    } else {
      label = 'Tạm dừng'
      tone = 'paused'
    }
  }
  return { label, tone, tone_class: 'heur-status--' + tone, reason: status_reason }
}

export function extractVnsSummary(study) {
  const policy = study.preview.policies.vns
  const group_order = [...(policy?.neighborhood_order ?? [])]
  const switch_reasons = []
  const rejected_proposals = []

  for (const arm of study.arms.filter(({ mode }) => mode === 'vns')) {
    const priorGroupByStage = new Map()
    for (const { stage, direction, reason, excluded } of arm.decisions) {
      const entry = { arm_id: arm.arm_id, stage, direction, reason }
      if (excluded > 0) rejected_proposals.push({ ...entry, excluded })
      if (!group_order.includes(direction)) continue
      const from = priorGroupByStage.get(stage)
      if (from !== undefined && from !== direction) switch_reasons.push({ ...entry, from, to: direction })
      priorGroupByStage.set(stage, direction)
    }
  }

  return {
    group_order,
    group_caps: { ...policy?.group_caps },
    switch_criterion: policy?.switch_criterion ?? null,
    restart_rule: policy?.restart_rule ?? null,
    switch_reasons,
    rejected_proposals,
  }
}

function termChange(previous, current) {
  if (!previous?.length || previous.length !== current.length) return null
  const remaining = [...current]
  const removed = []
  for (const id of previous) {
    const index = remaining.indexOf(id)
    if (index === -1) removed.push(id)
    else remaining.splice(index, 1)
  }
  return removed.length === 1 && remaining.length === 1
    ? { from: removed[0], to: remaining[0] }
    : null
}

export function extractPathRelinkingSteps(study) {
  const steps = []
  const pair_rejections = []
  for (const arm of study.arms.filter(({ mode }) => mode === 'path_relinking')) {
    const priorTermsByPair = new Map()
    for (const decision of arm.decisions) {
      const {
        stage, direction, attempts, excluded, reason, parent_refs = [], origin_term_ids = [],
        pair_overlap_days, structural_novelty, pnl_correlation,
      } = decision
      const endpoints = { from: parent_refs[0] ?? null, to: parent_refs[1] ?? null }
      const entry = { arm_id: arm.arm_id, stage, direction, endpoints, reason }
      if (attempts <= excluded) {
        if (excluded > 0) pair_rejections.push({ ...entry, excluded })
        continue
      }

      const pair = endpoints.from && endpoints.to ? JSON.stringify([stage, endpoints.from, endpoints.to]) : null
      const singleStep = attempts - excluded === 1
      // Only consecutive decisions with an identifiable pair can support a term diff.
      const priorTerms = pair ? priorTermsByPair.get(pair) : undefined
      steps.push({
        ...entry,
        attempts,
        excluded,
        origin_term_ids: [...origin_term_ids],
        component_diff: singleStep ? termChange(priorTerms, origin_term_ids) : null,
        overlap_days: pair_overlap_days ?? null,
        structural_novelty: { label: 'Khác biệt cấu trúc', value: structural_novelty ?? null },
        pnl_correlation: { label: 'Tương quan PnL', value: pnl_correlation ?? null },
      })
      if (pair) priorTermsByPair.set(pair, singleStep ? origin_term_ids : undefined)
    }
  }
  return { steps, pair_rejections }
}

const allocationLabels = {
  fixed_warmup: 'Phân bổ cố định · Đang lấy mẫu ban đầu',
  fixed_fallback_missing_feedback: 'Phân bổ cố định · Thiếu phản hồi',
  adaptive: 'Phân bổ thích nghi',
}

export function extractAllocationHistory(study) {
  const policy = study.preview.policies.adaptive_allocation
  const history = study.arms
    .filter(({ mode }) => mode === 'adaptive_allocation')
    .flatMap(({ arm_id, decisions }) => decisions.map(({ stage, direction, attempts, excluded, reward, reason }) => {
      const state = /\b(fixed_warmup|fixed_fallback_missing_feedback|adaptive)\b/.exec(reason)?.[1]
        ?? (Object.prototype.hasOwnProperty.call(allocationLabels, direction) ? direction : null)
      return {
        arm_id, stage, direction, attempts, excluded, reason,
        reward: reward ?? null,
        cap: policy?.direction_caps[direction] ?? null,
        state,
        state_label: state ? allocationLabels[state] : null,
      }
    }))
  return {
    objective: policy?.objective ?? null,
    min_observations: policy?.min_observations ?? null,
    exploration_share: policy?.exploration_share ?? null,
    direction_caps: { ...policy?.direction_caps },
    fixed_fallback: policy?.fixed_fallback ?? null,
    history,
  }
}

const evidenceLabels = {
  matched: 'Bằng chứng khớp',
  missing_components: 'Thiếu bằng chứng thành phần',
  context_mismatch: 'Sai bối cảnh',
  cohort_mismatch: 'Sai tập thành phần',
}

export function mapSuperEvidenceState(superTrial, accounting) {
  const { evidence_state, expected_component_count, verified_component_count, reason } = superTrial
  let accepted_budget = null
  if (accounting) {
    if (accounting.state === 'received' || Object.values(accounting.fresh_credit_by_arm).some((credit) => credit > 0)) {
      accepted_budget = true
    } else if (accounting.state === 'reused' || accounting.state === 'released') {
      accepted_budget = false
    }
  }
  return {
    evidence_state,
    label: evidenceLabels[evidence_state],
    expected_component_count,
    verified_component_count,
    reason,
    accepted_budget,
    accepted_budget_label: accepted_budget === true ? 'Đã tính vào ngân sách BRAIN'
      : accepted_budget === false ? 'Không phát sinh lượt BRAIN mới'
        : 'Tính vào ngân sách khi BRAIN thực nhận',
  }
}

export function buildExportUrl(studyId, filters = {}) {
  const params = new URLSearchParams({ format: filters.format ?? 'csv' })
  for (const key of ['arm_id', 'status', 'kind', 'q']) {
    if (filters[key]) params.set(key, filters[key])
  }
  return '/api/heuristics/studies/' + encodeURIComponent(studyId) + '/export?' + params
}
