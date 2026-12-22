export type RegularMode = 'vns' | 'path_relinking' | 'adaptive_allocation' | 'evolution'
  | 'memetic_legacy' | 'memetic_neworder'
export type SuperMode = 'super_grid' | 'super_adaptive'
export type HeuristicMode = RegularMode | SuperMode
export type StudyType = 'single' | 'ab' | 'super_ab'
export type Execution = 'offline' | 'live'
export type Allocation = 'adaptive' | 'fixed'
export type JsonValue = null | boolean | number | string | JsonValue[] | JsonObject
export interface JsonObject { [key: string]: JsonValue }

export interface HeuristicModeOption {
  readonly id: HeuristicMode
  readonly label: string
  readonly baseline: boolean
  readonly active: boolean
}

export const HEURISTIC_LAB_TITLE: string
export const HEURISTIC_MODES: readonly HeuristicModeOption[]

export interface Profile {
  instrument: string
  region: string
  universe: string
  delay: number
  neutralization: string
  settings: JsonObject
}

export type Market = string | (Pick<Profile, 'region'> & Partial<Omit<Profile, 'region'>>)

export interface PhaseWindow { start: string; end: string }
export interface Schedule {
  train: PhaseWindow
  validation: PhaseWindow
  final_is: PhaseWindow
  send_batches: Array<{ arm_id: string; batch: number; max_alphas: number }>
}
export interface ArmInput<Mode extends HeuristicMode = HeuristicMode> {
  arm_id: string
  mode: Mode
  seed: number
  allocation?: Allocation
}
export interface SuperControl {
  factor: 'selection' | 'combo'
  fixed_expression: string
  component_scope_id: string
  expected_component_count: number
  cohort_rule: string
  trial_cap: number
}

interface PreviewCommon {
  execution: Execution
  profile: Profile
  schedule: Schedule
  catalog_snapshot_id: string
  selection_rule: string
  dataset?: string
  cross_dataset?: boolean
  min_pnl_days?: number
  local_eval_cap?: number
  brain_sim_cap?: number
  shortlist_cap?: number
  shared_probe_cap?: number
  pilot_sharpe_tolerance?: number
}

interface RegularInputs {
  term_snapshot_id: string
  term_ids: string[]
}

export type PreviewRequest = PreviewCommon & (
  | (RegularInputs & { study_type: 'single'; arms: [ArmInput<RegularMode>] })
  | (RegularInputs & {
      study_type: 'ab'
      arms: [ArmInput<RegularMode>, ArmInput<RegularMode>]
      baseline_arm_id: string
      comparison_factor: string
    })
  | {
      study_type: 'super_ab'
      arms: [ArmInput<'super_grid'>, ArmInput<'super_adaptive'>]
          | [ArmInput<'super_adaptive'>, ArmInput<'super_grid'>]
      baseline_arm_id: string
      comparison_factor?: string
      super_control: SuperControl
    }
)

export interface HeuristicForm extends Required<Omit<PreviewCommon, 'pilot_sharpe_tolerance'>>, RegularInputs {
  study_type: StudyType
  mode: HeuristicMode
  arm_id: string
  baseline_mode: HeuristicMode
  baseline_arm_id: string
  seed: number
  allocation: Allocation
  baseline_allocation: Allocation
  comparison_factor: string
  super_control: SuperControl
  pilot_sharpe_tolerance?: number
}

export interface Budget {
  local_eval_cap: number
  brain_sim_cap: number
  batch_count: number
  shortlist_cap: number
  shared_probe_cap: number
  total_brain_sim_cap: number
  account_concurrency_cap: number
}

export type VnsGroup = 'numeric_parameter' | 'compatible_transform' | 'term_replace'

export interface Policies {
  vns?: {
    neighborhood_order: VnsGroup[]
    group_caps: Record<string, number>
    switch_criterion: string
    restart_rule: string
  }
  path_relinking?: {
    quality_rule: string
    diversity_rule: string
    cross_dataset: boolean
    min_overlap_days: number
    step_cap: number
  }
  adaptive_allocation?: {
    objective: string
    min_observations: number
    exploration_share: number
    direction_caps: Record<string, number>
    fixed_fallback: string
  }
  super_control?: SuperControl
}

export interface Coverage {
  days: number
  start: string | null
  end: string | null
  source: 'brain' | 'saved_pnl' | 'estimated'
  missing_reason: string | null
}

export interface Probe {
  term_id: string
  expression: string
  dataset: string
  field: string
  profile: Profile
  provenance: {
    source: 'memetic'
    generation: 1
    source_run_id: string
    source_ref: string
    evidence_window?: PhaseWindow
  }
  coverage: Coverage
  warnings: string[]
}

export interface Preview {
  preview_id: string
  study_id: string
  digest: string
  expires_at: string
  inputs: PreviewRequest
  budget: Budget
  policies: Policies
  source_terms: Probe[]
  exploratory: boolean
  warnings: string[]
}

export interface LedgerEntry {
  candidate_id: string
  arm_ids: string[]
  receipt_id: string | null
  batch_id: string | null
  state: 'reserved' | 'received' | 'reused' | 'pending' | 'reconciling' | 'released'
  fresh_credit_by_arm: Record<string, number>
  fresh_pass_credit_by_arm: Record<string, number>
  reused_from_study_id?: string
}
export interface Ledger {
  caps: Budget
  local_evals: number
  alpha_slots_allocated: number
  batches_sent: number
  fresh_received: number
  shared: number
  reused: number
  pending: number
  reconciling: number
  entries: LedgerEntry[]
}
export type LedgerCounts = Omit<Ledger, 'caps' | 'entries'>
export type LedgerSummary = Record<keyof LedgerCounts, string> & { caps: Record<keyof Budget, string> }

export interface FinalIsComparison {
  covered: number
  missing: number
  median_sharpe: number | null
  pnl_correlation: number | null
  overlap_days: number
}
export interface CompareRow {
  arm_id: string
  pool_size: number
  shortlist_size: number
  shortlist_pass: number
  shortlist_fail: number
  shortlist_pending: number
  shared: number
  reused: number
  pending: number
  reconciling: number
  fresh_received: number
  fresh_credit: number
  fresh_pass_credit: number
  pass_per_100_fresh: number | null
  field_families: number
  template_families: number
  local_eval_ms: number
  final_is?: FinalIsComparison
}
export interface Comparison {
  rows: CompareRow[]
  shortlist_overlap: number
  fresh_received_total: number
  provisional: boolean
  exploratory: boolean
}
export type CompareContext = Pick<Comparison, 'provisional' | 'exploratory'> & { shortlist_locked?: boolean }
export type FormattedCompareRow = Omit<CompareRow, 'pass_per_100_fresh' | 'final_is'> & {
  badges: string[]
  pass_per_100_fresh: string
  shared_credit_label: string | null
  final_is?: FinalIsComparison & { coverage_label: string }
}

export type StudyStatus = 'preview' | 'queued' | 'running' | 'waiting_auth' | 'waiting_brain'
  | 'reconciling' | 'completed' | 'failed' | 'cancelled'
export type StatusTone = 'neutral' | 'running' | 'waiting-auth' | 'waiting-brain'
  | 'reconciling' | 'success' | 'error' | 'paused'
export interface StudyStatusSummary {
  label: string
  tone: StatusTone
  tone_class: `heur-status--${StatusTone}`
  reason: string | null
}

export type Stage = 'train' | 'validation'
export interface Decision {
  stage: Stage
  direction: string
  attempts: number
  excluded: number
  reason: string
  reward?: number | null
  parent_refs?: string[]
  origin_term_ids?: string[]
  pair_overlap_days?: number
  pnl_correlation?: number | null
  structural_novelty?: number | null
}
export interface Arm {
  arm_id: string
  mode: HeuristicMode
  candidate_ids: string[]
  shortlist: Array<{
    rank: number
    candidate_id: string
    settings: JsonObject
    expression?: string
    selection?: string
    combo?: string
  }>
  local_evals: number
  brain_slots_allocated: number
  decisions: Decision[]
}

export type SuperEvidenceState = 'matched' | 'missing_components' | 'context_mismatch' | 'cohort_mismatch'
export interface SuperTrial {
  selection: string
  combo: string
  expected_component_count: number
  verified_component_count: number
  verified_component_ids: string[]
  evidence_state: SuperEvidenceState
  reason: string | null
}
type SuperEvidenceInput = Pick<SuperTrial, 'evidence_state' | 'expected_component_count' | 'verified_component_count' | 'reason'>
export interface SuperEvidenceSummary extends SuperEvidenceInput {
  label: string
  accepted_budget: boolean | null
  accepted_budget_label: string
}

export type CandidateStatus = 'proposed' | 'excluded' | 'pending' | 'reconciling' | 'pass' | 'fail'
export type CandidateKind = 'REGULAR' | 'SUPER'
export interface Check {
  name: string
  status: 'PASS' | 'WARNING' | 'FAIL' | 'PENDING' | 'ERROR' | 'UNMEASURED'
  value: number | null
  threshold: number | JsonObject | null
  source: string
  updated_at: string | null
}
export interface Metrics {
  coverage: Coverage
  sharpe: number | null
  fitness: number | null
  turnover: number | null
  returns: number | null
  drawdown: number | null
}
export interface Candidate {
  candidate_id: string
  kind: CandidateKind
  alpha_id: string | null
  status: CandidateStatus
  arm_ids: string[]
  origin_refs: string[]
  settings: JsonObject
  checks: Check[]
  metrics: Partial<Record<Stage | 'final_is', Metrics>>
  reason: string | null
  expression?: string
  selection?: string
  combo?: string
  super_trial?: SuperTrial
}
export interface Study {
  study_id: string
  status: StudyStatus
  status_reason: string | null
  paused: boolean
  preview: Preview
  shortlist_locked: boolean
  arms: Arm[]
  candidates: Candidate[]
  ledger: Ledger
  comparison: Comparison | null
  provisional: boolean
  exploratory: boolean
  pilot_gate: {
    decision: 'not_run' | 'insufficient_data' | 'keep_default' | 'recommend_change'
    scope_ids: string[]
    reason: string
    pending_checks: number
  }
}

type DecisionDisplay = Pick<Decision, 'stage' | 'direction' | 'reason'> & { arm_id: string }
export interface VnsSummary {
  group_order: VnsGroup[]
  group_caps: Record<string, number>
  switch_criterion: string | null
  restart_rule: string | null
  switch_reasons: Array<DecisionDisplay & { from: VnsGroup; to: VnsGroup }>
  rejected_proposals: Array<DecisionDisplay & { excluded: number }>
}

interface PathDecision extends DecisionDisplay {
  endpoints: { from: string | null; to: string | null }
  excluded: number
}
interface LabeledMetric { label: string; value: number | null }
export interface PathRelinkingSummary {
  steps: Array<PathDecision & {
    attempts: number
    origin_term_ids: string[]
    component_diff: { from: string; to: string } | null
    overlap_days: number | null
    structural_novelty: LabeledMetric
    pnl_correlation: LabeledMetric
  }>
  pair_rejections: PathDecision[]
}

export type AllocationState = 'fixed_warmup' | 'fixed_fallback_missing_feedback' | 'adaptive'
export interface AllocationHistory {
  objective: string | null
  min_observations: number | null
  exploration_share: number | null
  direction_caps: Record<string, number>
  fixed_fallback: string | null
  history: Array<DecisionDisplay & {
    attempts: number
    excluded: number
    reward: number | null
    cap: number | null
    state: AllocationState | null
    state_label: string | null
  }>
}

export interface ExportFilters {
  format?: 'csv' | 'json'
  arm_id?: string
  status?: CandidateStatus
  kind?: CandidateKind
  q?: string
}

export function defaultHeuristicForm(market: Market): HeuristicForm
export function probeUrl(profile: Profile): string
export function compatibleProfiles(a: Profile, b: Profile): boolean
export function pathBlock(form: HeuristicForm): string
export function preserveFormOnBack<Form extends HeuristicForm>(form: Form, preview?: Preview | null): Form
export function buildPreviewRequest(form: HeuristicForm): PreviewRequest
type ConfirmPreview = Pick<Preview, 'expires_at'> & {
  inputs: Pick<PreviewRequest, 'execution'>
  budget: Pick<Budget, 'brain_sim_cap' | 'shared_probe_cap' | 'total_brain_sim_cap'>
}
export function canConfirmLive(
  preview: ConfirmPreview | null | undefined,
  confirmedLive: boolean,
  sessionOk: boolean,
  now?: number,
): { ok: true; reason: null } | { ok: false; reason: string }
export function studyQueryUrl(studyId: string): string
export function parseStudyIdFromSearch(search: string): string | null
export function dossierLinkUrl(ref: string, studyId?: string): string
export function summarizeLedger(ledger: LedgerCounts & Pick<Ledger, 'caps'>): LedgerSummary
/** Pass the study or include its shortlist_locked flag to display Final IS. */
export function formatCompareRow(row: CompareRow, comparison?: CompareContext | null): FormattedCompareRow
export function summarizeStudyStatus(study: Pick<Study, 'status' | 'paused' | 'status_reason'>): StudyStatusSummary
type DecisionStudy = { preview: Pick<Preview, 'policies'>; arms: Array<Pick<Arm, 'arm_id' | 'mode' | 'decisions'>> }
export function extractVnsSummary(study: DecisionStudy): VnsSummary
export function extractPathRelinkingSteps(study: Pick<DecisionStudy, 'arms'>): PathRelinkingSummary
export function extractAllocationHistory(study: DecisionStudy): AllocationHistory
/** Supply the trial's ledger entry to resolve whether BRAIN accepted a fresh simulation. */
export function mapSuperEvidenceState(
  superTrial: SuperEvidenceInput,
  accounting?: Pick<LedgerEntry, 'state' | 'fresh_credit_by_arm'> | null,
): SuperEvidenceSummary
export function buildExportUrl(studyId: string, filters?: ExportFilters): string
