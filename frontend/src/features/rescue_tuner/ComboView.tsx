import { useState } from 'react'
import {
  Badge, Coverage, Details, Facts, Feedback, HandoffButton, Preflight, Reasons, SavedResource, ScopeBoundary,
  State, Table, VerifiedLinks, command, formText, onForm, path, query, useRescueAction, useRescueQuery, value,
} from './RescueTunerShared'
import type { Schema, VerifiedScope } from './RescueTunerShared'
import { isPreflightEligible } from './rescueTunerModel.mjs'
import type { RescueScope } from './rescueTunerModel.mjs'

const resource = '/combo/plans'
const minOverlap = 250
const vetoThreshold = '0.70'
type Plan = Schema<'ComboPlan'>
type PlanBody = Omit<Schema<'ComplementaryPlan'>, 'request_id'> | Omit<Schema<'CrossLineagePlan'>, 'request_id'>

export function ComboView({ scope }: { scope: RescueScope }) {
  return <ScopeBoundary scope={scope}>{verified => <ScopedCombo scope={verified} />}</ScopeBoundary>
}

function ScopedCombo({ scope }: { scope: VerifiedScope }) {
  const [kind, setKind] = useState<Plan['kind']>('COMPLEMENTARY')
  const [useCycle, setUseCycle] = useState(false)
  const [selected, setSelected] = useState('')
  const [created, setCreated] = useState<Plan>()
  const action = useRescueAction()
  const list = useRescueQuery<Schema<'ResourcePage_ComboSummary_'>>(query(resource, { region: scope.region }))
  const detail = useRescueQuery<Plan>(selected && created?.id !== selected ? query(path(resource, selected), { region: scope.region }) : null)
  const plan = created?.id === selected ? created : detail.data

  function open(id: string) {
    setSelected(id)
    setUseCycle(false)
  }

  function create(data: FormData) {
    return action.run(async () => {
      const cycle = useCycle ? plan : undefined
      if (useCycle && !cycle) throw new Error('Chọn bản đã lưu của vòng ghép.')
      const base = {
        ...command(scope, cycle?.cycle_revision),
        ...(cycle ? { cycle_id: cycle.cycle_id } : {}),
      }
      const first = formText(data, 'first')
      const second = formText(data, 'second')
      if (!first) throw new Error('Nhập ID nguồn đã xác minh.')
      let body: PlanBody
      if (kind === 'COMPLEMENTARY') {
        const companions = formText(data, 'companions').split(/[\s,]+/).filter(Boolean)
        if (companions.includes(first) || new Set(companions).size !== companions.length) {
          throw new Error('Chọn các alpha bổ trợ riêng biệt.')
        }
        body = {
          ...base, kind, parent_ref: { kind: 'ALPHA', id: first },
          ...(companions.length ? { companion_refs: companions.map(id => ({ kind: 'ALPHA' as const, id })) } : {}),
        }
      } else {
        if (!second || first === second) throw new Error('Chọn hai dòng nghiên cứu khác nhau.')
        body = { ...base, kind, lineage_refs: [first, second].map(id => ({ kind: 'LINEAGE', id })) }
      }
      const saved = await action.send<Plan>(resource, body)
      setCreated(saved)
      setSelected(saved.id)
      list.reload()
    })
  }

  return <>
    <h2>Tổ hợp Alpha</h2>
    <form onSubmit={onForm(create)}>
      <fieldset className="rt-form" disabled={action.locked}>
        <legend>Lập tổ hợp từ bằng chứng địa phương</legend>
        <label>Chế độ<select value={kind} onChange={event => setKind(event.target.value as Plan['kind'])}>
          <option value="COMPLEMENTARY">Ghép bổ trợ</option><option value="CROSS_LINEAGE">Ghép khác dòng</option>
        </select></label>
        <label key={kind}>{kind === 'COMPLEMENTARY' ? 'ID alpha cha' : 'ID dòng thứ nhất'}<input name="first" required /></label>
        {kind === 'COMPLEMENTARY'
          ? <label>Alpha bổ trợ (ID cách nhau bằng dấu phẩy, tùy chọn)<input name="companions" /></label>
          : <label>ID dòng thứ hai<input name="second" required /></label>}
        <label className="rt-check rt-span"><input type="checkbox" checked={useCycle} disabled={!plan}
          onChange={event => setUseCycle(event.target.checked)} />
          {useCycle && plan ? 'Nối vòng ' + plan.cycle_id + ' · CAS revision ' + plan.cycle_revision : 'Nối vòng ghép đang xem'}
        </label>
        <div><button disabled={useCycle && !plan}>Lập kế hoạch tổ hợp</button></div>
      </fieldset>
    </form>
    <Feedback loading={action.busy} error={action.error} repeat={action.repeat} />
    <SavedResource list={list} selected={selected} open={open} label="Kế hoạch đã lưu" />
    <Feedback {...detail} />
    {plan && <PlanDetail key={plan.id} plan={plan} scope={scope} />}
  </>
}

function PlanDetail({ plan, scope }: { plan: Plan; scope: VerifiedScope }) {
  const { limits, os_snapshot: os } = plan
  return <section className="rt-stack">
    <p><Badge status={plan.status} /> · {plan.kind} · {plan.as_of}</p>
    <Facts values={{
      'Vòng ghép': plan.cycle_id, 'CAS revision': plan.cycle_revision,
      'Đã chọn trước / trong kế hoạch': limits.selected_before + ' / ' + limits.selected_in_plan,
      'Tổng đã chọn trong vòng': limits.selected_count,
    }} />
    <Table caption="Trần và giới hạn của vòng ghép" headers={['Giới hạn', 'Hiện tại', 'Đóng băng', 'Áp dụng']}>
      {([
        ['Số dòng đích cho mỗi alpha bổ trợ', 'max_lineages_per_companion'],
        ['Số hạng tử cộng', 'max_merge_terms'],
        ['Số tổ hợp được chọn', 'max_merges_per_cycle'],
        ['Tương quan giữa hai vế', 'max_parent_rho'],
      ] as const).map(([label, key]) => <tr key={key}><th scope="row">{label}</th>
        <td className="numeric">{limits.current[key]}</td><td className="numeric">{limits.frozen[key]}</td><td className="numeric">{limits.effective[key]}</td></tr>)}
    </Table>
    <Coverage coverage={plan.coverage} />
    <p>Ảnh OS Pool · <Badge status={os.status} /></p>
    <Facts values={{ 'Ảnh OS': os.id, 'Nguồn': os.source, 'Thời điểm': os.as_of, 'Hết hạn': os.expires_at, 'Lý do': os.reason }} />
    {os.coverage && <Details label="Độ phủ OS Pool" data={os.coverage} />}
    <p>Tối thiểu {minOverlap} mức tăng PnL ngày chung mỗi cặp · Veto khi |corr| ≥ {vetoThreshold}</p>
    {plan.candidates.length ? <div className="rt-grid">{plan.candidates.map(child =>
      <CandidateCard key={child.id} child={child} plan={plan} scope={scope} />)}</div>
      : <State kind="EMPTY">Chưa có tổ hợp để đối chiếu.</State>}
  </section>
}

function CandidateCard({ child, plan, scope }: { child: Schema<'ComboCandidate'>; plan: Plan; scope: VerifiedScope }) {
  const selected = child.status === 'SELECTED' && plan.selected_child_ids.includes(child.id)
  return <article className="rt-card">
    <h3>{child.id} · Hạng xét {child.selection_rank}</h3>
    <p><Badge status={child.status} /> · <strong>Ước tính</strong> · {child.mode}</p>
    {child.expression !== null && <pre>{child.expression}</pre>}
    <ul>{child.parents.map((parent, index) => <li key={parent.alpha_id}>
      {parent.role} {parent.alpha_id} · Gốc {value(parent.root_id)} · Dòng {value(child.lineages[index])}
      {' · '}{parent.grade_verified ? value(parent.grade) : 'Hạng chưa xác minh'}
      {' · '}Fitness {value(parent.fitness)} · Sharpe {value(parent.sharpe)} · {value(child.term_counts[index])} hạng tử
    </li>)}</ul>
    <Facts values={{
      'Kỳ PnL': child.period?.join(' → '),
      'Mức tăng PnL ngày chung': child.overlap_days + ' / tối thiểu ' + minOverlap,
      'Pearson cặp gốc': child.raw_rho, 'Pearson sau áp dấu': child.signed_rho,
      'Dấu và trọng số': child.sign + ' × ' + child.weight, 'Hệ số phối': child.coefficients,
      'Sharpe lý thuyết · Ước tính': child.theoretical_sharpe, 'Sharpe đường ngày · Ước tính': child.curve_sharpe,
      'Returns · Ước tính': child.returns, 'Turnover · Ước tính': child.turnover, 'Fitness · Ước tính': child.fitness,
      'Chênh Fitness · Ước tính': child.fitness_delta, 'Giảm Turnover · Ước tính': child.turnover_reduction,
      'Mục tiêu': child.target_met === null ? null : child.target_met ? 'Đạt theo ước tính' : 'Chưa đạt theo ước tính',
    }} />
    {child.overlap_days < minOverlap && <State kind="INCOMPLETE">Chưa đủ {minOverlap} mức tăng chung.</State>}
    <Reasons items={child.assumptions} />
    {child.curve.length > 0 && <PnlCurve points={child.curve} />}
    {child.comparators.length > 0 && <Table caption={'Đối chứng veto |corr| ≥ ' + vetoThreshold}
      headers={['Đối chứng', 'Kỳ', 'Số ngày chung', 'ρ', '|ρ|', 'Kết quả']}>
      {child.comparators.map((item, i) => <tr key={i}>
        <th scope="row">{item.kind} · {item.id}</th><td>{value(item.period?.join(' → '))}</td>
        <td className="numeric">{item.overlap_days}</td><td className="numeric">{value(item.rho)}</td><td className="numeric">{value(item.abs_rho)}</td>
        <td><Badge status={item.status} /> {item.reason}</td>
      </tr>)}
    </Table>}
    <Preflight basis={child.preflight} />
    <Reasons items={child.reasons} />
    <VerifiedLinks links={child.links} />
    {selected && isPreflightEligible(child.preflight) && <HandoffButton scope={scope} body={{
      expected_revision: plan.revision, purpose: 'RESEARCH',
      candidate_ref: { kind: 'COMBO_CHILD', id: plan.id, candidate_id: child.id },
    }}>Research Handoff</HandoffButton>}
  </article>
}

function PnlCurve({ points }: { points: Schema<'CurvePoint'>[] }) {
  const [low, high] = points.reduce(([min, max], point) =>
    [Math.min(min, point.increment), Math.max(max, point.increment)], [0, 0])
  const scale = Math.max(Math.abs(low), Math.abs(high)) || 1
  const coordinates = points.map((point, i) =>
    (i * 300 / Math.max(1, points.length - 1)) + ',' + (40 - (point.increment / scale) * 37)).join(' ')
  return <figure className="rt-pnl">
    <svg viewBox="0 0 300 80" preserveAspectRatio="none" aria-hidden="true">
      <line x1="0" x2="300" y1="40" y2="40" stroke="currentColor" strokeOpacity=".35" />
      <polyline points={coordinates} fill="none" stroke="currentColor" vectorEffect="non-scaling-stroke" />
    </svg>
    <figcaption>PnL ngày · Ước tính · {points.length} mức tăng · {points[0].previous_date} → {points[points.length - 1]?.current_date}</figcaption>
    <details><summary>Mức tăng theo ngày</summary>
      <Table caption="PnL ngày · Ước tính" headers={['Từ', 'Đến', 'Mức tăng']}>
        {points.map((point, i) => <tr key={i}><td>{point.previous_date}</td><td>{point.current_date}</td><td>{point.increment}</td></tr>)}
      </Table>
    </details>
  </figure>
}
