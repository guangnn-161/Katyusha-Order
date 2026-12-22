export type OsmosisTab = 'status' | 'plan' | 'compare' | 'apply' | 'history'
export type OsmosisMethod = 'equal_weight' | 'shrinkage_max_sharpe' | 'min_variance'
  | 'risk_parity' | 'mixed_quality' | 'mdc' | 'inverse_vol' | 'greedy_sharpe'
export type OsmosisAction = 'APPLY' | 'CLEAR' | 'RESUME' | 'ROLLBACK'
export type OsmosisPlanStatus = 'SEALED' | 'BLOCKED'
export type OsmosisFeasibility = 'FEASIBLE' | 'INFEASIBLE_POOL' | 'BLOCKED'
export type OsmosisJobStatus = 'QUEUED' | 'RUNNING' | 'VERIFYING' | 'APPLIED'
  | 'PARTIAL_APPLIED' | 'NEEDS_RECONCILE' | 'ABORTED'
export type OsmosisReceiptStatus = 'PENDING' | 'SENT' | 'CONFIRMED' | 'FAILED' | 'AMBIGUOUS'
export type CorrelationSource = 'platform' | 'pnl' | 'code_signature' | 'missing'
export type NativePointState = 'missing' | 'null' | 'zero' | 'positive'
export type NativePoints = number | null
export type OsmosisScopeKey = `${string}/D${number}`

export interface OsmosisTabOption {
  readonly id: OsmosisTab
  readonly label: string
}

export interface OsmosisMethodOption {
  readonly id: OsmosisMethod
  readonly label: string
  readonly description: string
}

export const OSMOSIS_TABS: readonly OsmosisTabOption[]
export const OSMOSIS_METHODS: readonly OsmosisMethodOption[]
export const POINT_BUCKETS: readonly ['<500', '500-1k', '1-2k', '2-5k', '5-10k', '10-20k', '>20k']
export const CORRELATION_SOURCE_LABELS: Readonly<Record<CorrelationSource, string>>

export type ScopeInputResult =
  | { valid: true; scopeKey: OsmosisScopeKey; error: null }
  | { valid: false; scopeKey: null; error: string }

export interface OsmosisSeal {
  snapshot_hash: string
  config_hash: string
  plan_hash: string
}

interface AccountScope {
  account_id?: string
  scope_key?: string
}

export interface OsmosisConfirmPlan extends AccountScope {
  status?: OsmosisPlanStatus | null
  feasibility?: OsmosisFeasibility | null
  action?: OsmosisAction | null
  snapshot_hash?: string | null
  config_hash?: string | null
  plan_hash?: string | null
  config_json?: {
    parent_context?: (AccountScope & { parent_job_id: string; readback_hash?: string }) | null
  } | null
}

export interface OsmosisJobState extends AccountScope {
  id?: string
  status?: OsmosisJobStatus | null
  holds_scope_lock?: boolean
  reconciled_at?: string | null
  readback_state_json?: { complete: boolean } | null
  receipts?: readonly { status: OsmosisReceiptStatus }[] | null
}

interface ApiErrorFields {
  code?: string | null
  error_code?: string | null
  retry_after_seconds?: number | null
  details?: Readonly<Record<string, unknown>> | null
}

export type OsmosisApiError = string | (ApiErrorFields & { error?: ApiErrorFields | null })

export interface OsmosisApiErrorDescription {
  code: string | null
  message: string
  actionHint: string
}

export interface ConfirmOptions {
  activeLockJob?: OsmosisJobState | null
  staleError?: OsmosisApiError | null
}

export interface ConfirmAvailability {
  allowed: boolean
  reasons: string[]
}

export interface OsmosisConfirmPayload extends OsmosisSeal {
  confirmation_id: string
}

export interface OsmosisHistoryFilters {
  scope_key?: string | null
  method?: OsmosisMethod | '' | null
  action?: OsmosisAction | '' | null
  status?: OsmosisPlanStatus | OsmosisJobStatus | OsmosisReceiptStatus | '' | null
  date_from?: string | null
  date_to?: string | null
}

export type OsmosisExportFormat = 'csv' | 'json'

export interface HistoryQueryOptions {
  cursor?: string | null
  limit?: number
  format?: OsmosisExportFormat
}

export function normalizeScopeInput(raw: unknown): ScopeInputResult
export function formatNativePoints(points: NativePoints | undefined, present?: boolean): string
export function classifyPointState(points: NativePoints | undefined, present?: boolean): NativePointState
export function canConfirmPlan(plan: OsmosisConfirmPlan | null | undefined, options?: ConfirmOptions): ConfirmAvailability
export function buildConfirmPayload(plan: OsmosisConfirmPlan | null | undefined, confirmationId: string): OsmosisConfirmPayload | null
export function canReconcileJob(job: OsmosisJobState | null | undefined): boolean
export function canReleaseJobLock(job: OsmosisJobState | null | undefined): boolean
export function canPreviewResume(job: OsmosisJobState | null | undefined): boolean
export function canPreviewRollback(job: OsmosisJobState | null | undefined): boolean
export function describeApiError(errorPayload: OsmosisApiError | null | undefined): OsmosisApiErrorDescription
export function buildHistoryQueryParams(filters?: OsmosisHistoryFilters | null, options?: HistoryQueryOptions): URLSearchParams
export function buildHistoryExportUrl(filters: OsmosisHistoryFilters | null | undefined, format: OsmosisExportFormat): string
export function resolveDossierLink(row: { dossier_url?: string | null } | null | undefined): string | null
export function computeSnapshotAgeLabel(asOfIso: string | null | undefined, nowMs?: number): string
