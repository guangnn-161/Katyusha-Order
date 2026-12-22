import type { Schemas } from '../../lib/api.generated'

export type RescueTunerTab = 'clinic' | 'combo' | 'settings' | 'robustness' | 'history'
export const RESCUE_TUNER_TABS: readonly Readonly<{ id: RescueTunerTab; label: string }>[]
export function resolveRescueTunerTab(segment?: unknown): RescueTunerTab
export function buildRescueTunerPath(tab?: unknown, search?: string | URLSearchParams): string

type HistoryEvent = Schemas['app__modules__rescue_tuner__contracts__HistoryEvent']
export const HISTORY_EVENT_TYPES: readonly HistoryEvent['event_type'][]
export const HISTORY_STATUSES: readonly HistoryEvent['status'][]
export interface HistoryFilters {
  region: string
  event_type: HistoryEvent['event_type'] | ''
  status: HistoryEvent['status'] | ''
  from: string
  to: string
}
type FilterInput = Partial<Record<keyof HistoryFilters, unknown>> | null
export interface HistoryBookmark {
  cursor: string | null
  watermark: string | null
}
export type RescueTunerLink = HistoryBookmark & {
  tab: RescueTunerTab
  filters: HistoryFilters
  limit: number
  stale: boolean
}
export function normalizeHistoryFilters(filters?: FilterInput): HistoryFilters
export function normalizeBookmark(value: unknown): string | null
export function normalizeHistoryLimit(value?: unknown): number
export function buildHistoryQueryParams(filters?: FilterInput, limit?: unknown, cursor?: unknown): URLSearchParams
export function buildHistoryBookmarkParams(filters?: FilterInput, limit?: unknown, cursor?: unknown, watermark?: unknown): URLSearchParams
export function buildHistoryExportUrl(format: 'csv' | 'json', filters?: FilterInput, watermark?: unknown): string | null
export function parseRescueTunerLink(pathname: string, search?: string | URLSearchParams): RescueTunerLink
export function isStaleHistoryBookmark(bookmark: HistoryBookmark & { stale?: boolean }, pageWatermark?: string | null, httpStatus?: number): boolean
export function recoverHistoryBookmark(link: RescueTunerLink, pageWatermark?: string | null, httpStatus?: number): string | null
export function resetHistoryBookmark(previous: HistoryBookmark & { filters?: FilterInput }, next?: FilterInput): HistoryBookmark

export interface RescueScope {
  account: string | null
  region: string
  verified: boolean
}
export interface RescueScopeState extends HistoryBookmark {
  scope: RescueScope
  filters: HistoryFilters
  drafts: Record<string, unknown>
  confirmations: Record<string, unknown>
  cachedResponses: Record<string, unknown>
}
export function rescueScopeKey(scope: RescueScope): string
export function resetRescueScope(previous: RescueScopeState, next: RescueScope): RescueScopeState

export function describeRescueStatus(status?: string | null): { label: string; tone: 'ok' | 'warn' | 'error' | 'muted' }
export function isValidRationale(value: unknown): value is string
export function isPreflightEligible(basis?: Schemas['PreflightBasis'] | null): boolean
type Preview = Schemas['SettingsPreview'] | Schemas['RobustnessPreview']
export function confirmationIssues(preview: Preview, approvedCap: number, warningIds: readonly string[], spent?: number): string[]
export function isUnexpired(expiresAt?: string | null, now?: number): boolean
type Execution = Pick<Schemas['SettingsStudy'], 'status' | 'step' | 'confirmation' | 'budget' | 'progress'>
export function executionAvailability(subject: Execution, canReuse?: boolean, now?: number): {
  active: boolean; refresh: boolean; next: boolean; reconcile: boolean; retry: boolean; close: boolean
}
export function isRetryableItem(state: string, attempts?: readonly Pick<Schemas['Attempt'], 'state'>[]): boolean
export function verifiedRescueLink(value: unknown, kind: 'dossier' | 'staging' | 'preflight', alphaId?: string | null): string | null
