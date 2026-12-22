import { WorkspaceHeading, useReviewTabStrip } from '../ReviewWorkspace'
import { useRef } from 'react'
import type { KeyboardEvent } from 'react'
import { Link, Navigate, useLocation, useParams } from 'react-router-dom'
import { useSession } from '../../lib/session'
import { useMarketContext } from '../../lib/store'
import { HistoryPanel } from './HistoryPanel'
import { JobCenterView } from './JobCenterView'
import { KnowledgeRoiView } from './KnowledgeRoiView'
import { McpOsmosisView } from './McpOsmosisView'
import { OverfitRegimeView } from './OverfitRegimeView'
import { OPS_CENTER_TABS, buildOpsCenterPath, opsScopeKey, resolveOpsCenterTab } from './opsCenterModel.mjs'
import type { OpsTab } from './opsCenterModel.mjs'
import { Campaigns } from './campaigns/Campaigns'
import { campaignSearch } from './campaigns/links'
import './opsCenter.css'

const views = {
  jobs: JobCenterView, overfit: OverfitRegimeView, knowledge: KnowledgeRoiView,
  'mcp-osmosis': McpOsmosisView, history: HistoryPanel, campaigns: Campaigns,
}

export default function OpsCenter() {
  const { s } = useSession()
  const { ctx } = useMarketContext()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const linkedRegion = params.get('region') ?? ''
  const region = /^[A-Z][A-Z0-9_]{1,11}$/.test(linkedRegion) ? linkedRegion : ctx.region.trim().toUpperCase()
  const scope = {
    account: s.user_id?.trim() || null, region, verified: s.ok && s.state === 'valid',
  }
  return <OpsCenterWorkspace scope={scope} delay={ctx.delay} />
}

export function OpsCenterWorkspace({ scope, delay, localKey }: {
  scope: {account: string | null; region: string; verified: boolean}
  delay: number
  localKey?: string
}) {
  const { tab: segment } = useParams()
  const { pathname, search, hash } = useLocation()
  const tab = localKey ? 'campaigns' : resolveOpsCenterTab(segment)
  const tabStrip = useReviewTabStrip(tab)
  const tabLinks = useRef<Partial<Record<OpsTab, HTMLAnchorElement | null>>>({})
  const jobParams = new URLSearchParams(search)
  const focusJob = jobParams.get('job') || ''
  const focusRegion = jobParams.get('region') || ''
  const jobSearch = tab === 'jobs' && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(focusJob)
    ? new URLSearchParams({ job: focusJob, ...(/^[A-Z][A-Z0-9_]{1,11}$/.test(focusRegion) ? { region: focusRegion } : {}) }).toString() : ''
  const scopedEvidence = ['history', 'knowledge'].includes(tab) && /^[A-Z][A-Z0-9_]{1,11}$/.test(focusRegion)
    ? new URLSearchParams({ region: focusRegion }).toString() : ''
  const canonicalPath = buildOpsCenterPath(tab, tab === 'campaigns' ? campaignSearch(search) : jobSearch || scopedEvidence)
  const View = views[tab]

  function moveTab(event: KeyboardEvent<HTMLAnchorElement>, index: number) {
    const count = OPS_CENTER_TABS.length
    let next: number
    switch (event.key) {
      case 'ArrowRight': next = (index + 1) % count; break
      case 'ArrowLeft': next = (index + count - 1) % count; break
      case 'Home': next = 0; break
      case 'End': next = count - 1; break
      case ' ':
        event.preventDefault()
        event.currentTarget.click()
        return
      default: return
    }
    event.preventDefault()
    const id = OPS_CENTER_TABS[next].id
    tabLinks.current[id]?.focus()
  }

  if (pathname + search !== canonicalPath) return <Navigate replace to={canonicalPath + hash} />
  return <div className="ops-center review-workspace">
    <WorkspaceHeading title="Ops Center" description={scope.verified && scope.account
      ? scope.account + ' · ' + scope.region : 'Tác vụ đã lưu và hồ sơ vận hành'} />
    <div ref={tabStrip} className="review-tabs" role="tablist" aria-label="Ops Center">
      {OPS_CENTER_TABS.map(({ id, label }, index) => <Link key={id} id={'ops-tab-' + id}
        ref={element => { tabLinks.current[id] = element }}
        role="tab" aria-selected={tab === id} aria-controls={'ops-panel-' + id}
        tabIndex={tab === id ? 0 : -1} to={buildOpsCenterPath(id,
          id === 'campaigns' && scope.region ? new URLSearchParams({ region: scope.region }).toString() : '') + hash}
        onKeyDown={event => moveTab(event, index)}>{label}</Link>)}
    </div>
    {OPS_CENTER_TABS.map(({ id }) => <section key={id} id={'ops-panel-' + id} role="tabpanel"
      aria-labelledby={'ops-tab-' + id} tabIndex={0} hidden={id !== tab}>
      {id === tab && (id === 'campaigns'
        ? <Campaigns key={localKey || opsScopeKey(scope)} scope={scope} localKey={localKey} />
        : <View key={opsScopeKey(scope)} scope={scope} delay={delay} />)}
    </section>)}
  </div>
}
