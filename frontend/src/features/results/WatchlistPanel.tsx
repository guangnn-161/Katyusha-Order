import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../../lib/api";
import { ReviewTableRegion, WorkspaceHeading } from "../ReviewWorkspace";
import {
  buildDossierUrl, WATCHLIST_FILTERS,
  type AlphaKind, type WatchlistItem, type WatchlistStatus,
} from "./dossierModel.mjs";
import "./dossier.css";

type WatchedAlpha = WatchlistItem & { note?: string | null };
type WatchlistFilters = { status: WatchlistStatus; kind: AlphaKind | ""; q: string };

export const watchlistPath = (ref: string) => `/heuristics/watchlist/${encodeURIComponent(ref)}`;

export async function getWatchlist(filters: WatchlistFilters = { status: "all", kind: "", q: "" }) {
  const params = new URLSearchParams(filters);
  const result = await api.get<{ items?: WatchedAlpha[] } | WatchedAlpha[]>(`/heuristics/watchlist?${params}`);
  return { items: (Array.isArray(result) ? result : result.items ?? []).filter(item => item.watched !== false), error: result.error };
}

const statusTone = { pending: "pending", corr_only: "warning", fail: "fail", pass: "pass" };

export function WatchlistPanel({ initialStatus = "all", dossierState }: {
  initialStatus?: WatchlistStatus; dossierState?: unknown;
}) {
  const [status, setStatus] = useState(initialStatus);
  const [kind, setKind] = useState<AlphaKind | "">("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<WatchedAlpha[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [mutationError, setMutationError] = useState("");
  const [busyRef, setBusyRef] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setLoadError("");
    void getWatchlist({ status, kind, q: query }).then(result => {
      if (!active) return;
      setItems(result.items);
      setLoadError(result.error ?? "");
      setLoading(false);
    });
    return () => { active = false; };
  }, [status, kind, query]);

  async function update(ref: string, note: string | null) {
    if (busyRef !== null) return;
    setBusyRef(ref);
    setMutationError("");
    const result = note === null
      ? await api.del(watchlistPath(ref))
      : await api.put(watchlistPath(ref), { note });
    if (result.error) setMutationError(result.error);
    else setItems(current => current.flatMap(item => {
      if (item.dossier_key !== ref) return [item];
      return note === null ? [] : [{ ...item, note }];
    }));
    setBusyRef(null);
  }

  return <section className="alpha-watchlist dossier-section">
    <WorkspaceHeading title="Alpha đang theo dõi" />
    <form className="watchlist-filters" onSubmit={event => { event.preventDefault(); setQuery(search.trim()); }}>
      <label>Trạng thái <select value={status} disabled={busyRef !== null} onChange={event => setStatus(event.target.value as WatchlistStatus)}>
        {WATCHLIST_FILTERS.map(filter => <option key={filter.value} value={filter.value}>{filter.label}</option>)}
      </select></label>
      <label>Loại <select value={kind} disabled={busyRef !== null} onChange={event => setKind(event.target.value as AlphaKind | "")}>
        <option value="">Tất cả</option><option value="REGULAR">Regular</option><option value="SUPER">SuperAlpha</option>
      </select></label>
      <label>Từ khóa <input type="search" value={search} onChange={event => setSearch(event.target.value)} /></label>
      <button type="submit" disabled={busyRef !== null}>Tìm</button>
    </form>
    {loading && <p role="status">Đang tải danh sách theo dõi…</p>}
    {loadError && <p role="alert">{loadError}</p>}
    {mutationError && <p role="alert">{mutationError}</p>}
    {!loading && !loadError && (items.length ? <ReviewTableRegion caption="Alpha đang theo dõi"><table className="watchlist-table">
      <thead><tr>{["Hồ sơ", "Loại", "Trạng thái", "Bắt đầu theo dõi", "Đổi trạng thái", "Ghi chú", "Thao tác"]
        .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{items.map(item => <tr key={item.dossier_key}>
        <td><code>{item.dossier_key}</code></td>
        <td>{item.kind}</td>
        <td><span className={`dossier-status ${statusTone[item.status]}`}>
          {WATCHLIST_FILTERS.find(filter => filter.value === item.status)?.label ?? item.status}
        </span></td>
        <td>{item.pinned_at ?? "—"}</td><td>{item.status_changed_at ?? "—"}</td>
        <td><form className="watchlist-actions" onSubmit={event => {
          event.preventDefault();
          const note = new FormData(event.currentTarget).get("note");
          if (typeof note === "string") void update(item.dossier_key, note);
        }}>
          <input key={item.note ?? ""} name="note" aria-label={`Ghi chú cho ${item.dossier_key}`}
            defaultValue={item.note ?? ""} disabled={busyRef === item.dossier_key} />
          <button disabled={busyRef !== null}>Lưu</button>
        </form></td>
        <td><div className="watchlist-actions">
          <Link to={buildDossierUrl(item.dossier_key)} state={dossierState}>Mở hồ sơ</Link>
          <button type="button" disabled={busyRef !== null} onClick={() => void update(item.dossier_key, null)}>Bỏ theo dõi</button>
        </div></td>
      </tr>)}</tbody>
    </table></ReviewTableRegion> : <p className="dossier-empty">Chưa có alpha khớp bộ lọc.</p>)}
  </section>;
}
