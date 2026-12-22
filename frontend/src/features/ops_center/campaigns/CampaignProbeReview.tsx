import { useEffect, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useResearch } from '../../../lib/store'
import { HEURISTIC_LAB_TITLE } from '../../heuristics/heuristicsModel.mjs'
import { readProbeDraft, type Gen1Draft } from './api'
import { dossierLink, type ProbeRef, type Target } from './links'
import './campaigns.css'

export function CampaignProbeReview({ reference, target, children }: {
  reference: ProbeRef; target: Target; children: (draft: Gen1Draft) => ReactNode;
}) {
  const R = useResearch()
  const [draft, setDraft] = useState<Gen1Draft>()
  const [error, setError] = useState('')
  const [confirmed, confirm] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    readProbeDraft(reference, target, controller.signal)
      .then(data => { if (!controller.signal.aborted) setDraft(data) })
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [reference.campaign_id, reference.draft_id, reference.region, target])
  const settings = draft?.settings
  const market = draft?.market
  const currentMarket = market && R.ctx.instrument === 'EQUITY' && R.ctx.region === market.region &&
    R.ctx.delay === market.delay && R.ctx.universe === market.universe
  const matchingNeutralization = market && R.options.some(row => row.instrument === 'EQUITY' && row.region === market.region &&
    row.delay === market.delay && row.universes.includes(market.universe) &&
    row.neutralizations.includes(settings!.neutralization))
  const fieldsReady = draft?.terms.every(term => R.fields.some(row => row.id === term.field &&
    row.dataset_id === term.dataset && row.type?.toUpperCase() === term.field_type))
  const ready = draft && !R.transferStudy && (target === 'HEURISTICS' ||
    (currentMarket && matchingNeutralization && fieldsReady))
  return <>
    <section className="campaign029-pane">
      <h2>Nháp Gen1 · {target === 'EVOLUTION' ? 'Evolution' : HEURISTIC_LAB_TITLE}</h2>
      <Link to="/ops-center/campaigns">Về chiến dịch Regular</Link>
      {error && <p role="alert">{error}</p>}
      {!draft && !error && <p role="status">Đang xác minh bản nháp đã lưu…</p>}
      {draft && <><p><Link to={dossierLink(draft)}>Mở hồ sơ term nguồn</Link></p>
        <p>{draft.market.region} · {draft.market.universe} · D{draft.market.delay} · {draft.settings.neutralization}
        {draft.synthetic && ' · Dữ liệu giả lập'}</p>
        <ul>{draft.terms.map(term => <li key={term.term_id}><code>{term.expression}</code>
          {' · '}{term.dataset}/{term.field} · {term.coverage.days} ngày Train
          {' · '}{term.provenance.source_run_id}</li>)}</ul>
        {target === 'EVOLUTION' && !ready && <p role="status">Chọn đúng thị trường và nạp field nguồn trước khi đưa term vào Evolution.</p>}
        {target === 'EVOLUTION' && !R.transferStudy && !ready && <Link to="/data" onClick={() => {
          R.setCtx({ ...draft.market, instrument: 'EQUITY' })
          R.setSelDatasets(draft.datasets)
        }}>Mở Data Explorer</Link>}
        {!confirmed && <button type="button" disabled={!ready} onClick={() => confirm(true)}>Nạp term vào trình sửa</button>}
        {confirmed && !ready && <p role="status">Phạm vi nghiên cứu đã thay đổi.</p>}
      </>}
    </section>
    {draft && ready && confirmed && children(draft)}
  </>
}
