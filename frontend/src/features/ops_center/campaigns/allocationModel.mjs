import { campaignSearch } from './observerModel.mjs'

export function allocationLink(campaign, region, round) {
  return '/ops-center/campaigns?' + campaignSearch(new URLSearchParams({
    campaign, region, round: String(round), node: 'allocation',
  }))
}

export function allocationRows(snapshot) {
  return snapshot.grants.map(grant => {
    const inputs = snapshot.directions?.find(item => item.direction === grant.direction) ?? grant
    return { ...inputs, ...grant, score: inputs.total > 0 ? [inputs.passed, inputs.total] : null,
      granted: grant.explore + grant.exploit }
  })
}
