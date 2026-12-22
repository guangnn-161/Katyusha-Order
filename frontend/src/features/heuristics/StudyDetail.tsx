import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../../lib/api'
import {
  buildExportUrl, dossierLinkUrl, extractAllocationHistory, extractPathRelinkingSteps,
  extractVnsSummary, formatCompareRow, summarizeLedger, summarizeStudyStatus,
} from './heuristicsModel.mjs'
import type { Candidate, ExportFilters, FormattedCompareRow, LedgerSummary, Study } from './heuristicsModel.mjs'

type Action = 'lock-shortlist' | 'pause' | 'resume' | 'reconcile' | 'cancel'
type StudyResponse = Study | { study: Study }

const value = (number: number | null | undefined) =>
  number == null ? '—' : new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 4 }).format(number)

const candidateStatuses: Record<Candidate['status'], string> = {
  proposed: 'Đề xuất', excluded: 'Đã loại', pending: 'Chờ kết quả',
  reconciling: 'Đang đối soát', pass: 'PASS', fail: 'FAIL',
}

const ledgerLabels: Record<Exclude<keyof LedgerSummary, 'caps'>, string> = {
  local_evals: 'Lượt đánh giá cục bộ', alpha_slots_allocated: 'Slot alpha đã cấp',
  batches_sent: 'Nhóm multi-sim đã gửi', fresh_received: 'Alpha mới đã nhận',
  shared: 'Alpha dùng chung', reused: 'Alpha tái sử dụng',
  pending: 'Alpha đang chờ', reconciling: 'Alpha đang đối soát',
}

const capLabels: Record<keyof LedgerSummary['caps'], string> = {
  local_eval_cap: 'Trần đánh giá cục bộ', brain_sim_cap: 'Trần alpha BRAIN',
  batch_count: 'Số nhóm multi-sim theo lịch', shortlist_cap: 'Trần shortlist',
  shared_probe_cap: 'Trần alpha probe dùng chung', total_brain_sim_cap: 'Tổng trần alpha BRAIN',
  account_concurrency_cap: 'Trần chạy đồng thời của tài khoản',
}

const compareLabels = {
  pool_size: 'Kích thước pool', shortlist_size: 'Shortlist', shortlist_pass: 'PASS',
  shortlist_fail: 'FAIL', shortlist_pending: 'Shortlist đang chờ', shared: 'Dùng chung',
  reused: 'Tái sử dụng', pending: 'Đang chờ', reconciling: 'Đang đối soát',
  fresh_received: 'Alpha mới đã nhận', fresh_credit: 'Credit alpha mới',
  fresh_pass_credit: 'Credit PASS mới', pass_per_100_fresh: 'PASS trên 100 alpha mới',
  field_families: 'Họ field', template_families: 'Họ template', local_eval_ms: 'Đánh giá cục bộ (ms)',
} satisfies Partial<Record<keyof FormattedCompareRow, string>>

const activeStatuses = new Set(['queued', 'running', 'waiting_auth', 'waiting_brain', 'reconciling'])
const pilotDecisions: Record<Study['pilot_gate']['decision'], string> = {
  not_run: 'Chưa đánh giá', insufficient_data: 'Chưa đủ dữ liệu',
  keep_default: 'Giữ mặc định', recommend_change: 'Đề xuất thay đổi',
}

function LedgerCard({ study }: { study: Study }) {
  const { caps, ...counts } = summarizeLedger(study.ledger)
  return <section className="heur-panel heur-stack">
    <h2>Sổ ngân sách</h2>
    <dl className="heur-ledger">
      {(Object.keys(ledgerLabels) as Array<keyof typeof ledgerLabels>).map(key =>
        <div key={key}><dt>{ledgerLabels[key]}</dt><dd>{counts[key]}</dd></div>)}
    </dl>
    <h3>Giới hạn và lịch gửi</h3>
    <dl className="heur-ledger">
      {(Object.keys(capLabels) as Array<keyof typeof capLabels>).map(key =>
        <div key={key}><dt>{capLabels[key]}</dt><dd>{caps[key]}</dd></div>)}
    </dl>
  </section>
}

function ModePanels({ study, saving, onSave }: {
  study: Study; saving: boolean; onSave: (candidateId: string) => void
}) {
  const vns = extractVnsSummary(study)
  const path = extractPathRelinkingSteps(study)
  const allocation = extractAllocationHistory(study)
  const modes = new Set(study.arms.map(arm => arm.mode))
  const restarts = study.arms.filter(arm => arm.mode === 'vns').flatMap(arm =>
    arm.decisions.filter(decision => /restart|khởi động lại/i.test(decision.reason))
      .filter(decision => !vns.switch_reasons.some(event => event.arm_id === arm.arm_id && event.reason === decision.reason))
      .map(decision => ({ ...decision, armId: arm.arm_id })))
  const pathArms = new Set(study.arms.filter(arm => arm.mode === 'path_relinking').map(arm => arm.arm_id))
  const eligible = study.candidates.filter(candidate =>
    candidate.status === 'pass' && candidate.alpha_id && candidate.arm_ids.some(id => pathArms.has(id)))
  const endpoints = (pair: { from: string | null; to: string | null }) => [pair.from ?? '—', pair.to ?? '—'].join(' → ')

  return <>
    {modes.has('vns') && <section className="heur-panel heur-stack">
      <h2>Tìm lân cận (VNS)</h2>
      <p>Thứ tự nhóm · {vns.group_order.join(' → ') || '—'}</p>
      <p>Trần theo nhóm · {Object.entries(vns.group_caps).map(([group, cap]) => group + ' ' + cap).join(' · ') || '—'}</p>
      <p>Tiêu chí chuyển nhóm · {vns.switch_criterion ?? '—'}</p>
      <p>Quy tắc khởi động lại · {vns.restart_rule ?? '—'}</p>
      <h3>Chuyển nhóm và khởi động lại</h3>
      {vns.switch_reasons.map((event, index) =>
        <p key={index}>{event.arm_id} · {event.stage} · {event.from} → {event.to} · {event.reason}</p>)}
      {restarts.map((event, index) =>
        <p key={index}>{event.armId} · {event.stage} · {event.direction} · {event.reason}</p>)}
      {!vns.switch_reasons.length && !restarts.length && <p className="heur-muted">Chưa ghi nhận chuyển nhóm hoặc khởi động lại.</p>}
      <h3>Đề xuất bị loại trước mô phỏng</h3>
      {vns.rejected_proposals.length ? vns.rejected_proposals.map((event, index) =>
        <p key={index}>{event.arm_id} · {event.stage} · {event.direction} · {event.excluded} bị loại · {event.reason}</p>
      ) : <p className="heur-muted">Chưa ghi nhận đề xuất bị loại.</p>}
    </section>}
    {modes.has('path_relinking') && <section className="heur-panel heur-stack">
      <h2>Nối đường (Path Relinking)</h2>
      {path.steps.length ? <ol>{path.steps.map((step, index) => <li key={index}>
        <p>{step.arm_id} · {step.stage} · {endpoints(step.endpoints)}</p>
        {step.component_diff && <p>Thành phần thay đổi · <code>{step.component_diff.from}</code> → <code>{step.component_diff.to}</code></p>}
        <p>{step.reason}{step.origin_term_ids.length > 0 && ' · Term ' + step.origin_term_ids.join(', ')}</p>
        <div className="heur-badges">
          <span className="heur-badge">{step.structural_novelty.label} · {value(step.structural_novelty.value)}</span>
          <span className="heur-badge">{step.pnl_correlation.label} · {value(step.pnl_correlation.value)}</span>
          <span className="heur-badge">PnL trùng {value(step.overlap_days)} ngày</span>
        </div>
      </li>)}</ol> : <p className="heur-muted">Chưa có bước ghép.</p>}
      {path.pair_rejections.length > 0 && <>
        <h3>Cặp bị loại</h3>
        {path.pair_rejections.map((pair, index) =>
          <p key={index}>{pair.arm_id} · {pair.stage} · {endpoints(pair.endpoints)} · {pair.reason}</p>)}
      </>}
      {eligible.map(candidate => <div className="heur-actions" key={candidate.candidate_id}>
        <code>{candidate.expression ?? candidate.alpha_id}</code>
        <button type="button" disabled={saving} onClick={() => onSave(candidate.candidate_id)}>Lưu vào Kho alpha</button>
      </div>)}
    </section>}
    {modes.has('adaptive_allocation') && <section className="heur-panel heur-stack">
      <h2>Phân bổ thích nghi</h2>
      <p>Mục tiêu · {allocation.objective ?? '—'} · Quan sát tối thiểu {value(allocation.min_observations)}
        {' · Tỷ lệ thăm dò '}{allocation.exploration_share == null ? '—' : value(allocation.exploration_share * 100) + '%'}</p>
      <p>Trần theo hướng · {Object.entries(allocation.direction_caps).map(([direction, cap]) => direction + ' ' + cap).join(' · ') || '—'}</p>
      {allocation.fixed_fallback && <p>Quy tắc phân bổ cố định · {allocation.fixed_fallback}</p>}
      {allocation.history.length > 0 && <div className="heur-table-wrap" role="region" aria-label="Lịch sử phân bổ" tabIndex={0}><table className="heur-table">
        <thead><tr><th>Nhánh / giai đoạn</th><th>Hướng</th><th>Lượt thử</th><th>Đã loại</th><th>Reward</th><th>Trần</th><th>Chế độ / lý do</th></tr></thead>
        <tbody>{allocation.history.map((event, index) => <tr key={index}>
          <td>{event.arm_id} · {event.stage}</td><td>{event.direction}</td><td>{event.attempts}</td><td>{event.excluded}</td>
          <td>{value(event.reward)}</td><td>{value(event.cap)}</td>
          <td>{event.state && <span className="heur-badge" title={event.state_label ?? undefined}>{event.state}</span>} {event.reason}</td>
        </tr>)}</tbody>
      </table></div>}
    </section>}
  </>
}

function ComparisonTable({ study }: { study: Study }) {
  const { comparison, pilot_gate: gate, shortlist_locked: locked } = study
  if (!comparison) return null
  const rows = comparison.rows.map(row => formatCompareRow(row, { ...comparison, shortlist_locked: locked }))
  const metrics = Object.keys(compareLabels) as Array<keyof typeof compareLabels>
  const finalMetrics = {
    coverage_label: 'Final IS · độ phủ', median_sharpe: 'Final IS · Sharpe trung vị',
    pnl_correlation: 'Final IS · tương quan PnL', overlap_days: 'Final IS · ngày trùng',
  } as const

  return <section className="heur-panel heur-stack">
    <h2>So sánh A/B</h2>
    <div className="heur-table-wrap" role="region" aria-label="Thông tin từng nhánh" tabIndex={0}><table className="heur-table">
      <thead><tr>
        <th scope="col">Nhánh</th>
        {metrics.map(metric => <th scope="col" key={metric}>{compareLabels[metric]}</th>)}
        {locked && Object.entries(finalMetrics).map(([metric, label]) => <th scope="col" key={metric}>{label}</th>)}
      </tr></thead>
      <tbody>{rows.map(row => <tr key={row.arm_id}>
        <th scope="row">{row.arm_id} {row.badges.map(badge => <span key={badge} className="heur-badge">{badge}</span>)}</th>
        {metrics.map(metric => <td key={metric}>
          {metric === 'pass_per_100_fresh'
            ? row.fresh_credit > 0 && row.pass_per_100_fresh ? row.pass_per_100_fresh : '—'
            : value(row[metric])}
          {metric === 'fresh_credit' && row.shared_credit_label && <small> · {row.shared_credit_label}</small>}
        </td>)}
        {locked && (Object.keys(finalMetrics) as Array<keyof typeof finalMetrics>).map(metric => <td key={metric}>
          {metric === 'coverage_label' ? row.final_is?.coverage_label ?? '—' : value(row.final_is?.[metric])}
        </td>)}
      </tr>)}</tbody>
    </table></div>
    <p>Shortlist trùng · {value(comparison.shortlist_overlap)} · Tổng alpha mới đã nhận · {value(comparison.fresh_received_total)}</p>
    <p>Pilot gate · <strong>{pilotDecisions[gate.decision]}</strong> · {gate.reason}
      {' · '}{gate.pending_checks} kiểm tra đang chờ{gate.scope_ids.length ? ' · Phạm vi ' + gate.scope_ids.join(', ') : ''}</p>
  </section>
}

function CandidatesTable({ study, filters, onFilter }: {
  study: Study; filters: ExportFilters; onFilter: (filters: ExportFilters) => void
}) {
  const query = filters.q?.trim().toLowerCase()
  const candidates = study.candidates.filter(candidate =>
    (!filters.arm_id || candidate.arm_ids.includes(filters.arm_id)) &&
    (!filters.status || candidate.status === filters.status) &&
    (!filters.kind || candidate.kind === filters.kind) &&
    (!query || [candidate.candidate_id, candidate.alpha_id, candidate.expression, candidate.selection,
      candidate.combo, candidate.reason, ...candidate.origin_refs].some(item => item?.toLowerCase().includes(query))))
  const verified = new Set(study.ledger.entries.filter(entry => entry.state === 'received' || entry.state === 'reused')
    .map(entry => entry.candidate_id))

  return <section className="heur-panel heur-stack">
    <h2>Ứng viên và shortlist</h2>
    <div className="heur-filters">
      <label>Nhánh <select value={filters.arm_id ?? ''} onChange={event => onFilter({ ...filters, arm_id: event.target.value || undefined })}>
        <option value="">Tất cả</option>{study.arms.map(arm => <option key={arm.arm_id}>{arm.arm_id}</option>)}
      </select></label>
      <label>Trạng thái <select value={filters.status ?? ''} onChange={event =>
        onFilter({ ...filters, status: (event.target.value || undefined) as ExportFilters['status'] })}>
        <option value="">Tất cả</option>{Object.entries(candidateStatuses).map(([status, label]) =>
          <option key={status} value={status}>{label}</option>)}
      </select></label>
      <label>Loại <select value={filters.kind ?? ''} onChange={event =>
        onFilter({ ...filters, kind: (event.target.value || undefined) as ExportFilters['kind'] })}>
        <option value="">Tất cả</option><option>REGULAR</option><option>SUPER</option>
      </select></label>
      <label>Tìm <input type="search" value={filters.q ?? ''} onChange={event => onFilter({ ...filters, q: event.target.value })} /></label>
    </div>
    <div className="heur-table-wrap" role="region" aria-label="Danh sách trial" tabIndex={0}><table className="heur-table">
      <thead><tr><th>Biểu thức / Selection / Combo</th><th>Nhánh và hạng</th><th>Trạng thái / lý do</th><th>Term nguồn</th><th>Kiểm tra</th><th>Alpha</th></tr></thead>
      <tbody>{candidates.map(candidate => <tr key={candidate.candidate_id}>
        <td>{candidate.expression && <code>{candidate.expression}</code>}
          {candidate.selection && <p>Selection · <code>{candidate.selection}</code></p>}
          {candidate.combo && <p>Combo · <code>{candidate.combo}</code></p>}
          {!candidate.expression && !candidate.selection && !candidate.combo && <code>{candidate.candidate_id}</code>}</td>
        <td>{candidate.arm_ids.map(id => {
          const rank = study.arms.find(arm => arm.arm_id === id)?.shortlist.find(item => item.candidate_id === candidate.candidate_id)?.rank
          return <p key={id}>{id}{rank == null ? '' : ' · shortlist #' + rank}</p>
        })}</td>
        <td>{candidateStatuses[candidate.status]}{candidate.reason && <p>{candidate.reason}</p>}</td>
        <td>{candidate.origin_refs.join(', ') || '—'}</td>
        <td>{candidate.checks.length ? candidate.checks.map((check, index) =>
          <p key={index}>{check.name} · {check.status}</p>) : '—'}</td>
        <td><Link to={dossierLinkUrl(candidate.alpha_id || candidate.candidate_id, study.study_id)}>Chi tiết alpha</Link>
          {candidate.alpha_id && verified.has(candidate.candidate_id) && <p>
            <a href={'https://platform.worldquantbrain.com/alpha/' + encodeURIComponent(candidate.alpha_id)}
              target="_blank" rel="noreferrer">Mở trong BRAIN</a>
          </p>}</td>
      </tr>)}</tbody>
    </table></div>
    {!candidates.length && <p className="heur-muted">Không có ứng viên khớp bộ lọc.</p>}
  </section>
}

export function StudyDetail({ studyId, onLoaded }: { studyId: string; onLoaded: (study: Study) => void }) {
  const [study, setStudy] = useState<Study | null>(null)
  const [filters, setFilters] = useState<ExportFilters>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const current = useRef(0)
  const working = useRef(false)
  const endpoint = '/heuristics/studies/' + encodeURIComponent(studyId)

  const reload = useCallback(async () => {
    const version = ++current.current
    setError('')
    const data = await api.get<StudyResponse>(endpoint)
    if (current.current !== version) return
    if (data.error) {
      setError(typeof data.error === 'string' ? data.error : JSON.stringify(data.error))
      return
    }
    const saved = 'study' in data ? data.study : data
    if (!saved?.study_id) {
      setError('Phản hồi thiếu thông tin ca nghiên cứu.')
      return
    }
    setStudy(saved)
    onLoaded(saved)
  }, [endpoint, onLoaded])

  useEffect(() => {
    void reload()
    return () => { current.current += 1 }
  }, [reload])

  async function act(action: Action | 'save' | 'reload', candidateId?: string) {
    if (working.current) return
    working.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try {
      if (action !== 'reload') {
        const suffix = action === 'save' ? '/candidates/' + encodeURIComponent(candidateId ?? '') + '/save' : '/' + action
        const result = await api.post(endpoint + suffix)
        if (result.error) {
          setError(typeof result.error === 'string' ? result.error : JSON.stringify(result.error))
          return
        }
        if (action === 'save') setNotice('Đã lưu vào Kho alpha.')
      }
      await reload()
    } finally {
      working.current = false
      setBusy(false)
    }
  }

  if (!study) return <section className="heur-panel heur-stack" aria-live="polite">
    <p>{error || 'Đang tải ca nghiên cứu…'}</p>
    {error && <button type="button" disabled={busy} onClick={() => void act('reload')}>Tải lại</button>}
  </section>

  const summary = summarizeStudyStatus(study)
  const status: string = study.status
  const terminal = ['completed', 'failed', 'cancelled', 'expired', 'stopped', 'session_expired'].includes(status)
  const statusLabel = ['expired', 'session_expired'].includes(status) ? 'hết phiên'
    : status === 'stopped' ? 'đã dừng' : summary.label
  const actions: Array<{ id: Action | 'reload'; label: string; enabled: boolean }> = [
    { id: 'lock-shortlist', label: 'Khóa shortlist', enabled: !study.shortlist_locked && ['completed', 'running'].includes(status) },
    { id: 'pause', label: 'Tạm dừng', enabled: activeStatuses.has(status) && !study.paused },
    { id: 'resume', label: 'Tiếp tục', enabled: !terminal && (study.paused || status === 'waiting_auth' || status === 'waiting_brain') },
    { id: 'reconcile', label: 'Đối soát receipt', enabled: status === 'reconciling' || study.ledger.pending > 0 || study.ledger.reconciling > 0 },
    { id: 'cancel', label: 'Hủy ca', enabled: !terminal },
    { id: 'reload', label: 'Tải lại', enabled: true },
  ]

  return <article className="heur-stack">
    <header className="heur-panel heur-stack">
      <h2>Ca {study.study_id}</h2>
      <div className="heur-badges">
        <span className={'heur-status ' + summary.tone_class}>{statusLabel}</span>
        <span className="heur-badge">{study.shortlist_locked ? 'SHORTLIST_LOCKED' : 'DEVELOPMENT'}</span>
        {study.exploratory && <span className="heur-badge">Exploratory</span>}
        {study.provisional && <span className="heur-badge">Provisional</span>}
      </div>
      {study.status_reason && <p>{study.status_reason}</p>}
      {study.exploratory && study.preview.warnings.map((warning, index) => <p key={index}>{warning}</p>)}
      <div className="heur-actions">
        {actions.map(action => <button type="button" key={action.id} disabled={busy || !action.enabled}
          title={action.id === 'reload' || action.id === 'reconcile' ? '0 mô phỏng mới' : undefined}
          onClick={() => void act(action.id)}>{action.label}</button>)}
        <a href={buildExportUrl(study.study_id, { ...filters, q: filters.q?.trim(), format: 'csv' })}>Xuất CSV</a>
        <a href={buildExportUrl(study.study_id, { ...filters, q: filters.q?.trim(), format: 'json' })}>Xuất JSON</a>
      </div>
      {(error || notice) && <p role={error ? 'alert' : 'status'} className="heur-notice">{error || notice}</p>}
    </header>
    <LedgerCard study={study} />
    <ModePanels study={study} saving={busy} onSave={id => void act('save', id)} />
    <ComparisonTable study={study} />
    <CandidatesTable study={study} filters={filters} onFilter={setFilters} />
  </article>
}
