import { useEffect, useMemo, useState } from "react";
import { api } from "../../lib/api";
import { usePersistentState } from "../../lib/persist";
import { useToast } from "../../lib/toast";
import { WorkspaceHeading } from "../ReviewWorkspace";

interface Param { name: string; kind: string; required: boolean; default: string; }
interface Op { name: string; scope: string; signature: string; params: Param[]; example: string; notes: string; user_edited: boolean; }
interface Insight { operator: string; count: number; avg_fitness: number; }
interface Effect { operator:string; matched_pairs:number; mean_fitness_delta:number; shrunken_fitness_delta:number; standard_error:number; pass_rate_delta:number|null; }
interface Interaction { operator_a:string; operator_b:string; count:number; mean_fitness:number; shrunken_interaction_delta:number|null; standard_error:number; pass_posterior_mean:number; }

// Operator Atlas / Operator Lab: every operator with its signature, a canonical CORRECT-usage
// example, and notes — the single source of truth the LLM prompts read. Seeded from your
// account's operator definitions (keyword vs positional parsed from the signature) plus curated
// examples for the ones that are easy to misuse. Edit any example/notes and it's used everywhere;
// your edits survive re-seeding.
export function OperatorAtlas() {
  const { toast, toastErr } = useToast();
  const [ops, setOps] = useState<Op[]>([]);
  const [use, setUse] = useState<Record<string, Insight>>({});
  const [q, setQ] = usePersistentState("ops:q", "");
  const [scope, setScope] = usePersistentState("ops:scope", "REGULAR");   // REGULAR|SELECTION|COMBO|ALL
  const [onlyEdited, setOnlyEdited] = usePersistentState("ops:edited", false);
  const [onlyNoted, setOnlyNoted] = usePersistentState("ops:noted", false);
  const [busy, setBusy] = useState(false);
  const [edit, setEdit] = useState<{ name: string; example: string; notes: string } | null>(null);
  const [sandbox, setSandbox] = usePersistentState("ops:sandbox", "ts_rank(close, 20)");
  const [check, setCheck] = useState<{ expression: string; ok: boolean; issues: { code: string; message: string }[] } | null>(null);
  const [checking, setChecking] = useState(false);
  const [effects,setEffects]=useState<Effect[]>([]);
  const [interactions,setInteractions]=useState<Interaction[]>([]);
  const [evidenceNote,setEvidenceNote]=useState("");

  async function runCheck() {
    if (!sandbox.trim() || checking) return;
    const expression = sandbox;
    setChecking(true);
    setCheck(null);
    const r = await api.post<any>("/operators/check", { expression });
    setChecking(false);
    if (r.error) return toastErr(r.error);
    setCheck({ expression, ok: r.ok, issues: r.issues || [] });
  }

  const load = () => api.get<{ operators: Op[] }>("/operators/list").then((d) => setOps(d.operators || []));
  useEffect(() => {
    load();
    api.get<{ operator_insights: Insight[] }>("/analytics/summary").then((d) => {
      const m: Record<string, Insight> = {};
      (d.operator_insights || []).forEach((i) => { m[i.operator] = i; });
      setUse(m);
    });
    api.get<any>("/operators/empirical-effects?min_pairs=3&limit=40").then((d)=>{ if(!d.error){setEffects(d.effects||[]);setEvidenceNote(d.warning||"")} });
    api.get<any>("/operators/interactions?min_count=5&limit=40").then((d)=>{ if(!d.error)setInteractions(d.interactions||[]) });
  }, []);

  async function seed() {
    setBusy(true);
    const r = await api.post<any>("/operators/seed");
    setBusy(false);
    if (r.error) return toastErr(r.error);
    toast(`Reference rebuilt — ${r.added} added, ${r.updated} refreshed.`, "ok");
    load();
  }

  async function save() {
    if (!edit) return;
    const r = await api.post<any>(`/operators/op/${encodeURIComponent(edit.name)}`, { example: edit.example, notes: edit.notes });
    if (r.error) return toastErr(r.error);
    toast(`${edit.name} updated — the LLM will use it.`, "ok");
    setEdit(null); load();
  }

  const view = useMemo(() => ops.filter((o) => {
    if (scope !== "ALL" && (o.scope || "REGULAR") !== scope) return false;
    if (q && ![o.name, o.signature, o.example].join(" ").toLowerCase().includes(q.trim().toLowerCase())) return false;
    if (onlyEdited && !o.user_edited) return false;
    if (onlyNoted && !(o.notes || "").trim()) return false;
    return true;
  }), [ops, q, scope, onlyEdited, onlyNoted]);
  const scopeCounts = useMemo(() => {
    const m: Record<string, number> = { REGULAR: 0, SELECTION: 0, COMBO: 0 };
    ops.forEach((o) => { const s = o.scope || "REGULAR"; m[s] = (m[s] || 0) + 1; });
    return m;
  }, [ops]);

  const edited = ops.filter((o) => o.user_edited).length;

  return (
    <div className="operators-page route-workspace" style={{ display: "flex", flexDirection: "column", gap: 0, flex: 1, minHeight: 0 }}>
      <WorkspaceHeading title="Operator Atlas" description="Tra chữ ký, tham số bắt buộc và ví dụ FastExpr theo nhóm operator." />
      <div className="panel" style={{ padding: 14 }}>
        <div className="dx-head">
          <b>Operator Lab</b>
          <span className="mut">{view.length}/{ops.length} operator · {edited} đã chỉnh</span>
          <input aria-label="Tìm operator" placeholder="Tên, chữ ký hoặc ví dụ" value={q} onChange={(e) => setQ(e.target.value)} style={{ maxWidth: 180, marginLeft: "auto" }} />
          {(["REGULAR", "SELECTION", "COMBO", "ALL"] as const).map((s) =>
            <button type="button" key={s} aria-pressed={scope === s} className={"pill" + (scope === s ? " on" : "")} onClick={() => setScope(s)}>
              {s.toLowerCase()}{s !== "ALL" ? ` ${scopeCounts[s] || 0}` : ""}</button>)}
          <button type="button" className={"pill" + (onlyNoted ? " on" : "")} aria-pressed={onlyNoted} onClick={() => setOnlyNoted((v) => !v)}>Có ghi chú</button>
          <button type="button" className={"pill" + (onlyEdited ? " on" : "")} aria-pressed={onlyEdited} onClick={() => setOnlyEdited((v) => !v)}>Tôi đã chỉnh</button>
          <button className="btn ghost sm" onClick={seed} disabled={busy}>{busy ? <><span className="spin" /> Rebuilding…</> : "↻ Rebuild From Account"}</button>
        </div>
        <div className="mut" style={{ fontSize: "var(--text-label)" }}>
          Each operator's <b>example</b> is copied into every generation, research and strategy prompt as the
          correct-usage reference (keyword arguments, bucket-as-group, densify-on-group, vector wrapping). Edit
          any example or note to steer the LLM — your edits are kept when you rebuild.
          {ops.length === 0 ? <> Log in and press <b>Rebuild From Account</b> to populate it.</> : null}
        </div>
        <div className="dx-head" style={{ marginTop: 10 }}><b>Sandbox</b><span className="mut">test an expression's operators / keyword args</span></div>
        <div className="dx-filters">
          <input value={sandbox} onChange={(e) => { setSandbox(e.target.value); setCheck(null); }} placeholder="e.g. keep(close, open, period=5)"
            onKeyDown={(e) => e.key === "Enter" && runCheck()} style={{ flex: 1, fontFamily: "var(--mono)", fontSize: "var(--text-label)" }} />
          <button className="btn sm" onClick={runCheck} disabled={checking}>{checking ? <span className="spin" /> : "Validate"}</button>
        </div>
        {check?.expression === sandbox ? <div role="status" style={{ fontSize: "var(--text-label)", marginTop: 6, color: check.ok ? "var(--ok)" : "var(--bad)" }}>
          {check.ok ? "✓ valid" : "✗ " + check.issues.map((i) => i.message || i.code).join("; ")}</div> : null}
      </div>

      {(effects.length || interactions.length) ? <div className="panel" style={{padding:14}}>
        <div className="dx-head"><b>Empirical research evidence</b><span className="mut">matched structural families · uncertainty-aware</span></div>
        <div className="mut" style={{fontSize:"var(--text-label)",marginBottom:8}}>{evidenceNote || "Associations are descriptive, not causal."}</div>
        <div style={{display:"grid",gridTemplateColumns:"repeat(auto-fit,minmax(min(100%,320px),1fr))",gap:12}}>
          <div><b style={{fontSize:"var(--text-label)"}}>Matched single-operator deltas</b><div className="table-scroll table-scroll--bounded" role="region" aria-label="Matched single-operator deltas" tabIndex={0} style={{maxBlockSize:"min(50dvh, 18rem)",marginTop:6}}>
            <table><thead><tr><th>operator</th><th>pairs</th><th>Δ fitness</th><th>SE</th></tr></thead><tbody>
              {effects.slice(0,18).map(e=><tr key={e.operator}><td><code>{e.operator}</code></td><td>{e.matched_pairs}</td><td>{e.shrunken_fitness_delta>0?"+":""}{e.shrunken_fitness_delta.toFixed(3)}</td><td>{e.standard_error.toFixed(3)}</td></tr>)}
            </tbody></table></div></div>
          <div><b style={{fontSize:"var(--text-label)"}}>Operator-pair interactions</b><div className="table-scroll table-scroll--bounded" role="region" aria-label="Operator-pair interactions" tabIndex={0} style={{maxBlockSize:"min(50dvh, 18rem)",marginTop:6}}>
            <table><thead><tr><th>pair</th><th>n</th><th>interaction Δ</th><th>pass post.</th></tr></thead><tbody>
              {interactions.slice(0,18).map(e=><tr key={`${e.operator_a}:${e.operator_b}`}><td><code>{e.operator_a}</code> × <code>{e.operator_b}</code></td><td>{e.count}</td><td>{e.shrunken_interaction_delta==null?"—":`${e.shrunken_interaction_delta>0?"+":""}${e.shrunken_interaction_delta.toFixed(3)}`}</td><td>{(100*e.pass_posterior_mean).toFixed(1)}%</td></tr>)}
            </tbody></table></div></div>
        </div>
      </div>:null}

      <div className="panel panel-scroll" style={{ padding: 14 }}>
        {!view.length ? <div className="empty">No operators match — rebuild from your account after logging in, or clear the filter.</div> :
          <div className="operator-grid" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill,minmax(min(100%,300px),1fr))", gap: 10 }}>
            {view.map((o) => {
              const u = use[o.name];
              const kw = o.params.filter((p) => p.kind === "keyword").map((p) => p.name);
              return (
                <div key={o.name} className="panel" style={{ padding: "10px 12px", boxShadow: "none", borderColor: o.user_edited ? "var(--acc)" : "var(--line)" }}>
                  <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
                    <b style={{ color: "var(--acc)" }}>{o.name}</b>
                    <span className="mut" style={{ fontSize: "var(--text-label)", textTransform: "uppercase", letterSpacing: ".4px" }}>{o.scope}</span>
                    {o.user_edited ? <span className="badge ok">edited</span> : null}
                    {u ? <span className="mut" style={{ fontSize: "var(--text-label)" }}>used {u.count}×</span> : null}
                    <button className="btn ghost sm" style={{ marginLeft: "auto" }}
                      onClick={() => setEdit({ name: o.name, example: o.example, notes: o.notes })}>Edit</button>
                  </div>
                  {o.signature ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 3 }}>{o.signature}</div> : null}
                  {kw.length ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 2 }}>keyword args: {kw.join(", ")}</div> : null}

                  {edit?.name === o.name ?
                    <div style={{ marginTop: 6 }}>
                      <label className="fld"><span>Example</span>
                        <input value={edit.example} onChange={(e) => setEdit({ ...edit, example: e.target.value })} style={{ fontFamily: "var(--mono)", fontSize: "var(--text-label)" }} /></label>
                      <label className="fld" style={{ marginTop: 4 }}><span>Note</span>
                        <input value={edit.notes} onChange={(e) => setEdit({ ...edit, notes: e.target.value })} /></label>
                      <div className="dx-filters" style={{ marginTop: 6 }}>
                        <button className="btn sm" onClick={save}>Save</button>
                        <button className="btn ghost sm" onClick={() => setEdit(null)}>Cancel</button>
                      </div>
                    </div> :
                    <>
                      {o.example ? <code style={{ display: "block", background: "var(--surface-2)", padding: "5px 7px", borderRadius: 6, marginTop: 6, fontSize: "var(--text-label)" }}>{o.example}</code> : null}
                      {o.notes ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 4, fontStyle: "italic" }}>{o.notes}</div> : null}
                    </>}
                </div>
              );
            })}
          </div>}
      </div>
    </div>
  );
}
