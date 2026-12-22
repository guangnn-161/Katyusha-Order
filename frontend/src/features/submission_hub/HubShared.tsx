import { ReviewTableRegion } from '../ReviewWorkspace'
import { createContext, Fragment, useCallback, useContext, useEffect, useId, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import type { EvidenceBadge, SubmissionTrack } from './submissionHubModel.mjs'
import { describeCorrState, formatEvidenceValue, formatRetryAfterBanner } from './submissionHubModel.mjs'

type Evidence = Record<string, unknown>
export const tracks = ['REGULAR', 'POWER_POOL', 'ATOM'] as const satisfies readonly SubmissionTrack[]
const regions = ['USA', 'EUR', 'ASI', 'CHN', 'GLB', 'IND', 'JPN', 'KOR', 'TWN', 'HKG', 'AMR']

export function record(value: unknown): Evidence {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Evidence : {}
}

export function rows(value: unknown): Evidence[] {
  return Array.isArray(value) ? value.map(record) : []
}

export function show(value: unknown): string {
  if (value == null || value === '') return '—'
  if (Array.isArray(value)) return value.length ? value.map(show).join(', ') : '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

export function clock(value: string) {
  return new Date(value).toLocaleString('vi-VN')
}

export function path(resource: string, id: string) {
  return resource + '/' + encodeURIComponent(id)
}

export function query(resource: string, filters: Record<string, string | null | undefined>) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) {
    if (value?.trim()) params.set(key, value.trim())
  }
  return params.size ? resource + '?' + params : resource
}

export class HubError extends Error {
  constructor(readonly status: number, readonly code: unknown, message: string, readonly details: Evidence) {
    super([status, code, message].filter(Boolean).join(' · '))
  }
}

type RequestOptions = { method?: 'POST' | 'PATCH'; body?: unknown; signal?: AbortSignal }
type Send = <T>(url: string, options?: RequestOptions) => Promise<T>
type Run = (operation: () => Promise<void>) => Promise<void>
const HubActivity = createContext<{ send: Send; run: Run; busy: boolean } | null>(null)

export function useHub() {
  const context = useContext(HubActivity)
  if (!context) throw new Error('Submission Hub activity provider is missing.')
  return context
}

export function HubActivityProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<Error | null>(null)
  const [retryAfter, setRetryAfter] = useState<number | string | null>(null)
  const running = useRef(false)

  // The shared API wrapper does not expose Retry-After or support PATCH.
  const send: Send = useCallback(async <T,>(url: string, { method, body, signal }: RequestOptions = {}) => {
    setPending(count => count + 1)
    const requestId = crypto.randomUUID()
    window.dispatchEvent(new CustomEvent('ace-api-start', { detail: requestId }))
    try {
      const response = await fetch('/api/submission-hub' + url, {
        method, signal, cache: 'no-store',
        headers: method ? { 'Content-Type': 'application/json' } : undefined,
        body: method ? (typeof body === 'string' ? body : JSON.stringify(body ?? {})) : undefined,
      })
      const header = response.headers.get('Retry-After')
      if (header != null && !signal?.aborted) {
        const date = Date.parse(header)
        setRetryAfter(/^\d+$/.test(header) || !Number.isFinite(date) ? header : Math.max(0, Math.ceil((date - Date.now()) / 1000)))
      }
      const data: unknown = await response.json().catch(() => null)
      if (!response.ok) {
        const error = record(record(data).error)
        throw new HubError(response.status, error.code, show(error.message ?? response.statusText), record(error.details))
      }
      if (data == null) throw new Error('Máy chủ không trả về JSON hợp lệ.')
      const retry = record(record(data).stop_reason).retry_after
      if (header == null && typeof retry === 'number' && !signal?.aborted) setRetryAfter(retry)
      return data as T
    } catch (failure) {
      if (!signal?.aborted) setError(failure instanceof Error ? failure : new Error(show(failure)))
      throw failure
    } finally {
      setPending(count => count - 1)
      window.dispatchEvent(new CustomEvent('ace-api-end', { detail: requestId }))
    }
  }, [])

  const run: Run = useCallback(async operation => {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    try {
      await operation()
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error(show(failure)))
    } finally {
      running.current = false
      setBusy(false)
    }
  }, [])

  useEffect(() => {
    if (retryAfter == null) return
    const expiresAt = Date.now() + Number(retryAfter) * 1000
    if (!Number.isFinite(expiresAt)) return
    const timeout = window.setTimeout(() => setRetryAfter(null), Math.min(Math.max(0, expiresAt - Date.now()), 2147483647))
    return () => window.clearTimeout(timeout)
  }, [retryAfter])

  const retry = formatRetryAfterBanner(retryAfter)
  return <HubActivity.Provider value={{ send, run, busy }}>
    {pending > 0 && <p className="submission-hub-state" data-state="loading" role="status">Đang tải dữ liệu Submission Hub…</p>}
    {error && <div className="submission-hub-state" data-state="error" role="alert">
      <p>{error.message}</p>
      {error instanceof HubError && error.code !== 'POOL_CHANGED' && Object.keys(error.details).length > 0 &&
        <JsonDetails label="Chi tiết lỗi" value={error.details} />}
      <div><button onClick={() => setError(null)}>Đóng thông báo</button></div>
    </div>}
    {retryAfter != null && <p className="submission-hub-retry-banner" role="status">Retry-After · {retry?.label ?? retryAfter}</p>}
    {children}
  </HubActivity.Provider>
}

export function useHubQuery<T>(url: string | null) {
  const { send } = useHub()
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<{ url: string; version: number; data?: T; failed?: boolean }>()
  useEffect(() => {
    if (!url) return
    const controller = new AbortController()
    void send<T>(url, { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setResult({ url, version, data })
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ url, version, failed: true })
    })
    return () => controller.abort()
  }, [url, version, send])
  const current = result?.url === url && result.version === version ? result : undefined
  return { data: current?.data, failed: current?.failed, reload: () => setVersion(value => value + 1) }
}

export function QueryRetry({ result }: { result: { failed?: boolean; reload: () => void } }) {
  return result.failed ? <div><button type="button" onClick={result.reload}>Tải lại dữ liệu</button></div> : null
}

export function Badge({ badge, source }: { badge: EvidenceBadge; source?: string }) {
  return <span className="submission-hub-badge review-badge" data-tone={badge.tone} data-source={source}>{badge.label}</span>
}

export function Corr({ state, value }: { state?: unknown; value?: unknown }) {
  const status = typeof state === 'string' ? state : undefined
  return <Badge badge={value === undefined ? describeCorrState(status) : formatEvidenceValue(value, status)} />
}

export function Facts({ values }: { values: Evidence }) {
  return <dl className="submission-hub-seal">{Object.entries(values).map(([label, value]) =>
    <Fragment key={label}><dt>{label}</dt><dd>{show(value)}</dd></Fragment>)}</dl>
}

export function Table({ caption, headers, children }: { caption: string; headers: readonly string[]; children: ReactNode }) {
  return <ReviewTableRegion caption={caption}><table className="submission-hub-table">
    <caption>{caption}</caption>
    <thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></ReviewTableRegion>
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="submission-hub-state" data-state="empty">{children}</p>
}

export function JsonDetails({ label, value }: { label: string; value: unknown }) {
  return <details><summary>{label}</summary><pre>{JSON.stringify(value, null, 2)}</pre></details>
}

export function Drawer({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const heading = useId()
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => { dialog.current?.showModal() }, [])
  return <dialog ref={dialog} className="submission-hub-confirm-dialog review-dialog" aria-labelledby={heading} onClose={onClose}>
    <h2 id={heading}>{title}</h2>
    <div className="review-dialog-body">{children}</div>
    <div className="submission-hub-actions"><button autoFocus onClick={() => dialog.current?.close()}>Đóng</button></div>
  </dialog>
}

export function RegionSelect({ value, onChange, all, label = 'Region' }: {
  value: string; onChange: (value: string) => void; all?: boolean; label?: string
}) {
  return <label>{label} <select value={value} onChange={event => onChange(event.target.value)}>
    {all && <option value="">Tất cả</option>}
    {value && !regions.includes(value) && <option>{value}</option>}
    {regions.map(region => <option key={region}>{region}</option>)}
  </select></label>
}

export function ImportSnapshot({ onImport }: { onImport: (json: string) => void }) {
  const [json, setJson] = useState('')
  const { busy, run } = useHub()
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (json.trim()) onImport(json)
  }
  return <details><summary>Import JSON snapshot</summary>
    <form className="submission-hub-card" onSubmit={submit}>
      <label>Tệp JSON <input type="file" accept=".json,application/json" disabled={busy} onChange={event => {
        const file = event.target.files?.[0]
        if (file) void run(async () => setJson(await file.text()))
      }} /></label>
      <label>JSON (snapshot_hash, snapshot) <textarea rows={4} required value={json} onChange={event => setJson(event.target.value)} /></label>
      <div><button disabled={busy || !json.trim()}>Import snapshot</button></div>
    </form>
  </details>
}

export function OverrideFields({ allow, reason, setAllow, setReason }: {
  allow: boolean; reason: string; setAllow: (allow: boolean) => void; setReason: (reason: string) => void
}) {
  return <>
    <label><input type="checkbox" checked={allow} onChange={event => setAllow(event.target.checked)} /> Diversity override</label>
    {allow && <label>Lý do override <input required value={reason} onChange={event => setReason(event.target.value)} /></label>}
  </>
}
