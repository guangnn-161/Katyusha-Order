
import type { CampaignSelect } from './observerModel.mjs'
import type { ComparisonReport } from './Comparison'
import type { DirectionStatus } from './SearchDirections'
import type { AllocationSummary } from './AllocationView'
import { campaignGet, CampaignRequestError } from './api'
import type { CorrItem, CorrKind, DossierData, Job, View } from './api'

export type LocalScope = { account: string; region: string; regions: string[]; scope_key: string; live_available: boolean }
export type Stage = {
  id: string; node: string; arm: string; lab: string; round: number; family: string | null
  status: string; candidate_id: string | null; expression: string | null; job_id: string | null
  reason: string | null; updated_at: string; wait_seconds: number | null
}
export type Node = { id: string; label: string; lab: string; count: number; waiting: number }
export type ObserverData = {
  mode: 'FULL' | 'DELTA' | 'RESET'; scope_key: string; bookmark: string; watermark: number; more: boolean
  campaign: View; durable: boolean; admission_enabled: boolean; jobs: Job[]; stop_mode: string; nodes: Node[]; rows: Stage[]
  comparison?: ComparisonReport
  directions?: DirectionStatus[] | null
  allocations?: AllocationSummary[] | null
  events: { cursor: number; at: string }[]
  budget: { received: number; reused: number; held: number; steps: Record<string, number> }
  source: { updated_at: string | null; server_at: string; age_seconds: number | null }
  funnel: { id: string; count: number | null; denominator: number | null }[]
  account: {
    quota: { remaining: number | null; reason: string }
    correlation: { account_slot: string; account_waiting: number; retry_not_before: string | null; hold_reason: string | null;
      items: {id: string; kind: string; status: string; holds_slot: boolean}[] }
    independent: { status: string; reason: string; items: {id: string; lab: string; status: string; held_groups: number}[];
      jobs: {id: string; source_branch: string; status: string; reason: string | null}[] }
    campaigns: {id: string; region: string; state: string; selected: boolean}[]
  }
}

export async function localScope(region?: string, signal?: AbortSignal) {
  const payload = await campaignGet('/scope?' + new URLSearchParams(region ? { region } : {}), { signal }) as LocalScope
  if (!payload?.account || !payload?.scope_key || !payload.regions?.includes(payload.region)) {
    throw new Error('Phạm vi đã lưu không hợp lệ.')
  }
  return payload
}

export async function observe(query: CampaignSelect, scopeKey: string, after: string | undefined, signal: AbortSignal) {
  if (!query.campaign || !query.region) throw new Error('Thiếu phạm vi chiến dịch.')
  const params = new URLSearchParams({ region: query.region })
  for (const key of ['arm', 'lab', 'round', 'family', 'status', 'node'] as const) {
    if (query[key]) params.set(key, query[key]!)
  }
  if (after) params.set('after', after)
  const data = await campaignGet('/' + query.campaign + '/observer?' + params, { signal }) as ObserverData
  if (data?.scope_key !== scopeKey || data?.campaign?.id !== query.campaign || data?.campaign?.region !== query.region) {
    throw new CampaignRequestError(401, 'Phạm vi phiên ACE đã đổi.')
  }
  if (!data.source || !data.budget || !data.account || !Array.isArray(data.jobs) ||
      !Array.isArray(data.events) || !Array.isArray(data.rows) || !Array.isArray(data.nodes) || !Array.isArray(data.funnel)) {
    throw new Error('Ảnh trạng thái không hợp lệ.')
  }
  return data
}

export async function requestRecheck(dossier: DossierData, kind: CorrKind, signal: AbortSignal) {
  const result = await campaignGet('/' + dossier.campaign_id + '/rechecks', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ region: dossier.region, candidate_id: dossier.dossier_key,
      kinds: [kind], expected_revision: dossier.revision, request_id: crypto.randomUUID() }),
  }) as { campaign_id: string; candidate_id: string; revision: number; items: CorrItem[] }
  if (result.campaign_id !== dossier.campaign_id || result.candidate_id !== dossier.dossier_key ||
      !Array.isArray(result.items)) throw new Error('Kết quả recheck không khớp hồ sơ.')
  return result
}
