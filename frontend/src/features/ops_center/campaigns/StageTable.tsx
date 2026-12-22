
import { Link } from 'react-router-dom'
import { ReviewTableRegion } from '../../ReviewWorkspace'
import { executionTime } from '../../ExecutionWorkspace'
import { Badge } from '../OpsCenterShared'
import { campaignLink, dossierLink } from './links'
import type { CampaignSelect } from './observerModel.mjs'
import type { Node, Stage } from './observerApi'

export function StageTable({ rows, nodes, query, select, loading }: {
  rows: Stage[]; nodes: Node[]; query: CampaignSelect; select: (node: string) => void; loading?: boolean
}) {
  const labels = new Map(nodes.map(node => [node.id, node.label]))
  return <section id="campaign-stages" className="campaign029-pane" aria-busy={loading}>
    <h3>Bảng tiến độ</h3>
    <ReviewTableRegion caption="Bảng tổng hợp theo bước">
      <table><thead><tr><th scope="col">Bước</th><th scope="col">Số mục</th><th scope="col">Đang chờ</th></tr></thead>
        <tbody>{nodes.map(node => <tr key={node.id}>
          <th scope="row"><button aria-pressed={query.node === node.id} onClick={() => select(node.id)}>{node.label}</button></th>
          <td>{node.count}</td><td>{node.waiting}</td>
        </tr>)}</tbody>
      </table>
    </ReviewTableRegion>
    <h4>{query.node ? labels.get(query.node) || query.node : 'Quyết định và tác vụ'}</h4>
    {loading ? <p role="status">Đang đọc chi tiết bước…</p> : rows.length === 0 ? <p>Chưa có mục khớp bộ lọc.</p> :
      <ReviewTableRegion caption="Chi tiết bước và liên kết hồ sơ">
        <table className="observer-stage-table"><thead><tr><th scope="col">Bước</th><th scope="col">Nhánh / vòng</th><th scope="col">Trạng thái</th>
          <th scope="col">Lý do</th><th scope="col">Chờ</th><th scope="col">Cập nhật</th><th scope="col">Hồ sơ</th><th scope="col">Job</th></tr></thead>
          <tbody>{[...rows].reverse().map(row => <tr key={row.id}>
            <td>{labels.get(row.node) || row.node}<small>{row.lab}</small></td>
            <td>{row.arm === 'SINGLE' ? 'Ca đơn' : row.arm} · {row.round}</td><td><Badge status={row.status} /></td>
            <td>{row.reason ?? '—'}</td><td>{row.wait_seconds === null ? '—' : row.wait_seconds + ' giây'}</td>
            <td>{executionTime(row.updated_at)}</td>
            <td>{row.candidate_id && query.campaign && query.region ? <Link to={dossierLink({
              campaign_id: query.campaign, region: query.region, candidate_id: row.candidate_id,
            }, query)}>{row.expression || 'Mở hồ sơ'}</Link> : '—'}</td>
            <td>{row.job_id ? <Link to={campaignLink({ ...query, job: row.job_id })}>Mở job</Link> : '—'}</td>
          </tr>)}</tbody>
        </table>
      </ReviewTableRegion>}
  </section>
}
