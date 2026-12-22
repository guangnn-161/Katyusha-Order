import { useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { campaignGet, CampaignRequestError } from './api'
import type { View } from './api'
import { campaignLink, dossierLink } from './links'
import { localScope } from './observerApi'
import { campaignQuery, type CampaignSelect } from './observerModel.mjs'

import type { CampaignAuditView as AuditMode } from '../opsCenterModel.mjs'
import { ExecutionScope, executionTime } from '../../ExecutionWorkspace'
import { ReviewTableRegion } from '../../ReviewWorkspace'

type AuditItem = {
  id: string; kind: string; source: string; status?: string; expression?: string; node?: string; arm?: string; cost_reason?: string
  campaign_id?: string | null; candidate_id?: string; parent_id?: string; job_id?: string; reason?: string
  previous_id?: string; updated_at?: string; amount?: string; unit?: string; branch?: string
}
type Version = { version: number; previous_version: number | null; created_at: string }
type AuditPage = {
  campaign_id: string; region: string; watermark: number; ops_watermark: number; as_of: string; version: number | null
  bookmark: string; count: number; next_cursor: number | null; archives: Version[]; items: AuditItem[]
  report: {
    cost: {
      scope: { campaigns: number; received: number; held: number; independent_groups_with_receipt: number;
        independent_child_counts_unknown: number; branches: Record<string, number> }
      campaign: { received: number; held: number; shared_without_owner: number; claim_counts: Record<string, number>
        ab_credits: Record<string, { fresh_credit: number; pass_credit: number }> | null }
      known_costs: { unit: string; amount: string }[]; missing_count: number
      missing: {id: string; reason: string}[]
      tokens: number | null
    }
    repairs: { denominator: number; success: number; failed: number; unknown: number
      average_delta: Record<string, {value: number | null; denominator: number}>
      pairs: (AuditItem & { changes: Record<string, {before: unknown; after: unknown}>;
        delta?: Record<string, number> })[] }
    overfit: { status: string; reason?: string; period?: string[]; subjects: { candidate_id: string; arm: string
      checks: { name: string; value: number | null; verdict: string; reason: string | null }[] }[] }
    playbook: { version: number; matches: number; reason: string | null } | null
  }
}

const filters = ['arm', 'lab', 'round', 'family', 'status', 'node'] as const
const modes: Record<AuditMode, string> = { observer: 'Danh sách Observer', history: 'Lịch sử sự kiện', report: 'Báo cáo và biên nhận' }
const missing = 'Chưa xác minh'
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i
const compact = (value: number | null) => value === null ? missing : Number(value.toFixed(4)).toLocaleString('vi-VN')

export function historyAuditReturn(state: unknown, region: string, account?: string | null) {
  if (!state || typeof state !== 'object' || !('campaignAuditReturn' in state) ||
      !('campaignAuditAccount' in state) || state.campaignAuditAccount !== account ||
      typeof state.campaignAuditReturn !== 'string') return null
  const saved = campaignQuery(state.campaignAuditReturn)
  return saved.audit && saved.campaign && saved.region === region ? campaignLink(saved) : null
}

export function CampaignAuditReturn({ region, account }: { region: string; account?: string | null }) {
  const { state } = useLocation()
  const back = historyAuditReturn(state, region, account)
  return back && <p><Link to={back}>Quay về bộ lọc kiểm toán</Link></p>
}

export function HistoryAudit({ row, query, scopeKey, account, change }: {
  row: View; query: CampaignSelect; scopeKey: string; account: string; change: (patch: CampaignSelect) => void
}) {
  const [page, setPage] = useState<AuditPage>()
  const [trail, setTrail] = useState<number[]>([0])
  const [refresh, setRefresh] = useState(0)
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const operation = useRef<AbortController | null>(null)
  const archiveIntent = useRef<{ revision: number; id: string } | null>(null)
  const activeBookmark = useRef('')
  const cursor = trail[trail.length - 1] ?? 0
  const view = query.audit as AuditMode
  const prefix = '/' + row.id
  const params = new URLSearchParams({ region: row.region, view })
  if (query.version) params.set('version', query.version)
  for (const field of filters) if (query[field]) params.set(field, query[field]!)
  const paramsKey = params.toString()

  useEffect(() => () => operation.current?.abort(), [])
  useEffect(() => {
    const controller = new AbortController()
    const args = new URLSearchParams(paramsKey)
    if (cursor && activeBookmark.current) {
      args.set('cursor', String(cursor))
      args.set('bookmark', activeBookmark.current)
    }
    setPage(undefined)
    setNotice('')
    void campaignGet(prefix + '/audit?' + args, { signal: controller.signal }).then(raw => {
      const next = raw as AuditPage
      if (controller.signal.aborted) return
      if (next.campaign_id !== row.id || next.region !== row.region || !Array.isArray(next.items)) {
        throw new Error('Ảnh kiểm toán sai phạm vi.')
      }
      activeBookmark.current = next.bookmark
      setPage(next)
    }).catch(error => {
      if (!controller.signal.aborted) {
        if (error instanceof CampaignRequestError && [401, 403, 404].includes(error.status)) {
          window.dispatchEvent(new Event('campaign-scope-invalid'))
        }
        setNotice(error instanceof Error ? error.message : 'Không đọc được kiểm toán.')
      }
    })
    return () => controller.abort()
  }, [prefix, row.id, row.region, paramsKey, cursor, refresh])

  function renew() {
    activeBookmark.current = ''
    setTrail([0])
    setRefresh(count => count + 1)
  }

  async function download(format: 'csv' | 'json') {
    if (!page || operation.current) return
    const controller = new AbortController()
    operation.current = controller
    setBusy(true)
    setNotice('')
    try {
      const args = new URLSearchParams(paramsKey)
      args.set('bookmark', page.bookmark)
      const reply = await fetch('/api/ops-center/campaigns' + prefix + '/export/' + format + '?' + args,
        { signal: controller.signal, cache: 'no-store', credentials: 'same-origin' })
      if (!reply.ok) throw new CampaignRequestError(reply.status, 'Không xuất được ảnh chốt. Hãy tải lại mốc.')
      const blob = await reply.blob()
      if ((await localScope(row.region, controller.signal)).scope_key !== scopeKey) {
        throw new CampaignRequestError(401, 'Phiên ACE đã đổi.')
      }
      if (controller.signal.aborted) return
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = 'campaign-' + row.id + '-audit.' + format
      anchor.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (error) {
      if (!controller.signal.aborted) {
        if (error instanceof CampaignRequestError && [401, 403].includes(error.status)) {
          setPage(undefined)
          window.dispatchEvent(new Event('campaign-scope-invalid'))
        }
        setNotice(error instanceof Error ? error.message : 'Xuất thất bại.')
      }
    } finally {
      operation.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  async function archive() {
    if (!page || operation.current) return
    const controller = new AbortController()
    operation.current = controller
    setBusy(true)
    setNotice('')
    try {
      const intent = archiveIntent.current?.revision === row.revision
        ? archiveIntent.current : { revision: row.revision, id: crypto.randomUUID() }
      archiveIntent.current = intent
      const saved = await campaignGet(prefix + '/audit/snapshots', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
        body: JSON.stringify({ region: row.region, expected_revision: intent.revision, request_id: intent.id }),
      }) as Version
      archiveIntent.current = null
      if (!controller.signal.aborted) change({ version: String(saved.version) })
    } catch (error) {
      if (!controller.signal.aborted) setNotice(error instanceof Error ? error.message : 'Không lưu được ảnh chốt.')
    } finally {
      operation.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  const linkState = { campaignAuditReturn: paramsForReturn(query), campaignAuditAccount: account }
  const cost = page?.report.cost
  const repair = page?.report.repairs
  const checks = page?.report.overfit
  const previous = page?.archives.find(saved => saved.version === page.version)?.previous_version
  const stages = Object.fromEntries(filters.flatMap(key => query[key] ? [[key, query[key]]] : []))
  return <section className="campaign029-pane campaign-audit" aria-label="Kiểm toán chiến dịch">
    <h3>Kiểm toán chiến dịch</h3>
    <ExecutionScope scope={{ ...row.preview?.settings, region: row.region }}><code>{row.id.slice(0, 8)}</code></ExecutionScope>
    <div className="campaign029-form">
      <label>Tập bản ghi <select value={view} disabled={busy} onChange={e => change({ audit: e.target.value })}>
        {Object.entries(modes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      <label>Phiên bản <select value={query.version ?? ''} disabled={busy} onChange={e => change({ version: e.target.value })}>
        <option value="">Ảnh hiện tại</option>
        {page?.archives.map(saved => <option value={saved.version} key={saved.version}>Bản {saved.version}</option>)}
      </select></label>
      <button type="button" onClick={renew} disabled={busy}>Tải lại mốc kiểm toán</button>
      {!query.version && <button type="button" onClick={archive} disabled={busy || !page}>Lưu phiên bản hiện tại</button>}
      <button type="button" onClick={() => void download('csv')} disabled={!page || busy}>Tải CSV</button>
      <button type="button" onClick={() => void download('json')} disabled={!page || busy}>Tải JSON</button>
    </div>
    {notice && <p role="alert">{notice}</p>}
    {!page && !notice && <p role="status">Đang đọc mốc kiểm toán…</p>}
    {page && <>
      <p data-audit-count={page.count}>{page.count} bản ghi · Mốc ca {page.watermark} · Mốc 027 {page.ops_watermark} · {executionTime(page.as_of)}</p>
      {Object.keys(stages).length > 0 && <p>Bộ lọc {Object.values(stages).join(' · ')}</p>}
      {previous && <button type="button" onClick={() => change({ version: String(previous) })}>Mở bản trước {previous}</button>}
      {cost && <details open={view === 'report' || undefined}>
        <summary>Sổ sim và chi phí</summary>
        <p>Ca này {cost.campaign.received} sim có biên nhận · {cost.campaign.held} đang giữ.</p>
        {cost.campaign.shared_without_owner > 0 && <p>{cost.campaign.shared_without_owner} biên nhận chung chưa gán chủ.</p>}
        <p>{row.region} · {cost.scope.received} sim có biên nhận qua {cost.scope.campaigns} ca
          {' · '}{cost.scope.independent_groups_with_receipt} nhóm độc lập có biên nhận.</p>
        {Object.keys(cost.scope.branches).length > 0 && <p>Sim đã gán theo nguồn {
          Object.entries(cost.scope.branches).map(([branch, count]) => branch + ' ' + count).join(' · ')}</p>}
        {cost.scope.independent_child_counts_unknown > 0 && <p>{cost.scope.independent_child_counts_unknown} nhóm độc lập thiếu số alpha con.</p>}
        <p>Đã có chứng cứ {cost.known_costs.map(item => item.amount + ' ' + item.unit).join(' · ') || missing}
          {' · '}Tổng token {cost.tokens ?? missing} · {cost.missing_count} khoản thiếu bằng chứng.</p>
        {Object.keys(cost.campaign.claim_counts).some(arm => arm !== 'SINGLE') && <p>Sổ nhánh {
          Object.entries(cost.campaign.claim_counts).map(([arm, count]) => arm + ' ' + count).join(' · ')}</p>}
        {cost.campaign.ab_credits && <p>Quy đổi A/B {Object.entries(cost.campaign.ab_credits)
          .map(([arm, credit]) => arm + ' ' + credit.fresh_credit + ' suất').join(' · ')}</p>}
        {cost.missing.length > 0 && <ul>{cost.missing.map((item, index) => <li key={item.id + index}>{item.reason} · {item.id}</li>)}</ul>}
        <Link to={"/ops-center/knowledge?" + new URLSearchParams({ region: row.region })} state={linkState}>Mở Tri thức và ROI 027</Link>
      </details>}
      {repair && <details>
        <summary>So sánh trước và sau Rescue</summary>
        <p>{repair.success}/{repair.denominator} bản sửa đạt Train · {repair.failed} trượt · {repair.unknown} chưa kết luận</p>
        <p>Thay đổi Fitness trung bình {compact(repair.average_delta.fitness.value)} trên {repair.average_delta.fitness.denominator} cặp.</p>
        <ul>{repair.pairs.map(pair => <li key={pair.id}>
          {pair.status} · {pair.reason ?? Object.keys(pair.changes).join(', ') ?? ''}
          {pair.parent_id && <Link to={dossierLink({ campaign_id: row.id, region: row.region, candidate_id: pair.parent_id }, query)}>
            {' '}Trước</Link>}
          {pair.candidate_id && <Link to={dossierLink({ campaign_id: row.id, region: row.region, candidate_id: pair.candidate_id }, query)}>
            {' '}Sau</Link>}
        </li>)}</ul>
      </details>}
      {checks && checks.status !== 'DISABLED' && <details>
        <summary>Kiểm định sau khóa 027 · {checks.status}</summary>
        <p>{checks.reason} {checks.period?.join(' → ')}</p>
        <ul>{checks.subjects.map(subject => <li key={subject.candidate_id}>
          <Link to={dossierLink({ campaign_id: row.id, region: row.region, candidate_id: subject.candidate_id }, query)}>
            Ứng viên · {subject.arm}</Link>
          <ul>{subject.checks.map(item => <li key={item.name}>
            {item.name.toUpperCase()} · {item.reason ?? compact(item.value)}</li>)}</ul>
        </li>)}</ul>
      </details>}
      {page.report.playbook && <p>Playbook bản {page.report.playbook.version} · {page.report.playbook.matches} mồi Train hợp lệ
        {page.report.playbook.reason && ' · ' + page.report.playbook.reason}</p>}
      <ReviewTableRegion caption="Bảng kiểm toán đã lọc"><table className="campaign-audit-table">
        <thead><tr>{['Bản ghi', 'Nguồn', 'Trạng thái', 'Bằng chứng'].map(cell => <th scope="col" key={cell}>{cell}</th>)}</tr></thead>
        <tbody>{page.items.map(item => <tr key={item.kind + item.id} data-audit-id={item.id}>
          <td>{item.expression ?? item.node ?? item.kind}{item.arm && ' · ' + item.arm}</td>
          <td>{item.source}{item.branch && ' · ' + item.branch}</td><td>{item.status ?? missing}</td>
          <td>{item.reason ?? item.cost_reason}{item.previous_id && <div>Bản trước {item.previous_id}</div>}
            {item.amount && <div>{item.amount} {item.unit}</div>}
            {item.candidate_id && item.campaign_id === row.id && <Link
              to={dossierLink({ campaign_id: row.id, region: row.region, candidate_id: item.candidate_id }, query)}>Hồ sơ alpha</Link>}
            {item.job_id && uuid.test(item.job_id) && (item.campaign_id
              ? <Link to={campaignLink({ ...(item.campaign_id === row.id ? query : {}),
                campaign: item.campaign_id, region: row.region, job: item.job_id })}>Biên nhận trong ca</Link>
              : <Link to={'/ops-center/jobs?' + new URLSearchParams({ region: row.region, job: item.job_id })}
                state={linkState}>Job độc lập 027</Link>)}
            {item.kind === 'OPS_EVENT' && <Link to={"/ops-center/history?" + new URLSearchParams({ region: row.region })}
              state={{ ...linkState, campaignAuditEvent: item.id.slice(4) }}>Lịch sử 027</Link>}
          </td>
        </tr>)}</tbody>
      </table></ReviewTableRegion>
      <button type="button" disabled={trail.length < 2 || busy} onClick={() => setTrail(old => old.slice(0, -1))}>Trang trước</button>
      <button type="button" disabled={page.next_cursor === null || busy}
        onClick={() => { if (page.next_cursor !== null) setTrail(old => [...old, page.next_cursor!]) }}>Trang tiếp</button>
    </>}
  </section>
}

function paramsForReturn(query: CampaignSelect) {
  return new URLSearchParams({ ...query, candidate: '', job: '' }).toString()
}
