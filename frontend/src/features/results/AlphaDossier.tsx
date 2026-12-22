import { useEffect, useId, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../../lib/api";
import {
  assessRecheckAction, buildDossierUrl, buildPnlPolyline, formatCheckRow, formatMetricValue,
  sortObservations, summarizeSuperComponents, verifiedBrainUrl, visiblePerformancePhases,
  type AlphaKind, type DossierCheck, type DossierPhase, type Evidence, type MetricName,
  type PnlSeries, type QueueStatus, type RecheckDossier, type SuperComponents,
} from "./dossierModel.mjs";
import { watchlistPath } from "./WatchlistPanel";
import { ReviewTableRegion, useReviewTabStrip, WorkspaceHeading } from "../ReviewWorkspace";
import "./dossier.css";

type Props = { alphaRef: string; studyId?: string | null; onClose?: () => void; parentState?: unknown };
type Fields = Record<string, unknown>;
type Overview = {
  alpha_id: string | null;
  brain_url: string | null;
  kind: AlphaKind;
  expression?: string | null;
  selection?: string | null;
  combo?: string | null;
  profile?: Fields | null;
  sources?: unknown;
  simulation_phase?: string | null;
  updated_at?: string | null;
};
type Observation = {
  job?: string | null;
  observed_at: string;
  study_id?: string | number | null;
  arm_id?: string | number | null;
  arm?: string | null;
  attribution?: string | null;
  event?: string | null;
  metrics?: unknown;
  checks?: unknown;
  reason?: string | null;
};
type ComparisonPhase = {
  phase?: DossierPhase;
  overlap_days?: number | null;
  missing_reason?: string | null;
};
type ComparisonPhases = Partial<Record<DossierPhase, ComparisonPhase>> | ComparisonPhase[];
type QueueItem = {
  queue_id: string;
  requested_checks: string[];
  alpha_id: string;
  status: QueueStatus;
  attempts?: number | null;
  updated_at?: string | null;
  next_retry_at?: string | null;
};
export type Dossier = Omit<RecheckDossier, "overview" | "checks" | "watchlist"> & {
  overview: Overview;
  checks: DossierCheck[];
  watchlist?: (NonNullable<RecheckDossier["watchlist"]> & { watched?: boolean; note?: string | null }) | null;
  pnl_performance?: Parameters<typeof visiblePerformancePhases>[0];
  lineage?: Fields | null;
  parent_refs?: string[];
  observations?: Observation[];
  super_components?: SuperComponents | null;
  comparison?: Partial<Record<DossierPhase, ComparisonPhase>> & {
    phases?: ComparisonPhases;
    missing_reason?: string | null;
    ref?: string;
  };
};

const tabs = [
  ["overview", "Tổng quan"], ["performance", "PnL và hiệu năng"], ["checks", "Check BRAIN"],
  ["lineage", "Nguồn gốc"], ["history", "Lịch sử"], ["components", "Thành phần"],
] as const;
const metrics: [MetricName, string][] = [
  ["sharpe", "Sharpe"], ["fitness", "Fitness"], ["turnover", "Turnover"],
  ["returns", "Returns"], ["drawdown", "Drawdown"],
];
const queueLabels: Record<QueueStatus, string> = {
  queued: "Trong hàng đợi", running: "Đang chạy", waiting_auth: "Chờ xác thực",
  waiting_brain: "Chờ BRAIN", completed: "Hoàn tất", failed: "Lỗi",
  reserved: "Đã giữ chỗ", processing: "Đang xử lý", reconcile_required: "Cần đối soát", cancelled: "Đã hủy",
};
const evidenceLabels: Record<string, string> = {
  probe_terms: "Term từ probe", dataset: "Dataset", field: "Field", term_id: "Term ID",
  diffs: "Thay đổi", operator: "Toán tử", window: "Cửa sổ", param: "Tham số",
  selection_reason: "Lý do chọn", reject_reason: "Lý do loại",
  selection_origin: "Nguồn Selection", combo_origin: "Nguồn Combo",
};

function valueText(value: unknown): string {
  if (value == null || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function EvidenceDetails({ data }: { data: unknown }) {
  if (Array.isArray(data)) {
    return data.length ? <ul>{data.map((item, index) => <li key={index}><EvidenceDetails data={item} /></li>)}</ul> : <span>—</span>;
  }
  if (data && typeof data === "object") {
    const { before, after, ...rest } = data as Fields;
    const hasDiff = "before" in data && "after" in data;
    const entries = Object.entries(hasDiff ? rest : data);
    return <>
      {entries.length > 0 && <dl>{entries.map(([label, value]) => <div key={label}>
        <dt>{evidenceLabels[label] ?? label}</dt><dd><EvidenceDetails data={value} /></dd>
      </div>)}</dl>}
      {hasDiff && <p><code>{valueText(before)}</code> → <code>{valueText(after)}</code></p>}
      {!entries.length && !hasDiff && <span>—</span>}
    </>;
  }
  return <span>{valueText(data)}</span>;
}

function Formula({ label, value }: { label: string; value?: string | null }) {
  return <div><h3>{label}</h3><pre className="dossier-formula"><code>{value || "—"}</code></pre></div>;
}

function EvidenceLabel({ evidence }: { evidence: Evidence & { sourceLabel: string } }) {
  return <div className="dossier-evidence">
    <span className="dossier-status">{evidence.sourceLabel}</span>
    {evidence.observed_days != null && <span>{evidence.observed_days} ngày quan sát</span>}
    {(evidence.start || evidence.end) && <span>{evidence.start ?? "—"} → {evidence.end ?? "—"}</span>}
    {evidence.missing_reason && <span className="dossier-missing">{evidence.missing_reason}</span>}
  </div>;
}

function PnlChart({ series }: { series: PnlSeries & { sourceLabel: string } }) {
  const width = 320;
  const height = 100;
  const plot = buildPnlPolyline(series, width, height);
  const label = series.kind === "daily" ? "PnL hằng ngày" : "PnL tích lũy";
  const point = plot.coordinates.length === 1 ? plot.coordinates[0] : null;
  return <figure>
    <figcaption>{label}</figcaption>
    {plot.empty ? <p className="dossier-empty">{plot.missingReason ?? "Chưa có điểm PnL."}</p> :
      <svg className="dossier-plot" viewBox={`0 0 ${width} ${height}`} role="img"
        aria-label={`${label}, từ ${valueText(plot.min)} đến ${valueText(plot.max)}`}>
        {plot.zeroY !== null && <line className="dossier-zero-line" x1={0} x2={width} y1={plot.zeroY} y2={plot.zeroY} />}
        <polyline className="dossier-pnl-line" points={plot.points} />
        {point && <circle className="dossier-pnl-point" cx={point.x} cy={point.y} r={3} />}
      </svg>}
    <EvidenceLabel evidence={series} />
  </figure>;
}

function parentRefsFor(dossier?: Dossier | null): string[] {
  const refs = dossier?.lineage?.parent_refs ?? dossier?.parent_refs;
  return Array.isArray(refs) ? refs.filter((ref): ref is string => typeof ref === "string" && !!ref) : [];
}

function Lineage({ dossier, studyId, parentUrl, parentState }: {
  dossier: Dossier; studyId?: string | null; parentUrl?: (ref: string) => string; parentState?: unknown;
}) {
  const { overview, lineage } = dossier;
  const parents = parentRefsFor(dossier);
  const { parent_refs, ...details } = lineage ?? {};
  return <div className="dossier-lineage">
    {overview.kind === "SUPER" && <>
      <Formula label="Selection" value={overview.selection ?? dossier.super_components?.selection} />
      <Formula label="Combo" value={overview.combo ?? dossier.super_components?.combo} />
    </>}
    <h3>Alpha cha</h3>
    {parents.length ? <ul>{parents.map((ref, index) =>
      <li key={`${ref}:${index}`}><Link to={parentUrl ? parentUrl(ref) : buildDossierUrl(ref, studyId)} state={parentState}>{ref}</Link></li>
    )}</ul> : <p className="dossier-empty">Chưa có alpha cha trong hồ sơ.</p>}
    {Object.keys(details).length ? <EvidenceDetails data={details} /> :
      <p className="dossier-empty">Chưa có bằng chứng nguồn gốc bổ sung.</p>}
  </div>;
}

function History({ observations }: { observations: Observation[] }) {
  return observations.length ? <ol className="dossier-timeline">
    {sortObservations(observations).map((observation, index) => {
      const { study_id, arm_id, arm, attribution, event, observed_at, metrics, checks, reason } = observation;
      const context = [study_id != null ? `Study ${study_id}` : null, arm_id ?? arm].filter(value => value != null).join(" · ");
      return <li key={`${observed_at}:${index}`}>
        <div className="dossier-actions">
          <strong>{event || "Quan sát"}</strong>
          <time dateTime={observed_at}>{observed_at}</time>
          {attribution && <span className="dossier-status">{attribution}</span>}
          {study_id != null
            ? <Link to={`/evolution?study=${encodeURIComponent(String(study_id))}`}>{context}</Link>
            : context && <span>{context}</span>}
        </div>
        {metrics != null && <details><summary>Chỉ số</summary><EvidenceDetails data={metrics} /></details>}
        {checks != null && <details><summary>Checks</summary><EvidenceDetails data={checks} /></details>}
        {reason && <p>{reason}</p>}
        {observation.job && <p>Job 027 <code>{observation.job}</code></p>}
      </li>;
    })}
  </ol> : <p className="dossier-empty">Chưa có lịch sử quan sát.</p>;
}

export function AlphaDossier(props: Props) {
  return <DossierView key={JSON.stringify([props.alphaRef, props.studyId])} {...props} />;
}

export function SavedAlphaDossier({ alphaRef, data, parentUrl, parentState }: {
  alphaRef: string; data: Dossier; parentUrl: (ref: string) => string; parentState?: unknown;
}) {
  return <DossierView key={alphaRef} alphaRef={alphaRef} saved={data} parentUrl={parentUrl} parentState={parentState} />;
}

function DossierView({ alphaRef, studyId, onClose, saved, parentUrl, parentState }: Props & {
  saved?: Dossier; parentUrl?: (ref: string) => string;
}) {
  const id = useId();
  const path = `/heuristics/alphas/${encodeURIComponent(alphaRef)}`;
  const [tab, setTab] = useState<(typeof tabs)[number][0]>("overview");
  const tabStrip = useReviewTabStrip(tab);
  const [response, setResponse] = useState<{ dossier: Dossier; compareRef: string }>();
  const [compareSelection, setCompareSelection] = useState<string>();
  const [compareDraft, setCompareDraft] = useState<string>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [queue, setQueue] = useState<QueueItem[]>();
  const [queueError, setQueueError] = useState("");
  const [revision, refresh] = useState(0);
  const [watchOverride, setWatchOverride] = useState<boolean>();
  const [note, setNote] = useState<string>();
  const [busy, setBusy] = useState<"watch" | "recheck" | null>(null);
  const [actionError, setActionError] = useState("");
  const dossier = saved ?? response?.dossier;
  const compareRef = saved?.comparison?.ref ?? compareSelection ?? "";

  useEffect(() => {
    if (saved) return;
    let active = true;
    setLoading(true);
    setError("");
    const params = new URLSearchParams();
    if (studyId) params.set("study_id", studyId);
    if (compareRef) params.set("compare_to", compareRef);
    void api.get<Dossier>(params.size ? `${path}?${params}` : path).then(result => {
      if (!active) return;
      if (result.error) {
        if ([401, 403, 404].includes(result.httpStatus ?? 0)) setResponse(undefined);
        setError(result.error);
      }
      else {
        setResponse({ dossier: result, compareRef });
        setCompareSelection(selection => selection ?? parentRefsFor(result)[0] ?? "");
      }
      setLoading(false);
    });
    return () => { active = false; };
  }, [path, studyId, compareRef, revision, saved]);

  useEffect(() => {
    if (saved) return;
    let active = true;
    setQueueError("");
    void api.get<{ items?: QueueItem[]; queue?: QueueItem[] } | QueueItem[]>("/heuristics/recheck-queue").then(result => {
      if (!active) return;
      if (result.error) setQueueError(result.error);
      else setQueue(Array.isArray(result) ? result : result.items ?? result.queue ?? []);
    });
    return () => { active = false; };
  }, [revision, saved]);

  const watched = watchOverride ?? dossier?.watchlist?.watched ?? false;
  const currentNote = note ?? dossier?.watchlist?.note ?? "";
  const recheck = assessRecheckAction(dossier && { ...dossier, watchlist: dossier.watchlist ?? undefined }, queue);

  async function toggleWatch() {
    setBusy("watch");
    setActionError("");
    const result = watched ? await api.del(watchlistPath(alphaRef)) :
      await api.put(watchlistPath(alphaRef), currentNote ? { note: currentNote } : {});
    if (result.error) setActionError(result.error);
    else {
      setWatchOverride(!watched);
      if (watched) setNote("");
    }
    setBusy(null);
  }

  async function recheckCorrelation() {
    if (busy || loading || queueError || !queue || !recheck.eligible || recheck.activeQueueItems.length) return;
    setBusy("recheck");
    setActionError("");
    const result = await api.post<{ items: QueueItem[] }>(`${path}/recheck-correlation`);
    if (result.error) setActionError(result.error);
    else {
      const items = result.items ?? [];
      const ids = new Set(items.map(item => item.queue_id));
      setQueue(old => [...items, ...(old ?? []).filter(item => !ids.has(item.queue_id))]);
    }
    refresh(value => value + 1);
    setBusy(null);
  }

  const availableTabs = tabs.filter(([key]) => key !== "components" || dossier?.overview.kind === "SUPER");
  const brainUrl = verifiedBrainUrl(dossier?.overview);
  const comparison = saved || response?.compareRef === compareRef ? dossier?.comparison : undefined;
  const comparisonPhases = comparison?.phases ?? comparison;
  const components = summarizeSuperComponents(dossier?.super_components);
  const phases = visiblePerformancePhases(dossier?.pnl_performance);

  return <article className="alpha-dossier route-workspace">
    <WorkspaceHeading title={`Hồ sơ alpha ${alphaRef}`} actions={onClose &&
      <button type="button" className="btn ghost" onClick={onClose}>Đóng hồ sơ</button>} />
    {!saved && loading && <p role="status">Đang tải hồ sơ alpha…</p>}
    {error && <p role="alert">{error}</p>}
    {actionError && <p role="alert">{actionError}</p>}
    {dossier && <>
      <div ref={tabStrip} role="tablist" className="review-tabs" aria-label="Nội dung hồ sơ" onKeyDown={event => {
        const index = availableTabs.findIndex(([key]) => key === tab);
        const last = availableTabs.length - 1;
        const next = { ArrowLeft: index === 0 ? last : index - 1, ArrowRight: index === last ? 0 : index + 1, Home: 0, End: last }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        setTab(availableTabs[next][0]);
        event.currentTarget.querySelectorAll("button")[next]?.focus();
      }}>
        {availableTabs.map(([key, label]) => <button key={key} type="button" role="tab" id={`${id}-${key}`}
          className={`btn sm${tab === key ? " dossier-status" : ""}`} aria-selected={tab === key}
          aria-controls={`${id}-panel`} tabIndex={tab === key ? 0 : -1} onClick={() => setTab(key)}>{label}</button>)}
      </div>
      <section id={`${id}-panel`} role="tabpanel" aria-labelledby={`${id}-${tab}`} tabIndex={0} className="dossier-section">
        {tab === "overview" && <>
          <div className="dossier-actions">
            <span className="dossier-status">{dossier.overview.kind}</span>
            {brainUrl && <a href={brainUrl} target="_blank" rel="noreferrer">Mở {dossier.overview.alpha_id} trên BRAIN ↗</a>}
            {!saved && !watched && <label>Ghi chú (tùy chọn) <input value={currentNote} onChange={event => setNote(event.target.value)} disabled={!!busy} /></label>}
            {!saved && <button type="button" aria-pressed={watched} disabled={!!busy} onClick={() => void toggleWatch()}>
              {watched ? "Bỏ theo dõi" : "Theo dõi"}
            </button>}
          </div>
          {dossier.overview.kind === "SUPER" ? <>
            <Formula label="Selection" value={dossier.overview.selection} />
            <Formula label="Combo" value={dossier.overview.combo} />
          </> : <Formula label="Expression" value={dossier.overview.expression} />}
          <h3>Profile</h3><EvidenceDetails data={dossier.overview.profile} />
          <h3>Nguồn</h3><EvidenceDetails data={dossier.overview.sources} />
          <p>Pha mô phỏng {valueText(dossier.overview.simulation_phase)} · Cập nhật {valueText(dossier.overview.updated_at)}</p>
        </>}
        {tab === "performance" && <>
          {!saved && <form className="dossier-actions" onSubmit={event => {
            event.preventDefault();
            setCompareSelection((compareDraft ?? compareRef).trim());
            setCompareDraft(undefined);
          }}>
            <label>So sánh cùng profile <input placeholder="Mã hồ sơ alpha" value={compareDraft ?? compareRef}
              onChange={event => setCompareDraft(event.target.value)} /></label>
            <button type="submit">So sánh</button>
          </form>}
          <div className="dossier-phase-grid">
            {phases.map(phase => {
              const overlap = Array.isArray(comparisonPhases)
                ? comparisonPhases.find(entry => entry.phase === phase.phase)
                : comparisonPhases?.[phase.phase];
              return <section key={phase.phase} className="dossier-phase">
                <h3>{phase.label}</h3>
                {phase.pnl.length ? phase.pnl.map((series, index) => <PnlChart key={index} series={series} />) :
                  <p className="dossier-empty">Chưa có chuỗi PnL.</p>}
                <dl className="dossier-metrics">{metrics.map(([name, label]) => {
                  const measure = phase.metrics[name];
                  return <div key={name}><dt>{label}</dt><dd>
                    {formatMetricValue(measure)}
                    {measure && <EvidenceLabel evidence={measure} />}
                  </dd></div>;
                })}</dl>
                {compareRef && (saved || response?.compareRef === compareRef) && <p>
                  Ngày trùng nhau {valueText(overlap?.overlap_days)}
                  {(overlap?.missing_reason ?? comparison?.missing_reason) &&
                    <span className="dossier-missing">{overlap?.missing_reason ?? comparison?.missing_reason}</span>}
                  {!overlap && !comparison?.missing_reason && <span className="dossier-missing">Chưa có dữ liệu so sánh cho pha này.</span>}
                </p>}
              </section>;
            })}
          </div>
          {!phases.length && <p className="dossier-empty">Chưa có dữ liệu hiệu năng.</p>}
        </>}
        {tab === "checks" && <>
          {dossier.checks.length ? <ReviewTableRegion caption="Kiểm tra BRAIN"><table className="dossier-table">
            <thead><tr>{["Check", "Trạng thái", "Giá trị", "Giới hạn", "Nguồn", "Cập nhật"]
              .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
            <tbody>{dossier.checks.map((check, index) => {
              const row = formatCheckRow(check);
              return <tr key={`${row.name}:${index}`}>
                <th scope="row">{row.name}</th>
                <td><span className={`dossier-status ${row.tone}`} title={row.label}>{row.status}</span></td>
                <td>{row.valueText}</td><td>{valueText(row.threshold)}</td>
                <td>{valueText(row.source)}</td><td>{valueText(row.updated_at)}</td>
              </tr>;
            })}</tbody>
          </table></ReviewTableRegion> : <p className="dossier-empty">Chưa có check BRAIN.</p>}
          {!saved && <><button type="button" disabled={!!busy || !!queueError || !queue || loading || !recheck.eligible || !!recheck.activeQueueItems.length}
            onClick={() => void recheckCorrelation()}>Recheck correlation</button>
          {recheck.reason && <p className="dossier-missing">
            {recheck.reason.message} {recheck.reason.checks.join(", ")}
          </p>}
          {recheck.activeQueueItems.map(item => <p role="status" key={item.queue_id}>
            {item.requested_checks?.join(", ")} · <code>{item.queue_id}</code> · {queueLabels[item.status]}
          </p>)}
          <h3>Hàng đợi recheck của tài khoản</h3>
          <button type="button" disabled={!!busy || loading} onClick={() => refresh(value => value + 1)}>Cập nhật trạng thái</button>
          {queueError ? <p role="alert">{queueError}</p> : !queue ? <p role="status">Đang tải hàng đợi…</p> :
            queue.length ? <div className="dossier-scroll" role="region" aria-label="Hàng đợi kiểm tra" tabIndex={0}><table className="dossier-table">
              <thead><tr>{["Alpha ID", "ID yêu cầu", "Kiểm tra", "Trạng thái", "Số lần thử", "Cập nhật", "Thử lại vào"]
                .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
              <tbody>{queue.map(item => <tr key={item.queue_id}>
                <td>{item.alpha_id}</td><td>{item.queue_id}</td><td>{item.requested_checks?.join(", ")}</td>
                <td>{queueLabels[item.status] ?? item.status}</td><td>{valueText(item.attempts)}</td>
                <td>{valueText(item.updated_at)}</td><td>{valueText(item.next_retry_at)}</td>
              </tr>)}</tbody>
            </table></div> : <p className="dossier-empty">Hàng đợi trống.</p>}</>}
        </>}
        {tab === "lineage" && <Lineage dossier={dossier} studyId={studyId} parentUrl={parentUrl} parentState={parentState} />}
        {tab === "history" && <History observations={dossier.observations ?? []} />}
        {tab === "components" && (components ? <>
          <Formula label="Selection" value={components.selection} /><Formula label="Combo" value={components.combo} />
          <div className="dossier-evidence">
            <span className={`dossier-status ${components.state === "verified" ? "pass" : "warning"}`}>{components.label}</span>
            <span>{components.countText}</span>
          </div>
          {components.warning && <p className="dossier-missing">{components.warning}</p>}
          <h3>Alpha ID đã xác minh</h3>
          {components.verified_ids.length ? <ul>{components.verified_ids.map(ref => <li key={ref}><code>{ref}</code></li>)}</ul> :
            <p className="dossier-empty">Chưa có Alpha ID đã xác minh.</p>}
        </> : <span className="dossier-status unmeasured">Thiếu bằng chứng</span>)}
      </section>
    </>}
  </article>;
}
