import type { ApiPaths, Schemas } from '../../lib/api.generated'

export type OpsTab = 'jobs' | 'overfit' | 'knowledge' | 'mcp-osmosis' | 'history' | 'campaigns'
export const OPS_CENTER_TABS: readonly Readonly<{ id: OpsTab; label: string }>[]
export function resolveOpsCenterTab(segment?: unknown): OpsTab
export function buildOpsCenterPath(tab?: unknown, search?: string | URLSearchParams): string
export function parseOpsCenterLink(pathname: string): OpsTab

export interface OpsScope {
  account: string | null
  region: string
  verified: boolean
}
export type VerifiedOpsScope = OpsScope & { account: string; verified: true }
export function isVerifiedOpsScope(scope: OpsScope): scope is VerifiedOpsScope
export function opsScopeKey(scope: OpsScope): string
export interface OpsScopeState {
  scope: OpsScope
  results: Partial<Record<OpsTab, unknown>>
  pendingApprovals: Record<string, unknown>
  selections: Partial<Record<OpsTab, string>>
  bookmark: HistoryBookmark | null
  cursor: string | null
  watermark: string | null
}
export function resetOpsScope(previous: OpsScopeState, scope: OpsScope): OpsScopeState

type HistoryEvent = Schemas['app__modules__ops_center__contracts__HistoryEvent']
export const HISTORY_EVENT_TYPES: readonly HistoryEvent['event_type'][]
export const HISTORY_STATUSES: readonly HistoryEvent['status'][]
export interface HistoryFilters {
  region: string
  view: 'account' | ''
  event_type: HistoryEvent['event_type'] | ''
  status: HistoryEvent['status'] | ''
  from: string
  to: string
}
type FilterInput = Partial<Record<keyof HistoryFilters, unknown>> | null
export interface HistoryBookmark {
  readonly scopeKey: string
  readonly filters: Readonly<HistoryFilters>
  readonly correction: string | null
  readonly cursor: string | null
  readonly watermark: string
}
export function normalizeHistoryFilters(filters?: FilterInput): HistoryFilters
export function buildHistoryQueryParams(filters?: FilterInput, limit?: unknown, cursor?: unknown): URLSearchParams
type HistoryPage = Pick<Schemas['app__modules__ops_center__contracts__HistoryPage'], 'next_cursor' | 'watermark'>
export function freezeHistoryBookmark(scope: OpsScope, filters: FilterInput, page: HistoryPage, correction?: string | null): HistoryBookmark | null
export function resetHistoryBookmark(bookmark: HistoryBookmark | null, scope: OpsScope, filters: FilterInput, correction?: string | null): HistoryBookmark | null
export function buildHistoryExportUrl(format: 'csv' | 'json', bookmark: HistoryBookmark | null, scope: OpsScope,
  filters: FilterInput, correction?: string | null): string | null

type Job = Schemas['Job']
export type JobAction = Job['available_actions'][number]
export type ApprovalOperation = Schemas['ApprovalRequest']['operation'][number]
export type ApprovalDraft = Pick<Schemas['ApprovalRequest'], 'operation' | 'approved_send_cap' | 'expires_at' | 'acknowledged_warning_ids'>
export type ApprovalBasis = Pick<Job, 'region' | 'scope_key' | 'source_branch' | 'source_ref' | 'action' | 'target_ref' | 'plan_revision' | 'plan_hash'> & {
  account: string
  job_id: string
  job_revision: number
  confirmation_id: string | null
  confirmation_hash: string | null
  confirmed_at: string | null
  operation: ApprovalOperation[]
  approved_send_cap: number | null
  expires_at: string | null
}
export function approvalBasis(job: Job, scope: VerifiedOpsScope): ApprovalBasis
export function jobApprovalOperations(job: Job): ApprovalOperation[]
export function buildJobApproval(job: Job, draft: ApprovalDraft, now?: number): Schemas['ApprovalRequest'] | null
export function jobBlockers(job: Job, now?: number): string[]
export function usableConfirmation(job: Job, operation: ApprovalOperation, now?: number): string | null
export function eligibleJobActions(job: Job, now?: number): JobAction[]
export function sanitizeReceipt(receipt: unknown): Schemas['Receipt'] | null
export function latestReceipt(receipts: readonly Schemas['Receipt'][]): Schemas['Receipt'] | null

type QueuePage = Schemas['QueuePage']
type QueueItem = Schemas['QueueItem']
export type QueueAggregate = Pick<QueuePage, 'account_slot' | 'account_waiting' | 'retry_not_before' | 'wait_seconds' | 'hold_reason'>
export function queueAggregate(page: QueuePage): QueueAggregate
export function scopedQueueItems(page: QueuePage, scope: OpsScope): QueueItem[]
export function queueClaimBlockers(page: QueuePage, item: QueueItem, job: Job | undefined, scope: OpsScope, now?: number): string[]
export function queueSettlementOptions(item: QueueItem, job: Job | undefined, page: QueuePage): Schemas['QueueSettle']['disposition'][]

export function formatEvidenceValue(value: unknown, unit?: string | null): string
export interface EvidenceDisplay<Status extends string = string> {
  text: string
  status: Status
  reason: string | null
}
type Metric = Schemas['Metric']
type Cost = Schemas['MonetaryMetric']
type Pbo = Schemas['PboResult']
export function describeMetric(metric: Pick<Metric, 'value' | 'unit' | 'status' | 'reason'>): EvidenceDisplay<Metric['status']>
export function describeCost(metric: Pick<Cost, 'value' | 'unit' | 'status' | 'reason'>): EvidenceDisplay<Cost['status']>
export function describePbo(result: Pbo): EvidenceDisplay<Pbo['verdict']> & {
  estimate: boolean; sampledPairs: number | null; possibleSplits: number | null; evaluatedSplits: number
}
export function describeOpsStatus(status?: string | null): { label: string; tone: 'ok' | 'warn' | 'error' | 'muted' }

export type OpsLinkReasons = Schemas['OpsLinks']['link_reasons']
export interface OpsLinkActions {
  dossier: { href: string } | null
  osmosis: { href: '/osmosis'; scopeKey: string } | null
  link_reasons: OpsLinkReasons
}
export function verifiedOpsLinks(links: Schemas['OpsLinks'], recordedScope: OpsScope, currentScope: OpsScope, alphaId?: string | null): OpsLinkActions

type OpsError = Schemas['OpsError']
export class OpsApiError extends Error {
  readonly status: number | undefined
  readonly code: OpsError['code'] | 'HTTP_ERROR' | 'NETWORK_ERROR' | 'INVALID_RESPONSE'
  readonly details: OpsError['details']
}

type Method = 'get' | 'post' | 'patch'
type ApiRoute = Extract<keyof ApiPaths, `/api/ops-center/${string}`>
type Route<M extends Method> = {
  [P in ApiRoute]: M extends keyof ApiPaths[P] ? P extends `/api/ops-center${infer R}` ? R : never : never
}[ApiRoute]
type Endpoint<M extends Method, R extends Route<M>> =
  ApiPaths[`/api/ops-center${R}`][Extract<M, keyof ApiPaths[`/api/ops-center${R}`]>]
type RequestBody<M extends Method, R extends Route<M>> = Endpoint<M, R> extends { request: infer B } ? B : never
type ResponseBody<M extends Method, R extends Route<M>> = Endpoint<M, R> extends { response: infer B } ? B : never

type Region = { region: string }
type Partition = (Region & { view?: never }) | { view: 'account'; region?: never }
type Page = { limit?: number; offset?: number }
type HistoryQuery = Partition & Partial<Pick<HistoryEvent, 'event_type' | 'status'>> & { from?: string; to?: string }
type SnapshotQuery = Partial<Region> & { kind: 'DISTILL' | 'PLAYBOOK' | 'COST_ROI' }
type OsmosisScope = Region & { scope_key: string }
export type CampaignAuditView = 'observer' | 'history' | 'report'
type CampaignFilters = { arm?: 'SINGLE' | 'A' | 'B'; lab?: string; round?: number; family?: string; status?: string; node?: string }
type CampaignAuditQuery = Region & CampaignFilters & {
  view?: CampaignAuditView; version?: number; bookmark?: string; cursor?: number; limit?: number
}
type GetQueries = {
  '/campaigns/scope'?: Partial<Region>
  '/campaigns/bootstrap': Region
  '/campaigns': Region & { limit?: number; cursor?: string; status?: Schemas['CampaignView']['state'] }
  '/campaigns/{campaign_id}': Region
  '/campaigns/{campaign_id}/observer': Region & CampaignFilters & { after?: string; limit?: number }
  '/campaigns/{campaign_id}/jobs': Region
  '/campaigns/{campaign_id}/jobs/{job_id}': Region
  '/campaigns/{campaign_id}/candidates/{candidate_id}': Region & { compare_to?: string }
  '/campaigns/{campaign_id}/probe-drafts/{draft_id}': Region & { target: 'EVOLUTION' | 'HEURISTICS' }
  '/campaigns/{campaign_id}/allocations': Region & { round?: number }
  '/campaigns/{campaign_id}/reports': Region & { version?: number }
  '/campaigns/{campaign_id}/audit': CampaignAuditQuery
  '/jobs': Partition & Page & Partial<Pick<Job, 'status' | 'source_branch'>>
  '/jobs/{job_id}': Partition
  '/correlation-queue': Region & Page & Partial<Pick<QueueItem, 'status' | 'check_kind'>>
  '/correlation-queue/{queue_id}': Region
  '/overfit/reports': Region & Page & Partial<Pick<Schemas['OverfitSummary'], 'campaign_ref' | 'status'>>
  '/overfit/reports/{report_id}': Region
  '/knowledge/cost-roi': Partial<Region> & Schemas['OpsPeriod']
  '/knowledge/playbook'?: Partial<Region> & Page & { version?: number }
  '/knowledge/snapshots': SnapshotQuery & Page & { status?: 'COMPLETE' | 'INCOMPLETE' }
  '/knowledge/snapshots/{snapshot_id}': SnapshotQuery
  '/osmosis-safety/lock-status': OsmosisScope
  '/osmosis-safety/order-previews': Region & Page & Partial<Pick<Schemas['OrderPreview'], 'scope_key' | 'status'>>
  '/osmosis-safety/order-previews/{preview_id}': OsmosisScope
  '/osmosis-safety/spc-previews': Region & Page & Partial<Pick<Schemas['SpcPreview'], 'entry_id' | 'status'>>
  '/osmosis-safety/spc-previews/{preview_id}': Region
  '/mcp/tools'?: Partial<Region>
  '/history': HistoryQuery & { cursor?: string; limit?: number }
  '/history/{event_id}': Partition
  '/exports/history': HistoryQuery & { format: 'json'; watermark: string }
}
type ParamKeys<R> = R extends `${string}{${infer P}}${infer Rest}` ? P | ParamKeys<Rest> : never
type PathParams<R> = [ParamKeys<R>] extends [never] ? { params?: never } : { params: Record<ParamKeys<R>, string> }
type GetOptions<R> = PathParams<R> & { signal?: AbortSignal } & (
  R extends keyof GetQueries
    ? undefined extends GetQueries[R] ? { query?: GetQueries[R] } : { query: GetQueries[R] }
    : { query?: never }
)
type WriteOptions<R> = PathParams<R> & { signal?: AbortSignal }
type Options<T> = {} extends T ? [options?: T] : [options: T]

export interface OpsClient {
  get<R extends Route<'get'>>(route: R, ...options: Options<GetOptions<R>>): Promise<ResponseBody<'get', R>>
  post<R extends Route<'post'>>(route: R, body: RequestBody<'post', R>, ...options: Options<WriteOptions<R>>):
    Promise<ResponseBody<'post', R> | (R extends '/mcp/rpc' ? undefined : never)>
  patch<R extends Route<'patch'>>(route: R, body: RequestBody<'patch', R>, ...options: Options<WriteOptions<R>>):
    Promise<ResponseBody<'patch', R>>
}
export function createOpsClient(fetcher?: typeof fetch): OpsClient
export const opsClient: OpsClient
export function opsCommand(scope: VerifiedOpsScope, expectedRevision?: number, requestId?: string,
  cryptoProvider?: Pick<Crypto, 'randomUUID'>): { region: string; expected_revision: number; request_id: string }
