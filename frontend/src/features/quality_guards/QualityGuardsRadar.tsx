import { useReviewTabStrip, WorkspaceHeading } from '../ReviewWorkspace'
import { useRef } from 'react'
import type { KeyboardEvent } from 'react'
import { Link, useLocation, useParams } from 'react-router-dom'
import { FailuresView } from './FailuresView'
import { HistoryPanel } from './HistoryPanel'
import { LadderView } from './LadderView'
import { PreflightView } from './PreflightView'
import { QuarantineView } from './QuarantineView'
import { RadarView } from './RadarView'
import { QUALITY_GUARDS_TABS, buildQualityGuardsPath, resolveQualityGuardsTab } from './qualityGuardsModel.mjs'
import type { QualityGuardsTab } from './qualityGuardsModel.mjs'
import './qualityGuards.css'

const views = {
  preflight: PreflightView,
  quarantine: QuarantineView,
  radar: RadarView,
  ladder: LadderView,
  failures: FailuresView,
}

export default function QualityGuardsRadar() {
  const { tab: segment } = useParams()
  const tab = resolveQualityGuardsTab(segment)
  const { search, hash } = useLocation()
  const tabStrip = useReviewTabStrip(tab)
  const tabLinks = useRef<Partial<Record<QualityGuardsTab, HTMLAnchorElement | null>>>({})

  function moveTab(event: KeyboardEvent<HTMLAnchorElement>, index: number) {
    const count = QUALITY_GUARDS_TABS.length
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
    const id = QUALITY_GUARDS_TABS[next].id
    tabLinks.current[id]?.focus()
  }

  return <div className="quality-guards review-workspace">
    <WorkspaceHeading title="Quality Guards & Radar"
      description="Kiểm đầu vào, đọc các cửa chất lượng và phân loại lỗi từ bằng chứng đã lưu." />
    <div ref={tabStrip} className="review-tabs" role="tablist" aria-label="Quality Guards & Radar">
      {QUALITY_GUARDS_TABS.map(({ id, label }, index) => <Link key={id} id={'qg-tab-' + id}
        ref={element => { tabLinks.current[id] = element }}
        role="tab" aria-selected={tab === id} aria-controls={'qg-panel-' + id}
        tabIndex={tab === id ? 0 : -1} to={buildQualityGuardsPath(id, search) + hash}
        onKeyDown={event => moveTab(event, index)}>
        {label}
      </Link>)}
    </div>
    {QUALITY_GUARDS_TABS.map(({ id }) => {
      const View = views[id]
      return <section key={id} className="qg-panel" id={'qg-panel-' + id} role="tabpanel"
        aria-labelledby={'qg-tab-' + id} tabIndex={0} hidden={tab !== id}>
        {tab === id && <View />}
      </section>
    })}
    <HistoryPanel />
  </div>
}
