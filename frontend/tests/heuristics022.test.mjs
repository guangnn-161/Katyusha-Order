import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildExportUrl,
  buildPreviewRequest,
  canConfirmLive,
  defaultHeuristicForm,
  extractAllocationHistory,
  extractPathRelinkingSteps,
  extractVnsSummary,
  formatCompareRow,
  mapSuperEvidenceState,
  parseStudyIdFromSearch,
  preserveFormOnBack,
  probeUrl, pathBlock, compatibleProfiles,
  studyQueryUrl,
  summarizeLedger,
  summarizeStudyStatus,
} from '../src/features/heuristics/heuristicsModel.mjs'

function previewForm(overrides = {}) {
  return {
    ...defaultHeuristicForm({ region: 'USA', universe: 'TOP3000', neutralization: 'SECTOR' }),
    schedule: {
      train: { start: '2024-01-01', end: '2024-06-30' },
      validation: { start: '2024-07-01', end: '2024-09-30' },
      final_is: { start: '2024-10-01', end: '2024-12-31' },
      send_batches: [],
    },
    catalog_snapshot_id: 'catalog-022',
    term_snapshot_id: 'terms-022',
    term_ids: ['price', 'volume'],
    ...overrides,
  }
}

test('T009 preserves selected form controls when returning from preview', () => {
  const defaults = defaultHeuristicForm('USA')
  assert.equal(defaults.mode, 'vns')
  assert.deepEqual(defaults.term_ids, [])

  const selected = {
    term_ids: ['volume', 'price'],
    local_eval_cap: 48,
    brain_sim_cap: 12,
    shortlist_cap: 4,
    shared_probe_cap: 3,
    cross_dataset: true,
    allocation: 'fixed',
    baseline_allocation: 'adaptive',
  }

  for (const mode of ['vns', 'adaptive_allocation']) {
    const form = previewForm({ ...selected, mode })
    const restored = preserveFormOnBack(form, { inputs: buildPreviewRequest(form) })

    assert.equal(restored.mode, mode)
    for (const [key, value] of Object.entries(selected)) {
      assert.deepEqual(restored[key], value, key)
    }
  }
})

test('T009 builds a single offline VNS request with the selected terms and caps', () => {
  const request = buildPreviewRequest(previewForm({ local_eval_cap: 48, shortlist_cap: 4 }))

  assert.equal(request.study_type, 'single')
  assert.equal(request.execution, 'offline')
  assert.deepEqual(request.arms, [{ arm_id: 'active', mode: 'vns', seed: 0 }])
  assert.equal(request.term_snapshot_id, 'terms-022')
  assert.deepEqual(request.term_ids, ['price', 'volume'])
  assert.equal(request.local_eval_cap, 48)
  assert.equal(request.brain_sim_cap, 0)
  assert.equal(request.shortlist_cap, 4)
})

test('022 queries the complete active market, locks profile settings and guards both Path arms', () => {
  const form = previewForm({term_ids:['left'], mode:'path_relinking'})
  const url = new URL(probeUrl(form.profile), 'https://example.test')
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    instrument:'EQUITY', region:'USA', universe:'TOP3000', delay:'1', neutralization:'SECTOR',
  })
  assert.throws(() => probeUrl({...form.profile,neutralization:''}))
  assert.ok(pathBlock(form))
  assert.throws(() => buildPreviewRequest(form), /hai đầu mút/)
  assert.ok(pathBlock({...form, mode:'vns', study_type:'ab', baseline_mode:'path_relinking'}))
  const pair = {...form,term_ids:['left','right']}
  assert.equal(pathBlock(pair), '')
  assert.equal(buildPreviewRequest(pair).brain_sim_cap, 0)
  assert.equal(buildPreviewRequest(pair).selection_rule, 'validation_sharpe')
  assert.equal(defaultHeuristicForm('USA').brain_sim_cap, 0)
  assert.equal(compatibleProfiles(form.profile, {...form.profile,settings:{decay:2}}), false)
  assert.equal(compatibleProfiles({...form.profile,settings:{a:1,b:2}},{...form.profile,settings:{b:2,a:1}}), true)
})

test('T009 surfaces VNS neighborhood order, switches, restarts, and proposal rejections', () => {
  const policy = {
    neighborhood_order: ['field', 'operator', 'window'],
    group_caps: { field: 12, operator: 8, window: 4 },
    switch_criterion: 'no_improvement',
    restart_rule: 'restart_at_first_group',
  }
  const study = {
    preview: { policies: { vns: policy } },
    arms: [{
      arm_id: 'active',
      mode: 'vns',
      decisions: [
        { stage: 'train', direction: 'field', reason: 'start', excluded: 0 },
        { stage: 'train', direction: 'field', reason: 'wrong_field_type', excluded: 2 },
        { stage: 'train', direction: 'operator', reason: 'no_improvement', excluded: 0 },
        { stage: 'train', direction: 'operator', reason: 'unknown_operator', excluded: 1 },
        { stage: 'train', direction: 'field', reason: 'restart_at_first_group', excluded: 0 },
        { stage: 'train', direction: 'field', reason: 'profile_mismatch', excluded: 3 },
      ],
    }],
  }

  const summary = extractVnsSummary(study)

  assert.deepEqual(summary.group_order, ['field', 'operator', 'window'])
  assert.deepEqual(summary.group_caps, { field: 12, operator: 8, window: 4 })
  assert.equal(summary.switch_criterion, 'no_improvement')
  assert.equal(summary.restart_rule, 'restart_at_first_group')
  assert.deepEqual(summary.switch_reasons, [
    { arm_id: 'active', stage: 'train', direction: 'operator', from: 'field', to: 'operator', reason: 'no_improvement' },
    { arm_id: 'active', stage: 'train', direction: 'field', from: 'operator', to: 'field', reason: 'restart_at_first_group' },
  ])
  assert.deepEqual(summary.rejected_proposals, [
    { arm_id: 'active', stage: 'train', direction: 'field', reason: 'wrong_field_type', excluded: 2 },
    { arm_id: 'active', stage: 'train', direction: 'operator', reason: 'unknown_operator', excluded: 1 },
    { arm_id: 'active', stage: 'train', direction: 'field', reason: 'profile_mismatch', excluded: 3 },
  ])
})

test('T015 applies the same request-level caps to both A/B arms', () => {
  const request = buildPreviewRequest(previewForm({
    study_type: 'ab',
    execution: 'live',
    arm_id: 'treatment',
    baseline_arm_id: 'control',
    seed: 17,
    local_eval_cap: 60,
    brain_sim_cap: 12,
    shortlist_cap: 5,
    shared_probe_cap: 2,
  }))

  assert.equal(request.study_type, 'ab')
  assert.equal(request.execution, 'live')
  // The caps are carried by the request, with no per-arm overrides.
  assert.deepEqual(request.arms, [
    { arm_id: 'control', mode: 'evolution', seed: 17 },
    { arm_id: 'treatment', mode: 'vns', seed: 17 },
  ])
  assert.equal(request.local_eval_cap, 60)
  assert.equal(request.brain_sim_cap, 12)
  assert.equal(request.shortlist_cap, 5)
  assert.equal(request.shared_probe_cap, 2)
  assert.equal(request.baseline_arm_id, 'control')
  assert.equal(request.comparison_factor, 'mode')
})

const now = Date.parse('2026-01-01T00:00:00Z')
const expiresAt = '2026-01-01T00:01:00Z'

test('T015 requires explicit live confirmation, a valid session, and an unexpired preview', () => {
  const preview = { preview_id: 'id', digest: 'd', inputs: { execution: 'live' }, expires_at: expiresAt }
  assert.equal(canConfirmLive({...preview, digest:''}, true, true, now).ok, false)
  assert.equal(canConfirmLive({...preview, preview_id:''}, true, true, now).ok, false)

  assert.equal(canConfirmLive(null, true, true, now).ok, false)
  assert.equal(canConfirmLive(preview, false, true, now).ok, false)
  assert.equal(canConfirmLive(preview, 'true', true, now).ok, false)
  assert.equal(canConfirmLive(preview, true, false, now).ok, false)
  assert.equal(canConfirmLive(preview, true, 1, now).ok, false)
  assert.equal(canConfirmLive(preview, true, true, Date.parse(expiresAt)).ok, false)
  assert.equal(canConfirmLive({ ...preview, expires_at: 'invalid' }, true, true, now).ok, false)
  assert.deepEqual(canConfirmLive(preview, true, true, now), { ok: true, reason: null })
})

test('T015 allows offline confirmation with zero BRAIN budget and no live session', () => {
  const budget = { brain_sim_cap: 0, shared_probe_cap: 0, total_brain_sim_cap: 0 }
  const preview = { preview_id: 'id', digest: 'd', inputs: { execution: 'offline' }, expires_at: expiresAt, budget }

  assert.deepEqual(canConfirmLive(preview, false, false, now), { ok: true, reason: null })
  for (const cap of Object.keys(budget)) {
    const nonzero = { ...preview, budget: { ...budget, [cap]: 1 } }
    assert.equal(canConfirmLive(nonzero, false, false, now).ok, false, cap)
  }
  assert.equal(canConfirmLive(preview, false, false, Date.parse(expiresAt)).ok, false)
})

test('T015 reloads the study ID from the evolution URL', () => {
  assert.equal(studyQueryUrl('study-022'), '/evolution?study=study-022')
  for (const studyId of ['study-022', 'ca nghiên cứu/022+1&2']) {
    const url = new URL(studyQueryUrl(studyId), 'https://example.test')
    assert.equal(url.pathname, '/evolution')
    assert.equal(parseStudyIdFromSearch(url.search), studyId)
  }
  assert.equal(parseStudyIdFromSearch('?study='), null)
  assert.equal(parseStudyIdFromSearch('?tab=ledger'), null)
})

test('T015 distinguishes study status labels and retains their reasons', () => {
  const cases = [
    ['waiting_auth', false, 'Chờ xác thực BRAIN', 'waiting-auth', 'session_expired'],
    ['waiting_brain', false, 'Chờ BRAIN', 'waiting-brain', 'retry_after'],
    ['reconciling', false, 'Đang đối soát lượt nhận', 'reconciling', 'receipt_pending'],
    ['running', false, 'Đang chạy', 'running', null],
    ['completed', false, 'Hoàn tất', 'success', null],
    ['running', true, 'Tạm dừng', 'paused', 'user_paused'],
    ['cancelled', false, 'Đã hủy', 'neutral', 'user_cancelled'],
  ]
  for (const [status, paused, label, tone, reason] of cases) {
    assert.deepEqual(summarizeStudyStatus({ status, paused, status_reason: reason }), {
      label, tone, tone_class: 'heur-status--' + tone, reason,
    }, label)
  }
})

test('T015 formats fractional shared credit and ledger counters', () => {
  const ledger = summarizeLedger({
    local_evals: 8,
    alpha_slots_allocated: 3,
    batches_sent: 1,
    fresh_received: 2,
    shared: 0.5,
    reused: 1,
    pending: 1,
    reconciling: 0,
    caps: {
      local_eval_cap: 60,
      brain_sim_cap: 12,
      batch_count: 2,
      shortlist_cap: 5,
      shared_probe_cap: 2,
      total_brain_sim_cap: 14,
      account_concurrency_cap: 3,
    },
  })

  assert.deepEqual(ledger, {
    local_evals: '8',
    alpha_slots_allocated: '3',
    batches_sent: '1',
    fresh_received: '2',
    shared: '0,5',
    reused: '1',
    pending: '1',
    reconciling: '0',
    caps: {
      local_eval_cap: '60',
      brain_sim_cap: '12',
      batch_count: '2',
      shortlist_cap: '5',
      shared_probe_cap: '2',
      total_brain_sim_cap: '14',
      account_concurrency_cap: '3',
    },
  })
})

test('T015 shows shared credit and report badges while withholding final IS until shortlist lock', () => {
  const row = {
    shared: 1,
    fresh_credit: 2.5,
    pass_per_100_fresh: 40,
    final_is: { covered: 2, missing: 1 },
  }
  const unlocked = formatCompareRow(row, { provisional: true, exploratory: true, shortlist_locked: false })

  assert.equal(unlocked.fresh_credit, 2.5)
  assert.equal(unlocked.shared_credit_label, '0.5 lượt mới/nhánh cho mỗi lượt dùng chung')
  assert.equal(unlocked.pass_per_100_fresh, '40')
  assert.deepEqual(unlocked.badges, ['Tạm tính — còn check bắt buộc', 'Thăm dò — chỉ báo cáo mô tả'])
  assert.equal(Object.hasOwn(unlocked, 'final_is'), false)

  const locked = formatCompareRow(row, { provisional: false, exploratory: false, shortlist_locked: true })
  assert.deepEqual(locked.badges, [])
  assert.deepEqual(locked.final_is, { covered: 2, missing: 1, coverage_label: '2 có dữ liệu · 1 thiếu' })
})

test('T015 renders a null pass rate with zero fresh credit without NaN', () => {
  const row = formatCompareRow({ shared: 0, fresh_credit: 0, pass_per_100_fresh: null }, {})

  assert.equal(row.pass_per_100_fresh, 'Chưa đủ mẫu số (0 lượt mới)')
  assert.equal(row.shared_credit_label, null)
  assert.doesNotMatch(JSON.stringify(row), /NaN/)
})

test('T015 preserves active export filters, including encoded search text', () => {
  const filters = { format: 'json', arm_id: 'test arm', status: 'pending', kind: 'shared', q: 'giá + khối lượng & PnL' }
  const url = new URL(buildExportUrl('study/022', filters), 'https://example.test')

  assert.equal(url.pathname, '/api/heuristics/studies/study%2F022/export')
  assert.deepEqual(Object.fromEntries(url.searchParams), filters)
})

test('T029 reports path endpoints, one-component diffs, overlap, and rejection reasons', () => {
  const decision = {
    stage: 'validation', direction: 'forward', parent_refs: ['alpha-a', 'alpha-b'],
    attempts: 1, excluded: 0, pair_overlap_days: 87,
    structural_novelty: 0.6, pnl_correlation: 0.2,
  }
  const study = {
    arms: [{
      arm_id: 'path',
      mode: 'path_relinking',
      decisions: [
        { ...decision, origin_term_ids: ['price', 'volume'], reason: 'start' },
        {
          ...decision, origin_term_ids: ['price', 'returns'], attempts: 2, excluded: 1,
          reason: 'step_profile_mismatch',
        },
        {
          ...decision, origin_term_ids: ['quality', 'returns'], reason: 'step_accepted',
        },
        {
          ...decision, parent_refs: ['alpha-a', 'alpha-c'], pair_overlap_days: 4,
          excluded: 1, reason: 'pair_overlap_below_minimum',
        },
      ],
    }],
  }

  const { steps, pair_rejections } = extractPathRelinkingSteps(study)

  assert.equal(steps.length, 3)
  assert.deepEqual(steps.map(step => step.component_diff), [
    null, { from: 'volume', to: 'returns' }, { from: 'price', to: 'quality' },
  ])
  assert.deepEqual(steps[1], {
    arm_id: 'path',
    stage: 'validation',
    direction: 'forward',
    endpoints: { from: 'alpha-a', to: 'alpha-b' },
    reason: 'step_profile_mismatch',
    attempts: 2,
    excluded: 1,
    origin_term_ids: ['price', 'returns'],
    component_diff: { from: 'volume', to: 'returns' },
    overlap_days: 87,
    structural_novelty: { label: 'Khác biệt cấu trúc', value: 0.6 },
    pnl_correlation: { label: 'Tương quan PnL', value: 0.2 },
  })
  assert.deepEqual(pair_rejections, [{
    arm_id: 'path',
    stage: 'validation',
    direction: 'forward',
    endpoints: { from: 'alpha-a', to: 'alpha-c' },
    reason: 'pair_overlap_below_minimum',
    excluded: 1,
  }])
})

test('T033 preserves directional allocation metrics and distinguishes allocation states', () => {
  const policy = {
    objective: 'validation_reward',
    min_observations: 3,
    exploration_share: 0.25,
    direction_caps: { field: 8, operator: 6 },
    fixed_fallback: true,
  }
  const decisions = [
    { direction: 'field', attempts: 3, excluded: 1, reward: 0, reason: 'fixed_warmup' },
    { direction: 'operator', attempts: 4, excluded: 2, reason: 'fixed_fallback_missing_feedback' },
    { direction: 'field', attempts: 2, excluded: 0, reward: 0.4, reason: 'fixed' },
    { direction: 'operator', attempts: 5, excluded: 1, reward: 0.75, reason: 'adaptive' },
  ].map(decision => ({ stage: 'validation', ...decision }))
  const study = {
    preview: { policies: { adaptive_allocation: policy } },
    arms: [{ arm_id: 'allocation', mode: 'adaptive_allocation', decisions }],
  }

  const { history, ...settings } = extractAllocationHistory(study)

  assert.deepEqual(settings, policy)
  assert.deepEqual(history, [
    {
      ...decisions[0], arm_id: 'allocation', cap: 8, state: 'fixed_warmup',
      state_label: 'Phân bổ cố định · Đang lấy mẫu ban đầu',
    },
    {
      ...decisions[1], arm_id: 'allocation', cap: 6, reward: null, state: 'fixed_fallback_missing_feedback',
      state_label: 'Phân bổ cố định · Thiếu phản hồi',
    },
    // Plain fixed allocation retains its reason and has no state badge.
    { ...decisions[2], arm_id: 'allocation', cap: 8, state: null, state_label: null },
    {
      ...decisions[3], arm_id: 'allocation', cap: 6, state: 'adaptive',
      state_label: 'Phân bổ thích nghi',
    },
  ])
})

for (const factor of ['combo', 'selection']) {
  test('T037 builds the SuperAlpha A/B request for the ' + factor + ' toggle', () => {
    const form = previewForm({ study_type: 'super_ab', arm_id: 'adaptive', baseline_arm_id: 'grid' })
    const superControl = {
      ...form.super_control,
      factor,
      component_scope_id: 'cohort-022',
      fixed_expression: 'rank(sharpe)',
      expected_component_count: 6,
      trial_cap: 9,
    }
    const request = buildPreviewRequest({ ...form, super_control: superControl })

    assert.equal(request.study_type, 'super_ab')
    assert.equal(request.baseline_arm_id, 'grid')
    assert.equal(request.comparison_factor, factor)
    assert.deepEqual(request.arms, [
      { arm_id: 'grid', mode: 'super_grid', seed: 0 },
      { arm_id: 'adaptive', mode: 'super_adaptive', seed: 0 },
    ])
    assert.deepEqual(request.super_control, superControl)
  })
}

test('T037 maps SuperAlpha evidence, component counts, and budget acceptance independently', () => {
  const accepted = 'Đã tính vào ngân sách BRAIN'
  const excluded = 'Không phát sinh lượt BRAIN mới'
  const pending = 'Tính vào ngân sách khi BRAIN thực nhận'
  const cases = [
    {
      state: 'matched', label: 'Bằng chứng khớp', verified: 6, reason: null,
      accounting: { state: 'received', fresh_credit_by_arm: {} }, budget: true, budgetLabel: accepted,
    },
    {
      state: 'missing_components', label: 'Thiếu bằng chứng thành phần', verified: 4, reason: 'two_missing',
      accounting: { state: 'reused', fresh_credit_by_arm: {} }, budget: false, budgetLabel: excluded,
    },
    {
      state: 'context_mismatch', label: 'Sai bối cảnh', verified: 6, reason: 'unexpected_region',
      accounting: { state: 'pending', fresh_credit_by_arm: {} }, budget: null, budgetLabel: pending,
    },
    {
      state: 'cohort_mismatch', label: 'Sai tập thành phần', verified: 6, reason: 'different_cohort',
      accounting: { state: 'shared', fresh_credit_by_arm: { adaptive: 0.5 } }, budget: true, budgetLabel: accepted,
    },
  ]

  for (const { state, label, verified, reason, accounting, budget, budgetLabel } of cases) {
    const evidence = mapSuperEvidenceState({
      evidence_state: state, expected_component_count: 6, verified_component_count: verified, reason,
    }, accounting)

    assert.deepEqual(evidence, {
      evidence_state: state,
      label,
      expected_component_count: 6,
      verified_component_count: verified,
      reason,
      accepted_budget: budget,
      accepted_budget_label: budgetLabel,
    }, state)
  }
})
