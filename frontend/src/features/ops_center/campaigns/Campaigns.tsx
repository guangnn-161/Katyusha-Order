import { useEffect, useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { CampaignDossier } from './CampaignDossier'
import { campaignLink, dossierLink, dossierRef, probeLink } from './links'
import { campaignQuery } from './observerModel.mjs'
import { Observer } from './Observer'
import { opsScopeKey } from '../opsCenterModel.mjs'
import type { OpsScope } from '../opsCenterModel.mjs'
import { bootstrap, list } from './api'
import type { Bootstrap, View } from './api'
import { CampaignDraft } from './CampaignDraft'
import type { Handoff } from './sourceModel.mjs'
import type { DirectionHint } from './SearchDirections'
import { CampaignControls } from './CampaignControls'
import { WorkspaceHeading } from '../../ReviewWorkspace'
import { ExecutionScope } from '../../ExecutionWorkspace'
import { Badge } from '../OpsCenterShared'
import { AlphaLabDraftReview } from '../../generate/AlphaLabDraftReview'
import type { AlphaLabDraft } from '../../generate/researchDraft'
import './campaigns.css'

export function Campaigns({ scope, localKey }: { scope: OpsScope; localKey?: string }) {
  const [search] = useSearchParams()
  const query = campaignQuery(search)
  const reference = dossierRef(search)
  if (reference && scope.verified && reference.region === scope.region) {
    return <CampaignDossier key={opsScopeKey(scope) + reference.candidate_id} reference={reference} />
  }
  if (localKey && scope.verified && query.campaign) {
    return <Observer key={localKey + query.campaign} query={{ ...query, region: scope.region }} scopeKey={localKey} account={scope.account ?? ""} />
  }
  return <CampaignsHome key={opsScopeKey(scope)} scope={scope} local={!!localKey} />
}

function CampaignsHome({ scope, local }: { scope: OpsScope; local: boolean }) {
  const navigate = useNavigate()
  const location = useLocation()
  const link = location.state as (Partial<Handoff> & { direction?: DirectionHint; alphaLabDraft?: AlphaLabDraft }) | null
  const transfer = link?.account === scope.account && link?.region === scope.region ? link : null
  const lab = transfer?.alphaLabDraft
  const source = transfer?.campaignSource
  const labMatches = !link?.alphaLabDraft || !!lab && !!source && lab.account === scope.account &&
    lab.market?.region === scope.region && lab.market?.universe === source.universe &&
    lab.market?.instrument === source.instrument && lab.market?.delay === source.delay &&
    JSON.stringify(lab.expressions) === JSON.stringify(source.expressions)
  const incoming = labMatches ? source : undefined
  const direction = transfer?.direction
  const [loaded, setLoaded] = useState<{ source: Bootstrap; items: View[] } | null>(null)
  const [error, setError] = useState('')
  const [selected, select] = useState<View | null>(null)
  const [creating, create] = useState(Boolean(incoming || direction))
  const [editing, setEditing] = useState<View | null>(null)
  useEffect(() => {
    if (!scope.verified) return
    const controller = new AbortController()
    Promise.all([bootstrap(scope.region, controller.signal), list(scope.region, controller.signal)])
      .then(([source, items]) => { if (!controller.signal.aborted) setLoaded({ source, items }) })
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [scope.region, scope.verified])

  function updateCampaign(item: View) {
    select(current => current?.id === item.id && current.revision <= item.revision && (
      current.revision !== item.revision || current.state !== item.state
    ) ? item : current)
    setLoaded(previous => previous ? { ...previous, items: previous.items.map(saved =>
      saved.id === item.id && saved.revision < item.revision ? item : saved) } : previous)
  }

  if (!scope.verified) return <p role="status">Cần phiên ACE đã xác minh để mở chiến dịch.</p>
  if (error) return <p role="alert">{error}</p>
  if (!loaded) return <p role="status">Đang đọc chiến dịch đã lưu…</p>
  const result = selected?.result
  const supportsLabScope = labMatches && !!lab && loaded.source.profiles.some(profile => profile.catalog_version &&
    profile.universe === lab.market.universe && profile.delay === lab.market.delay && profile.instrument === lab.market.instrument)
  return <div className="campaign029">
    <WorkspaceHeading title="Chiến dịch Regular" level={2}
      description="Mở ca đã lưu để theo dõi tiến độ, ngân sách và biên nhận."
      actions={<button type="button" disabled={!loaded.source.admission_enabled && !creating}
        onClick={() => { select(null); setEditing(null); create(!creating) }}>
        {creating ? 'Đóng bản nháp' : 'Tạo chiến dịch'}
      </button>} />
    {!loaded.source.live_available && <p role="status">Chạy Live cho chiến dịch Regular đang tắt trên máy chủ.</p>}
    {!loaded.source.admission_enabled && <p role="status">Đang khóa tạo ca mới và gửi nhóm. Ca đã lưu vẫn xem và đối soát được.</p>}
    {link?.alphaLabDraft && <AlphaLabDraftReview draft={labMatches ? lab : undefined}
      blocked={labMatches ? undefined : "Bản nháp khác tài khoản hoặc phạm vi thị trường."} />}
    {lab && labMatches && loaded.source.admission_enabled && !supportsLabScope &&
      <p role="status">Chưa có hồ sơ catalog được xác minh cho phạm vi của bản nháp Alpha Lab.</p>}
    {!loaded.source.offline_available && <p>Bộ dữ liệu giả lập chưa được nạp trong phiên này.</p>}
    {creating && (loaded.source.admission_enabled || editing) && (!lab || supportsLabScope || editing) &&
      <CampaignDraft key={editing?.id ?? location.key} source={loaded.source} resume={editing}
      incoming={editing || lab && !supportsLabScope ? undefined : incoming} direction={direction}
      onSave={item => setLoaded(prev => prev ? { ...prev, items: [item, ...prev.items.filter(row => row.id !== item.id)] } : prev)}
      onRun={item => {
      if (local) { navigate(campaignLink({ campaign: item.id, region: item.region })); return }
      select(item); create(false)
      setLoaded(prev => prev ? {...prev, items: [item, ...prev.items.filter(row => row.id !== item.id)]} : prev)
    }}/>}
    {selected && !['DRAFT', 'PREVIEWED'].includes(selected.state) &&
      (loaded.source.durable_available || ['RUNNING', 'PAUSED', 'DRAINING', 'STOPPED'].includes(selected.state)) &&
      <CampaignControls key={selected.id} row={selected} onUpdate={updateCampaign} />}
    {result && <section className="campaign029-pane" aria-label="Kết quả TWN giả lập">
      <h3>Kết quả TWN giả lập</h3>
      <dl className="campaign029-metrics">
        <div><dt>Sim nhận</dt><dd>{result.budget.received}</dd></div>
        <div><dt>Dùng lại</dt><dd>{result.budget.reused}</dd></div>
        <div><dt>Còn giữ suất</dt><dd>{result.budget.held}</dd></div>
      </dl>
      <div className="campaign029-scroll" tabIndex={0} role="region" aria-label="Shortlist">
        <table><thead><tr><th>Công thức</th><th>Cha</th><th>BRAIN Check</th><th>Robustness</th><th>Xét Kho Chờ Nộp</th></tr></thead>
          <tbody>{result.shortlist.map(row => <tr key={row.candidate}>
            <td>{selected && row.dossier_id ? <Link to={dossierLink({
              campaign_id: selected.id, region: selected.region, candidate_id: row.dossier_id,
            })}>{row.expression}</Link> : row.expression}</td><td>{row.parent || 'Gốc'}</td><td>{row.native}</td>
            <td>{row.robustness}</td><td>{row.staging}{row.reasons.length > 0 && ' · ' + row.reasons.join(', ')}</td>
          </tr>)}</tbody>
        </table>
      </div>
    </section>}
    {result && selected && <section className="campaign029-pane">
      <h3>Hồ sơ đã ghi</h3>
      <ul>{result.guard.map(row => <li key={row.candidate}>
        {row.dossier_id ? <Link to={dossierLink({ campaign_id: selected.id, region: selected.region, candidate_id: row.dossier_id })}>
          {row.expression}
        </Link> : row.expression} · {row.status}
      </li>)}</ul>
      {(result.probe_drafts?.length || 0) > 0 && <><h3>Bản nháp Gen1</h3>
        <ul>{result.probe_drafts?.map(item => <li key={item.id}>
          {item.work_id && (item.receiver === 'EVOLUTION' || item.receiver === 'HEURISTICS') &&
            <Link to={probeLink({ campaign_id: selected.id, region: selected.region, draft_id: item.work_id }, item.receiver)}>
              {item.receiver === 'EVOLUTION' ? 'Mở nháp Evolution' : 'Mở nháp 022'}
            </Link>} · {item.terms} term
          {' · '}<Link to={dossierLink({ campaign_id: selected.id, region: selected.region, candidate_id: item.candidate_id })}>
            Hồ sơ nguồn
          </Link>
        </li>)}</ul></>}
      {(result.probe_rejections?.length || 0) > 0 && <details><summary>Term chưa đủ điều kiện</summary>
        <ul>{result.probe_rejections?.map(({term_id, target, reason}, index) =>
          <li key={index}>{term_id} · {target} · {reason}</li>)}</ul>
      </details>}
    </section>}
    {loaded.items.length === 0 && <p role="status">Chưa có chiến dịch đã lưu.</p>}
    {loaded.items.length > 0 && <section className="campaign029-pane">
      <h3>Ca đã lưu</h3>
      <ul className="campaign-saved-list">{loaded.items.map(item => <li key={item.id} className="execution-card">
        <ExecutionScope scope={{ ...item.preview?.settings, region: item.region }} />
        <Badge status={item.state} />
        {item.preview && <small> · {item.preview.candidate_count} đề xuất · Trần {item.preview.budget} lượt</small>}
        <button type="button" onClick={() => {
        if (item.state === 'DRAFT' || item.state === 'PREVIEWED') {
          select(null); setEditing(item); create(true); return
        }
        if (local) { navigate(campaignLink({ campaign: item.id, region: item.region })); return }
        select(item); create(false)
      }}>{item.region} · {item.state} · {item.id.slice(0, 8)}</button></li>)}</ul>
    </section>}
  </div>
}
