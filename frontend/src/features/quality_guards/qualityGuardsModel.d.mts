import type { Schemas } from '../../lib/api.generated'

export type QualityGuardsTab = 'preflight' | 'quarantine' | 'radar' | 'ladder' | 'failures'
export function qualityRegion(currentMarket: string, selection?: { market: string; region: string }):
  { market: string; region: string; mismatch: boolean }
export const QUALITY_GUARDS_TABS: readonly Readonly<{ id: QualityGuardsTab; label: string }>[]
export function resolveQualityGuardsTab(segment?: unknown): QualityGuardsTab
export function buildQualityGuardsPath(tab?: unknown, search?: string | URLSearchParams): string

type HistoryEvent = Schemas['HistoryEvent']
export const HISTORY_EVENT_TYPES: readonly HistoryEvent['event_type'][]
export const HISTORY_STATUSES: readonly HistoryEvent['status'][]
export interface HistoryFilters {
  region: string
  event_type: HistoryEvent['event_type'] | ''
  status: HistoryEvent['status'] | ''
  alpha_id: string
  from: string
  to: string
}
type FilterInput = Partial<Record<keyof HistoryFilters, unknown>> | null
export interface HistoryBookmark {
  cursor: string | null
  watermark: string | null
}
interface HistoryScope {
  account?: string | null
  filters?: FilterInput
}
export type HistoryLink = HistoryBookmark & {
  tab: QualityGuardsTab
  filters: HistoryFilters
  limit: number
  stale: boolean
}
export function normalizeHistoryFilters(filters?: FilterInput): HistoryFilters
export function normalizeBookmark(value: unknown): string | null
export function normalizeHistoryLimit(value: unknown): number
export function buildHistoryQueryParams(filters?: FilterInput, limit?: unknown, cursor?: unknown): URLSearchParams
export function buildHistoryBookmarkParams(filters?: FilterInput, limit?: unknown, cursor?: unknown, watermark?: unknown): URLSearchParams
export type ExportFormat = 'csv' | 'json'
export function buildHistoryExportUrl(format: ExportFormat, filters?: FilterInput, watermark?: unknown): string | null
export function parseQualityGuardsLink(pathname: string, search?: string | URLSearchParams): HistoryLink
export function resetHistoryScope(previous: HistoryScope & HistoryBookmark, next: HistoryScope): HistoryBookmark
export function isStaleHistoryBookmark(
  bookmark: HistoryBookmark & { stale?: boolean }, pageWatermark?: string, httpStatus?: number,
): boolean

export function describeQualityStatus(status?: string | null): { label: string; tone: 'ok' | 'warn' | 'error' | 'muted' }
export function formatEvidenceValue(value: unknown, reason?: string | null): string
export function formatSignedMargin(value: unknown): string
export function formatCoverageGap(gap: Schemas['CoverageGap']): string
export function preserveCasDraft<T extends { reason: string }>(
  draft: T, latestRevision: unknown,
): Omit<T, 'expected_revision'> & { expected_revision: number | null }
export function hasAsciiDigit(value: unknown): boolean
export function isWeakSignalText(value: unknown): value is string
export function sanitizeWeakSignalText(value: unknown): string
export function verifiedDossierUrl(event?: Pick<HistoryEvent, 'dossier_url' | 'alpha_id'> | null): string | null
