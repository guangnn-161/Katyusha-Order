
import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { OpsCenterWorkspace } from '../OpsCenter'
import { CampaignRequestError } from './api'
import { localScope, type LocalScope } from './observerApi'
import { campaignQuery, scopeIssue } from './observerModel.mjs'
import { api } from '../../../lib/api'
import { workspaceContext, workspaceScopeLabel } from '../../../app/workspaceContext'

export default function LocalCampaigns() {
  const [params, setParams] = useSearchParams()
  const selection = campaignQuery(params)
  const region = selection.region
  const [verified, setVerified] = useState<LocalScope | null>(null)
  const lastAccount = useRef<string>()
  const [message, setMessage] = useState('')
  const [recovery, setRecovery] = useState<'sync' | 'regions' | 'login'>()
  const [syncing, setSyncing] = useState(false)
  const [syncError, setSyncError] = useState('')
  const [checking, setChecking] = useState(true)
  const [nonce, refresh] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setChecking(true)
    let active = false
    async function check() {
      if (active || document.hidden) return
      active = true
      try {
        const fresh = await localScope(region, controller.signal)
        if (!controller.signal.aborted) {
          lastAccount.current = fresh.account
          setVerified(current => current?.scope_key === fresh.scope_key ? current : fresh)
          setMessage('')
          setRecovery(undefined)
          setSyncError('')
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          if (error instanceof CampaignRequestError && (error.status === 401 || error.status === 403)) {
            setVerified(null)
            setRecovery(scopeIssue(error.reason)?.action ?? (error.status === 403 ? 'regions' : 'login'))
          }
          setMessage(error instanceof Error ? error.message : 'Chưa đọc được phiên ACE.')
        }
      } finally {
        active = false
        if (!controller.signal.aborted) setChecking(false)
      }
    }
    void check()
    // Observer checks its scope on every snapshot. A cold Dossier or list must still react to sign-out.
    const timer = !selection.campaign || selection.candidate ? window.setInterval(check, 2000) : undefined
    window.addEventListener('campaign-scope-invalid', check)
    document.addEventListener('visibilitychange', check)
    return () => {
      controller.abort()
      if (timer !== undefined) window.clearInterval(timer)
      window.removeEventListener('campaign-scope-invalid', check)
      document.removeEventListener('visibilitychange', check)
    }
  }, [region, nonce, selection.campaign, selection.candidate])

  async function syncRegions() {
    if (syncing) return
    setSyncing(true)
    setSyncError('')
    // Only this explicit action can contact BRAIN. Observer polling always stays local.
    const result = await api.post<{ records?: unknown[] }>('/data/options/sync?force=true')
    if (result.error || !result.records?.length) {
      setSyncError('Chưa đồng bộ được quyền thị trường. Kiểm tra phiên và kết nối BRAIN.')
    }
    setSyncing(false)
    refresh(n => n + 1)
  }

  const scope = verified && (!region || verified.region === region) ? verified : null
  const display = workspaceContext({ accountKey: scope?.account, market: scope ? { region: scope.region } : undefined,
    sessionState: scope ? 'verified' : 'unverified' })
  return <main className="campaign029-local">
    <header className="campaign029-toolbar campaign-local-top">
      <Link to="/" className="campaign-local-home"><span className="campaign-mark" aria-hidden="true">K</span>Tổng quan</Link>
      <span className="campaign-scope-label">{scope ? workspaceScopeLabel(display.market) : 'Phạm vi chiến dịch'}</span>
      {selection.campaign && scope?.live_available === false && <span>Chạy Live đang tắt</span>}
      {display.environment === 'synthetic' && <span className="workspace-environment">Dữ liệu giả lập</span>}
      {scope && <label>Vùng chiến dịch <select value={scope.region} onChange={event => {
        setVerified(null)
        setParams({ region: event.target.value })
      }}>
        {scope.regions.map(item => <option key={item}>{item}</option>)}
      </select></label>}
    </header>
    {message && <p role="status">{message}</p>}
    {scope
      ? <OpsCenterWorkspace key={scope.scope_key} localKey={scope.scope_key}
          scope={{ account: scope.account, region: scope.region, verified: true }} delay={1} />
      : checking ? <p role="status">Đang xác minh phiên ACE tại máy…</p> : <section aria-label="Phiên ACE">
          {syncError && <p role="alert">{syncError}</p>}
          {recovery === 'sync' && <button type="button" disabled={syncing} onClick={syncRegions}>
            {syncing ? 'Đang xác minh quyền…' : 'Đồng bộ quyền thị trường từ BRAIN'}
          </button>}
          {recovery === 'regions' && <Link to="/ops-center/campaigns">Về danh sách chiến dịch</Link>}
          {recovery === 'login' &&
            <Link to="/settings?section=session" state={{
              campaignResume: { search: params.toString(), account: lastAccount.current },
            }}>Xác minh phiên ACE</Link>}{' '}
          <button disabled={syncing} onClick={() => refresh(n => n + 1)}>Kiểm tra lại phiên đã lưu</button>
        </section>}
  </main>
}
