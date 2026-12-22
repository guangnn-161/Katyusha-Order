import type { Schemas } from '../../lib/api.generated'

export type SubmissionHubTab = 'os-pool' | 'eligibility' | 'staging' | 'genius' | 'review'
export type SubmissionHubPath = '/submission-hub' | `/submission-hub/${Exclude<SubmissionHubTab, 'staging'>}`
export const SUBMISSION_HUB_TABS: readonly Readonly<{ id: SubmissionHubTab; label: string }>[]
export function resolveSubmissionHubTab(segment?: unknown): SubmissionHubTab
export function buildSubmissionHubPath(tab?: unknown): SubmissionHubPath

export type EvidenceTone = 'ok' | 'warn' | 'danger' | 'muted' | 'locked'
export interface EvidenceBadge<Tone extends EvidenceTone = EvidenceTone> {
  label: string
  tone: Tone
}

type CorrState = string | { status?: string | null }
type FreshnessState = CorrState | { status?: string | null; expired?: boolean | null }
export function formatEvidenceValue(value: unknown, status?: string | null): EvidenceBadge
export function describeCorrState(state?: CorrState | null): EvidenceBadge
export function describeFreshnessState(state?: FreshnessState | null): EvidenceBadge

type Classification = Schemas['SubmissionClassificationResponse']
export type CombinedLabel = Classification['combined_label']
export type SubmissionTrack = Schemas['StagingItemResponse']['track']
export const COMBINED_LABELS: readonly CombinedLabel[]

interface Ac10Evidence {
  ac10_submit_locked?: boolean | null
  native_checks?: { normalized_statuses?: Readonly<Partial<Record<string, readonly string[]>>> | null } | null
}

type EligibilityEvidence = Ac10Evidence & Partial<Pick<Classification,
  'combined_label' | 'language' | 'operators_pp' | 'n_fields' | 'operator_count_source' | 'free_operators_json'
  | 'excluded_grouping_fields_json' | 'regular_blockers' | 'pp_blockers' | 'atom_blockers' | 'description_missing'
  | 'description_check'>>

type ClassificationFilterRow = Ac10Evidence & Pick<Classification, 'alpha_id' | 'region' | 'combined_label'>
  & Partial<Pick<Classification, 'track_results' | 'language'>>

interface BudgetLimit {
  count: number | null
  maximum: number
  withinLimit: boolean | null
}

export interface EligibilityReasons {
  budget: {
    operators: BudgetLimit
    fields: BudgetLimit
    operatorCountSource: Classification['operator_count_source']
    freeOperators: Record<'ts_backfill' | 'group_backfill', number | null>
    groupingFields: readonly ['country', 'industry', 'subindustry', 'currency', 'market', 'sector', 'exchange']
    excludedGroupingFields: readonly string[]
    language: string | null
    powerPoolLanguageEligible: boolean | null
    languageReason: string | null
  }
  regularBlockers: readonly string[]
  powerPoolBlockers: readonly string[]
  atomBlockers: readonly string[]
  atomEstimate: EvidenceBadge<'warn'>
  description: {
    required: boolean
    minimumCharacters: 100
    characterCount: number | null
    lengthOk: boolean | null
    ok: boolean | null
    missing: boolean | null
    nativeStatuses: readonly string[]
    source: string | null
  }
  ac10: {
    locked: boolean
    reasons: (EvidenceBadge<'locked'> & {
      check: 'SELF_CORRELATION' | 'PROD_CORRELATION' | 'POWER_POOL_CORRELATION'
      status: 'PENDING' | 'MISSING'
    })[]
    badge: EvidenceBadge<'locked'> | null
  }
}

export interface ClassificationFilters {
  region?: string | null
  alpha_id?: string | null
  combined_label?: CombinedLabel | '' | null
  track?: SubmissionTrack | '' | null
  ac10_locked?: boolean | null
  search?: string | null
}

export function isSubmitLockedByAc10(classification?: Ac10Evidence | null): boolean
export function getEligibilityReasons(classification?: EligibilityEvidence | null): EligibilityReasons
export function filterClassifications<T extends ClassificationFilterRow>(items: readonly T[], filters?: ClassificationFilters | null): T[]

type StagingItem = Schemas['StagingItemResponse']
type StagingOrderEntry = Pick<StagingItem, 'id' | 'priority_order'>
type StagingRevisionEntry = StagingOrderEntry & Pick<StagingItem, 'revision'> & Partial<Pick<StagingItem, 'status'>>
type StagingSelectionEntry = Pick<StagingItem, 'id' | 'alpha_id'> & Partial<Pick<StagingItem, 'status'>>
type PyramidMatrix = Schemas['PyramidMatrixResponse']
export type PyramidCategory = Schemas['PyramidRow']['pyramid']
export const PYRAMID_CATEGORIES: readonly PyramidCategory[]
export const PYRAMID_TIER_TARGETS: Readonly<{ Expert: 10; Master: 30; Grandmaster: 60 }>

type Validation<T> = { valid: true; payload: T; error: null } | { valid: false; payload: null; error: string }
type DiversityOverridePayload = Required<Pick<Schemas['StagingAddRequest'], 'allow_diversity_override' | 'diversity_override_reason'>>

export function sortStagingItems<T extends StagingOrderEntry>(items: readonly T[]): T[]
export function moveStagingOrder(items: readonly StagingRevisionEntry[], itemId: string, direction: 'up' | 'down'): {
  items: (Schemas['StagingReorderEntry'] & { priority_order: number })[]
} | null
export function validateDiversityOverrideInput(allow: unknown, reason?: unknown): Validation<DiversityOverridePayload>
/** Maps ordered staging item IDs to preview Alpha IDs. Invalid or duplicate selections yield an empty list. */
export function buildStagingSelectionOrder(items: readonly StagingSelectionEntry[], selectedIds: readonly string[]): string[]
export function summarizePyramidMatrix(matrix?: Partial<PyramidMatrix> | null): PyramidMatrix

type ReviewBatch = Schemas['ReviewBatchResponse']
type Receipt = Schemas['SubmissionReceiptResponse']
type ReceiptOrderEntry = Pick<Receipt, 'sequence_no' | 'status'>
type ConfirmBatch = Partial<Pick<ReviewBatch, 'status' | 'pool_hash' | 'batch_hash' | 'blockers'>>
type ReconcileBatch = Partial<Pick<ReviewBatch, 'status'>> & { receipts?: readonly Pick<Receipt, 'status'>[] | null }
type DiffRow = ReviewBatch['diff'][number]
interface PoolChangedError {
  code?: string | null
  details?: { diff?: DiffRow[] | null; batch?: { diff?: DiffRow[] | null } | null } | null
}
type PoolChangedPayload = PoolChangedError & {
  error?: PoolChangedError | string | null
  stop_reason?: PoolChangedError | null
  diff?: DiffRow[] | null
}

export function canConfirmBatch(batch: ConfirmBatch | null | undefined, confirmationId: unknown): boolean
export function canReconcileBatch(batch?: ReconcileBatch | null): boolean
export function describeBatchStatus(status?: ReviewBatch['status'] | null): EvidenceBadge
export function describeReceiptStatus(status?: Receipt['status'] | null): EvidenceBadge
export function projectReceipts<T extends ReceiptOrderEntry>(receipts?: readonly T[] | null): (T & { badge: EvidenceBadge })[]
export function formatRetryAfterBanner(retryAfter?: number | string | null): EvidenceBadge<'warn'> | null
export function summarizePoolChangedDiff(payload?: PoolChangedPayload | null): (EvidenceBadge<'locked'> & {
  changes: DiffRow[]
  fields: string[]
}) | null

type WhatIfRequest = Schemas['GeniusWhatIfRequest']
type TierAnalysis = Schemas['GeniusTierAnalysis']
export type GeniusTier = WhatIfRequest['tier']
export type GeniusDimension = keyof WhatIfRequest['changes']
type HigherIntegerDimension = 'operatorCount' | 'fieldCount' | 'maxSimulationStreak'
export const GENIUS_TIERS: readonly ['EXPERT', 'MASTER', 'GRANDMASTER']
export const GENIUS_DIMENSIONS: Readonly<
  Record<HigherIntegerDimension, Readonly<{ direction: 'higher-is-better'; integer: true }>>
  & Record<'communityActivity', Readonly<{ direction: 'higher-is-better'; integer: false }>>
  & Record<'operatorAvg' | 'fieldAvg', Readonly<{ direction: 'lower-is-better'; integer: false }>>
>

export interface GeniusDomain {
  min?: number | null
  max?: number | null
  step?: number | null
}

export function buildWhatIfPayload(
  tier: unknown,
  draftChanges: Readonly<Partial<Record<GeniusDimension, number | string | null>>> | null | undefined,
  domains?: Readonly<Partial<Record<GeniusDimension, GeniusDomain | null>>> | null,
): Validation<Pick<WhatIfRequest, 'tier' | 'changes'>>

export type GeniusTierSummary = Pick<TierAnalysis,
  'estimated_quota' | 'quota_label' | 'user' | 'user_tier_eligible' | 'quota_boundary_tie'
  | 'median_inside_quota' | 'median_inside_quota_reason'> & {
  tier: GeniusTier | null
  quotaBadge: EvidenceBadge
  hasBoundaryTie: boolean
  coverage: TierAnalysis['coverage'] | null
}

export function summarizeGeniusTier(tierAnalysis?: Partial<TierAnalysis> | null): GeniusTierSummary

type HistoryEvent = Schemas['SubmissionHistoryEvent']
export interface HistoryFilters {
  region?: string | null
  event_type?: HistoryEvent['event_type'] | '' | null
  status?: HistoryEvent['status'] | '' | null
  alpha_id?: string | null
  from?: string | null
  to?: string | null
}

interface ExportFilters {
  staging: { region?: string | null; status?: StagingItem['status'] | '' | null; track?: SubmissionTrack | '' | null }
  pyramids: { region?: string | null }
  classifications: ClassificationFilters
  history: HistoryFilters
}

export type ExportView = keyof ExportFilters
export type ExportFormat = 'csv' | 'json'
export function buildHistoryQueryParams(filters?: HistoryFilters | null, limit?: number | null, cursor?: string | null): URLSearchParams
export function buildExportUrl<View extends ExportView>(view: View, format: ExportFormat, filters?: ExportFilters[View] | null, watermark?: string | null): string
export function isSafeDossierUrl(url: unknown): url is `/results?source=all&alpha=${string}`
