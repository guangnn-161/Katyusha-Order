import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useToast } from "../../lib/toast";
import { useResearch } from "../../lib/store";
import { WorkspaceHeading } from "../ReviewWorkspace";
import type { LabInput } from "../generate/researchDraft";
import "../generate/researchWorkspace.css";

interface Prompt { id: number; name: string; scope: string; category: string; region: string; body: string; created_at: number; datasets: string[]; }

// The Prompt Library holds reusable prompts saved from the Research Lab and Strategy Atlas —
// the raw hypotheses/strategy with a nice name and an id. Open one in Generation, where you can
// auto-rewrite it into a full master prompt on demand.
export function PromptLibrary() {
  const R = useResearch();
  const { toast, toastErr } = useToast();
  const nav = useNavigate();
  const [prompts, setPrompts] = useState<Prompt[]>([]);
  const [sel, setSel] = useState<Prompt | null>(null);
  const [q, setQ] = useState("");
  const [group, setGroup] = useState("");
  const [draft,setDraft]=useState(""); const [revisions,setRevisions]=useState<any[]>([]);
  const [intel,setIntel]=useState<any>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  async function exportAll() {
    const d = await api.get<any>("/generate/export");
    if (d.error) return toastErr(d.error);
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(d, null, 2)], { type: "application/json" }));
    a.download = `ace_studio_export_${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(a); a.click(); a.remove();
    toast(`Exported ${d.prompts?.length || 0} prompt(s) + ${d.research_sessions?.length || 0} session(s).`, "ok");
  }
  async function importFile(f: File) {
    let payload: any;
    try { payload = JSON.parse(await f.text()); } catch { return toast("That isn't a valid export file.", "warn"); }
    const r = await api.post<any>("/generate/import", payload);
    if (r.error) return toastErr(r.error);
    toast(`Imported ${r.prompts_added} new prompt(s), ${r.sessions_added} session(s).`, "ok");
    load();
  }

  const load = () => api.get<{ prompts: Prompt[] }>("/generate/prompts").then((d) => {
    setPrompts(d.prompts || []);
    setSel((cur) => cur ? (d.prompts || []).find((p) => p.id === cur.id) || null : (d.prompts?.[0] || null));
  });
  useEffect(() => { load(); }, []);
  useEffect(()=>{if(sel&&draft==="")setDraft(sel.body)},[sel?.id]);

  const groups = [...new Set(prompts.map(prompt => prompt.scope).filter(Boolean))].sort();
  const view = useMemo(() => prompts.filter((p) => (!group || p.scope === group) &&
    [p.name, p.category, p.body, ...(p.datasets ?? [])].join(" ").toLowerCase().includes(q.trim().toLowerCase())), [prompts, group, q]);

  async function del(p: Prompt) {
    if (!confirm(`Delete prompt “${p.name}”?`)) return;
    const d = await api.post(`/generate/prompts/${p.id}/delete`);
    if (d.error) return toastErr(d.error);
    setSel(null); toast("Deleted."); load();
  }
  async function openPrompt(p:Prompt){
    setSel(p);setDraft(p.body);
    const [d,i]=await Promise.all([api.get<any>(`/generate/prompts/${p.id}/revisions`),api.get<any>(`/generate/prompts/${p.id}/intelligence`)]);
    setRevisions(d.revisions||[]);setIntel(i.error?null:i);
  }
  async function saveRevision(){if(!sel)return;const d=await api.post<any>(`/generate/prompts/${sel.id}/revisions`,{body:draft,protocol:{scope:sel.scope,category:sel.category,region:sel.region,datasets:sel.datasets}});if(d.error)return toastErr(d.error);toast(`Saved revision ${d.revision}.`,`ok`);load();openPrompt({...sel,body:draft})}

  return (
    <div className="dx-split prompts-page route-workspace">
      <WorkspaceHeading title="Prompt Library" description="Tìm chỉ dẫn đã lưu, đọc lịch sử sửa đổi và mở nội dung đang xem trong Alpha Lab." />
      <div className="panel" style={{ padding: 14 }}>
        <div className="dx-head"><b>Prompts</b><span className="mut">{prompts.length}</span>
          <button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={load}>Refresh</button>
          <button className="btn ghost sm" onClick={exportAll} title="Download all prompts + research sessions">Export</button>
          <button className="btn ghost sm" onClick={() => fileRef.current?.click()} title="Import a bundle">Import</button>
          <input ref={fileRef} type="file" accept="application/json" style={{ display: "none" }}
            onChange={(e) => { const f = e.target.files?.[0]; if (f) importFile(f); e.currentTarget.value = ""; }} /></div>
        <div className="workspace-controls research-filters">
          <input aria-label="Tìm chỉ dẫn" placeholder="Tên, nội dung hoặc dataset" value={q} onChange={(e) => setQ(e.target.value)} />
          <select aria-label="Nhóm chỉ dẫn" value={group} onChange={e => setGroup(e.target.value)}>
            <option value="">Mọi nhóm</option>{groups.map(name => <option key={name}>{name}</option>)}
          </select>
        </div>
        <div className="panel-scroll">
          {!view.length ? <div className="empty">{prompts.length ? "Không có chỉ dẫn khớp bộ lọc." : "Chưa có chỉ dẫn đã lưu."}</div> :
            view.map((p) => (
              <button type="button" key={p.id} className="prompt-choice" aria-pressed={sel?.id === p.id}
                onClick={() => openPrompt(p)}>
                <strong>{p.name} <span className="mut">#{p.id}</span></strong>
                <span className="mut">
                  <span className="badge info">{p.scope}</span>
                  {p.category ? " " + p.category : ""} {p.region ? "· " + p.region : ""}
                </span>
                {p.datasets?.length ? <span className="dx-filters wrap">
                  {p.datasets.slice(0, 6).map((d) => <span key={d} className="chip"><code>{d}</code></span>)}
                  {p.datasets.length > 6 ? <span className="mut">+{p.datasets.length - 6}</span> : null}
                </span> : null}
              </button>))}
        </div>
      </div>

      <div className="panel" style={{ padding: 14 }}>
        <div className="dx-head"><b>{sel ? sel.name : "Prompt"}</b>
          {sel ? <span className="mut">#{sel.id}</span> : null}
          {sel ? <>
            <button className="btn sm" style={{ marginLeft: "auto" }}
              onClick={() => nav("/generate", { state: { labInput: {
                account: R.accountKey, market: R.ctx, source: "Prompt Library · " + sel.name,
                prompt: draft, datasets: sel.datasets,
              } satisfies LabInput } })}>Mở trong Alpha Lab</button>
            <button className="btn ghost sm" onClick={() => { navigator.clipboard?.writeText(sel.body); toast("Copied."); }}>Copy</button>
            <button className="btn ghost sm" disabled={draft===sel.body} onClick={saveRevision}>Save revision</button>
            <button className="btn danger sm" onClick={() => del(sel)}>Delete</button>
          </> : null}
        </div>
        {sel?.datasets?.length ? <div className="dx-filters wrap" style={{ marginBottom: 8 }}>
          <span className="mut" style={{ fontSize: "var(--text-label)" }}>Datasets to fetch:</span>
          {sel.datasets.map((d) => <span key={d} className="chip" style={{ fontSize: "var(--text-label)" }}><code>{d}</code></span>)}
        </div> : null}
        <div className="panel-scroll">
          {!sel ? <div className="empty">Select a prompt to view it. Prompts carry their dataset knowledge, so opening one in Alpha Lab restores which data to fetch — for single- or multi-field alphas alike.</div> :
            <><textarea aria-label="Prompt body" value={draft} onChange={e=>setDraft(e.target.value)} rows={9} /><div className="dx-filters wrap"><b>History</b>{revisions.map(r=><button className="btn ghost sm" key={r.id} onClick={()=>setDraft(r.body)}>v{r.revision} · {new Date(r.created_at*1000).toLocaleDateString()}</button>)}</div>
            {intel?.revisions?.length?<div className="panel" style={{padding:10,marginTop:10,boxShadow:"none"}}><div className="dx-head"><b>Revision evidence</b><span className="mut">descriptive attribution</span></div><div className="table-scroll table-scroll--bounded" role="region" aria-label="Prompt revision evidence" tabIndex={0}><table><thead><tr><th>rev</th><th className="numeric">proposals</th><th className="numeric">accepted</th><th className="numeric">trialed</th><th className="numeric">passed</th><th className="numeric">robust</th><th className="numeric">fitness</th></tr></thead><tbody>{intel.revisions.map((r:any)=><tr key={r.revision_id}><td>v{r.revision}</td><td className="numeric">{r.proposals}</td><td className="numeric">{r.accepted}</td><td className="numeric">{r.trialed}</td><td className="numeric">{r.passed}</td><td className="numeric">{r.robust_survivors}</td><td className="numeric">{r.mean_fitness==null?<span title="Mean fitness unavailable" aria-label="Mean fitness unavailable">—</span>:Number(r.mean_fitness).toFixed(3)}</td></tr>)}</tbody></table></div><div className="mut" style={{fontSize: "var(--text-label)",marginTop:6}}>{intel.warning}</div></div>:null}</>}
        </div>
      </div>
    </div>
  );
}
