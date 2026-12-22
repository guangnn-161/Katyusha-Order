export type AlphaKind = 'REGULAR' | 'SUPER';
export type LibraryFilters = Record<'q' | 'source' | 'kind' | 'region' | 'universe' | 'delay' | 'date_from' | 'date_to' | 'status', string>;
export const LIBRARY_PAGE_SIZE: 50;
export const LIBRARY_ROUTE: string;
export function readLibraryBookmark(search: string): { filters: LibraryFilters; offset: number };
export function libraryQuery(filters: LibraryFilters): URLSearchParams;
export function libraryUrl(filters: LibraryFilters, offset?: number): string;
export function libraryReturnPath(path: unknown): string;
export type AlphaStatus = 'pending' | 'corr_only' | 'fail' | 'pass';
export type WatchlistStatus = AlphaStatus | 'all' | 'changed';
export type DossierPhase = 'train' | 'validation' | 'final_is';
export type EvidenceSource = 'brain' | 'saved_pnl' | 'estimated' | 'synthetic_fixture';
export type MetricName = 'sharpe' | 'fitness' | 'turnover' | 'returns' | 'drawdown';
export type CheckStatus = 'PASS' | 'WARNING' | 'FAIL' | 'PENDING' | 'ERROR' | 'UNMEASURED';
export type CorrelationCheck = 'SELF_CORRELATION' | 'PROD_CORRELATION';
export type QueueStatus = 'queued' | 'running' | 'waiting_auth' | 'waiting_brain' | 'completed' | 'failed' |
  'reserved' | 'processing' | 'reconcile_required' | 'cancelled';

export interface ResultsRoute {
  source: string;
  alphaRef: string | null;
  studyId: string | null;
  view: 'library' | 'dossier' | 'watchlist';
  watchStatus: WatchlistStatus;
}

export interface Evidence {
  source: EvidenceSource;
  start: string | null;
  end: string | null;
  observed_days: number;
  missing_reason: string | null;
}

export interface Measure extends Evidence {
  value: number | null;
}

export interface PnlSeries extends Evidence {
  kind: 'daily' | 'cumulative';
  points: readonly { date: string; value: number }[];
}

export interface Performance {
  pnl: readonly PnlSeries[];
  metrics: Partial<Record<MetricName, Measure>>;
}

type LabeledEvidence = { sourceLabel: 'BRAIN' | 'PnL lưu' | 'Ước tính' | 'Dữ liệu giả lập' };

export interface VisiblePerformancePhase {
  phase: DossierPhase;
  label: 'Train' | 'Validation' | 'Final IS';
  pnl: (PnlSeries & LabeledEvidence)[];
  metrics: Partial<Record<MetricName, Measure & LabeledEvidence>>;
}

export interface PnlPolyline {
  points: string;
  coordinates: { x: number; y: number }[];
  min: number | null;
  max: number | null;
  zeroY: number | null;
  empty: boolean;
  missingReason: string | null;
}

export interface DossierCheck {
  name: string;
  status: CheckStatus;
  value: number | null;
  threshold: number | object | null;
  source: string;
  updated_at: string | null;
}

export interface CheckPresentation {
  label: 'Đạt' | 'Cảnh báo (WARNING)' | 'Trượt (FAIL)' | 'Đang chờ' | 'Lỗi' | 'Chưa đo';
  tone: Lowercase<CheckStatus>;
  valueText: string;
}

export interface RecheckDossier {
  overview: { alpha_id: string | null };
  checks: readonly Pick<DossierCheck, 'name' | 'status'>[];
  watchlist?: { status: AlphaStatus };
  /** Full set of non-correlation check names, when supplied by the caller. */
  required_non_correlation_checks?: readonly string[];
}

type RecheckReasonCode = 'ALREADY_QUEUED' | 'NO_VERIFIED_ALPHA_ID' | 'MISSING_NON_CORRELATION_CHECKS' |
  'BLOCKING_NON_CORRELATION_CHECKS' | 'NO_RECHECKABLE_CORRELATION';

export type RecheckAction<T> = { activeQueueItems: T[] } & (
  | { eligible: true; recheckableChecks: CorrelationCheck[]; reason: null }
  | { eligible: false; recheckableChecks: []; reason: { code: RecheckReasonCode; message: string; checks: string[] } }
);

export interface SuperComponents {
  selection: string;
  combo: string;
  expected_count: number;
  verified_count: number;
  verified_ids: readonly string[];
  state: 'verified' | 'incomplete' | 'missing';
}

export interface SuperComponentsSummary extends SuperComponents {
  label: 'Đã xác minh' | 'Chưa đầy đủ' | 'Thiếu bằng chứng';
  countText: string;
  verified_ids: string[];
  warning: string | null;
}

interface WatchSearchFields {
  candidate_id?: string | null;
  alpha_id?: string | null;
  expression?: string | null;
  selection?: string | null;
  combo?: string | null;
}

export interface WatchlistItem extends WatchSearchFields {
  dossier_key: string;
  kind: AlphaKind;
  watched: boolean;
  pinned_at: string | null;
  status: AlphaStatus;
  status_changed_at: string | null;
  overview?: WatchSearchFields | null;
}

export const WATCHLIST_FILTERS: readonly Readonly<{ value: WatchlistStatus; label: string }>[];

export function buildDossierUrl(ref: string, studyId?: string | null): string;
export function buildWatchlistUrl(status?: WatchlistStatus): string;
export function parseResultsRoute(search: string | URLSearchParams): ResultsRoute;
export function verifiedBrainUrl(overview?: { alpha_id: string | null; brain_url: string | null } | null): string | null;
export function visiblePerformancePhases(
  pnlPerformance?: Partial<Record<DossierPhase, Performance>> | null,
): VisiblePerformancePhase[];
export function buildPnlPolyline(
  series?: Pick<PnlSeries, 'points'> & Partial<Pick<PnlSeries, 'missing_reason'>> | null,
  width?: number,
  height?: number,
): PnlPolyline;
export function formatMetricValue(measure?: { value?: number | null; missing_reason?: string | null } | null): string;
export function formatCheckRow<T extends Pick<DossierCheck, 'status'> & Partial<Pick<DossierCheck, 'value'>>>(
  check: T,
): T & CheckPresentation;
export function assessRecheckAction<T extends { alpha_id: string; status: QueueStatus }>(
  dossier?: RecheckDossier | null,
  queueItems?: readonly T[],
): RecheckAction<T>;
export function sortObservations<T extends { observed_at: string }>(observations: readonly T[]): T[];
export function summarizeSuperComponents(superComponents: SuperComponents): SuperComponentsSummary;
export function summarizeSuperComponents(superComponents?: SuperComponents | null): SuperComponentsSummary | null;
export function filterWatchlistItems<T extends WatchlistItem>(
  items: readonly T[],
  filters?: { status?: WatchlistStatus; kind?: AlphaKind; q?: string },
): T[];
