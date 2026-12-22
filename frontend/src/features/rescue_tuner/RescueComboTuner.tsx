import { useReviewTabStrip, WorkspaceHeading } from '../ReviewWorkspace'
import { ExecutionScope } from '../ExecutionWorkspace'
import { useEffect, useRef } from 'react'
import type { KeyboardEvent } from 'react'
import { Link, Navigate, useLocation, useParams } from 'react-router-dom'
import type { ApiPaths } from '../../lib/api.generated'
import { useSession } from '../../lib/session'
import { useMarketContext } from '../../lib/store'
import { ClinicView } from './ClinicView'
import { ComboView } from './ComboView'
import { SettingsTunerView } from './SettingsTunerView'
import { RobustnessView } from './RobustnessView'
import { HistoryPanel } from './HistoryPanel'
import { Feedback, State, query, useRescueQuery } from './RescueTunerShared'
import {
  RESCUE_TUNER_TABS, buildRescueTunerPath, parseRescueTunerLink, rescueScopeKey, resolveRescueTunerTab,
} from './rescueTunerModel.mjs'
import type { RescueTunerTab } from './rescueTunerModel.mjs'
import type { VerifiedScope } from './RescueTunerShared'

type Policy = ApiPaths['/api/rescue-tuner/policy']['get']['response']
const views = {
  clinic: ClinicView, combo: ComboView, settings: SettingsTunerView, robustness: RobustnessView,
}

export default function RescueComboTuner() {
  const { s } = useSession()
  const { ctx } = useMarketContext()
  const { pathname, search } = useLocation()
  const region = ctx.region.trim().toUpperCase()
  const scope = {
    account: s.user_id?.trim() || null, region, verified: s.ok && s.state === 'valid',
  }
  const scopeKey = rescueScopeKey(scope)
  const previous = useRef(scopeKey)
  const bookmarkRegion = parseRescueTunerLink(pathname, search).filters.region
  const resetBookmark = Boolean(search && (previous.current !== scopeKey || (bookmarkRegion && bookmarkRegion !== region)))
  useEffect(() => { if (!resetBookmark) previous.current = scopeKey }, [resetBookmark, scopeKey])

  if (resetBookmark) return <Navigate replace to={pathname} />
  return <ScopedTuner key={scopeKey} account={scope.account} region={region}
    canVerify={scope.verified && Boolean(scope.account) && /^[A-Z]{3}$/.test(region)} />
}

function ScopedTuner({ account, region, canVerify }: { account: string | null; region: string; canVerify: boolean }) {
  const { tab: segment } = useParams()
  const tab = resolveRescueTunerTab(segment)
  const { search, hash } = useLocation()
  const tabStrip = useReviewTabStrip(tab)
  const tabLinks = useRef<Partial<Record<RescueTunerTab, HTMLAnchorElement | null>>>({})
  const policy = useRescueQuery<Policy>(canVerify ? query('/policy', { region }) : null)
  const scope: VerifiedScope | null = account && canVerify && !policy.error && policy.data?.region === region
    ? { account, region, verified: true } : null

  function moveTab(event: KeyboardEvent<HTMLAnchorElement>, index: number) {
    const count = RESCUE_TUNER_TABS.length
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
    const id = RESCUE_TUNER_TABS[next].id
    tabLinks.current[id]?.focus()
  }

  return <div className="rescue-tuner review-workspace">
    <WorkspaceHeading title="Rescue Combo Tuner"
      description="Đọc hồ sơ gốc, xem điều kiện nhận và đối chiếu kết quả sau khi sửa." />
    {scope && <ExecutionScope scope={{ region: scope.region }}>{scope.account}</ExecutionScope>}
    <div ref={tabStrip} className="review-tabs" role="tablist" aria-label="Rescue Combo Tuner">
      {RESCUE_TUNER_TABS.map(({ id, label }, index) => <Link key={id} id={'rt-tab-' + id}
        ref={element => { tabLinks.current[id] = element }}
        role="tab" aria-selected={tab === id} aria-controls={'rt-panel-' + id}
        tabIndex={tab === id ? 0 : -1} to={buildRescueTunerPath(id, search) + hash}
        onKeyDown={event => moveTab(event, index)}>{label}</Link>)}
    </div>
    {RESCUE_TUNER_TABS.filter(({ id }) => id !== 'history').map(({ id }) => {
      const View = views[id as keyof typeof views]
      return <section key={id} id={'rt-panel-' + id} role="tabpanel" aria-labelledby={'rt-tab-' + id}
        tabIndex={0} className="rt-panel" hidden={tab !== id}>
        {tab === id && (scope ? <View scope={scope} /> : <ScopeFeedback {...policy} />)}
      </section>
    })}
    <section id="rt-panel-history" role={tab === 'history' ? 'tabpanel' : undefined}
      aria-labelledby={tab === 'history' ? 'rt-tab-history' : undefined} tabIndex={tab === 'history' ? 0 : undefined}>
      {scope ? <HistoryPanel scope={scope} /> : tab === 'history' && <ScopeFeedback {...policy} />}
    </section>
  </div>
}

function ScopeFeedback({ loading, error, reload }: ReturnType<typeof useRescueQuery<Policy>>) {
  return loading || error ? <Feedback loading={loading} error={error} reload={reload} />
    : <State kind="BLOCKED">Cần xác minh tài khoản và region đang chọn.</State>
}
