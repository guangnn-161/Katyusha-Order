import type { Schemas } from '../../../lib/api.generated'
import type { Dossier } from '../../results/AlphaDossier'
import type { Probe } from '../../heuristics/heuristicsModel.mjs'
import type { RegularDraft } from '../../memetic/model'
import type { DossierRef, ProbeRef, Target } from './links'
import type { Plan } from './sourceModel.mjs'
import type { AllocationPolicy } from './AllocationView'
import { scopeIssue } from './observerModel.mjs'

export type Bootstrap = Omit<Schemas['Bootstrap'], 'profiles'> & {
  profiles: (Schemas['Choice'] & { catalog_version?: string | null; universe?: string | null;
    delay?: number | null; instrument?: string | null })[]
}
export type Campaign = Schemas['CampaignView']
export type Draft = Schemas['Draft']
export type Preview = { digest: string; blocked: string[]; candidate_count: number; budget: number; reserved: number;
  comparison?: { protocol: string; per_arm: number; physical_cap: number };
  allocation?: AllocationPolicy;
  playbook?: { version: number; matches: number; reason: string | null };
  directions?: { direction: number; kind: string; reasons: string[]; sim_cap: number; generations: number }[];
  proposal_pool?: { digest: string; accepted: number; rejected: number; reserves: number };
  max_groups: number; settings: { universe: string; delay: number; neutralization: string; instrument?: string } }
export type Row = { candidate: string; dossier_id?: string; expression: string; parent: string | null; alpha_id: string | null;
  native: string; robustness: string; staging: string; reasons: string[] }
export type Result = { source: string; locked: string; shortlist: Row[]; guard: {
  candidate: string; dossier_id?: string; expression: string; status: string }[];
  probe_drafts?: (Handoff & { candidate_id: string; terms: number })[];
  probe_rejections?: { target: string; term_id: string; reason: string }[];
  budget: {
  received: number; held: number; reused: number; steps: Record<string, number> } }
export type View = Omit<Campaign, 'preview' | 'result'> & { preview: Preview | null; result: Result | null }

const root = '/api/ops-center/campaigns'
const isObject = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === 'object' && !Array.isArray(value))
const isCount = (value: unknown) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string')
const tagged = (value: unknown, fields: string[]): boolean =>
  isObject(value) && fields.every(field => typeof value[field] === 'string')

function validPreview(value: unknown) {
  return isObject(value) && tagged(value, ['digest']) && strings(value.blocked) &&
    ['candidate_count', 'budget', 'reserved', 'max_groups'].every(key => isCount(value[key])) &&
    isObject(value.settings) && tagged(value.settings, ['universe', 'neutralization']) && isCount(value.settings.delay)
}

function validResult(value: unknown) {
  return isObject(value) && value.source === 'SYNTHETIC_FIXTURE' && typeof value.locked === 'string' &&
    isObject(value.budget) && isCount(value.budget.received) && isCount(value.budget.reused) && isCount(value.budget.held) &&
    isObject(value.budget.steps) && Object.values(value.budget.steps).every(isCount) &&
    Array.isArray(value.guard) && value.guard.every(row => tagged(row, ['candidate', 'expression', 'status'])) &&
    Array.isArray(value.shortlist) && value.shortlist.every(row =>
      isObject(row) && tagged(row, ['candidate', 'expression', 'native', 'robustness', 'staging']) &&
      (row.parent === null || typeof row.parent === 'string') &&
      (row.alpha_id === null || typeof row.alpha_id === 'string') && strings(row.reasons))
}

function view(raw: unknown): View {
  if (!isObject(raw) || !tagged(raw, ['id', 'region', 'state']) || !isCount(raw.revision) ||
      !isObject(raw.draft) || (raw.preview !== null && !validPreview(raw.preview)) ||
      (raw.result !== null && !validResult(raw.result))) {
    throw new Error('Dữ liệu chiến dịch không hợp lệ.')
  }
  return raw as unknown as View
}

export async function campaignGet(path: string, options?: RequestInit): Promise<unknown> {
  const resp = await fetch(root + path, { credentials: 'same-origin', cache: 'no-store', ...options })
  if (!resp.ok) {
    const data: unknown = await resp.json().catch(() => null)
    const error = isObject(data) && isObject(data.error) ? data.error : null
    const reason = isObject(error?.details) && typeof error.details.reason === 'string' ? error.details.reason : undefined
    const message = scopeIssue(reason)?.message ?? error?.message
    const header = resp.headers.get('Retry-After')?.trim()
    const retryAt = header && /^\d+(?:\.\d+)?$/.test(header) ? Date.now() + Number(header) * 1000
      : header ? Date.parse(header) : undefined
    throw new CampaignRequestError(resp.status, typeof message === 'string' ? message : 'Không thể đọc chiến dịch.',
      retryAt !== undefined && Number.isFinite(retryAt) ? retryAt : undefined, reason)
  }
  return resp.json()
}

export async function bootstrap(region: string, signal?: AbortSignal): Promise<Bootstrap> {
  const raw = await campaignGet('/bootstrap?' + new URLSearchParams({ region }), { signal })
  const hasChoices = (v: unknown) => Array.isArray(v) && v.every(x => tagged(x, ['ref', 'label']))
  if (!isObject(raw) || raw.region !== region || typeof raw.offline_available !== 'boolean' ||
      typeof raw.live_available !== 'boolean' || typeof raw.admission_enabled !== 'boolean' || !hasChoices(raw.profiles) || !hasChoices(raw.pools)) {
    throw new Error('Không xác minh được nguồn của chiến dịch.')
  }
  return raw as unknown as Bootstrap
}

export async function list(region: string, signal?: AbortSignal): Promise<View[]> {
  const raw = await campaignGet('?' + new URLSearchParams({ region }), { signal })
  if (!isObject(raw) || !Array.isArray(raw.items)) throw new Error('Danh sách chiến dịch không hợp lệ.')
  return raw.items.map(view).filter(item => item.region === region)
}

export async function write(
  path: string, region: string, revision: number, body: (Partial<Omit<Draft, 'proposal_plan'>> & { proposal_plan?: Plan })
    | { digest: string; mode: 'OFFLINE' | 'DURABLE_OFFLINE' },
  signal?: AbortSignal, requestId: string = crypto.randomUUID(),
) {
  const result = view(await campaignGet(path, {
    signal, method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...body, region, expected_revision: revision, request_id: requestId }),
  }))
  if (result.region !== region) throw new Error('Phản hồi sai region.')
  return result
}

export class CampaignRequestError extends Error {
  constructor(readonly status: number, message: string, readonly retryAt?: number, readonly reason?: string) { super(message) }
}

export type Job = Omit<Schemas['CampaignJob'], 'manifest' | 'approval' | 'members'> & {
  manifest: { trial: string; candidate: { expression: string; settings: Record<string, unknown> } }[]
  approval: { expires_at: string; allowed_operations: string[] } | null
  members: { trial: string; state: string }[]
}

export async function execution(row: View, signal?: AbortSignal) {
  const path = '/' + encodeURIComponent(row.id) + '/jobs?' + new URLSearchParams({ region: row.region })
  const raw = await campaignGet(path, { signal })
  if (!isObject(raw) || typeof raw.durable !== 'boolean' || typeof raw.admission_enabled !== 'boolean' || !Array.isArray(raw.jobs) ||
      !raw.jobs.every(item => isObject(item) && tagged(item, ['id', 'status', 'stage', 'digest']) &&
        isCount(item.revision) && isCount(item.sends) && isCount(item.source_charged) && strings(item.warnings) &&
        Array.isArray(item.members) && item.members.every(member => tagged(member, ['trial', 'state'])) &&
        Array.isArray(item.manifest) && item.manifest.every(entry => isObject(entry) && typeof entry.trial === 'string' &&
          isObject(entry.candidate) && typeof entry.candidate.expression === 'string' && isObject(entry.candidate.settings)) &&
        (item.approval === null || isObject(item.approval) && typeof item.approval.expires_at === 'string' &&
          strings(item.approval.allowed_operations)))) throw new Error('Dữ liệu hàng đợi không hợp lệ.')
  const current = view(raw.campaign)
  if (current.id !== row.id || current.region !== row.region) throw new Error('Hàng đợi không khớp phạm vi.')
  return { campaign: current, durable: raw.durable, admission_enabled: raw.admission_enabled, jobs: raw.jobs as Job[] }
}

export async function execute(row: View, route: string, body: Record<string, unknown>, requestId: string, signal?: AbortSignal) {
  const data = view(await campaignGet('/' + encodeURIComponent(row.id) + '/' + route, {
    signal, method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...body, region: row.region, expected_revision: row.revision, request_id: requestId }),
  }))
  if (data.id !== row.id || data.region !== row.region) throw new Error('Lệnh không khớp phạm vi.')
  return data
}

export type Handoff = { id: string; sender: string; receiver: string; purpose: string; state: string;
  work_id: string | null; reason: string }
export type CorrKind = 'SELF' | 'PRODUCTION'
export type CorrItem = { id: string | null; kind: CorrKind; status: string; wait_until: string | null }
export type DossierData = Dossier & { dossier_key: string; campaign_id: string; region: string; handoffs: Handoff[];
  lineage: Dossier['lineage'] & { development?: { direction: string; generation: number; operation: string;
    parents: { candidate_id: string; role: string; expression: string }[] }[] };
  revision?: number; rechecks?: { available: CorrKind[]; items: CorrItem[]; reason: string | null } }
export type Gen1Draft = Omit<RegularDraft, 'target' | 'owner' | 'draft_id'> & {
  id: string; campaign_id: string; candidate_id: string; region: string; target: Target; synthetic: boolean;
  catalog_ref: string; minimum_train_days: number; profile: Probe['profile']; terms: (Probe & { field_type: 'MATRIX' | 'VECTOR' })[];
  schedule: Record<'train' | 'validation' | 'final', string[]>;
}

function validHandoffs(raw: unknown) {
  return Array.isArray(raw) && raw.every(item =>
    isObject(item) && tagged(item, ['id', 'sender', 'receiver', 'purpose', 'state', 'reason']) &&
    (item.work_id === null || typeof item.work_id === 'string'))
}

export async function readDossier(ref: DossierRef, compare: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ region: ref.region })
  if (compare) query.set('compare_to', compare)
  const raw = await campaignGet('/' + encodeURIComponent(ref.campaign_id) + '/candidates/' +
    encodeURIComponent(ref.candidate_id) + '?' + query, { signal })
  if (!isObject(raw) || raw.campaign_id !== ref.campaign_id || raw.region !== ref.region ||
    raw.dossier_key !== ref.candidate_id || !isObject(raw.overview) || raw.overview.kind !== 'REGULAR' ||
    !Array.isArray(raw.checks) || !Array.isArray(raw.observations) || !validHandoffs(raw.handoffs) ||
    !isObject(raw.lineage) || !isObject(raw.pnl_performance)) {
    throw new Error('Hồ sơ chiến dịch không khớp phạm vi.')
  }
  return raw as unknown as DossierData
}

export async function readProbeDraft(ref: ProbeRef, target: Target, signal?: AbortSignal) {
  const raw = await campaignGet('/' + encodeURIComponent(ref.campaign_id) + '/probe-drafts/' +
    encodeURIComponent(ref.draft_id) + '?' + new URLSearchParams({ region: ref.region, target }), { signal })
  if (!isObject(raw) || raw.id !== ref.draft_id || raw.campaign_id !== ref.campaign_id ||
    raw.region !== ref.region || raw.target !== target || raw.source !== 'probe' || typeof raw.synthetic !== 'boolean' ||
    typeof raw.candidate_id !== 'string' || !isCount(raw.minimum_train_days) ||
    typeof raw.catalog_ref !== 'string' || !isObject(raw.market) || raw.market.region !== ref.region ||
    !isObject(raw.settings) || !isObject(raw.profile) || !strings(raw.expressions) ||
    !strings(raw.datasets) || !strings(raw.parent_ids) || !strings(raw.conflicts) ||
    !Array.isArray(raw.fields) || !raw.fields.every(field => strings(field) && field.length === 2) ||
    !Array.isArray(raw.terms) || raw.terms.length < 1 || raw.terms.length > 4 ||
    !raw.terms.every(term => isObject(term) && tagged(term, ['term_id', 'expression', 'dataset', 'field']) &&
      (term.field_type === 'MATRIX' || term.field_type === 'VECTOR') && isObject(term.coverage) && isCount(term.coverage.days) && isObject(term.provenance) && strings(term.warnings)) ||
    !isObject(raw.schedule) || !strings(raw.schedule.train) || !strings(raw.schedule.validation) ||
    !strings(raw.schedule.final)) throw new Error('Nháp Gen1 không khớp phạm vi.')
  return raw as unknown as Gen1Draft
}
