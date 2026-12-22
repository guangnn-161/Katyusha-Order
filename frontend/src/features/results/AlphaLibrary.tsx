import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch } from "../../lib/store";
import { ReviewTableRegion, WorkspaceHeading } from "../ReviewWorkspace";
import { TransferToCampaign } from "../ops_center/campaigns/TransferToCampaign";
import { dossierLink, type DossierRef } from "../ops_center/campaigns/links";
import {
  buildDossierUrl, libraryQuery, libraryUrl, LIBRARY_PAGE_SIZE, readLibraryBookmark, verifiedBrainUrl,
  type LibraryFilters,
} from "./dossierModel.mjs";
import { getWatchlist, watchlistPath } from "./WatchlistPanel";
import "./alpha-library.css";

const sources: Record<string, string> = {
  memetic_legacy: "Memetic cũ", memetic_neworder: "Memetic Neworder", memetic: "Memetic",
  simulation: "Simulation Regular", transfer: "Transfer", autopilot: "AutoPilot",
  robustness: "Robustness", evolution: "Evolution Regular", super: "SuperAlpha",
  "super-adaptive": "Adaptive SuperAlpha", heuristics: "Heuristics", campaign: "Chiến dịch Regular",
};
const statusLabels: Record<string, string> = {
  pass: "BRAIN PASS", fail: "FAIL", warning: "Cảnh báo (WARNING)", corr_only: "Chờ corr",
  pending: "Đang chờ kiểm tra", unverified: "Thiếu bằng chứng",
};
const statusTones: Record<string, string> = { pass: "ok", fail: "error", warning: "warn", corr_only: "info", pending: "info" };

type Observation = { source: string; status: string; run_id: string | null; phase: string | null; date?: string | null };
type Alpha = {
  alpha_id: string | null; alpha_url: string | null; alpha_type: string; sources: string[];
  dossier_key?: string | null; campaign_dossier?: DossierRef | null;
  region: string; universe: string; delay: number | null; date: string;
  expression: string; selection: string; combo: string; status: string; check_status?: string;
  records: Observation[]; sharpe: number | null; fitness: number | null; turnover: number | null;
  self_corr: number | null; prod_corr: number | null;
};
type Page = { items: Alpha[]; total: number; next_offset: number | null };

const fields: { key: keyof LibraryFilters; label: string; type?: string; maxLength?: number; options?: Record<string, string> }[] = [
  { key: "q", label: "ID hoặc công thức", type: "search", maxLength: 256 },
  { key: "source", label: "Nguồn", options: sources },
  { key: "kind", label: "Loại", options: { REGULAR: "Regular", SUPER: "SuperAlpha" } },
  { key: "region", label: "Region", maxLength: 24 },
  { key: "universe", label: "Universe", maxLength: 48 },
  { key: "delay", label: "Delay", options: { "0": "D0", "1": "D1" } },
  { key: "date_from", label: "Từ ngày", type: "date" },
  { key: "date_to", label: "Đến ngày", type: "date" },
  { key: "status", label: "Trạng thái", options: statusLabels },
];

const display = (value: number | null) => value == null ? "—" : value.toFixed(3);

async function readLibrary(params: URLSearchParams, account: string, signal: AbortSignal) {
  const response = await fetch("/api/memetic/library?" + params, {
    cache: "no-store", signal, headers: { "X-ACE-Library-Account": account },
  });
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new CustomEvent("ace-session-required"));
    const body = await response.json().catch(() => ({}));
    throw new Error(body.message || body.error || "Không đọc được kho alpha.");
  }
  return response;
}

function ExportDialog({ filters, total, error, exporting, close, download }: {
  filters: LibraryFilters; total: number; error: string; exporting: boolean;
  close: () => void; download: (format: "csv" | "json") => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  useLayoutEffect(() => {
    const element = dialog.current;
    const opener = document.activeElement;
    element?.showModal();
    return () => {
      element?.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);
  const applied = fields.filter(({ key }) => filters[key]);
  return <dialog ref={dialog} className="review-dialog library-export" aria-labelledby={title}
    onCancel={event => { event.preventDefault(); if (!exporting) close(); }}>
    <h2 id={title}>Xuất kho alpha</h2>
    <div className="review-dialog-body">
      <p><strong>{total.toLocaleString("vi-VN")} alpha</strong> khớp trong tài khoản hiện tại. Tệp gồm mọi trang theo bộ lọc dưới đây.</p>
      {applied.length ? <dl className="library-scope">{applied.map(({ key, label, options }) =>
        <div key={key}><dt>{label}</dt><dd>{options?.[filters[key]] ?? filters[key]}</dd></div>
      )}</dl> : <p>Tất cả nguồn, thị trường và trạng thái được phép.</p>}
      <p className="library-note">Kho sẽ kiểm lại quyền lúc tải. JSON giữ nguyên công thức và giá trị thiếu.</p>
      {exporting && <p role="status">Đang chuẩn bị tệp…</p>}
      {error && <p role="alert">{error}</p>}
    </div>
    <footer className="workspace-actions">
      <button type="button" className="btn ghost" autoFocus onClick={close} disabled={exporting}>Đóng</button>
      <button type="button" className="btn ghost" onClick={() => download("csv")} disabled={exporting}>Tải CSV</button>
      <button type="button" className="btn" onClick={() => download("json")} disabled={exporting}>Tải JSON</button>
    </footer>
  </dialog>;
}

export function AlphaLibrary({ scope, account }: { scope: string; account: string }) {
  const location = useLocation();
  return <LibraryPage key={scope + location.search} search={location.search} scope={scope} account={account} />;
}

function LibraryPage({ search, scope, account }: { search: string; scope: string; account: string }) {
  const R = useResearch();
  const navigate = useNavigate();
  const { filters, offset } = readLibraryBookmark(search);
  const [form, setForm] = useState(filters);
  const [revision, refresh] = useState(0);
  const [page, setPage] = useState<Page>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [formError, setFormError] = useState("");
  const [preview, setPreview] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");
  const [watched, setWatched] = useState<Set<string>>();
  const [pinBusy, setPinBusy] = useState<string | null>(null);
  const [pinError, setPinError] = useState("");
  const exportRequest = useRef<AbortController>();
  const formId = useId();
  const back = libraryUrl(filters, offset);
  const navState = { libraryScope: scope, libraryReturn: back };
  const query = libraryQuery(filters).toString();
  const dirty = libraryQuery(form).toString() !== query;

  useEffect(() => {
    let active = true;
    void getWatchlist().then(result => {
      if (!active) return;
      if (result.error) setPinError(result.error);
      else setWatched(new Set(result.items.map(item => item.dossier_key)));
    });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setPage(undefined);
    setError("");
    const params = new URLSearchParams(query);
    params.set("offset", String(offset));
    void readLibrary(params, account, controller.signal)
      .then(response => response.json() as Promise<Page>)
      .then(result => {
        if (controller.signal.aborted) return;
        if (offset > 0 && offset >= result.total) {
          const last = Math.floor(Math.max(0, result.total - 1) / LIBRARY_PAGE_SIZE) * LIBRARY_PAGE_SIZE;
          navigate(libraryUrl(readLibraryBookmark(search).filters, last), {
            replace: true, state: { libraryScope: scope },
          });
          return;
        }
        setPage(result);
      })
      .catch(problem => { if (!controller.signal.aborted) setError(problem.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [account, navigate, offset, query, revision, scope, search]);

  useEffect(() => () => exportRequest.current?.abort(), []);

  function apply(value: LibraryFilters) {
    if (value.date_from && value.date_to && value.date_from > value.date_to) {
      setFormError("Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.");
      return;
    }
    setFormError("");
    const destination = libraryUrl(value);
    if (destination === back) refresh(n => n + 1);
    else navigate(destination, { state: { libraryScope: scope } });
  }

  async function toggleWatch(key: string) {
    if (!watched || pinBusy) return;
    const pinned = watched.has(key);
    setPinBusy(key);
    setPinError("");
    const result = pinned ? await api.del(watchlistPath(key)) : await api.put(watchlistPath(key));
    if (result.error) setPinError(result.error);
    else setWatched(current => {
      const next = new Set(current);
      if (pinned) next.delete(key);
      else next.add(key);
      return next;
    });
    setPinBusy(null);
  }

  async function download(format: "csv" | "json") {
    if (!page?.total || exportRequest.current) return;
    const controller = new AbortController();
    exportRequest.current = controller;
    setExporting(true);
    setExportError("");
    const params = new URLSearchParams(query);
    params.set("format", format);
    try {
      const response = await readLibrary(params, account, controller.signal);
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = "katyusha-alphas." + format;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (problem) {
      if (!controller.signal.aborted) setExportError(problem instanceof Error ? problem.message : "Không tải được kho alpha.");
    } finally {
      exportRequest.current = undefined;
      if (!controller.signal.aborted) setExporting(false);
    }
  }

  return <div className="alpha-library review-workspace route-workspace">
    <WorkspaceHeading title="Kho alpha chung" description="Alpha đã lưu từ Memetic và Katyusha của tài khoản hiện tại."
      actions={<nav className="workspace-actions" aria-label="Màn hình kết quả">
        <Link to="/results?source=memetic">Memetic Regular</Link><Link to="/results">Phân tích Katyusha</Link>
      </nav>} />
    <section className="library-panel" aria-label="Bộ lọc kho alpha">
      <form onSubmit={event => { event.preventDefault(); apply(form); }}>
        <div className="library-filters">
          {fields.map(({ key, label, type, maxLength, options }) => {
            const id = formId + key;
            const change = (value: string) => { setForm(previous => ({ ...previous, [key]: value })); setFormError(""); };
            return <div className="library-field" key={key}>
              <label htmlFor={id}>{label}</label>
              {options ? <select id={id} value={form[key]} onChange={event => change(event.target.value)}>
                <option value="">Tất cả</option>
                {Object.entries(options).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
              </select> : <input id={id} type={type ?? "text"} maxLength={maxLength}
                value={form[key]} onChange={event => change(event.target.value)} />}
            </div>;
          })}
        </div>
        <div className="library-actions">
          <button type="submit" className="btn">Áp dụng bộ lọc</button>
          <button type="button" onClick={() => { const empty = readLibraryBookmark("").filters; setForm(empty); apply(empty); }}>Xóa lọc</button>
          <button type="button" disabled={!page?.total || dirty} onClick={() => { setExportError(""); setPreview(true); }}>Xem phạm vi xuất</button>
        </div>
      </form>
      {dirty && <p className="library-note">Áp dụng thay đổi để cập nhật danh sách và phạm vi xuất.</p>}
      {loading && <p role="status">Đang đọc kho alpha…</p>}
      {(formError || error) && <p role="alert">{formError || error}</p>}
      {pinError && <p role="alert">{pinError}</p>}
    </section>
    {page && <section className="library-panel" aria-label="Kết quả đã lọc">
      <h2>{page.total.toLocaleString("vi-VN")} alpha trong phạm vi lọc</h2>
      {!page.items.length ? <p>Chưa có alpha trong phạm vi này.</p> : <>
        <ReviewTableRegion caption="Danh sách alpha"><table className="library-table">
          <thead><tr>{["Alpha ID", "Loại", "Nguồn", "Thị trường", "Sharpe", "Fitness", "Turnover",
            "Self Corr", "Prod Corr", "Trạng thái", "Công thức", "Thao tác"].map(label =>
            <th scope="col" key={label}>{label}</th>)}</tr></thead>
          <tbody>{page.items.map(row => {
            const key = row.dossier_key || row.alpha_id || "";
            const pinned = watched?.has(key) ?? false;
            const status = row.check_status || row.status;
            const brain = verifiedBrainUrl({ alpha_id: row.alpha_id, brain_url: row.alpha_url });
            return <tr key={key}>
              <th scope="row">{row.alpha_id && brain
                ? <a href={brain} target="_blank" rel="noreferrer">{row.alpha_id}</a>
                : row.alpha_id || <small>Chưa có ID BRAIN</small>}</th>
              <td>{row.alpha_type}</td><td>{row.sources.map(source => sources[source] || source).join(" · ")}</td>
              <td>{[row.region, row.universe, row.delay != null ? "D" + row.delay : null].filter(Boolean).join(" · ")}</td>
              <td className="numeric">{display(row.sharpe)}</td><td className="numeric">{display(row.fitness)}</td>
              <td className="numeric">{display(row.turnover)}</td><td className="numeric">{display(row.self_corr)}</td>
              <td className="numeric">{display(row.prod_corr)}</td>
              <td><details><summary><span className="review-badge" data-tone={statusTones[status]}>
                {statusLabels[status] || status || "Thiếu bằng chứng"}
              </span></summary>
                {row.records.map((record, index) => <p key={index}>
                  {[sources[record.source] || record.source, statusLabels[record.status] || record.status,
                    record.phase, record.date?.slice(0, 10), record.run_id].filter(Boolean).join(" · ")}
                </p>)}
              </details></td>
              <td><details><summary>{row.alpha_type === "SUPER" ? "Selection và Combo" : "Xem công thức"}</summary>
                <code>{row.alpha_type === "SUPER" ? [row.selection, row.combo].filter(Boolean).join("\n") || row.expression : row.expression}</code>
              </details></td>
              <td><div className="library-row-actions">
                {row.campaign_dossier ? <Link to={dossierLink(row.campaign_dossier)} state={navState}>Chi tiết chiến dịch</Link>
                  : key && <Link to={buildDossierUrl(key)} state={navState}>Chi tiết alpha</Link>}
                {row.alpha_type === "REGULAR" && row.delay != null && row.region && row.universe && row.expression &&
                  <TransferToCampaign account={account}
                    market={{ region: row.region, universe: row.universe, delay: row.delay, instrument: R.ctx.instrument }}
                    source={{ kind: "LIBRARY", expressions: [row.expression] }} />}
                <button type="button" aria-pressed={pinned} disabled={!key || !watched || pinBusy !== null || key.startsWith("campaign:")}
                  aria-label={`Theo dõi ${key}`} onClick={() => void toggleWatch(key)}>{pinned ? "Đang theo dõi" : "Theo dõi"}</button>
              </div></td>
            </tr>;
          })}</tbody>
        </table></ReviewTableRegion>
        <div className="library-actions" aria-label="Phân trang">
          <button type="button" disabled={offset === 0} onClick={() =>
            navigate(libraryUrl(filters, Math.max(0, offset - LIBRARY_PAGE_SIZE)), { state: { libraryScope: scope } })}>Trang trước</button>
          <span>{offset + 1}–{offset + page.items.length} / {page.total}</span>
          <button type="button" disabled={page.next_offset == null} onClick={() =>
            page.next_offset != null && navigate(libraryUrl(filters, page.next_offset), { state: { libraryScope: scope } })}>Trang sau</button>
        </div>
      </>}
    </section>}
    {preview && page && <ExportDialog filters={filters} total={page.total} error={exportError} exporting={exporting}
      close={() => setPreview(false)} download={format => void download(format)} />}
  </div>;
}
