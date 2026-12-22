import { Link } from 'react-router-dom'
import { dossierLink } from './links'
import { AllocationSettings, type AllocationPolicy } from './AllocationView'

const labels = {
  MEMETIC_LEGACY: 'Memetic cũ', MEMETIC_NEWORDER: 'Memetic Neworder',
  EVOLUTION: 'Evolution Regular', VNS: 'Heuristic 022 · VNS', PATH: 'Heuristic 022 · Path Relinking',
  COMBO: 'Ghép bổ trợ 026',
}
export type DirectionKind = keyof typeof labels
type Origin = 'PILOT' | 'GEN1' | 'FIELDS'
const origins: Record<DirectionKind, Origin[]> = {
  MEMETIC_LEGACY: ['GEN1', 'FIELDS'], MEMETIC_NEWORDER: ['GEN1', 'FIELDS'],
  EVOLUTION: ['PILOT', 'GEN1'], VNS: ['PILOT', 'GEN1'], PATH: ['PILOT', 'GEN1'], COMBO: ['PILOT'],
}
const originLabels = { PILOT: 'Alpha đạt Train trong ca', GEN1: 'Probe Gen1 đã xác minh', FIELDS: 'Probe field trong catalog' }

export type Direction = {
  kind: DirectionKind; origin: Origin; seed: number; seed_count: number; generations: number; sim_cap: number;
  local_cap: number; per_line: number; max_workers: number; mixed: boolean; mutation: boolean; drop_term: boolean;
  source_campaign?: string | null; gen1_draft?: string | null;
  hypothesis?: string; reserve?: boolean; weight?: number;
}
export type DirectionPlan = { directions: Direction[]; sim_cap: number; local_cap: number; minutes: number;
  allocation?: AllocationPolicy | null }
export type DirectionHint = Pick<Direction, 'kind' | 'origin' | 'source_campaign' | 'gen1_draft'>
export type DirectionStatus = {
  direction: number; kind: DirectionKind; issues: string[]; evaluations: number; received: number; generations: number;
  held: number; released: number; rejected: { reason: string }[];
  children: { candidate_id: string; expression: string; generation: number; operation: string; parents: string[]; state: string }[];
}

export function initDirectionPlan(plan: DirectionPlan | null, hint?: DirectionHint): DirectionPlan {
  if (!hint || !(hint.kind in origins) || !origins[hint.kind].includes(hint.origin)) {
    return plan ?? { directions: [], sim_cap: 0, local_cap: 160, minutes: 60 }
  }
  const next = { ...defaultDirection(hint.kind), ...hint }
  if (plan?.directions.some(row => row.kind === next.kind && row.origin === next.origin)) {
    return { ...plan, directions: plan.directions.map(row => row.kind === next.kind && row.origin === next.origin
      ? { ...row, ...hint } : row) }
  }
  return plan ? { ...plan, directions: [...plan.directions, next] }
    : { directions: [next], sim_cap: next.sim_cap, local_cap: 160, minutes: 60 }
}

function defaultDirection(kind: DirectionKind): Direction {
  return { kind, origin: origins[kind][0], seed: 42, seed_count: 1, generations: 2, sim_cap: 2,
    local_cap: 48, per_line: 2, max_workers: 1, mixed: false, mutation: false, drop_term: false }
}

export function DirectionLink({ region, account, hint }: {
  region: string; account?: string; hint: DirectionHint
}) {
  return account && /^[A-Z][A-Z0-9_]{1,11}$/.test(region) && <Link className="btn ghost sm"
    to={'/ops-center/campaigns?' + new URLSearchParams({ region })}
    state={{ region, account, direction: hint }}>Mở hướng trong Orchestrator</Link>
}

export function SearchDirections({ plan, enabled, shared, update }: {
  plan: DirectionPlan | null; enabled: boolean; shared: number; update: (plan: DirectionPlan) => void
}) {
  const current = initDirectionPlan(plan)
  const edit = (i: number, value: Partial<Direction>) => update({
    ...current, directions: current.directions.map((item, index) => i === index ? { ...item, ...value } : item),
  })
  if (!enabled && !current.directions.length) return null
  return <fieldset disabled={!enabled}>
    <legend>Hướng phát triển Regular</legend>
    <label>Thêm hướng <select value="" onChange={e => {
      const entry = defaultDirection(e.target.value as DirectionKind)
      const cap = current.directions.length ? current.sim_cap : Math.max(0, Math.min(shared, entry.sim_cap))
      update({ ...current, sim_cap: cap, directions: [...current.directions, entry] })
    }}>
      <option value="">Chọn Lab</option>
      {(Object.keys(labels) as DirectionKind[]).filter(kind => !current.directions.some(item => item.kind === kind))
        .map(kind => <option key={kind} value={kind}>{labels[kind]}</option>)}
    </select></label>
    {current.directions.length > 0 && <>
      <p>Còn {Math.max(0, shared)} suất trong trần ca sau Pilot, Rescue và Robustness.</p>
      <label>Trần sim chung cho phát triển <input type="number" min={0} max={Math.max(0, Math.min(shared, 80))}
        value={current.sim_cap} onChange={e => update({ ...current, sim_cap: Number(e.target.value) })} /></label>
      <label>Trần lượt tính chung <input type="number" min={1} max={6000} value={current.local_cap}
        onChange={e => update({ ...current, local_cap: Number(e.target.value) })} /></label>
      <label>Hạn phát triển (phút) <input type="number" min={1} max={1440} value={current.minutes}
        onChange={e => update({ ...current, minutes: Number(e.target.value) })} /></label>
      <AllocationSettings policy={current.allocation} update={allocation => update({ ...current, allocation })} />
      {current.directions.map((item, i) => <fieldset key={item.kind + i}>
        <legend>{labels[item.kind]}</legend>
        <label>Đầu vào <select value={item.origin} onChange={e => edit(i, {
          origin: e.target.value as Origin, source_campaign: null, gen1_draft: null,
        })}>{origins[item.kind].map(value => <option key={value} value={value}>{originLabels[value]}</option>)}</select></label>
        {item.gen1_draft && <span>Nháp Gen1 {item.gen1_draft.slice(0, 8)}</span>}
        {current.allocation && <>
          <label>Mã giả thuyết <input pattern="[A-Za-z0-9_\-]{1,48}" maxLength={48} placeholder="default"
            value={item.hypothesis ?? 'default'} onChange={e => edit(i, { hypothesis: e.target.value })} /></label>
          <label>Trọng số cố định <input type="number" min={0} max={100}
            value={item.weight ?? 1} onChange={e => edit(i, { weight: Number(e.target.value) })} /></label>
          {current.allocation.mode === 'ADAPTIVE' && <label><input type="checkbox" checked={item.reserve ?? false}
            onChange={e => edit(i, { reserve: e.target.checked })} /> Hướng dự phòng cho khám phá</label>}
        </>}
        {([['seed','Seed',0,2147483647],['generations','Số đời',1,6],['sim_cap','Trần sim của hướng',1,40],
          ['local_cap','Trần lượt tính của hướng',1,3000],['per_line','Con tối đa mỗi dòng',1,20],
          ...(item.kind.startsWith('MEMETIC') ? [['seed_count','Số seed',1,8] as const] : [])] as const)
          .map(([key, title, min, max]) => <label key={key}>{title} <input type="number" min={min} max={max}
            value={item[key]} onChange={e => edit(i, { [key]: Number(e.target.value) })} /></label>)}
        {['MEMETIC_NEWORDER', 'VNS', 'PATH'].includes(item.kind) && <label>
          <input type="checkbox" checked={item.mixed} onChange={e => edit(i, { mixed: e.target.checked })} /> Cho phép khác dataset
        </label>}
        {item.kind.startsWith('MEMETIC') && <>
          <label><input type="checkbox" checked={item.mutation}
            onChange={e => edit(i, { mutation: e.target.checked })} /> Mutation smoothing</label>
          <label><input type="checkbox" checked={item.drop_term}
            onChange={e => edit(i, { drop_term: e.target.checked })} /> Thử bỏ term</label>
        </>}
        <button type="button" onClick={() => update({ ...current, directions: current.directions.filter((_, k) => k !== i) })}>
          Bỏ {labels[item.kind]}</button>
      </fieldset>)}
    </>}
  </fieldset>
}

export function DirectionResults({ items, campaign, region }: { items: DirectionStatus[]; campaign: string; region: string }) {
  return <section className="campaign029-pane" aria-label="Sổ hướng phát triển">
    <h3>Sổ hướng phát triển</h3>
    <ExecutionScope scope={{ region }}><code>{campaign.slice(0, 8)}</code></ExecutionScope>
    {items.map(item => <details key={item.direction}>
      <summary>{labels[item.kind]} · {item.generations} thế hệ</summary>
      <ExecutionFacts facts={[
        ['Lượt tính', item.evaluations], ['Sim đã nhận', item.received], ['Suất còn giữ', item.held],
        ['Đề xuất bị chặn', item.rejected.length],
      ]} />
      {item.issues.length > 0 && <p>{item.issues.join(' · ')}</p>}
      {item.rejected.length > 0 && <p>{item.rejected.length} đề xuất bị chặn · {[...new Set(item.rejected.map(row => row.reason))].join(', ')}</p>}
      <ul>{item.children.map(child => <li key={child.candidate_id}>
        <Link to={dossierLink({ campaign_id: campaign, region, candidate_id: child.candidate_id })}>{child.expression}</Link>
        {' · '}{child.operation} · Đời {child.generation} · {child.parents.length} cha · {child.state}
      </li>)}</ul>
    </details>)}
  </section>
}
import { ExecutionFacts, ExecutionScope } from '../../ExecutionWorkspace'
