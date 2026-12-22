import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../../lib/api";
import { terminal, useRecentJobs, type AceJob } from "../../lib/jobs";
import { useSession } from "../../lib/session";
import { useMarketContext } from "../../lib/store";
import { ReviewTableRegion, WorkspaceHeading } from "../ReviewWorkspace";
import { list, type View } from "../ops_center/campaigns/api";
import { campaignLink } from "../ops_center/campaigns/links";
import { localScope, observe, type ObserverData } from "../ops_center/campaigns/observerApi";
import "../workspace.css";

const fmt = (value: unknown) => {
  if (value == null || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString("vi-VN") : "—";
};
const jobName = (job: AceJob) => String(job.kind || "Tác vụ").replace(/[-_]/g, " ");
const runStates: Record<string, string> = {
  RUNNING: "Đang chạy", PAUSED: "Tạm dừng", DRAINING: "Đang kết thúc",
  COMPLETED: "Đã hoàn tất", STOPPED: "Đã dừng", DRAFT: "Bản nháp", PREVIEWED: "Đã xem trước",
};
const observable = (item: View) => ["RUNNING", "PAUSED", "DRAINING", "COMPLETED", "STOPPED"].includes(item.state);
const active = (item: View) => ["RUNNING", "DRAINING"].includes(item.state);

type AccountOverview = {
  account?: { level?: string; genius_level?: string; approved?: boolean };
  alpha_summary?: { is?: number; os?: number; prod?: number };
  simulations?: Activity;
  submissions?: Activity;
  simulation_allowance?: { remaining?: number; used?: number; limit?: number };
  local_submitted_alphas?: number;
  pyramids?: { active_scopes?: number; alpha_total?: number; minimum_alphas?: number; period_start?: string;
    max_multiplier?: number; average_multiplier?: number };
  updated_at?: number;
  errors?: Record<string, unknown>;
};
type Activity = Partial<Record<"yesterday" | "current" | "previous" | "ytd" | "total", { value?: number }>>;
type Catalog = { field_concepts?: number; contexts?: number };
type CampaignSummary = { scope: string; rows: View[]; selected: View | null; snapshot: ObserverData | null };

export function CommandCenter({ readyPaths = [] }: { readyPaths?: readonly string[] }) {
  const { ctx } = useMarketContext();
  const { s: session } = useSession();
  const accountKey = session.ok ? session.user_id : undefined;
  const { jobs, ready: jobsReady, refresh: refreshJobs } = useRecentJobs(30);
  const [overview, setOverview] = useState<AccountOverview>({});
  const [catalog, setCatalog] = useState<Catalog>({});
  const [online, setOnline] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(false);
  const [reload, refresh] = useState(0);
  const [summary, setSummary] = useState<CampaignSummary | null>(null);
  const [failedScope, setFailedScope] = useState<string>();
  const canOpen = (path: string) => readyPaths.includes(path);
  const regular = canOpen("/ops-center");
  const marketKey = (accountKey ?? "") + ":" + ctx.region;

  useEffect(() => {
    let activeRead = true;
    setLoading(true);
    const request = async () => {
      try {
        const [account, health, ping] = await Promise.all([
          api.get<AccountOverview>("/account-research/overview" + (reload ? "?refresh=true" : "")),
          api.get<Catalog>("/catalog/health"),
          api.get<{ status?: string }>("/health/ping"),
        ]);
        if (!activeRead) return;
        if (!account.error) setOverview(account);
        if (!health.error) setCatalog(health);
        setOnline(!ping.error);
      } finally {
        if (activeRead) setLoading(false);
      }
    };
    void request();
    return () => { activeRead = false; };
  }, [reload]);

  useEffect(() => {
    if (!regular || !accountKey) return;
    setSummary(null);
    setFailedScope(undefined);
    const controller = new AbortController();
    const { signal } = controller;
    const read = async () => {
      try {
        const scope = await localScope(ctx.region, signal);
        if (scope.account !== accountKey || scope.region !== ctx.region) throw new Error("Mismatched scope");
        const rows = await list(scope.region, signal);
        const selected = rows.find(active) ?? rows.find(observable) ?? null;
        if (signal.aborted) return;
        setSummary({ scope: marketKey, rows, selected, snapshot: null });
        if (!selected) return;
        const snapshot = await observe({ region: scope.region, campaign: selected.id }, scope.scope_key, undefined, signal);
        if (!signal.aborted) setSummary({ scope: marketKey, rows, selected, snapshot });
      } catch {
        if (!signal.aborted) setFailedScope(marketKey);
      }
    };
    void read();
    return () => controller.abort();
  }, [accountKey, ctx.region, marketKey, regular, reload]);

  const usable = regular && summary?.scope === marketKey ? summary : null;
  const progress = usable?.snapshot;
  const chosen = usable?.selected;
  const cap = progress?.campaign.preview?.comparison?.physical_cap ?? progress?.campaign.preview?.budget;
  const pass = progress?.funnel?.find(row => row.id === "brain_pass")?.count;
  const phaseTime = progress?.source.updated_at ? new Date(progress.source.updated_at).toLocaleString("vi-VN") : undefined;
  const currentRows = usable?.rows ?? [];
  const held = progress?.budget.held;
  const attention = jobs.filter(job => ["error", "failed", "interrupted"].includes(job.status)).slice(0, 3);
  const activeJobs = jobs.filter(job => !terminal(job.status));
  const localHref = campaignLink({ region: ctx.region });
  const chosenHref = chosen ? campaignLink({ region: chosen.region, campaign: chosen.id }) : localHref;
  const stateNote = !accountKey ? "Chưa xác minh được tài khoản cho phạm vi đang chọn."
    : failedScope === marketKey ? "Chưa đọc được dữ liệu chiến dịch trong phạm vi này."
    : !usable ? "Đang đọc danh sách chiến dịch."
    : !currentRows.length ? "Chưa có chiến dịch đã lưu."
    : !chosen ? "Các ca hiện có chưa có tiến độ để theo dõi."
    : "Chưa có bảng số liệu cho ca này.";

  const simulations = overview.simulations || {};
  const submissions = overview.submissions || {};
  const allowance = overview.simulation_allowance || {};
  const pyramid = overview.pyramids || {};
  const alpha = overview.alpha_summary || {};
  const account = overview.account || {};
  const accountMetrics = [
    ["Cấp tài khoản", account.level || account.genius_level || "—"],
    ["Alpha IS", fmt(alpha.is)], ["Alpha OS", fmt(alpha.os)], ["Alpha PROD", fmt(alpha.prod)],
    ["Sim hôm qua", fmt(simulations.yesterday?.value)], ["Sim tháng này", fmt(simulations.current?.value)],
    ["Sim tháng trước", fmt(simulations.previous?.value)], ["Sim từ đầu năm", fmt(simulations.ytd?.value)],
    ["Tổng sim", fmt(simulations.total?.value)], ["Quota còn lại hôm nay", fmt(allowance.remaining)],
    ["Quota đã dùng", fmt(allowance.used)], ["Giới hạn quota", fmt(allowance.limit)],
    ["Nộp hôm qua", fmt(submissions.yesterday?.value)], ["Nộp tháng này", fmt(submissions.current?.value)],
    ["Nộp tháng trước", fmt(submissions.previous?.value)], ["Nộp từ đầu năm", fmt(submissions.ytd?.value)],
    ["Tổng lượt nộp", fmt(submissions.total?.value)], ["Alpha đã nộp có đồng bộ", fmt(overview.local_submitted_alphas)],
    ["Phạm vi Pyramid hoạt động", fmt(pyramid.active_scopes)], ["Tổng vị trí Pyramid", fmt(pyramid.alpha_total)],
    ["Số alpha tối thiểu", fmt(pyramid.minimum_alphas)], ["Bắt đầu kỳ Pyramid", pyramid.period_start || "—"],
    ["Multiplier lớn nhất", fmt(pyramid.max_multiplier)], ["Multiplier trung bình", fmt(pyramid.average_multiplier)],
    ["Field trong catalog", fmt(catalog.field_concepts)], ["Phạm vi catalog", fmt(catalog.contexts)],
  ];

  return <div className="order-overview route-workspace">
    <WorkspaceHeading title="Tổng quan" description="Tiến độ chiến dịch Regular và công việc nghiên cứu cần xử lý."
      actions={<section className="overview-links" aria-label="Lối vào nghiên cứu">
        {canOpen("/generate") && <Link className="btn ghost" to="/generate">Alpha Lab</Link>}
        {canOpen("/memetic") && <Link className="btn ghost" to="/memetic">Memetic</Link>}
        {canOpen("/results") && <Link className="btn ghost" to="/results?source=all">Kho alpha chung</Link>}
        {regular && <Link className="btn" to={localHref}>Chiến dịch Regular</Link>}
      </section>} />
    {regular && <>
      <dl className="overview-metrics" aria-label="Tóm tắt chiến dịch">
        <div><dt>Ca đang chạy</dt><dd>{fmt(usable ? currentRows.filter(active).length : null)}</dd><small>Trong danh sách đã tải · {ctx.region}</small></div>
        <div><dt>Sim mới đã nhận</dt><dd>{fmt(progress?.budget.received)}{cap != null && <small> / {fmt(cap)}</small>}</dd><small>Ca đang theo dõi</small></div>
        <div><dt>Suất còn giữ</dt><dd className="warn">{fmt(held)}</dd><small>Ca đang theo dõi</small></div>
        <div><dt>BRAIN PASS</dt><dd className="ok">{fmt(pass)}</dd><small>Phễu ca đang theo dõi</small></div>
      </dl>
      <div className="overview-grid">
        <section className="overview-panel">
          <header className="overview-panel-head"><div><h2>Tiến độ mô phỏng</h2>
            {chosen && <p>Ca {chosen.id.slice(0, 8)} · {chosen.region} · {runStates[chosen.state] ?? chosen.state}</p>}</div>
            {chosen && <Link to={chosenHref}>Mở System Observer</Link>}
          </header>
          {progress
            ? <><p><strong>{fmt(progress.budget.received)}</strong> lượt nhận mới · <strong>{fmt(progress.budget.reused)}</strong> dùng lại</p>
              {cap && cap > 0 ? <progress aria-label="Sim mới đã nhận trong trần ca" max={cap} value={progress.budget.received} /> : null}
              <p className="overview-note">{phaseTime ? "Mốc dữ liệu " + phaseTime : "Chưa có mốc cập nhật."}
                {failedScope === marketKey && " · Không đọc được cập nhật mới."}</p></>
            : <p className="overview-note">{stateNote}</p>}
        </section>
        <section className="overview-panel">
          <header className="overview-panel-head"><h2>Cần xử lý</h2></header>
          {held != null && held > 0 && <p><Link to={chosenHref}>Xem {fmt(held)} suất đang giữ</Link></p>}
          {attention.length ? <ul>{attention.map(job => <li key={job.id}>{jobName(job)} · {job.error || job.message || "Cần kiểm tra"}</li>)}</ul>
            : <p className="overview-note">{jobsReady ? "Không có lỗi trong danh sách tác vụ gần đây."
              : "Chưa đọc được danh sách tác vụ gần đây."}</p>}
          {jobsReady && <p className="overview-note">{fmt(activeJobs.length)} tác vụ độc lập đang hoạt động</p>}
          <Link to="/ops-center">Mở Trung tâm tác vụ</Link>
        </section>
      </div>
      <section className="overview-panel">
        <header className="overview-panel-head"><h2>Ca đã lưu</h2><Link to={localHref}>Xem chiến dịch</Link></header>
        {currentRows.length ? <ReviewTableRegion caption="Bảng ca đã lưu"><table>
          <thead><tr><th scope="col">Mã ca</th><th scope="col">Phạm vi</th><th scope="col">Trạng thái</th><th scope="col">Sim mới</th></tr></thead>
          <tbody>{currentRows.slice(0, 8).map(item => {
            const href = observable(item) ? campaignLink({ region: item.region, campaign: item.id }) : campaignLink({ region: item.region });
            const received = progress && item.id === progress.campaign.id ? progress.budget.received : item.result?.budget.received;
            return <tr key={item.id}><td><Link to={href}>{item.id.slice(0, 8)}</Link></td>
              <td>{item.region}{item.preview?.settings.universe && " · " + item.preview.settings.universe}</td>
              <td>{runStates[item.state] ?? item.state}</td><td className="numeric">{fmt(received)}</td></tr>;
          })}</tbody>
        </table></ReviewTableRegion> : <p className="overview-note">{stateNote}</p>}
      </section>
    </>}
    <details className="overview-panel overview-account">
      <summary>Số liệu tài khoản và catalog</summary>
      <dl>{accountMetrics.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      <p className="overview-note">{overview.updated_at
        ? "Mốc tài khoản " + new Date(overview.updated_at * 1000).toLocaleString("vi-VN")
        : "Chưa có mốc tài khoản."} {Object.keys(overview.errors || {}).length > 0 && "Một số chỉ số chưa có dữ liệu."}</p>
      <div className="overview-links">{[["Danh mục dữ liệu", "/catalog"], ["AutoPilot", "/autopilot"],
        ["Mô phỏng", "/simulate"], ["My Alphas", "/my-alphas"]].filter(([, path]) => canOpen(path))
        .map(([label, path]) => <Link key={path} to={path}>{label}</Link>)}</div>
    </details>
    <footer className="overview-footer">
      <span>{online == null ? "Đang đọc kết nối ACE" : online ? "ACE đang kết nối" : "Không đọc được kết nối ACE"}</span>
      <button type="button" className="btn ghost" disabled={loading}
        onClick={() => { refresh(value => value + 1); void refreshJobs(); }}>{loading ? "Đang cập nhật…" : "Cập nhật"}</button>
    </footer>
  </div>;
}
