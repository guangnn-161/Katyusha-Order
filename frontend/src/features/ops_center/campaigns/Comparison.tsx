
import { Link } from 'react-router-dom'
import { ReviewTableRegion } from '../../ReviewWorkspace'
import { ExecutionFacts, ExecutionScope } from '../../ExecutionWorkspace'
import { campaignLink, dossierLink } from './links'
import type { CampaignSelect } from './observerModel.mjs'
import { viewComparison } from './comparisonModel.mjs'

type Funnel = { passed: number; failed: number; assessed: number; missing: number; not_applicable: number }
type Arm = {
  received: number; reused: number; held: number; released: number; absolute_pass: number; shortlist: number
  fresh_credit: number; pass_credit: number; pass_per_40: number | null; native_pending: number
  steps: Record<string, Record<string, number>>
  funnel: Record<string, Funnel>
  outcomes: { dossier_id: string; expression: string; native: string; robustness: string; staging: string }[]
}
export type ComparisonReport = {
  campaign_id: string; version: number; label: string; comparison_available: boolean; reasons: string[]
  joint_lock: string | null; physical_received: number; shared_received: number; physical_held: number
  absolute_pass_unique: number; duplicate_posts: number; posted_alphas: number; uncertain_posts: number
  delta: number | null; arms: Record<'A' | 'B', Arm>
  timing: { union_seconds: number; by_reason_seconds: Record<string, number> }
  final: { correlation: number | null; overlap: number; arms: Record<'A' | 'B', { sharpe: number | null }> } | null
}
const arms = ['A', 'B'] as const
const display = (value: number | null) => value == null ? 'Chưa đủ dữ liệu'
  : new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 4 }).format(value)
const messages: Record<string, string> = {
  SHORTLIST_NOT_LOCKED: 'Chưa khóa cả hai shortlist', UNVERIFIED_OR_EXPOSED_PROVENANCE: 'Nguồn thiếu xác minh hoặc có Final',
  UNDER_40: 'Chưa đủ 40 sim nhận mỗi nhánh', UNRESOLVED: 'Còn kết quả cần đối soát',
  ZERO_PASS: 'Chưa có alpha PASS', DUPLICATE_SENDS: 'Có lượt gửi trùng',
  SIMULATION_AVAILABILITY_CHANGED: 'Quyền hoặc Guard làm thay đổi cơ hội thử',
}
const stages: Record<string, string> = {
  proposed: 'Đề xuất', guard: 'Qua Guard', received: 'Sim được nhận', fitness: 'Đạt Fitness',
  correlation: 'Qua corr', native: 'BRAIN PASS',
}

export function Comparison({ report, query, region }: {
  report: ComparisonReport; query: CampaignSelect; region: string
}) {
  const data = viewComparison(report)
  const metrics: [string, keyof Arm][] = [
    ['Sim mới thực nhận', 'received'], ['Dùng lại trước ca', 'reused'], ['Đang giữ suất', 'held'],
    ['Bị bác có chứng cứ', 'released'], ['Trong shortlist', 'shortlist'], ['BRAIN PASS trên shortlist', 'absolute_pass'],
    ['Mẫu số sim quy đổi', 'fresh_credit'], ['PASS quy đổi', 'pass_credit'], ['PASS trên 40 sim quy đổi', 'pass_per_40'],
  ]
  return <section className="campaign029-pane" aria-label="Đối chứng A/B">
    <h3>Đối chứng A/B TWN giả lập</h3>
    <ExecutionScope scope={{ region }}><span>{data.version ? 'Phiên bản ' + data.version : 'Ảnh tạm tính'}</span></ExecutionScope>
    <p>{data.label === 'EXPLORATORY' ? 'Khám phá' : data.label === 'MATCHED_PILOT' ? 'Đối chứng pilot' : 'Mô tả'}
      {' · '}{data.version ? 'Báo cáo ' + data.version : 'Tạm tính'}</p>
    {data.reasons.length > 0 && <p>{data.reasons.map(reason => messages[reason] || reason).join(' · ')}</p>}
    <ExecutionFacts facts={[
      ['Sim vật lý nhận', data.physical_received], ['Sim chung hợp lệ', data.shared_received],
      ['Alpha ID PASS duy nhất', data.absolute_pass_unique],
      ['Gửi trùng đã xác minh', data.duplicate_posts + ' / ' + data.posted_alphas],
      ['Lần gửi chưa rõ', data.uncertain_posts],
      ['Thời gian chờ hợp nhất', data.timing.union_seconds == null ? display(null) : display(data.timing.union_seconds) + ' giây'],
    ]} />
    <ReviewTableRegion caption="Ngân sách và kết quả hai nhánh">
      <table>
        <thead><tr><th scope="col">Chỉ số</th><th scope="col">A · Quy trình đối chứng</th>
          <th scope="col">B · Điều phối</th></tr></thead>
        <tbody>{metrics.map(([label, key]) => <tr key={key}><th scope="row">{label}</th>
          {arms.map(arm => <td key={arm}>{display(data.arms[arm][key] as number | null)}</td>)}</tr>)}</tbody>
      </table>
    </ReviewTableRegion>
    <ReviewTableRegion caption="Phễu từng nhánh">
      <table><thead><tr><th scope="col">Cửa kiểm tra</th><th scope="col">A</th><th scope="col">B</th></tr></thead>
        <tbody>{Object.entries(stages).map(([key, name]) => <tr key={key}><th scope="row">{name}</th>
          {arms.map(arm => {
            const item = data.arms[arm].funnel[key]
            return <td key={arm}>{item.passed}/{item.assessed} đạt · {item.failed} trượt · {item.missing} thiếu · {item.not_applicable} không áp dụng</td>
          })}</tr>)}
        </tbody>
      </table>
    </ReviewTableRegion>
    {data.final && <p>Final IS giả lập · Sharpe A {display(data.final.arms.A.sharpe)} · Sharpe B {display(data.final.arms.B.sharpe)}
      {' · '}Corr PnL {display(data.final.correlation)} trên {data.final.overlap} ngày chung
      {' · '}Chênh lệch B − A {display(data.delta)} PASS / 40 sim</p>}
    {arms.map(arm => <div key={arm}>
      <h4>Nhánh {arm}</h4>
      <Link to={campaignLink({ ...query, campaign: report.campaign_id, region, arm, node: 'pilot' })}>Xem sổ nhóm nhánh {arm}</Link>
      <ul>{data.arms[arm].outcomes.map(item => <li key={item.dossier_id}>
        <Link to={dossierLink({ campaign_id: report.campaign_id, candidate_id: item.dossier_id, region }, { ...query, arm })}>
          {item.expression}
        </Link>{' · '}{item.native} · Robustness {item.robustness} · 024 {item.staging}
      </li>)}</ul>
    </div>)}
  </section>
}
