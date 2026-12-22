import { useState } from "react";
import {useResearch} from "../../lib/store";
import { api } from "../../lib/api";

type Child = { request?: { regular: string; settings: Record<string, string | number> }; ordinal: number; simulation?: string; status: string; alpha?: string; detail?: string; unresolved: number };
type Batch = { item?: string; parent?: string; status: string; detail?: string; observed: string[]; children: Child[] };

export function SimulationReceipts({ job, cacheOnly }: { job: string; cacheOnly:boolean }) {
  const {accountKey}=useResearch();
  const [rows, setRows] = useState<Batch[]>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function lookup(remote=false) {
    if (remote && (cacheOnly || !accountKey)) return;
    setBusy(true);
    const data = remote ? await api.post<{batches:Batch[]}>("/simulate/jobs/"+encodeURIComponent(job)+"/reconcile",{account:accountKey}) :
      await api.get<{ batches: Batch[] }>("/simulate/jobs/" + encodeURIComponent(job) + "/receipts");
    setBusy(false);
    setError(data.error || "");
    setRows(data.batches);
  }
  return <details>
    <summary>Biên nhận · {job}</summary>
    <button type="button" className="btn ghost sm" disabled={busy} onClick={() => void lookup()}>Đọc biên nhận đã lưu</button>
    {rows?.some(r=>r.parent && r.children.some(c=>c.unresolved)) && <button type="button" className="btn sm"
      disabled={busy||cacheOnly} onClick={()=>void lookup(true)}>Đối soát ID đã lưu · chỉ GET BRAIN</button>}
    {error && <p role="alert">{error}</p>}
    {rows && !rows.length && <p>Chưa có biên nhận lưu cho ca này.</p>}
    {rows?.map((b, i) => <div key={i}>
      <b>Lô {i + 1} {b.item && "· " + b.item.slice(0, 8)} · {b.parent || "chưa có ID"} · {b.status}</b> {b.detail}
      {b.children.some(c => c.unresolved) && <p role="status">Còn mục chưa đối soát. Đã khóa gửi lại.</p>}
      {!!b.observed.length && !b.children.some(c => c.simulation) && <p>ID chưa ghép được · {b.observed.join(", ")}</p>}
      <ol>{b.children.map(c => <li key={c.ordinal}>
        {c.simulation || "chưa có ID"} · {c.status} {c.alpha} {c.detail}
        {c.request && <details><summary style={{ overflowWrap: "anywhere" }}>{c.request.regular}</summary>
          <code style={{ overflowWrap: "anywhere" }}>{JSON.stringify(c.request.settings)}</code>
        </details>}
      </li>)}</ol>
    </div>)}
  </details>;
}
