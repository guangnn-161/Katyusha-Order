import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { campaignGet } from './api'
import { allocationLink, allocationRows } from './allocationModel.mjs'
import type { AllocationGrant, AllocationInput } from './allocationModel.mjs'
import { dossierLink } from './links'

export type AllocationPolicy = {
  mode: 'FIXED' | 'ADAPTIVE'; rounds: number; round_cap: number; exploration_pct: number;
  minimum_samples: number; corr_cap: number; min_overlap_days: number;
}

export const defaultAllocation: AllocationPolicy = {
  mode: 'ADAPTIVE', rounds: 2, round_cap: 10, exploration_pct: 20,
  minimum_samples: 4, corr_cap: 0.7, min_overlap_days: 20,
}

export type AllocationSummary = {
  round: number; basis: string; digest: string; available: number; exploration_reserved: number; unallocated: number;
  settled?: boolean;
}

type Settlement = { round: number; received: number; held: number; released: number }

type Snapshot = AllocationSummary & {
  watermark: number; policy: AllocationPolicy; exploration_unallocated: number;
  directions: AllocationInput[]; grants: AllocationGrant[];
  families: Record<string, { signal: string; sample_count: number; corr_veto: boolean;
    guards: { code: string; status: string }[] }>;
  samples: { trial: string; event: number; candidate: string; family: string; direction: number; reason: string }[];
  budget_before: { received: number; held: number; reserved_other_steps: number; search_committed: number };
  budget_after: { planned: number; unallocated: number };
}

const basis: Record<string, string> = {
  FIXED: 'Trọng số cố định', FIXED_INSUFFICIENT_SAMPLE: 'Trọng số cố định vì thiếu mẫu Train',
  FIXED_ZERO_SCORE: 'Trọng số cố định vì tổng điểm Train bằng 0', TRAIN_RATE: 'Theo tỷ lệ đạt Train và độ đa dạng',
}

const reasons: Record<string, string> = {
  ...basis, PROTECTED_EXPLORATION: 'Suất bảo vệ khám phá', AWAITING_EXPLORATION: 'Chờ suất khám phá',
  ZERO_TRAIN_RATE: 'Tỷ lệ đạt bằng 0', NO_SHARE_THIS_ROUND: 'Chưa có suất trong vòng này',
  FAMILIES_CLOSED: 'Họ tín hiệu đã đóng', DIRECTION_CAP: 'Đã chạm trần của hướng',
  NO_MORE_CANDIDATES: 'Hết ứng viên hoặc số đời', RADAR_SWITCH_TO_APPROVED_RESERVE: 'Radar chuyển sang hướng dự phòng',
}

export function AllocationSettings({ policy, update }: {
  policy?: AllocationPolicy | null; update: (policy: AllocationPolicy | null) => void
}) {
  return <fieldset>
    <legend>Phân bổ suất mô phỏng</legend>
    <label>Chính sách <select value={policy?.mode ?? ''} onChange={event => {
      const mode = event.target.value
      update(mode === 'FIXED' || mode === 'ADAPTIVE' ? { ...defaultAllocation, ...policy, mode } : null)
    }}>
      <option value="">Theo trần từng hướng</option>
      <option value="FIXED">Cố định theo trọng số</option>
      <option value="ADAPTIVE">Thích nghi theo Train</option>
    </select></label>
    {policy && <>
      {([
        ['rounds', 'Số vòng phân bổ', 1, 12, 1], ['round_cap', 'Trần sim mỗi vòng', 1, 80, 1],
        ['exploration_pct', 'Suất giữ cho khám phá (%)', 0, 100, 1], ['minimum_samples', 'Mẫu tối thiểu mỗi hướng', 1, 40, 1],
        ['corr_cap', 'Trần tương quan PnL Train', 0, 1, 0.01], ['min_overlap_days', 'Cặp phiên chung tối thiểu', 2, 252, 1],
      ] as const).filter(([key]) => policy.mode === 'ADAPTIVE' || key !== 'exploration_pct' && key !== 'minimum_samples')
        .map(([key, label, min, max, step]) => <label key={key}>{label} <input type="number" min={min} max={max}
          step={step} value={policy[key]} onChange={event => update({ ...policy, [key]: Number(event.target.value) })} /></label>)}
      <p>Để so hai chính sách, lập hai ca riêng với cùng nguồn, seed, trần và điều kiện dừng.</p>
    </>}
  </fieldset>
}

export function AllocationView({ campaign, region, rounds, selected }: {
  campaign: string; region: string; rounds: AllocationSummary[]; selected?: string
}) {
  const round = rounds.find(item => item.round === Number(selected))
  const [read, setRead] = useState<{ key: string; snapshot?: Snapshot; settlement?: Settlement }>()
  const key = round ? round.digest + String(round.settled) : undefined
  useEffect(() => {
    if (!round || !key) return
    const controller = new AbortController()
    const query = new URLSearchParams({ region, round: String(round.round) })
    void campaignGet('/' + campaign + '/allocations?' + query, { signal: controller.signal })
      .then(value => {
        const response = value as { campaign_id: string; region: string; items: Snapshot[]; settlements: Settlement[] }
        if (controller.signal.aborted) return
        const snapshot = response.campaign_id === campaign && response.region === region
          ? response.items.find(item => item.round === round.round && item.digest === round.digest) : undefined
        setRead({ key, snapshot, settlement: snapshot && response.settlements.find(item => item.round === round.round) })
      }).catch(() => { if (!controller.signal.aborted) setRead({ key }) })
    return () => controller.abort()
  }, [campaign, region, key, round?.round])
  const snapshot = read?.key === key ? read?.snapshot : undefined
  const settlement = read?.key === key ? read?.settlement : undefined

  return <section className="campaign029-pane" aria-label="Phân bổ suất mô phỏng">
    <h3>Phân bổ suất mô phỏng</h3>
    <ExecutionScope scope={{ region }}><code>{campaign.slice(0, 8)}</code></ExecutionScope>
    {rounds.length ? <ul>{rounds.map(item => <li key={item.round}>
      <Link to={allocationLink(campaign, region, item.round)} aria-current={item.round === round?.round ? 'page' : undefined}>
        Vòng {item.round}</Link>
      {' · '}{basis[item.basis] ?? item.basis} · Cấp {item.available - item.unallocated}/{item.available} suất
      {' · '}{item.exploration_reserved} suất dành cho khám phá
    </li>)}</ul> : <p>Chưa chốt vòng phân bổ.</p>}
    {selected && !round && <p>Chưa có ảnh chốt cho vòng này.</p>}
    {round && !snapshot && <p role="status">{read?.key === key ? 'Không đọc được ảnh chốt.' : 'Đang đọc ảnh chốt…'}</p>}
    {snapshot && <>
      <h4>Ảnh chốt vòng {snapshot.round}</h4>
      <p>Mốc bằng chứng {snapshot.watermark} · Mã ảnh {snapshot.digest.slice(0, 12)}</p>
      <p>Trước khi cấp có {snapshot.budget_before.received} sim thực nhận, {snapshot.budget_before.held} suất đang giữ
        {' và '}{snapshot.budget_before.reserved_other_steps} suất dành cho bước khác.</p>
      <ExecutionFacts facts={[
        ['Đã cấp', snapshot.budget_after.planned], ['Chưa cấp', snapshot.unallocated],
        ['Khám phá còn giữ', snapshot.exploration_unallocated], ['Sim thực nhận cuối vòng', settlement?.received],
      ]} />
      {settlement && <p>Cuối vòng có {settlement.received} sim thực nhận · {settlement.held} đang giữ
        {' · '}{settlement.released} suất được giải phóng.</p>}
      {snapshot.budget_after.planned === 0 && <p>Không còn hướng đủ điều kiện nhận suất trong vòng này.</p>}
      <div className="review-table-scroll"><table>
        <thead><tr>{['Hướng', 'Radar', 'Đạt Train và đa dạng', 'Trần còn', 'Khám phá', 'Phát triển', 'Lý do']
          .map(title => <th scope="col" key={title}>{title}</th>)}</tr></thead>
        <tbody>{allocationRows(snapshot).map(row => <tr key={row.direction}>
          <th scope="row">{row.kind ?? row.direction} {row.reserve && '· Dự phòng'}</th>
          <td>{row.signal ?? 'Chưa có'}</td>
          <td>{row.score ? row.score.join(' / ') : 'Thiếu bằng chứng'}</td>
          <td>{row.capacity}</td><td>{row.explore}</td><td>{row.exploit}</td><td>{row.grant_reasons?.map(code => reasons[code] ?? code).join(' · ')}</td>
        </tr>)}</tbody>
      </table></div>
      {Object.keys(snapshot.families).length > 0 && <details>
        <summary>Họ tín hiệu và hàng rào Radar</summary>
        <ul>{Object.entries(snapshot.families).map(([family, result]) => <li key={family}>
          {family} · {result.signal} · {result.sample_count} mẫu
          {result.corr_veto && ' · Vượt trần corr Train'}
          {' · '}{result.guards.filter(guard => guard.status === 'TRIGGERED').map(guard => guard.code).join(' · ')}
        </li>)}</ul>
      </details>}
      {snapshot.samples.length > 0 && <details>
        <summary>Ứng viên làm bằng chứng</summary>
        <ul>{snapshot.samples.map(row => <li key={row.trial}>
          <Link to={dossierLink({ campaign_id: campaign, region, candidate_id: row.candidate },
            { node: 'allocation', round: selected })}>Mở hồ sơ ứng viên</Link>
          {' · '}{row.reason} · Mốc {row.event}
        </li>)}</ul>
      </details>}
    </>}
  </section>
}
import { ExecutionFacts, ExecutionScope } from '../../ExecutionWorkspace'
