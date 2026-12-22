import { ReviewTableRegion } from '../ReviewWorkspace'
import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import type { Schemas } from '../../lib/api.generated'
import { formText, onForm } from '../quality_guards/QualityGuardsShared'
import {
  describeOpsStatus, formatEvidenceValue, isVerifiedOpsScope, OpsApiError, opsScopeKey, verifiedOpsLinks,
} from './opsCenterModel.mjs'
import type { EvidenceDisplay, OpsLinkActions, OpsScope, VerifiedOpsScope } from './opsCenterModel.mjs'
import './opsCenter.css'
import { executionTime } from '../ExecutionWorkspace'

export { formText, onForm }
export type Schema<K extends keyof Schemas> = Schemas[K]

export function ScopeBoundary({ scope, children }: {
  scope: OpsScope; children: (verified: VerifiedOpsScope) => ReactNode
}) {
  if (!isVerifiedOpsScope(scope)) return <section className="ops-center">
    <State kind="BLOCKED">Cần xác minh tài khoản và region.</State>
  </section>
  const verified = { ...scope, region: scope.region.trim().toUpperCase() }
  return <section className="ops-center" key={opsScopeKey(verified)}>{children(verified)}</section>
}

export function useOpsQuery<T>(load: ((signal: AbortSignal) => Promise<T>) | null) {
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<{
    load: typeof load; version: number; data?: T; error?: unknown
  }>()
  const reload = useCallback(() => setVersion(value => value + 1), [])
  useEffect(() => {
    if (!load) return
    const controller = new AbortController()
    void load(controller.signal).then(
      data => { if (!controller.signal.aborted) setResult({ load, version, data }) },
      error => { if (!controller.signal.aborted) setResult({ load, version, error }) },
    )
    return () => controller.abort()
  }, [load, version])
  const match = result?.load === load ? result : undefined
  return { data: match?.data, error: match?.error, loading: Boolean(load && match?.version !== version), reload }
}

export function useOpsAction(refresh: () => void) {
  const running = useRef(false)
  const pending = useRef<(() => void) | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [repeat, setRepeat] = useState<(() => void) | null>(null)
  const [notice, setNotice] = useState<string>()

  async function perform(send: (requestId: string) => Promise<string>, requestId: string) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setNotice(undefined)
    setError(null)
    pending.current = null
    setRepeat(null)
    try {
      setNotice(await send(requestId))
      refresh()
    } catch (failure) {
      setError(failure)
      if (failure instanceof OpsApiError && (failure.status === undefined || failure.status >= 500
        || failure.code === 'INVALID_RESPONSE')) {
        const retry = () => { void perform(send, requestId) }
        pending.current = retry
        setRepeat(() => retry)
      } else {
        refresh()
      }
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return {
    run: (send: (requestId: string) => Promise<string>) => {
      if (!pending.current && !running.current) void perform(send, crypto.randomUUID())
    },
    busy, locked: busy || repeat !== null, error, repeat, notice,
  }
}

export function useExpiryRefresh(expiresAt?: string | null) {
  const [, tick] = useState(0)
  useEffect(() => {
    const remaining = expiresAt ? Date.parse(expiresAt) - Date.now() : 0
    if (!Number.isFinite(remaining) || remaining <= 0) return
    const timer = window.setTimeout(() => tick(value => value + 1), remaining + 1)
    return () => window.clearTimeout(timer)
  }, [expiresAt])
}

export function Badge({ status }: { status?: string | null }) {
  const { label, tone } = describeOpsStatus(status)
  return <span className="ops-badge review-badge" data-tone={tone}>{label}</span>
}

export function JobEvidenceStamp({ updated, changed }: { updated?: string | null; changed?: string | null }) {
  return <div className="execution-meta">
    <small>Chuyển trạng thái {executionTime(changed)}</small>
    <br /><small>Cập nhật {executionTime(updated)}</small>
  </div>
}

export function State({ kind, children }: {
  kind: 'LOADING' | 'EMPTY' | 'INCOMPLETE' | 'BLOCKED' | 'ERROR'; children?: ReactNode
}) {
  return <div className="ops-state" data-state={kind} role={kind === 'ERROR' ? 'alert' : 'status'}>
    <Badge status={kind} />{children && <div>{children}</div>}
  </div>
}

export function Feedback({ loading, error, reload, repeat }: {
  loading?: boolean; error?: unknown; reload?: () => void; repeat?: (() => void) | null
}) {
  if (loading) return <State kind="LOADING" />
  if (!error) return null
  const details = error instanceof OpsApiError ? error.details : undefined
  const message = error instanceof OpsApiError ? error.code + ' · ' + error.message
    : error instanceof Error ? error.message : 'Yêu cầu thất bại.'
  return <State kind="ERROR">
    <p>{message}</p>
    {details && <Reasons items={[
      details.current_revision == null ? '' : 'Revision hiện tại ' + details.current_revision,
      details.account_slot ?? '', details.account_waiting == null ? '' : 'Số mục chờ ' + details.account_waiting,
      details.hold_reason ?? '', details.retry_not_before ?? '',
      details.wait_seconds == null ? '' : details.wait_seconds + ' giây',
    ].filter(Boolean)} />}
    <div className="ops-actions">
      {reload && <button type="button" onClick={reload}>Tải lại</button>}
      {repeat && <button type="button" onClick={repeat}>Kiểm tra lại cùng request ID</button>}
    </div>
  </State>
}

export function Facts({ values }: { values: Record<string, unknown> }) {
  return <dl className="ops-facts">{Object.entries(values).map(([label, value]) =>
    <Fragment key={label}><dt>{label}</dt><dd>{formatEvidenceValue(value)}</dd></Fragment>)}</dl>
}

export function Evidence({ evidence }: { evidence: EvidenceDisplay }) {
  return <span className="ops-evidence">
    {evidence.text} <Badge status={evidence.status} />{evidence.reason && <> · {evidence.reason}</>}
  </span>
}

export function Reasons({ items }: { items: readonly string[] }) {
  return items.length ? <ul>{items.map((item, index) => <li key={index}>{item}</li>)}</ul> : null
}

export function Table({ caption, headers, children }: {
  caption: string; headers: readonly string[]; children: ReactNode
}) {
  return <ReviewTableRegion caption={caption}><table>
    <caption>{caption}</caption>
    <thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></ReviewTableRegion>
}

const linkLabels = { dossier: 'Alpha Dossier 022', osmosis: 'Osmosis 023' } as const

export function VerifiedLinks({ links, scope, alphaId, recheck, disabled }: {
  links: Schema<'OpsLinks'>; scope: VerifiedOpsScope; alphaId?: string | null; disabled?: boolean
  recheck: (signal: AbortSignal) => Promise<{ links: Schema<'OpsLinks'>; region: string | null; alphaId?: string | null }>
}) {
  const navigate = useNavigate()
  const active = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const actions = verifiedOpsLinks(links, scope, scope, alphaId)
  useEffect(() => () => active.current?.abort(), [scope.account, scope.region, recheck])

  async function open(kind: 'dossier' | 'osmosis') {
    if (disabled || (active.current && !active.current.signal.aborted)) return
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    setError(null)
    try {
      const fresh = await recheck(controller.signal)
      if (controller.signal.aborted) return
      const refreshedScope = { ...scope, region: fresh.region ?? '' }
      const verified = verifiedOpsLinks(fresh.links, scope, refreshedScope, fresh.alphaId === undefined ? alphaId : fresh.alphaId)
      const destination = verified[kind]
      const previous = actions[kind]
      if (!destination || !previous || destination.href !== previous.href
        || (kind === 'osmosis' && verified.osmosis?.scopeKey !== actions.osmosis?.scopeKey)) {
        throw new Error(verified.link_reasons[kind] ?? 'LINK_TARGET_CHANGED')
      }
      if (kind === 'dossier') navigate(destination.href)
      else navigate(destination.href, { state: {
        osmosis_scope_key: verified.osmosis?.scopeKey, osmosis_account: scope.account,
      } })
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure)
    } finally {
      if (active.current === controller) {
        active.current = null
        setBusy(false)
      }
    }
  }

  const items: (keyof Pick<OpsLinkActions, 'dossier' | 'osmosis'>)[] = ['dossier', 'osmosis']
  return <div className="ops-stack">
    <div className="ops-actions">{items.map(kind => actions[kind]
      ? <button key={kind} type="button" disabled={busy || disabled} onClick={() => void open(kind)}>{linkLabels[kind]}</button>
      : <span key={kind} className="ops-link-reason">{linkLabels[kind]} · {actions.link_reasons[kind]}</span>)}
    </div>
    <Feedback loading={busy} error={error} />
  </div>
}
