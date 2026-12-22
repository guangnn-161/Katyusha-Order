import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { SavedAlphaDossier } from '../../results/AlphaDossier'
import { libraryReturnPath } from '../../results/dossierModel.mjs'
import { CampaignRequestError, readDossier, type CorrKind, type DossierData } from './api'
import { requestRecheck } from './observerApi'
import { campaignQuery } from './observerModel.mjs'
import { campaignReturn, dossierLink, probeLink, type DossierRef } from './links'

export function CampaignDossier({ reference }: { reference: DossierRef }) {
  const [panel, setPanel] = useState<DossierData>()
  const [error, setError] = useState('')
  const [compare, setCompare] = useState('')
  const [params] = useSearchParams()
  const { state } = useLocation()
  const [feedback, setFeedback] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const operation = useRef<AbortController | null>(null)
  useEffect(() => () => operation.current?.abort(), [])

  async function recheck(kind: CorrKind) {
    if (!panel || operation.current) return
    const active = new AbortController()
    operation.current = active
    setSubmitting(true); setFeedback('')
    try {
      const result = await requestRecheck(panel, kind, active.signal)
      if (!active.signal.aborted) {
        setPanel(previous => previous && ({...previous, revision: result.revision,
          rechecks: previous.rechecks && { ...previous.rechecks, items: [
            ...previous.rechecks.items.filter(item => item.kind !== kind), ...result.items,
          ] },
        }))
        setFeedback('Đã ghi yêu cầu vào hàng chờ corr.')
      }
    } catch (error) {
      if (active.signal.aborted) return
      setFeedback(error instanceof Error ? error.message : 'Chưa ghi được yêu cầu.')
      if (error instanceof CampaignRequestError && error.status === 409) {
        try { setPanel(await readDossier(reference, compare, active.signal)) } catch { /* Keep prior saved evidence. */ }
      }
    } finally {
      operation.current = null
      if (!active.signal.aborted) setSubmitting(false)
    }
  }
  useEffect(() => {
    const controller = new AbortController()
    readDossier(reference, compare, controller.signal)
      .then(result => { if (!controller.signal.aborted) { setPanel(result); setError('') } })
      .catch(error => { if (!controller.signal.aborted) { setPanel(undefined); setError(error.message) } })
    return () => controller.abort()
  }, [reference.campaign_id, reference.candidate_id, reference.region, compare])
  return <div className="campaign029">
    <nav className="workspace-actions">
      <Link to={campaignReturn(params)}>Về chiến dịch Regular</Link>
      <Link to={libraryReturnPath(state?.libraryReturn)} state={state}>{state?.libraryReturn ? 'Về kho alpha chung' : 'Kho alpha chung'}</Link>
    </nav>
    {error ? <p role="alert">{error}</p> : !panel ? <p role="status">Đang đọc hồ sơ đã lưu…</p> : <>
      {panel.lineage.development?.map(item => <section key={item.direction + item.generation} className="campaign029-pane">
        <h3>Phát triển · {item.direction} · Đời {item.generation}</h3>
        <p>{item.operation}</p>
        <ul>{item.parents.map(parent => <li key={parent.candidate_id + parent.role}>
          <Link to={dossierLink({ ...reference, candidate_id: parent.candidate_id }, campaignQuery(params))}
            state={state}>{parent.expression}</Link> · {parent.role}
        </li>)}</ul>
      </section>)}
      <SavedAlphaDossier alphaRef={panel.dossier_key} data={panel} parentState={state}
        parentUrl={ref => dossierLink({ ...reference, candidate_id: ref }, campaignQuery(params))} />
      {panel.rechecks && <section className="campaign029-pane" aria-label="Recheck correlation">
        <h3>Recheck correlation</h3>
        {panel.rechecks.available.length === 0 && <p>{panel.rechecks.reason ?? 'Chưa có check đủ điều kiện.'}</p>}
        {panel.rechecks.available.map(kind => <button key={kind} disabled={submitting}
          type="button" onClick={() => void recheck(kind)}>{kind === 'SELF' ? 'Yêu cầu Self Corr' : 'Yêu cầu Prod Corr'}</button>)}
        {panel.rechecks.items.map(item => <p key={item.kind}>{item.kind} · {item.status}
          {item.wait_until && ' · ' + new Date(item.wait_until).toLocaleString('vi-VN')}</p>)}
        {feedback && <p role="status">{feedback}</p>}
      </section>}
      {panel.handoffs.length > 0 && <section className="campaign029-pane">
        <h2>Bàn giao giữa các Lab</h2>
        <ul>{panel.handoffs.map(item => <li key={item.id}>
          {item.sender} → {item.receiver} · {item.state} · {item.reason}
          {item.purpose === 'GEN1' && item.work_id && (item.receiver === 'EVOLUTION' || item.receiver === 'HEURISTICS')
            && <> · <Link to={probeLink({ campaign_id: panel.campaign_id, draft_id: item.work_id, region: panel.region },
              item.receiver)}>Mở nháp {item.receiver === 'EVOLUTION' ? 'Evolution' : '022'}</Link></>}
        </li>)}</ul>
      </section>}
      <form onSubmit={event => {
        event.preventDefault()
        const field = new FormData(event.currentTarget).get('compare')
        setCompare(typeof field === 'string' ? field.trim() : '')
      }}>
        <label>Mã hồ sơ cùng ca <input name="compare" /></label>{' '}
        <button type="submit">So sánh trên ngày chung</button>
      </form>
    </>}
  </div>
}
