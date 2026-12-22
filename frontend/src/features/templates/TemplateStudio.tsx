import { TransferToCampaign } from "../ops_center/campaigns/TransferToCampaign";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch } from "../../lib/store";
import { usePersistentState, useWorkspaceStorage } from "../../lib/persist";
import { LedgerPager, LEDGER_PAGE_SIZE } from "../../components/LedgerPager";
import { NumberInput } from "../../lib/NumberInput";
import { useToast } from "../../lib/toast";
import { Link } from "react-router-dom";
import { WorkspaceHeading } from "../ReviewWorkspace";
import "../generate/researchWorkspace.css";
import "./templates.css";

interface Op { name: string; params: string[]; }
const lines = (s: string) => s.split("\n").map((x) => x.trim()).filter(Boolean);

// Fuzzy match: every letter of the query appears IN ORDER in the operator name (underscores in
// both are ignored), so "tsrnk" or "trank" both find "ts_rank".
function subseq(needle: string, hay: string): boolean {
  const n = needle.replace(/_/g, ""), h = hay.replace(/_/g, "");
  let i = 0;
  for (const c of h) if (i < n.length && c === n[i]) i++;
  return i === n.length;
}

// Unwrap vec_*( … ) → its inner expression (templates must not carry vec_*; it's re-applied at
// expansion). Balanced-paren, repeated until none remain.
// The starting example switches with the mode so the placeholders always match: one {field}
// for single-field, {field} + {field2} for multi-field.
const SINGLE_EX = "group_zscore(ts_rank({field}, 60), subindustry)";
const MULTI_EX = "group_zscore(ts_regression({field}, {field2}, 120), subindustry)";

const RECIPE_LIBRARY = [
  {id:"momentum",name:"Momentum rank",mode:"single",tag:"trend",description:"Recent change ranked through time, then neutralized by peer group.",expr:"group_zscore(ts_rank(ts_delta({field}, 5), 60), subindustry)"},
  {id:"level",name:"Relative level",mode:"single",tag:"cross-sectional",description:"Standardized field level relative to subindustry peers.",expr:"group_zscore(ts_rank({field}, 60), subindustry)"},
  {id:"reversal",name:"Short reversal",mode:"single",tag:"mean reversion",description:"Invert a short-horizon change rank to test reversal behavior.",expr:"-group_zscore(ts_rank(ts_delta({field}, 5), 20), subindustry)"},
  {id:"pair-spread",name:"Field spread",mode:"multi",tag:"two-field",description:"Compare two distinct fields before ranking the relationship.",expr:"group_zscore(ts_rank(subtract({field}, {field2}), 60), subindustry)"},
  {id:"pair-regression",name:"Pair regression",mode:"multi",tag:"relationship",description:"Use one field to explain another over a medium horizon.",expr:"group_zscore(ts_regression({field}, {field2}, 120), subindustry)"},
];

// Structural check (not a full parser): unbalanced brackets, empty call, dangling comma,
// missing {field} slot.
function checkExpr(e: string): string[] {
  const iss: string[] = []; let depth = 0;
  for (const ch of e) { if (ch === "(") depth++; else if (ch === ")") { depth--; if (depth < 0) { iss.push("A ')' has no matching '('"); break; } } }
  if (depth > 0) iss.push(depth + " unclosed '('");
  if (/\(\s*\)/.test(e)) iss.push("Empty ( ) — missing input");
  if (/,\s*\)/.test(e) || /\(\s*,/.test(e) || /,\s*,/.test(e)) iss.push("Stray comma");
  if (!/\{field\d*(:\w+)?\}/.test(e)) iss.push("No {field} slot");
  return iss;
}

export function TemplateStudio() {
  const workspace = useWorkspaceStorage();
  const [recipeQuery, setRecipeQuery] = useState("");
  const R = useResearch();
  const nav = useNavigate();
  const { toast, toastErr } = useToast();

  // Persisted so leaving and returning (or a reload) keeps the template, mode and results.
  const [tmpl, setTmpl] = usePersistentState("tpl:text", SINGLE_EX);
  const [vecOps, setVecOps] = usePersistentState<string[]>("tpl:vecops", ["vec_avg", "vec_max", "vec_min", "vec_norm"]);
  const [multi, setMulti] = usePersistentState("tpl:multi", false);
  const [maxOps, setMaxOps] = usePersistentState("tpl:maxops", 4);
  const [field2Src, setField2Src] = usePersistentState("tpl:field2src", "same");   // same | <datasetId> | custom
  const [customFields, setCustomFields] = usePersistentState("tpl:customfields", "");
  const [maxCombos, setMaxCombos] = usePersistentState("tpl:maxcombos", 0);   // 0 = all combinations
  const [maxFields, setMaxFields] = usePersistentState("tpl:maxfields", 0);   // 0 = use every selected field
  const [comboStrategy, setComboStrategy] = usePersistentState("tpl:comboStrategy", "diverse_random");
  const [comboSeed, setComboSeed] = usePersistentState("tpl:comboSeed", 731);
  // Large previews (thousands of expansions) are kept in memory only: writing megabytes to
  // localStorage on every preview blocked the page. Small results still survive navigation.
  const [out, setOutState] = useState<any | null>(() => { try { return JSON.parse(workspace.read("tpl:out") || "null"); } catch { return null; } });
  const setOut = (value: any | null) => {
    setOutState(value); setResultPage(0);
    try {
      const saved = value && (value.results?.length || 0) <= 2000 ? value : null;
      localStorage.setItem(workspace.key("tpl:out"), JSON.stringify(saved));
    } catch { /* storage full or unavailable: keep the in-memory result */ }
  };
  const [resultPage, setResultPage] = useState(0);
  const [savedTemplates,setSavedTemplates]=useState<any[]>([]);
  const [selectedAsset,setSelectedAsset]=useState<any|null>(null);
  const [templateIntel,setTemplateIntel]=useState<any|null>(null);
  const [bindingPlan,setBindingPlan]=useState<any|null>(null);

  const [ops, setOps] = useState<Op[]>([]);
  const [busy, setBusy] = useState(false);       // Preview & validate
  // The preview sends a sample of rows; Send re-expands with exactly these settings (deterministic).
  const lastRequest = useRef<any>(null);
  const [sending, setSending] = useState("");
  // Live server-side structure check (stand-in fields, no binding, no BRAIN request).
  const [serverCheck, setServerCheck] = useState<{ key: string; lines: any[] } | null>(null);
  const [busyS, setBusyS] = useState(false);     // Suggest from data
  const [suggestN, setSuggestN] = usePersistentState("tpl:suggestn", 8);   // how many templates to suggest
  // Operator panel: pick operators, get templates built from them (locally, or via AI).
  const [ideaSource, setIdeaSource] = usePersistentState<"data" | "operators">("tpl:idea-source", "data");
  const [pickedOps, setPickedOps] = usePersistentState<string[]>("tpl:picked-ops", []);
  const [opQuery, setOpQuery] = useState("");
  const [opTemplates, setOpTemplates] = useState<{ template: string; operators: number }[]>([]);
  const [busyOps, setBusyOps] = useState(false);
  const [variants,setVariants]=usePersistentState<string[]>("tpl:variants",["original"]);
  const [profile,setProfile]=usePersistentState("tpl:profile","medium");
  // Datasets to retry with, set when a near-miss result is reused as a template.
  const [retryDs, setRetryDs] = useState<string[]>(() => { try { return JSON.parse(localStorage.getItem("ace2:tpl:retry") || "[]"); } catch { return []; } });
  const taRef = useRef<HTMLTextAreaElement>(null);

  // ── operator autocomplete ────────────────────────────────────────────────────────
  const [ac, setAc] = useState<{ open: boolean; matches: Op[]; idx: number; start: number; end: number }>(
    { open: false, matches: [], idx: 0, start: 0, end: 0 });

  useEffect(() => { api.get<{ operators: Op[] }>("/generate/operators").then((d) => setOps(d.operators || [])); }, []);
  const loadSavedTemplates=()=>api.get<any>("/generate/templates/saved").then(d=>setSavedTemplates(d.templates||[]));
  useEffect(()=>{loadSavedTemplates()},[]);
  const VEC = ["vec_avg", "vec_max", "vec_min", "vec_norm", "vec_sum", "vec_count", "vec_stddev", "vec_range"];

  const selFields = R.fields.filter((f) => R.selFields.includes(f.id));
  const dsById = Object.fromEntries(R.datasets.map((d) => [d.id, d]));
  const fieldCats: Record<string, string> = {};
  selFields.forEach((f) => { const c = f.dataset_id && dsById[f.dataset_id]?.category_id; if (c) fieldCats[f.id] = c; });
  const nVec = selFields.filter((f) => String(f.type).toUpperCase() === "VECTOR").length;

  // {field2} may draw from the selected field pool OR from every locally available field in one/all
  // selected datasets. Previously a dataset source was filtered through selFields, which could
  // collapse field2 to one field even when the dataset itself had many available fields.
  const selectedDatasets = R.datasets.filter((d) => R.selDatasets.includes(d.id));
  const selectedDatasetIds = new Set(selectedDatasets.map((d) => d.id));
  const selectedDatasetFields = R.fields.filter((f) => !!f.dataset_id && selectedDatasetIds.has(f.dataset_id));
  const customList = customFields.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  const field2SourceFields =
    field2Src === "same" ? selFields :
    field2Src === "selected-datasets" ? selectedDatasetFields :
    field2Src === "custom" ? [] :
    R.fields.filter((f) => f.dataset_id === field2Src);
  const field2Ids = field2Src === "custom" ? customList : field2SourceFields.map((f) => f.id);
  // The validator and diversification engine need type + dataset metadata only for fields that can
  // actually reach either slot. Deduplicate because selected fields can also appear in field2.
  const knownFields = [...selFields, ...field2SourceFields];
  const allFieldsPayload = Array.from(new Map(knownFields.map((f) => [f.id, { id: f.id, type: f.type, dataset_id: f.dataset_id }])).values());
  customList.forEach((id) => { if (!allFieldsPayload.some((f) => f.id === id)) allFieldsPayload.push({ id, type: "MATRIX", dataset_id: undefined }); });

  const checkKey = `${tmpl}|${maxOps}|${multi}|${vecOps.join(",")}`;
  const syntax = useMemo(() => {
    const ls = lines(tmpl); let bad = 0; const detail: string[] = []; const notes: string[] = [];
    const server = serverCheck && serverCheck.key === checkKey ? serverCheck.lines : null;
    ls.forEach((e, i) => {
      const is = checkExpr(e);
      const sv = server ? server[i] : null;
      const problems = is.length ? is : sv && !sv.ok ? (sv.issues || []).map((x: any) => x.message || x.code) : [];
      if (problems.length) { bad++; if (detail.length < 2) detail.push(`Line ${i + 1}: ${problems[0]}`); }
      else if (sv && sv.vector_ok === false && notes.length < 2) notes.push(`Line ${i + 1} fails with VECTOR fields: ${(sv.vector_issues || [])[0]?.message || "check reducers"}`);
      else if (sv && (sv.advisory || []).length && notes.length < 2) notes.push(`Line ${i + 1}: ${sv.advisory[0].message || sv.advisory[0].code} (fine if that field is selected)`);
    });
    const depths = server ? server.map((x: any) => x.operators).filter((x: any) => x != null) : [];
    return { bad, total: ls.length, detail, notes, checked: !!server, depths };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tmpl, serverCheck, checkKey]);
  useEffect(() => {
    const ls = lines(tmpl);
    if (!ls.length) { setServerCheck(null); return; }
    const key = checkKey;
    const timer = window.setTimeout(async () => {
      const d = await api.post<any>("/generate/templates/check", { templates: ls, max_operators: maxOps, multi_field: multi, vec_ops: vecOps.length ? vecOps : ["vec_avg"] });
      if (!d.error) setServerCheck({ key, lines: d.lines || [] });
    }, 600);
    return () => window.clearTimeout(timer);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [checkKey]);

  // Rank matches: exact-prefix, then contains, then FUZZY subsequence (letters in order, underscores
  // ignored) — so you never need to type the operator exactly to get suggestions.
  function computeMatches(token: string): Op[] {
    const t = token.toLowerCase();
    const pre = ops.filter((o) => o.name.toLowerCase().startsWith(t));
    const mid = ops.filter((o) => !o.name.toLowerCase().startsWith(t) && o.name.toLowerCase().includes(t));
    const seen = new Set([...pre, ...mid].map((o) => o.name));
    const fuzzy = ops.filter((o) => !seen.has(o.name) && subseq(t, o.name.toLowerCase()));
    pre.sort((a, b) => a.name.length - b.name.length || a.name.localeCompare(b.name));
    mid.sort((a, b) => a.name.localeCompare(b.name));
    fuzzy.sort((a, b) => a.name.length - b.name.length || a.name.localeCompare(b.name));
    return [...pre, ...mid, ...fuzzy].slice(0, 40);
  }

  // After any edit / caret move, recompute the token under the caret and the suggestion list.
  function refreshAc(ta: HTMLTextAreaElement) {
    const pos = ta.selectionStart;
    if (pos !== ta.selectionEnd) return setAc((a) => ({ ...a, open: false }));
    const m = ta.value.slice(0, pos).match(/([A-Za-z_][A-Za-z0-9_]*)$/);
    if (!m) return setAc((a) => ({ ...a, open: false }));
    const token = m[1], start = pos - token.length;
    const matches = computeMatches(token);
    setAc({ open: matches.length > 0, matches, idx: 0, start, end: pos });
  }

  function insertOp(op: Op) {
    const ta = taRef.current; if (!ta) return;
    // Insert `op()` and drop the caret INSIDE the parens — you type the field/args yourself; the
    // suggestion no longer fills in a {field} placeholder for you.
    const ins = op.name + "()";
    const v = tmpl.slice(0, ac.start) + ins + tmpl.slice(ac.end);
    setTmpl(v);
    const caret = ac.start + op.name.length + 1;   // just after "("
    setAc((a) => ({ ...a, open: false }));
    requestAnimationFrame(() => { ta.focus(); ta.selectionStart = ta.selectionEnd = caret; });
  }

  function onKeyDown(ev: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (!ac.open) {
      if (ev.key === "Tab" && !ev.shiftKey) { const ta = ev.currentTarget; refreshAc(ta); }
      return;
    }
    if (ev.key === "ArrowDown") { ev.preventDefault(); setAc((a) => ({ ...a, idx: (a.idx + 1) % a.matches.length })); }
    else if (ev.key === "ArrowUp") { ev.preventDefault(); setAc((a) => ({ ...a, idx: (a.idx - 1 + a.matches.length) % a.matches.length })); }
    else if (ev.key === "Enter" || ev.key === "Tab") { ev.preventDefault(); insertOp(ac.matches[ac.idx]); }
    else if (ev.key === "Escape") { ev.preventDefault(); setAc((a) => ({ ...a, open: false })); }
  }

  // Switching the mode swaps in the matching example (only if the text is still an untouched
  // example, so a user's own work is never overwritten).
  function applyRecipe(recipe: (typeof RECIPE_LIBRARY)[number]) {
    setMulti(recipe.mode === "multi");
    setTmpl(recipe.expr);
    setOut(null);
    setSelectedAsset(null);
    if (recipe.mode === "multi" && field2Src === "custom" && !customFields.trim()) setField2Src("same");
  }

  function toggleMulti() {
    setMulti((was) => {
      const now = !was;
      setTmpl((cur) => (cur.trim() === SINGLE_EX || cur.trim() === MULTI_EX || !cur.trim())
        ? (now ? MULTI_EX : SINGLE_EX) : cur);
      return now;
    });
  }

  async function expand() {
    if (!selFields.length) return toast("Select datafields in the Data Explorer first.", "warn");
    if (syntax.bad) return toast(`Fix the template first — ${syntax.detail[0]}.`, "warn");
    // Send the COMPLETE selected pool. The backend applies maxFields after strategy-aware
    // randomization/rotation, so "use 10" no longer always means "the first 10".
    const fieldIds = selFields.map((f) => f.id);
    setBusy(true);
    const request = {
      templates: applyVariants(lines(tmpl)), field_ids: fieldIds,
      field2_ids: multi ? field2Ids : [],
      fields: allFieldsPayload, vec_ops: vecOps,
      max_operators: maxOps, multi_field: multi,
      max_combos: maxCombos,   // counts FIELD bindings; vec_* fan-out does not consume this cap
      max_fields: maxFields, combination_strategy: comboStrategy, random_seed: comboSeed,
    };
    // Every expansion is validated server-side; only the first rows travel back for review.
    const d = await api.post<any>("/generate/templates/expand", { ...request, sample: 500 });
    setBusy(false);
    if (d.error) return toastErr(d.error);
    lastRequest.current = request;
    setOut(d);
    toast(`${d.report.valid} valid of ${d.report.total} expansions.`);
  }

  function applyVariants(input:string[]){const horizons=profile==="short"?[5,10,20]:profile==="low-turnover"?[120,180,252]:[40,60,90];const out:string[]=[];for(const e of input){if(variants.includes("original"))out.push(e);if(variants.includes("invert"))out.push(`-(${e})`);if(variants.includes("rank"))out.push(`rank(${e})`);if(variants.includes("zscore"))out.push(`zscore(${e})`);if(variants.includes("scale"))out.push(`scale(${e})`);if(variants.includes("level"))out.push(`ts_mean(${e}, ${horizons[1]})`);if(variants.includes("change"))out.push(`ts_delta(${e}, ${horizons[0]})`);if(variants.includes("acceleration"))out.push(`ts_delta(ts_delta(${e}, ${horizons[0]}), ${horizons[0]})`);if(variants.includes("dispersion"))out.push(`ts_std_dev(${e}, ${horizons[1]})`);if(variants.includes("persistence"))out.push(`ts_rank(${e}, ${horizons[2]})`);if(variants.includes("reversal"))out.push(`-(ts_delta(${e}, ${horizons[0]}))`);if(variants.includes("industry"))out.push(`group_rank(${e}, industry)`)}return [...new Set(out.length?out:input)]}

  async function saveCurrentTemplate(){
    const first=lines(tmpl)[0]; if(!first)return toast("Write a template first.","warn");
    const name=prompt("Template name",selectedAsset?.name||`Template ${new Date().toLocaleDateString()}`);if(!name)return;
    const d=await api.post<any>("/generate/templates/saved",{name,template_text:first,nugget:"",context:{region:R.ctx.region,delay:R.ctx.delay,universe:R.ctx.universe,multi_field:multi}});
    if(d.error)return toastErr(d.error);toast(`Saved ${name} · revision ${d.revision}.`,"ok");await loadSavedTemplates();
  }
  async function openSavedTemplate(asset:any){
    setSelectedAsset(asset);setTmpl(asset.template_text);setBindingPlan(null);
    const i=await api.get<any>(`/generate/templates/saved/${asset.id}/intelligence`);setTemplateIntel(i.error?null:i);
  }
  async function optimizeBindings(){
    if(!selectedAsset)return toast("Select a saved template first.","warn");
    if(!selFields.length)return toast("Select datafields in Data Explorer first.","warn");
    const d=await api.post<any>(`/generate/templates/saved/${selectedAsset.id}/optimize-bindings`,{fields:selFields.map(f=>({id:f.id,type:f.type,description:f.description,dataset_id:f.dataset_id})),region:R.ctx.region,delay:R.ctx.delay,universe:R.ctx.universe,n:12,seed:731});
    if(d.error)return toastErr(d.error);setBindingPlan(d);
  }

  async function buildFromOperators() {
    if (!pickedOps.length) return toast("Pick one or more operators first.", "warn");
    setBusyOps(true);
    const d = await api.post<any>("/generate/templates/from-operators", { operators: pickedOps, max_operators: maxOps, multi_field: multi, n: Math.max(12, suggestN * 3) });
    setBusyOps(false);
    if (d.error) return toastErr(d.error);
    setOpTemplates(d.templates || []);
    toast(d.templates?.length ? `${d.templates.length} templates built from ${pickedOps.length} operator${pickedOps.length === 1 ? "" : "s"}.` : "No valid templates for that combination within the operator limit.", d.templates?.length ? "ok" : "warn");
  }
  const useTemplates = (items: string[]) => { setTmpl((cur) => [...lines(cur), ...items].filter((x, i, a) => a.indexOf(x) === i).join("\n")); toast(`${items.length} template${items.length === 1 ? "" : "s"} added.`, "ok"); };

  async function suggest(required?: string[]) {
    if (!selFields.length) return toast("Select datafields first.", "warn");
    setBusyS(true);
    const start = await api.post<any>("/generate/templates/suggest", {
      region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument, universe: R.ctx.universe,
      dataset_names: R.datasets.filter((d) => R.selDatasets.includes(d.id)).map((d) => d.name || d.id),
      fields: selFields.map((f) => ({ id: f.id, type: f.type, description: f.description })),
      categories: fieldCats, max_operators: maxOps, n: suggestN, multi_field: multi,
      required_operators: required || [],
    });
    if (start.error || !start.job_id) { setBusyS(false); return toastErr(start.error || "Could not start."); }
    let s: any = {};
    for (; ;) { s = await api.get(`/generate/jobs/${start.job_id}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1400)); }
    setBusyS(false);
    if (s.status !== "done") return toastErr(s.error || s.status);
    const t = (s.result?.templates || []);
    if (t.length) { setTmpl(t.join("\n")); toast(`${t.length} templates suggested via ${s.result.provider}.`); }
    else toast("No templates returned.", "warn");
  }

  const validCount: number = out?.report?.valid ?? 0;
  async function sendValid(target: "simulate" | "evolution") {
    if (!lastRequest.current) return toast("Preview again before sending.", "warn");
    setSending(target);
    try {
      const d = await api.post<any>("/generate/templates/expand", { ...lastRequest.current, only_valid: true });
      if (d.error) return toastErr(d.error);
      const list: string[] = d.valid || [];
      if (!list.length) return toast("No valid expansions to send.", "warn");
      if (target === "simulate") { R.setPending(list); nav("/simulate"); }
      else { R.setEvolutionPending(list); nav("/evolution"); }
    } finally { setSending(""); }
  }

  return (
    <div className="templates-workbench route-workspace">
      <WorkspaceHeading title="Template Studio" description="Chọn mẫu FastExpr, gắn field đã chọn và kiểm từng công thức được mở rộng."
        actions={<Link className="btn ghost" to="/operators">Tra operator</Link>} />
      <section className="tpl-recipe-strip" aria-label="Mẫu FastExpr">
        <div className="research-filters"><label className="fld">Tìm mẫu
          <input value={recipeQuery} onChange={event => setRecipeQuery(event.target.value)} placeholder="Tên, nhóm hoặc công thức" />
        </label><div className="template-status"><span><b>{selFields.length}</b> field</span><span><b>{syntax.total}</b> dòng mẫu</span>
          <span><b>{validCount.toLocaleString()}</b> công thức hợp lệ</span></div></div>
        <div className="tpl-recipes">{RECIPE_LIBRARY.filter(recipe =>
          [recipe.name, recipe.tag, recipe.expr].join(" ").toLowerCase().includes(recipeQuery.trim().toLowerCase()))
          .map(r=><button key={r.id} aria-pressed={tmpl.trim() === r.expr} onClick={()=>applyRecipe(r)}
            className={(tmpl.trim()===r.expr?"active ":"")+(r.mode==="multi"?"multi":"single")}>
            <span>{r.tag}</span><b>{r.name}</b><small>{r.description}</small>
          </button>)}</div>
        <button className="btn ghost sm" onClick={()=>{setTmpl(multi?MULTI_EX:SINGLE_EX);setOut(null)}}>Khôi phục ví dụ</button>
      </section>
      <div className="tpl-workspace">
      {/* ── editor / binding design ── */}
      <div className="panel tpl-panel tpl-builder">
        <div className="dx-head">
          <div className="tpl-head-copy"><span className="eyebrow">STEP 2 · DEFINE STRUCTURE</span><b>Template editor</b><small>{"{field}"} = primary slot · {"{field2}"} = second slot · type an operator and use Tab / ↑↓ + Enter</small></div>
        </div>
        <div className="tpl-body">
          {retryDs.length ? (
            <div className="mut" style={{ fontSize: "var(--text-label)", color: "var(--acc)", background: "var(--acc-weak)", padding: "8px 10px", borderRadius: "var(--radius)", marginBottom: 8 }}>
              ⟳ Reused from a near-miss. Retry with dataset id(s): <b>{retryDs.join(", ")}</b> — fetch them in the Data Explorer and select their fields, then Preview.
              <button type="button" className="pill sm" style={{ marginLeft: 8 }} onClick={() => { localStorage.removeItem("ace2:tpl:retry"); setRetryDs([]); }}>Dismiss</button>
            </div>
          ) : null}
          <div className="tpl-editor">
            <textarea
              ref={taRef} value={tmpl} spellCheck={false} aria-label="FastExpr template"
              onChange={(e) => { setTmpl(e.target.value); refreshAc(e.currentTarget); }}
              onKeyDown={onKeyDown}
              onKeyUp={(e) => { if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) refreshAc(e.currentTarget); }}
              onBlur={() => setTimeout(() => setAc((a) => ({ ...a, open: false })), 120)}
            />
            {ac.open ? (
              <div className="tpl-ac">
                {ac.matches.map((o, i) => (
                  <div key={o.name} className={"tpl-ac-item" + (i === ac.idx ? " on" : "")}
                    onMouseEnter={() => setAc((a) => ({ ...a, idx: i }))}
                    onMouseDown={(e) => { e.preventDefault(); insertOp(o); }}>
                    <span>{o.name}</span>
                    <span className="sig">({(o.params || []).join(", ")})</span>
                  </div>
                ))}
                <div className="tpl-ac-hint">↑↓ to move · Enter / Tab to insert · Esc to dismiss</div>
              </div>
            ) : null}
          </div>

          <div className={"tpl-structure-check "+(syntax.bad?"bad":"ok")}><div><span>STRUCTURE CHECK</span><b>{syntax.bad ? `${syntax.bad} template line${syntax.bad===1?"":"s"} need attention` : `${syntax.total} template line${syntax.total===1?"":"s"} structurally ready`}</b><small>{syntax.bad ? syntax.detail.join("; ") : `${multi?"Two-field":"Single-field"} binding · ${nVec} selected VECTOR field${nVec===1?"":"s"} · ${maxOps} operator limit${syntax.depths.length ? ` · operators per line ${syntax.depths.join(", ")}` : ""}${syntax.checked ? " · validated" : ""}`}{syntax.notes.length ? ` · ${syntax.notes.join("; ")}` : ""}</small></div><div className="tpl-slot-summary"><span><b>{selFields.length}</b><small>{"{field}"} candidates</small></span>{multi?<span><b>{field2Ids.length}</b><small>{"{field2}"} candidates</small></span>:null}<span><b>{maxCombos||"all"}</b><small>binding cap</small></span></div></div>

          <div className="tpl-binding-design">
            <div className="tpl-binding-head"><span className="eyebrow">STEP 3 · BIND DATA</span><b>Field binding strategy</b><small>Control which selected fields reach each slot and how ACE diversifies pairings.</small></div>
            <div>
              <div className="mut" style={{ fontSize: "var(--text-label)", textTransform: "uppercase", letterSpacing: ".5px", marginBottom: 4 }}>Mode</div>
              <div className="dx-filters">
                <button type="button" className={"pill" + (!multi ? " on" : "")} aria-pressed={!multi} onClick={() => multi && toggleMulti()}>Single {"{field}"}</button>
                <button type="button" className={"pill" + (multi ? " on" : "")} aria-pressed={multi} onClick={() => !multi && toggleMulti()}>Multi {"{field}"} + {"{field2}"}</button>
              </div>
            </div>
            <div style={{ display: "flex", gap: 10 }}>
              <label className="fld" style={{ width: 88 }}><span>Max Ops</span>
                <NumberInput min={1} fallback={4} value={maxOps} onChange={setMaxOps} /></label>
              <label className="fld" style={{ width: 100 }}
                title="How many of your selected fields to feed into the sweep. 0 = use them all.">
                <span>Fields to use</span>
                <NumberInput min={0} fallback={0} value={maxFields} onChange={setMaxFields} placeholder="all" /></label>
            </div>

            {multi ? <div style={{ gridColumn: "1 / -1" }}>
              <label className="fld"><span>{"{field2}"} source</span>
                <select value={field2Src} onChange={(e) => setField2Src(e.target.value)}>
                  <option value="same">Same selected fields</option>
                  <option value="selected-datasets">All available fields · selected datasets</option>
                  {selectedDatasets.map((d) => <option key={d.id} value={d.id}>All available · {d.name || d.id}</option>)}
                  <option value="custom">My own field ids…</option>
                </select></label>
              {field2Src === "custom" ?
                <label className="fld" style={{ marginTop: 6 }}><span>Your field ids (comma / space separated)</span>
                  <input value={customFields} onChange={(e) => setCustomFields(e.target.value)} placeholder="anl4_xxx, fnd6_yyy" /></label> : null}
              <div className="tpl-combination-controls">
                <label className="fld"><span>Combination method</span>
                  <select value={comboStrategy} onChange={(e) => setComboStrategy(e.target.value)}>
                    <option value="diverse_random">Diversified random · no repeats per wave</option>
                    <option value="balanced_rotation">Balanced rotation · deterministic coverage</option>
                    <option value="cross_dataset">Cross-dataset first · diversified</option>
                    <option value="exhaustive_random">Exhaustive random · shuffle every pair</option>
                    <option value="cartesian">Cartesian · legacy ordered pairs</option>
                  </select></label>
                <label className="fld" title="Reproducible seed used by randomized combination methods."><span>Random seed</span>
                  <NumberInput min={0} fallback={731} value={comboSeed} onChange={setComboSeed} /></label>
                <label className="fld" title="Cap FIELD bindings per template/transform variant, not vec_* reducer expressions. 0 = every possible unique binding.">
                  <span>Max combinations</span>
                  <NumberInput min={0} fallback={0} value={maxCombos} onChange={setMaxCombos} placeholder="all" /></label>
              </div>
              <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 5 }}>
                {"{field}"} has {selFields.length} selected candidate(s){maxFields > 0 ? `; ${maxFields} sampled/used` : ""} ·
                {" "}{"{field2}"} has {field2Ids.length} source candidate(s) · {" "}
                {comboStrategy === "diverse_random" || comboStrategy === "balanced_rotation" || comboStrategy === "cross_dataset"
                  ? "each pairing wave avoids reusing either slot until a pool is exhausted"
                  : comboStrategy === "exhaustive_random" ? "all unique pairs are shuffled" : "legacy ordered Cartesian traversal"} · {" "}
                {maxCombos > 0 ? `cap ${maxCombos} field bindings per template` : "all field bindings"}.
              </div>
            </div> : null}
          </div>

          <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 10, marginBottom: 4 }}>
            Vector operators — VECTOR fields ({nVec} selected) are wrapped in one of these
          </div>
          <div className="dx-filters wrap">
            {VEC.map((v) => <button type="button" key={v} className={"pill" + (vecOps.includes(v) ? " on" : "")} aria-pressed={vecOps.includes(v)}
              onClick={() => setVecOps((x) => x.includes(v) ? x.filter((y) => y !== v) : [...x, v])}>{v}</button>)}
          </div>

          <div className="dx-filters" style={{ marginTop: 12, alignItems: "center" }}>
            <button className="btn" onClick={expand} disabled={busy || busyS}>
              {busy ? <><span className="spin" /> Expanding…</> : "Preview & Validate"}</button>
            <span className="seg" role="group" aria-label="Template ideas from">
              <button type="button" className={"pill" + (ideaSource === "data" ? " on" : "")} aria-pressed={ideaSource === "data"} onClick={() => setIdeaSource("data")}>From data</button>
              <button type="button" className={"pill" + (ideaSource === "operators" ? " on" : "")} aria-pressed={ideaSource === "operators"} onClick={() => setIdeaSource("operators")}>From operators</button>
            </span>
            {ideaSource === "data" ? <button className="btn ghost" onClick={() => void suggest()} disabled={busy || busyS}>
              {busyS ? <><span className="spin" /> Suggesting…</> : "✦ Suggest From Data"}</button> : null}
            <span className="mut" style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: "var(--text-label)" }}>
              how many
              <span style={{ width: 60 }}><NumberInput min={1} max={50} fallback={8} value={suggestN} onChange={setSuggestN} /></span>
            </span>
          </div>

          {ideaSource === "operators" ? <div className="tpl-subsection"><div className="dx-head"><div className="tpl-head-copy"><span className="eyebrow">OPERATOR PANEL</span><b>Build templates from operators you choose</b><small>Pick one or more operators. ACE nests them in every order, combines them through arithmetic and logical mechanisms, adds scaling, and keeps only structurally valid templates within {maxOps} operators.</small></div></div>
            <input value={opQuery} onChange={(e) => setOpQuery(e.target.value)} placeholder="Find an operator (e.g. regression, corr, decay, group)" style={{ width: "100%", marginTop: 6 }} />
            <div className="dx-filters wrap" style={{ marginTop: 6 }}>
              {ops.filter((o) => !opQuery || o.name.toLowerCase().includes(opQuery.toLowerCase())).slice(0, 80).map((o) =>
                <button type="button" key={o.name} className={"pill" + (pickedOps.includes(o.name) ? " on" : "")} aria-pressed={pickedOps.includes(o.name)} onClick={() => setPickedOps((x) => x.includes(o.name) ? x.filter((y) => y !== o.name) : [...x, o.name])}>{o.name}</button>)}
            </div>
            <div className="dx-filters" style={{ marginTop: 6, alignItems: "center" }}>
              <span className="mut" style={{ fontSize: "var(--text-label)" }}>{pickedOps.length ? `Picked: ${pickedOps.join(", ")}` : "No operators picked"}</span>
              {pickedOps.length ? <button className="btn ghost sm" onClick={() => setPickedOps([])}>Clear</button> : null}
              <button className="btn sm" style={{ marginLeft: "auto" }} disabled={busyOps || !pickedOps.length} onClick={() => void buildFromOperators()}>{busyOps ? <span className="spin" /> : null}Build templates</button>
              <button className="btn ghost sm" disabled={busyS || !pickedOps.length || !selFields.length} title="LLM suggestions that must use the picked operators" onClick={() => void suggest(pickedOps)}>{busyS ? <span className="spin" /> : null}✦ Ask AI with these</button>
            </div>
            {opTemplates.length ? <div className="table-scroll table-scroll--bounded" role="region" aria-label="Generated operator templates" tabIndex={0} style={{ marginTop: 6 }}>
              <div className="dx-filters"><span className="mut" style={{ fontSize: "var(--text-label)" }}>{opTemplates.length} templates · most operators and richest first</span><button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={() => useTemplates(opTemplates.map((x) => x.template))}>Use all</button></div>
              {opTemplates.map((x) => <div key={x.template} style={{ display: "grid", gridTemplateColumns: "28px 1fr auto", gap: 6, padding: "4px 0", borderTop: "1px solid var(--line)", alignItems: "center" }}>
                <b className="mut" style={{ fontSize: "var(--text-label)" }}>{x.operators}</b><code style={{ fontSize: "var(--text-label)" }}>{x.template}</code>
                <button className="btn ghost sm" onClick={() => useTemplates([x.template])}>Use</button></div>)}
            </div> : null}
          </div> : null}
          <div className="tpl-subsection"><div className="dx-head"><div className="tpl-head-copy"><span className="eyebrow">STEP 4 · EXPAND RESEARCH VARIANTS</span><b>Typed transformation sweep</b><small>Apply only transformations that preserve type/arity validity.</small></div><select value={profile} onChange={e=>setProfile(e.target.value)}><option value="short">Short horizon</option><option value="medium">Medium horizon</option><option value="low-turnover">Low turnover</option></select></div><div className="mut" style={{fontSize: "var(--text-label)"}}>Every expansion retains placeholder types and is checked for arity, required keywords, redundancy, field count and complexity.</div><div className="dx-filters wrap" style={{marginTop:6}}>{[["original","Original"],["invert","Invert sign"],["rank","Rank"],["zscore","Z-score"],["scale","Scale"],["level","Level"],["change","Change"],["acceleration","Acceleration"],["dispersion","Dispersion"],["persistence","Persistence"],["reversal","Reversal"],["industry","Industry rank"]].map(([id,label])=><button type="button" key={id} className={"pill"+(variants.includes(id)?" on":"")} aria-pressed={variants.includes(id)} onClick={()=>setVariants(x=>x.includes(id)?x.filter(v=>v!==id):[...x,id])}>{label}</button>)}</div></div>
          <div className="tpl-subsection"><div className="dx-head"><div className="tpl-head-copy"><span className="eyebrow">REUSE & EVIDENCE</span><b>Saved template intelligence</b><small>Compare revisions, measured outcomes and optimized field bindings.</small></div><button className="btn ghost sm" style={{marginLeft:"auto"}} onClick={saveCurrentTemplate}>Save current</button></div><div className="dx-filters wrap">{savedTemplates.slice(0,20).map((a:any)=><button key={a.id} className={"pill"+(selectedAsset?.id===a.id?" on":"")} onClick={()=>openSavedTemplate(a)}>{a.name} · v{a.revision}</button>)}</div>{templateIntel?<><div className="mut" style={{fontSize: "var(--text-label)",marginTop:6}}>Typed slots: {(templateIntel.current_ir?.slots||[]).map((x:any)=>`${x.name} [${(x.required_types||[]).join("/")}]`).join(" · ")||"none"}</div><div className="dx-filters" style={{marginTop:6}}><button className="btn ghost sm" onClick={optimizeBindings}>Optimize field bindings</button><span className="mut">{templateIntel.revisions?.map((r:any)=>`v${r.revision}: ${r.passed}/${r.trialed} passed`).join(" · ")}</span></div></>:null}{bindingPlan?.bindings?.length?<div className="table-scroll table-scroll--bounded" role="region" aria-label="Optimized template bindings" tabIndex={0} style={{ marginTop: 8 }}>{bindingPlan.bindings.map((b:any,i:number)=><div key={i} className="tpl-binding-result"><b>{b.score.toFixed(3)}</b><code style={{fontSize: "var(--text-label)"}}>{b.expression}</code><button className="btn ghost sm" onClick={()=>{setTmpl(selectedAsset?.template_text||tmpl);R.setPending([b.expression]);nav("/simulate")}}>Simulate</button></div>)}</div>:null}</div>
        </div>
      </div>

      {/* ── expansions (header sticks; only the table scrolls) ── */}
      <div className="panel tpl-panel">
        <div className="dx-head">
          <div className="tpl-head-copy"><span className="eyebrow">STEP 5 · REVIEW OUTPUT</span><b>Validated expansions</b><small>Only valid expressions can move into Simulation or Evolution.</small></div>
          {out ? <span className="mut">{out.report.valid} valid · {out.report.rejected} rejected · {out.report.binding_combinations ?? 0} field bindings · {String(out.report.combination_strategy || "").replace(/_/g, " ")}</span> : null}
          {validCount ? <button className="btn sm" style={{ marginLeft: "auto" }} disabled={!!sending || !lastRequest.current}
            title={lastRequest.current ? "Expands every binding with the previewed settings and sends all valid expressions" : "Preview again to send"}
            onClick={() => void sendValid("simulate")}>{sending === "simulate" ? <span className="spin" /> : null}Send {validCount.toLocaleString()} To Simulate →</button> : null}
          {validCount ? <button className="btn ghost sm" disabled={!!sending || !lastRequest.current} onClick={() => void sendValid("evolution")}>{sending === "evolution" ? <span className="spin" /> : null}Explore variants</button> : null}
          {out?.results?.some((row: {ok: boolean}) => row.ok) &&
            <TransferToCampaign market={R.ctx} account={R.accountKey} disabled={!!sending}
              source={{ kind: "TEMPLATE", expressions: out.results.filter((row: {ok: boolean}) => row.ok)
                .map((row: {expr: string}) => row.expr).slice(0, 300),
                template: selectedAsset?.id != null ? String(selectedAsset.id) : undefined, seed: comboSeed }} />}
        </div>
        <div className="tpl-body flush">
          {!out ? <div className="empty">Select fields, write a template, and Preview. VECTOR fields fan out across your vec_* choices; multi-field takes a bounded product.</div> :
            <>{out.sampled ? <div className="mut" style={{ fontSize: "var(--text-label)", padding: "6px 10px" }}>Showing the first {out.results.length.toLocaleString()} of {out.report.total.toLocaleString()} expansions. All of them were validated; Send uses every valid one.</div> : null}
            {(out.rejection_groups || []).length ? <div className="mut" style={{ fontSize: "var(--text-label)", padding: "0 10px 6px" }}><b>Rejected by shape:</b> {(out.rejection_groups || []).slice(0, 6).map((g: any) => `${g.count.toLocaleString()} × ${g.template}${g.slots?.length ? ` [${g.slots.join(", ")}]` : ""}: ${(g.issues || []).join(", ")}`).join(" · ")}</div> : null}
            <LedgerPager total={out.results.length} page={Math.min(resultPage, Math.max(0, Math.ceil(out.results.length / LEDGER_PAGE_SIZE) - 1))} onPage={setResultPage} />
            <div className="table-scroll table-scroll--bounded" role="region" aria-label="Template expansion results" tabIndex={0}><table><thead><tr><th></th><th>Expansion</th><th>Issues</th></tr></thead>
              <tbody>{out.results.slice(resultPage * LEDGER_PAGE_SIZE, (resultPage + 1) * LEDGER_PAGE_SIZE).map((r: any, i: number) => (
                <tr key={i}><td><span className={"badge " + (r.ok ? "ok" : "bad")}>{r.ok ? "ok" : "rej"}</span></td>
                  <td><code style={{ fontSize: "var(--text-label)" }}>{r.expr}</code></td>
                  <td className="mut" style={{ fontSize: "var(--text-label)" }}>{(r.issues || []).join(", ")}</td></tr>))}</tbody></table></div></>}
        </div>
      </div>
      </div>
    </div>
  );
}
