import { ReviewTableRegion } from '../ReviewWorkspace'
import { Fragment, useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { api } from '../../lib/api'
import { useMarketContext } from '../../lib/store'
import type { Schemas } from '../../lib/api.generated'
import { RegionSelect, clock, path, query, record } from '../submission_hub/HubShared'
import { describeQualityStatus, formatEvidenceValue, qualityRegion } from './qualityGuardsModel.mjs'

export { RegionSelect, clock, path, query }
export type Schema<K extends keyof Schemas> = Schemas[K]
export const qualityApi = '/quality-guards'

export function useQualityRegion() {
  const { ctx } = useMarketContext()
  const [choice, select] = useState<{ market: string; region: string }>()
  const scope = qualityRegion(ctx.region, choice)
  useEffect(() => { select(undefined) }, [scope.market])
  return { ...scope, onChange: (region: string) => select({ market: scope.market, region }) }
}

export function QualityRegionSelect({ market, region, mismatch, onChange }: ReturnType<typeof useQualityRegion>) {
  return <>
    <RegionSelect value={region} onChange={onChange} />
    {mismatch && <div className="qg-span" key={market + '/' + region}>
      <State kind="incomplete">
        Thị trường đang mở là {market}. Lần đánh giá này sẽ dùng dữ liệu và lưu kết quả cho {region}.
        <label className="qg-check"><input type="checkbox" required /> Xác nhận đánh giá {region}</label>
      </State>
    </div>}
  </>
}

export class QualityError extends Error {
  readonly code: string | undefined

  constructor(readonly status: number | undefined, error: unknown) {
    const { code, message } = record(error)
    super(typeof message === 'string' ? message : typeof error === 'string' ? error : 'Yêu cầu thất bại.')
    this.code = typeof code === 'string' ? code : undefined
  }
}

function checked<T>(response: T & { error?: unknown; httpStatus?: number }): T {
  if (response.error) throw new QualityError(response.httpStatus, response.error)
  return response
}

export async function qualityFetch(url: string, options?: RequestInit) {
  const requestId = crypto.randomUUID()
  window.dispatchEvent(new CustomEvent('ace-api-start', { detail: requestId }))
  try {
    const response = await fetch(url, { ...options, cache: 'no-store' })
    if (!response.ok) {
      const data: unknown = await response.json().catch(() => null)
      throw new QualityError(response.status, record(data).error ?? response.statusText)
    }
    return response
  } finally {
    window.dispatchEvent(new CustomEvent('ace-api-end', { detail: requestId }))
  }
}

export async function postQuality<T>(url: string, body: object): Promise<T> {
  return checked(await api.post<T>(qualityApi + url, body))
}

export async function patchPolicy(body: Schema<'PolicyPatchRequest'>): Promise<Schema<'QualityPolicy'>> {
  const response = await qualityFetch('/api' + qualityApi + '/policy', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  return response.json()
}

export function useQualityQuery<T>(url: string | null) {
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<{ url: string; version: number; data?: T; error?: unknown }>()
  useEffect(() => {
    if (!url) return
    let current = true
    void api.get<T>(qualityApi + url).then(checked).then(
      data => { if (current) setResult({ url, version, data }) },
      error => { if (current) setResult({ url, version, error }) },
    )
    return () => { current = false }
  }, [url, version])
  const matching = result?.url === url && result.version === version ? result : undefined
  return {
    data: matching?.data,
    error: matching?.error,
    loading: Boolean(url && !matching),
    reload: () => setVersion(value => value + 1),
  }
}

export function useQualityAction() {
  const running = useRef(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  async function run(operation: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    try {
      await operation()
    } catch (failure) {
      setError(failure)
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  return { run, busy, error }
}

export function useEvaluation() {
  const draft = useRef<{ payload: string; id: string }>()
  return async function evaluate<T>(url: string, body: object): Promise<T> {
    const payload = JSON.stringify(body)
    // Reuse the request ID when retrying the same body after a lost response.
    if (draft.current?.payload !== payload) draft.current = { payload, id: crypto.randomUUID() }
    const result = await postQuality<T>(url, { ...body, request_id: draft.current.id })
    draft.current = undefined
    return result
  }
}

export function onForm(handler: (data: FormData) => void | Promise<void>) {
  return (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    void handler(new FormData(event.currentTarget))
  }
}

export function formText(data: FormData, key: string) {
  return String(data.get(key) ?? '').trim()
}

export function utcDate(value: string) {
  const parsed = new Date(value)
  if (!Number.isFinite(parsed.getTime())) throw new Error('Nhập thời điểm hợp lệ.')
  return parsed.toISOString()
}

type EvidenceRef = Schema<'EvidenceRef'>
export function parseEvidenceRef(value: string): EvidenceRef {
  const match = /^([a-z][a-z0-9_]*)\s*:\s*(\S.*)$/i.exec(value.trim())
  if (!match) throw new Error('Nhập mã bằng chứng theo dạng LOẠI:ID.')
  return { kind: match[1].toUpperCase(), id: match[2] }
}

export function parseEvidenceRefs(value: string) {
  return value.split(/\r?\n/).filter(entry => entry.trim()).map(parseEvidenceRef)
}

export function Pill({ status }: { status: string }) {
  const { label, tone } = describeQualityStatus(status)
  return <span className="qg-pill review-badge" data-tone={tone}>{label}</span>
}

export function State({ kind, children }: { kind: 'loading' | 'empty' | 'incomplete' | 'error'; children: ReactNode }) {
  return <div className="qg-state" data-state={kind} role={kind === 'error' ? 'alert' : 'status'}>{children}</div>
}

export function Feedback({ loading, error, reload }: { loading?: boolean; error?: unknown; reload?: () => void }) {
  if (error) return <State kind="error">
    {error instanceof QualityError && error.code ? error.code + ' · ' : ''}
    {error instanceof Error ? error.message : 'Yêu cầu thất bại.'}
    {reload && <button type="button" onClick={reload}>Tải lại</button>}
  </State>
  return loading ? <State kind="loading">Đang tải…</State> : null
}

export function Facts({ values }: { values: Record<string, unknown> }) {
  return <dl className="qg-facts">{Object.entries(values).map(([label, value]) =>
    <Fragment key={label}><dt>{label}</dt><dd>{formatEvidenceValue(value)}</dd></Fragment>)}</dl>
}

export function Evidence({ label = 'Bằng chứng', value }: { label?: string; value: unknown }) {
  return <details><summary>{label}</summary>
    {value == null ? <p>Thiếu bằng chứng.</p> : <pre>{JSON.stringify(value, null, 2)}</pre>}
  </details>
}

export function Table({ caption, headers, children }: { caption: string; headers: readonly string[]; children: ReactNode }) {
  return <ReviewTableRegion caption={caption}><table>
    <caption>{caption}</caption>
    <thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></ReviewTableRegion>
}

export function SavedPicker<T extends { id: string }>({ list, selected, onSelect, label, summarize }: {
  list: { data?: { items: T[] }; error?: unknown; loading: boolean; reload: () => void }
  selected: string
  onSelect: (id: string) => void
  label: string
  summarize: (item: T) => string
}) {
  return <>
    <Feedback {...list} />
    {list.data?.items.length === 0 && <State kind="empty">Chưa có bản ghi đã lưu.</State>}
    {Boolean(list.data?.items.length) && <label>{label}<select value={selected} onChange={event => onSelect(event.target.value)}>
      <option value="">Chọn bản ghi</option>
      {list.data?.items.map(item => <option key={item.id} value={item.id}>{summarize(item)}</option>)}
    </select></label>}
  </>
}

export function useDiagnostics<K extends Schema<'DiagnosticList'>['items'][number]['report_kind']>(kind: K, region?: string) {
  const [selected, setSelected] = useState('')
  useEffect(() => { setSelected('') }, [region])
  const [latest, setLatest] = useState<Extract<Schema<'IsLadderReport'> | Schema<'FailureTaxonomyReport'>, { report_kind: K }>>()
  const list = useQualityQuery<Schema<'DiagnosticList'>>(query('/diagnostics', { report_kind: kind, region }))
  const detail = useQualityQuery<Schema<'IsLadderReport'> | Schema<'FailureTaxonomyReport'>>(selected ? path('/diagnostics', selected) : null)
  return {
    list, detail, selected,
    report: selected ? detail.data : latest,
    open: setSelected,
    show: (report: NonNullable<typeof latest>) => {
      setLatest(report)
      setSelected('')
      list.reload()
    },
  }
}
