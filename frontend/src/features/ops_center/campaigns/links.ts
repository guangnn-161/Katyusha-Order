import { campaignQuery, campaignSearch, type CampaignSelect } from './observerModel.mjs'
export { campaignSearch } from './observerModel.mjs'

const identifier = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i
const regionCode = /^[A-Z][A-Z0-9_]{1,11}$/

export interface DossierRef { campaign_id: string; candidate_id: string; region: string }
export type Target = 'EVOLUTION' | 'HEURISTICS'
export interface ProbeRef { campaign_id: string; draft_id: string; region: string }

export function campaignLink(query: CampaignSelect) {
  const search = campaignSearch(new URLSearchParams(query))
  return '/ops-center/campaigns' + (search ? '?' + search : '')
}

export function dossierLink(ref: DossierRef, previous: CampaignSelect = {}) {
  return campaignLink({ ...previous, campaign: ref.campaign_id, candidate: ref.candidate_id, region: ref.region })
}

export function campaignReturn(raw: URLSearchParams) {
  const query = campaignQuery(raw)
  delete query.candidate
  delete query.job
  return campaignLink(query)
}

export function probeLink(ref: ProbeRef, target: Target) {
  const query = new URLSearchParams({ campaign: ref.campaign_id, gen1: ref.draft_id, region: ref.region })
  if (target === 'HEURISTICS') query.set('lab', 'heuristics')
  return '/evolution?' + query
}

export function dossierRef(search: URLSearchParams): DossierRef | null {
  const campaign_id = search.get('campaign') ?? '', candidate_id = search.get('candidate') ?? '', region = search.get('region') ?? ''
  return identifier.test(campaign_id) && identifier.test(candidate_id) && regionCode.test(region)
    ? { campaign_id, candidate_id, region } : null
}

export function probeRef(search: URLSearchParams): ProbeRef | null {
  const campaign_id = search.get('campaign') ?? '', draft_id = search.get('gen1') ?? '', region = search.get('region') ?? ''
  return identifier.test(campaign_id) && identifier.test(draft_id) && regionCode.test(region)
    ? { campaign_id, draft_id, region } : null
}

