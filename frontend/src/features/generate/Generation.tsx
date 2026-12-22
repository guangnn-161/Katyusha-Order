import { TransferToCampaign } from "../ops_center/campaigns/TransferToCampaign";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch, type Field } from "../../lib/store";
import { usePersistentState } from "../../lib/persist";
import { NumberInput } from "../../lib/NumberInput";
import { useToast } from "../../lib/toast";
import { WorkspaceHeading } from "../ReviewWorkspace";
import { workspaceScopeLabel } from "../../app/workspaceContext";
import { originLabel, selectedOrigins, type OriginMap, labScopeKey, matchesLabScope, type AlphaLabDraft, type LabInput, type LabOrigin, type LabRejection } from "./researchDraft";
import "./researchWorkspace.css";

// Alpha Lab keeps source data, editable hypotheses and validated expressions in one workspace.

interface Hyp {
  idea: string; mechanism: string; sign: string; horizon: string; expression: string;
  confidence?: number; expression_valid?: boolean; expression_issues?: string[];
  falsification?: string; field_requirements?: string;
}
interface SavedHyp { id: number; hypothesis: Hyp; context?: any; use_count?: number; }

const RESEARCH_MODES: { id: string; label: string; hint: string }[] = [
  { id: "single", label: "Single Field", hint: "One datafield per idea" },
  { id: "multi_single_dataset", label: "Multi · One Dataset", hint: "Combine fields from the same dataset" },
  { id: "multi_two_categories", label: "Multi · Two Categories", hint: "Combine fields from at most two categories" },
];

export function Generation() {
  const R = useResearch();
  const scopeKey = labScopeKey({ account: R.accountKey, market: R.ctx });
  const draftKey = JSON.stringify([scopeKey, R.transferStudy?.id, [...R.selFields].sort()]);
  return <GenerationWorkspace key={draftKey} draftKey={draftKey} />;
}

function GenerationWorkspace({ draftKey }: { draftKey: string }) {
  const R = useResearch();
  const nav = useNavigate();
  const location = useLocation();
  const { toast, toastErr } = useToast();
  const scope = { account: R.accountKey, market: R.ctx };
  const mayEdit = !!scope.account;
  const prefix = "lab030:" + draftKey + ":";
  const incoming = (location.state as { labInput?: LabInput } | null)?.labInput;
  const transferable = matchesLabScope(incoming, scope) ? incoming : undefined;
  const [appliedInput, setAppliedInput] = usePersistentState(prefix + "import-key", "");
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  // which half of the setup panel is showing, and which output tab is active
  const [stage, setStage] = usePersistentState<"ideate" | "generate">(prefix + "stage", "ideate");
  const [otab, setOtab] = usePersistentState<"hyps" | "expr">(prefix + "results", "hyps");

  // shared knobs (mean the same thing to both halves)
  const [econ, setEcon] = usePersistentState("gen:econ", true);
  const [maxOps, setMaxOps] = usePersistentState("gen:maxops", 4);

  // ── ideate (research) state ────────────────────────────────────────────────
  const [providers, setProviders] = useState<{ available: string[]; used?: string[]; models?: Record<string, string>; error?: string }>();
  const [goal, setGoal] = usePersistentState(prefix + "goal", "");
  const [researchError, setResearchError] = useState("");
  const [generationError, setGenerationError] = useState("");
  const [researchProvider, setResearchProvider] = usePersistentState(prefix + "research-provider", "");
  const [goalBusy, setGoalBusy] = useState(false);
  const [rMode, setRMode] = usePersistentState("research:mode", "single");
  const [hypN, setHypN] = usePersistentState("research:n", 6);
  const [paperText, setPaperText] = usePersistentState(prefix + "paper-text", "");
  const [paperName, setPaperName] = usePersistentState(prefix + "paper-name", "");
  const [pages, setPages] = usePersistentState(prefix + "paper-pages", "");
  const [community, setCommunity] = usePersistentState("research:community", false);
  const [hyps, setHyps] = usePersistentState<Hyp[]>(prefix + "hypotheses", []);
  const [rJob, setRJob] = usePersistentState<string>(prefix + "research-job", "");
  const [rBusy, setRBusy] = useState(false);
  const [composing, setComposing] = useState(false);   // auto research→complex-prompt chain
  const [sortConf, setSortConf] = usePersistentState("research:sortconf", false);
  const [general, setGeneral] = usePersistentState("research:general", false);
  const [savedHyps, setSavedHyps] = useState<SavedHyp[]>([]);
  const [studioSuggestions, setStudioSuggestions] = useState<any[]>([]);
  const [studioBusy, setStudioBusy] = useState(false);
  const [studioView, setStudioView] = useState<any>(null);
  const [studioDraft, setStudioDraft] = useState<any>({});
  const [notebook, setNotebook] = useState<any[]>([]);
  const [noteText, setNoteText] = useState("");
  const [decisionSupport,setDecisionSupport]=useState<any>(null);
  const [decisionBusy,setDecisionBusy]=useState(false);
  const [noteRef,setNoteRef]=useState("");
  const [noteRefLabel,setNoteRefLabel]=useState("");
  const [noteRefKind,setNoteRefKind]=useState("link");
  const [alphaId, setAlphaId] = usePersistentState(prefix + "source-alpha", "");
  const [sourceCode, setSourceCode] = useState("");
  const [alphaBusy, setAlphaBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  // ── generate state ─────────────────────────────────────────────────────────
  const [mode, setMode] = usePersistentState<"single" | "multi">(prefix + "mode", "single");
  const [prompt, setPrompt] = usePersistentState(prefix + "prompt", "");
  const [promptHypothesis, setPromptHypothesis] = usePersistentState(prefix + "prompt-hypothesis", "");
  const [n, setN] = usePersistentState("gen:n", 12);
  const [llmOnly, setLlmOnly] = usePersistentState(prefix + "only-llm", false);
  const [hypIds, setHypIds] = usePersistentState<number[]>(prefix + "hypothesis-ids", []);
  const [allocation, setAllocation] = useState<{ seed:number; allocations:Record<string,number> }>();
  const [planError, setPlanError] = useState("");
  const [planRevision, retryPlan] = useState(0);
  useEffect(() => {
    let current = true;
    setAllocation(undefined); setPlanError("");
    if (stage !== "generate" || !mayEdit) return;
    const timer = window.setTimeout(async () => {
      const next = await api.post<any>("/generate/plan", { region:R.ctx.region, n, ensemble:!llmOnly });
      if (!current) return;
      if (next.allocations) setAllocation(next);
      else setPlanError(next.error || "Chưa đọc được phân bổ nguồn.");
    }, 180);
    return () => { current = false; clearTimeout(timer); };
  }, [n, llmOnly, R.ctx.region, stage, mayEdit, planRevision]);
  const [diversityPolicy, setDiversityPolicy] = usePersistentState<"quality" | "balanced" | "novelty">("gen:diversity-policy", "balanced");
  const [noveltyPressure, setNoveltyPressure] = usePersistentState("gen:novelty-pressure", 0.35);
  const [memoryPolicy, setMemoryPolicy] = usePersistentState<"observe"|"adaptive"|"avoid_failed">("gen:memory-policy", "adaptive");
  const [valid, setValid] = usePersistentState<string[]>(prefix + "valid", []);
  const [rejected, setRejected] = usePersistentState<LabRejection[]>(prefix + "rejected", []);
  const [meta, setMeta] = usePersistentState<{ provider?: string; used?: string[]; fields?: string[]; origins?: OriginMap }>(prefix + "meta", {});
  const [seen, setSeen] = usePersistentState<string[]>(prefix + "seen", []);
  const [gJob, setGJob] = usePersistentState<string>(prefix + "generation-job", "");
  const [origin, setOrigin] = usePersistentState<LabOrigin | null>(prefix + "generation-origin", null);
  const [picked, setPicked] = usePersistentState<string[]>(prefix + "selected", []);
  const [busy, setBusy] = useState(false);
  const [rewriteBusy, setRewriteBusy] = useState(false);
  const [saveBusy, setSaveBusy] = useState(false);
  const [expl, setExpl] = useState<Record<number, string>>({});
  const [explBusy, setExplBusy] = useState<number | null>(null);
  const [libPrompts, setLibPrompts] = useState<{ id: number; name: string; body: string; datasets?: string[] }[]>([]);
  const [reqDatasets, setReqDatasets] = usePersistentState<string[]>(prefix + "required-datasets", []);
  // Operator constraint handed over by Strategy Lab: generation may use ONLY these operators.
  const [allowedOps, setAllowedOps] = usePersistentState<string[]>(prefix + "allowed-operators", []);
  useEffect(() => {
    if (!transferable || appliedInput === location.key) return;
    setAppliedInput(location.key);
    if (transferable.stage) setStage(transferable.stage);
    if (transferable.prompt === undefined) return;
    setPrompt(transferable.prompt);
    setPromptHypothesis(""); setHypIds([]);
    setReqDatasets(transferable.datasets ?? []);
    setAllowedOps(transferable.operators ?? []);
    if (transferable.mode) setMode(transferable.mode);
    setStage("generate");
    setOtab("expr");
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.key]);

  useEffect(() => {
    api.get<any>("/generate/prompts?scope=generate").then((d) => setLibPrompts(d.prompts || []));
    api.get<NonNullable<typeof providers>>("/research/providers").then(data => {
      if (mounted.current) setProviders(data);
    });
    refreshSaved(); refreshNotebook();
  }, []);
  // Reconnect running jobs on return / reload.
  useEffect(() => { if (gJob) { setBusy(true); pollGen(gJob); } if (rJob) { setRBusy(true); pollResearch(rJob); } /* eslint-disable-next-line */ }, []);

  // ── shared derived context ─────────────────────────────────────────────────
  const selectedIds = new Set(R.selFields);
  const mountedFields = R.fields.filter(field => selectedIds.has(field.id));
  const mountedIds = new Set(mountedFields.map(field=>field.id));
  const missingKey = R.transferStudy ? "" : R.selFields.filter(id=>!mountedIds.has(id)).join(",");
  const [exactFields,setExactFields] = useState<{key:string; fields:Field[]; errors:Set<string>}>();

  useEffect(() => {
    if (!missingKey || R.mount.busy) return;
    let active = true;
    async function readSelectedFields() {
      const fields:Field[] = [];
      const errors = new Set<string>();
      const ids = missingKey.split(",");
      const {instrument,region,delay,universe} = R.ctx;
      for (let index=0; active && index<ids.length; index+=50) {
        const group=ids.slice(index,index+50);
        const query=new URLSearchParams({instrument,region,delay:String(delay),universe,
          field_ids:group.join(","),limit:String(group.length)});
        const result=await api.getTimed<{fields:Field[]}>("/catalog/fields?"+query,10000);
        if (result.error) group.forEach(id=>errors.add(id));
        else fields.push(...(result.fields||[]));
      }
      if (active) setExactFields({key:missingKey,fields,errors});
    }
    void readSelectedFields();
    return () => { active=false; };
  }, [missingKey, R.mount.busy, R.ctx.instrument, R.ctx.region, R.ctx.delay, R.ctx.universe]);

  const lookup = exactFields?.key === missingKey ? exactFields : undefined;
  const selectedDatasets = new Set(R.selDatasets);
  const resolved = new Map(mountedFields.map(field=>[field.id,field]));
  for (const field of lookup?.fields || []) {
    if (selectedIds.has(field.id) && (!field.dataset_id || selectedDatasets.has(field.dataset_id))) resolved.set(field.id,field);
  }
  const selFields = [...resolved.values()];
  const unavailableFields = R.selFields.filter(id=>!resolved.has(id));
  const checkingFields = unavailableFields.length>0 && (R.mount.busy || (!!missingKey && !lookup));
  const dsById = Object.fromEntries(R.datasets.map((d) => [d.id, d]));
  const fieldCategory: Record<string, string> = {};
  selFields.forEach((f) => { const c = f.dataset_id && dsById[f.dataset_id]?.category_id; if (c) fieldCategory[f.id] = c; });
  const dsNames = R.datasets.filter((d) => R.selDatasets.includes(d.id)).map((d) => d.name || d.id);
  const nCats = new Set(Object.values(fieldCategory)).size;
  const usedDatasets = new Set(selFields.flatMap(f => f.dataset_id ? [f.dataset_id] : []));
  const categoryLabel = Object.keys(fieldCategory).length < selFields.length ? "chưa đủ metadata nhóm" : nCats + " nhóm";
  const category = [...new Set(Object.values(fieldCategory))].join(", ");
  const fetchedIds = R.datasets.map((d) => d.id.toLowerCase());
  const missingDs = reqDatasets.filter((d) => !fetchedIds.includes(d.toLowerCase()));
  const fieldPayload = () => selFields.map((f) => ({ id: f.id, type: f.type, description: f.description, dataset_id: f.dataset_id }));
  const transferNote=R.transferStudy?`TRANSFER STUDY: this idea must preserve its economic meaning and expected sign across ${R.transferStudy.contexts.map(x=>`${x.region} D${x.delay} ${x.universe}`).join(", ")}. Use only the verified common fields.`:"";

  async function refreshSaved() {
    const d = await api.get<any>("/research/hypotheses");
    if (!d.error) setSavedHyps((d.hypotheses || []).filter((entry: SavedHyp) => entry.hypothesis?.idea));
  }
  async function saveHyp(h: Hyp) {
    const d = await api.post<any>("/research/hypotheses", { hypothesis: h, context: {
      region: R.ctx.region, delay: R.ctx.delay, datasets: dsNames, field_ids: selFields.map((f) => f.id) } });
    if (d.error) return toastErr(d.error);
    await refreshSaved(); toast(d.duplicate ? "That hypothesis is already saved." : `Saved hypothesis #${d.id}.`, "ok");
  }
  async function saveAllHyps() {
    if (!hyps.length) return;
    let added = 0;
    for (const h of hyps) {
      const d = await api.post<any>("/research/hypotheses", { hypothesis: h, context: {
        region: R.ctx.region, delay: R.ctx.delay, datasets: dsNames, field_ids: selFields.map((f) => f.id) } });
      if (!d.error && !d.duplicate) added++;
    }
    await refreshSaved(); toast(`${added} new hypotheses saved; duplicates were kept once.`, "ok");
  }
  async function refreshNotebook() {
    const d = await api.get<any>("/research/notebook?limit=40");
    if (!d.error) setNotebook(d.entries || []);
  }
  async function suggestStudio() {
    if (!selFields.length) return toast("Select datafields first so suggestions stay grounded.", "warn");
    setStudioBusy(true);
    const d = await api.post<any>("/research/hypothesis-studio/suggest", {
      fields: fieldPayload(), limit: 8, context: { ...R.ctx, datasets: dsNames, field_ids: selFields.map((f) => f.id) }
    });
    setStudioBusy(false);
    if (d.error) return toastErr(d.error);
    setStudioSuggestions(d.hypotheses || []);
    toast(`${d.hypotheses?.length || 0} metadata-grounded hypotheses suggested.`, "ok");
  }
  async function openStudio(id: number) {
    const d = await api.get<any>(`/research/hypotheses/${id}/studio`);
    if (d.error) return toastErr(d.error);
    setStudioView(d); setStudioDraft({ ...(d.hypothesis || {}) });
    const latest=d.revisions?.[0];
    if(latest?.id){const ds=await api.get<any>(`/research/hypothesis-revisions/${latest.id}/decision-support`);setDecisionSupport(ds.error?null:ds)}else setDecisionSupport(null);
  }
  async function saveStudioSuggestion(h: any) {
    const d = await api.post<any>("/research/hypotheses", { hypothesis: h, context: {
      ...R.ctx, datasets: dsNames, fields: fieldPayload(), field_ids: selFields.map((f) => f.id) } });
    if (d.error) return toastErr(d.error);
    await refreshSaved(); await openStudio(d.id);
    toast(d.duplicate ? "Opened the existing hypothesis in Studio." : "Saved as a revisioned hypothesis.", "ok");
  }
  async function saveStudioRevision() {
    if (!studioView?.hypothesis_id) return;
    const d = await api.post<any>(`/research/hypotheses/${studioView.hypothesis_id}/revisions`, {
      hypothesis: studioDraft, note: "Edited in Hypothesis Studio", status: "active",
      context: { ...R.ctx, datasets: dsNames, fields: fieldPayload(), field_ids: selFields.map((f) => f.id) }
    });
    if (d.error) return toastErr(d.error);
    await openStudio(studioView.hypothesis_id); await refreshNotebook();
    toast(`Saved hypothesis revision ${d.revision}.`, "ok");
  }
  async function applyEvidenceDecision(decision:string){
    const latest=studioView?.revisions?.[0];if(!latest?.id)return;setDecisionBusy(true);
    const d=await api.post<any>(`/research/hypothesis-revisions/${latest.id}/decision`,{decision,note:noteText.trim()});setDecisionBusy(false);
    if(d.error)return toastErr(d.error);setNoteText("");await openStudio(studioView.hypothesis_id);await refreshNotebook();toast(`Evidence decision saved as revision ${d.revision||""}.`,"ok");
  }
  async function saveNotebookNote() {
    if (!noteText.trim()) return;
    const latest = studioView?.revisions?.[0];
    const d = await api.post<any>("/research/notebook", { kind: "note", title: studioView ? `Hypothesis #${studioView.hypothesis_id} note` : "Research note",
      body: noteText, hypothesis_id: studioView?.hypothesis_id || 0, hypothesis_revision_id: latest?.id || 0,
      tags: ["manual-note"], context: { ...R.ctx },
      attachments: noteRef.trim()&&noteRefKind!=="link"?[{label:noteRefLabel.trim()||noteRef.trim(),uri:noteRef.trim(),kind:noteRefKind}]:[],
      links: noteRef.trim()&&noteRefKind==="link"?[{label:noteRefLabel.trim()||noteRef.trim(),uri:noteRef.trim(),kind:"link"}]:[] });
    if (d.error) return toastErr(d.error);
    setNoteText("");setNoteRef("");setNoteRefLabel(""); await refreshNotebook();
    if (studioView) await openStudio(studioView.hypothesis_id);
    toast("Research note saved.", "ok");
  }
  async function fetchAlpha() {
    if (!alphaId.trim()) return toast("Enter a BRAIN alpha ID.", "warn");
    setAlphaBusy(true); const d = await api.get<any>(`/research/alpha/${encodeURIComponent(alphaId.trim())}`); setAlphaBusy(false);
    if (d.error) return toastErr(d.error); setSourceCode(d.expression || "");
    toast(d.expression ? "Fetched the source alpha code." : "Alpha found, but no code was returned.", d.expression ? "ok" : "warn");
  }
  async function replicateAlpha() {
    if (!selFields.length) return toast("Select target datafields first.", "warn");
    if (!alphaId.trim()) return toast("Enter a BRAIN alpha ID.", "warn");
    setAlphaBusy(true);
    const start = await api.post<any>("/research/replicate", { alpha_id: alphaId.trim(), fields: fieldPayload(),
      categories: fieldCategory, region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument, goal:[goal,transferNote].filter(Boolean).join("\n"), n: hypN });
    if (start.error || !start.job_id) { setAlphaBusy(false); return toastErr(start.error || "Could not start."); }
    let s: any = {}; for (;;) { s = await api.get(`/research/jobs/${start.job_id}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1400)); }
    setAlphaBusy(false); if (s.status !== "done") return toastErr(s.error || s.status);
    const list = s.result?.hypotheses || []; setSourceCode(s.result?.source?.expression || sourceCode); setHyps(list); setOtab("hyps");
    toast(`${list.length} transferable hypotheses curated from the source alpha.`, "ok");
  }

  // ── ideate (research) actions ──────────────────────────────────────────────
  async function uploadPaper(file: File) {
    const fd = new FormData(); fd.append("file", file); fd.append("pages", pages);
    toast("Reading PDF…");
    const d = await api.upload<{ text: string; chars: number; name: string; complete: boolean }>("/research/paper", fd);
    if (d.error) return toastErr(d.error);
    setPaperText(d.text); setPaperName(d.name);
    toast(`Loaded ${d.complete ? "the complete paper" : "the selected pages"} · ${d.chars.toLocaleString()} characters from ${d.name}.`, "ok");
  }
  function removePaper() { setPaperText(""); setPaperName(""); setPages(""); toast("Removed the uploaded paper."); }

  async function autoGoal() {
    if (!providers?.available.length) return toast("Chưa cấu hình nhà cung cấp AI.", "warn");
    if (!selFields.length && !paperText.trim()) return toast("Select some datafields (or upload a paper) first.", "warn");
    setGoalBusy(true);
    const d = await api.post<any>("/research/goal", {
      region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument,
      dataset_names: dsNames, fields: selFields.map((f) => ({ id: f.id, type: f.type, description: f.description })),
      categories: fieldCategory, paper_text: paperText,
    });
    setGoalBusy(false);
    if (d.error) return toastErr(d.error);
    if (d.goal) { setGoal(d.goal); toast("Goal drafted — edit as you like.", "ok"); }
    else toast("Couldn't generate a goal.", "warn");
  }

  async function pollResearch(id: string) {
    let s: any = {};
    while (mounted.current) {
      s = await api.get(`/research/jobs/${id}`);
      if (s.status !== "running") break;
      await new Promise((r) => setTimeout(r, 1400));
    }
    if (!mounted.current) return;
    setRBusy(false); setRJob("");
    if (s.status !== "done") {
      setResearchError(s.error || "Không hoàn tất tác vụ sinh giả thuyết. Có thể thử lại.");
      return;
    }
    const r = s.result || {};
    const list: Hyp[] = r.hypotheses || [];
    setHyps(list);
    setOtab("hyps");
    setResearchProvider(r.provider || "");
    if (!list.length) setResearchError("Nhà cung cấp không trả về giả thuyết.");
  }

  // The user decides when to use the current, potentially edited hypotheses in the instruction.
  async function composeFromHyps(list: Hyp[]) {
    const usable = list.filter((h) => h.idea.trim());
    if (!usable.length) return;
    const body = (transferNote?transferNote+"\n\n":"")+
      "Build alphas that TEST each of the researched hypotheses below. Focus on the HYPOTHESIS " +
      "(the economic mechanism) — any example expression only ILLUSTRATES the idea and is NOT a field " +
      "restriction. Use whichever of the selected datafields best express each hypothesis, drawing on " +
      "ALL of them across the batch where they fit.\n\n" +
      usable.map((h, i) => `${i + 1}. ${h.idea} — ${h.mechanism} (sign ${h.sign || "?"}, ~${h.horizon || "?"}d).`
        + (h.expression && h.expression_valid !== false ? ` Illustrative form: ${h.expression}` : "")).join("\n");
    setComposing(true);
    let master = body;
    if (providers?.available.length) {
      try {
        const start = await api.post<any>("/generate/rewrite", {
          prompt: body, region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument,
          universe: R.ctx.universe, dataset_names: dsNames, fields: fieldPayload(),
          categories: fieldCategory, max_operators: maxOps, n,
        });
        if (start.job_id) {
          let s: any = {};
          while (mounted.current) {
            s = await api.get(`/generate/jobs/${start.job_id}`);
            if (s.status !== "running") break;
            await new Promise((r) => setTimeout(r, 1400));
          }
          if (s.status === "done" && s.result?.prompt) master = s.result.prompt;
        }
      } catch { /* fall back to the plain composed body */ }
    }
    if (!mounted.current) return;
    setComposing(false);
    setPrompt(master);
    setHypIds(savedHyps.filter(entry => usable.some(h => h === entry.hypothesis)).map(x => x.id));
    setPromptHypothesis(usable.map(h => h.idea.trim()).join(" · "));
    setReqDatasets([]);   // research is grounded in the selected fields already
    setStage("generate");
    setOtab("expr");
    toast(master === body ? "Đã ghép giả thuyết vào chỉ dẫn bằng mẫu cục bộ." : "Đã tạo chỉ dẫn từ giả thuyết.", "ok");
  }

  async function runResearch() {
    if (!mayEdit || !providers?.available.length || rBusy) return;
    if (!general && !selFields.length) return toast("Select datafields, or enable General hypotheses.", "warn");
    setRBusy(true); setResearchError("");
    const start = await api.post<{ job_id: string; error?: string }>("/research/run", {
      category, region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument,
      dataset_names: dsNames, fields: fieldPayload(),
      categories: fieldCategory, goal:[goal,transferNote].filter(Boolean).join("\n"), paper_text: paperText, paper_name: paperName, paper_is_community: community,
      mode: rMode, max_operators: maxOps, n: hypN, economic_review: econ, general,
    });
    if (!mounted.current) return;
    if (start.error || !start.job_id) { setRBusy(false); setResearchError(start.error || "Không khởi động được tác vụ."); return; }
    setRJob(start.job_id); pollResearch(start.job_id);
  }

  // ── generate actions ───────────────────────────────────────────────────────
  async function pollGen(id: string) {
    let s: any = {};
    while (mounted.current) {
      s = await api.get(`/generate/jobs/${id}`);
      if (s.status !== "running") break;
      await new Promise((r) => setTimeout(r, 1400));
    }
    if (!mounted.current) return;
    setBusy(false); setGJob("");
    if (s.status !== "done") { setGenerationError(s.error || "Không hoàn tất tác vụ sinh công thức."); return; }
    const r = s.result || {};
    const all: string[] = r.valid || [];
    const fresh = all.filter((e) => !seen.includes(e));
    const dups = all.length - fresh.length;
    setValid(fresh); setRejected(r.rejected || []); setPicked([]);
    if (!all.length && !r.rejected?.length) setGenerationError("Nhà cung cấp không trả về công thức.");
    setSeen([...new Set([...seen, ...all])].slice(-2000));
    setMeta({ provider: r.provider, used: r.operators_used, fields: r.fields_used, origins: r.origins });
    if (r.source_warning) setGenerationError(r.source_warning);
    retryPlan(x => x + 1);
    setOtab("expr");
    toast(`${fresh.length} new via ${r.provider}${dups ? ` · ${dups} duplicate(s) skipped` : ""} · ${r.operators_used?.length || 0} operators.`);
  }

  async function autoRewrite() {
    if (!selFields.length) return toast("Select datafields in the Data Explorer first.", "warn");
    setRewriteBusy(true);
    const start = await api.post<any>("/generate/rewrite", {
      prompt:[prompt,transferNote].filter(Boolean).join("\n\n"), region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument, universe: R.ctx.universe,
      dataset_names: dsNames, fields: fieldPayload(), categories: fieldCategory, max_operators: maxOps, n,
    });
    if (start.error || !start.job_id) { setRewriteBusy(false); return toastErr(start.error || "Could not start."); }
    let s: any = {}; for (; ;) { s = await api.get(`/generate/jobs/${start.job_id}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1400)); }
    setRewriteBusy(false);
    if (s.status !== "done") return toastErr(s.error || s.status);
    if (s.result?.prompt) { setPrompt(s.result.prompt); toast("Rewrote into a rich instruction — datasets & operators are added at generation.", "ok"); }
  }

  async function explainOne(i: number, e: string) {
    if (expl[i]) { setExpl((m) => { const c = { ...m }; delete c[i]; return c; }); return; }
    setExplBusy(i);
    const r = await api.post<any>("/generate/explain", {
      expression: e, fields: fieldPayload(), region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument });
    setExplBusy(null);
    if (r.error) return toastErr(r.error);
    setExpl((m) => ({ ...m, [i]: r.explanation || "(no explanation)" }));
  }

  // Save the current instruction as a reusable Prompt Library entry, carrying its dataset knowledge
  // (the selected fields' datasets) and single/multi field mode, so it can be reopened later.
  async function saveToLibrary() {
    if (!prompt.trim()) return toast("Nothing to save — compose or write an instruction first.", "warn");
    setSaveBusy(true);
    const dsIds = [...new Set(selFields.map((f) => (f as any).dataset_id).filter(Boolean))] as string[];
    const start = await api.post<any>("/research/push", {
      scope: "generate", category: mode === "multi" ? "multi-field" : "single-field",
      region: R.ctx.region, body: prompt, dataset_names: dsIds, compose: false, source: "research",
    });
    if (start.error || !start.job_id) { setSaveBusy(false); return toastErr(start.error || "Could not save."); }
    let s: any = {}; for (; ;) { s = await api.get(`/research/jobs/${start.job_id}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1200)); }
    setSaveBusy(false);
    if (s.status !== "done") return toastErr(s.error || s.status);
    const r = s.result || {};
    toast(r.duplicate ? `Already in the Library as “${r.name}”.` : `Saved to Library as “${r.name}” (#${r.prompt_id}) with ${dsIds.length} dataset(s).`, "ok");
  }

  async function runGen() {
    if (!mayEdit || !providers?.available.length || busy || !allocation) return;
    if (!selFields.length) return toast("Select datafields in the Data Explorer first.", "warn");
    if (missingDs.length) return toast(`Fetch the required dataset(s) first: ${missingDs.join(", ")}.`, "warn");
    setBusy(true); setGenerationError(""); setValid([]); setRejected([]); setPicked([]);
    setOrigin({ fields: selFields.map(f => f.id),
      datasets: [...new Set(selFields.flatMap(f => f.dataset_id ? [f.dataset_id] : []))],
      hypothesis: promptHypothesis });
    const start = await api.post<{ job_id: string; error?: string }>("/generate/run", {
      mode, prompt:[prompt,transferNote].filter(Boolean).join("\n\n"), region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument,
      universe: R.ctx.universe, dataset_names: dsNames, fields: fieldPayload(),
      categories: fieldCategory, max_operators: maxOps, n, economic_review: econ,
      ensemble: !llmOnly, plan_seed: allocation.seed, allocations: allocation.allocations, hypothesis_ids: hypIds,
      allowed_operators: allowedOps, diversity_policy: diversityPolicy, novelty_pressure: Number(noveltyPressure), memory_policy: memoryPolicy,
    });
    if (!mounted.current) return;
    if (start.error || !start.job_id) { setBusy(false); setGenerationError(start.error || "Không khởi động được tác vụ."); return; }
    setGJob(start.job_id); pollGen(start.job_id);
  }

  const ctxLine = `${selFields.length} field(s) · ${categoryLabel} · ${R.ctx.region} D${R.ctx.delay}`;
  const providerName = providers?.used?.[0] || providers?.available?.[0];
  const model = providerName ? providers?.models?.[providerName] : undefined;
  const expressions = valid.filter(expression => picked.includes(expression));
  const draft: AlphaLabDraft | undefined = origin && mayEdit && expressions.length && !busy
    ? { ...scope, ...origin, expressions, rejected, version: 1, source: "Alpha Lab", provider: meta.provider,
        origins: selectedOrigins(expressions, meta.origins) }
    : undefined;
  const campaignReady = !!draft && draft.fields.length <= 300 && draft.datasets.length <= 100 && draft.expressions.length <= 300;

  return (
    <div className="research-workspace generation-page route-workspace">
      <WorkspaceHeading title="Alpha Lab" description="Tạo giả thuyết từ field đã chọn, kiểm công thức FastExpr và bàn giao bản nháp." />
      {incoming && !transferable && <p role="alert">Nguồn bàn giao khác tài khoản hoặc phạm vi thị trường.</p>}
      <div className="research-stepbar" aria-label="Các bước nghiên cứu">
        <a href="#lab-data">Dữ liệu</a>
        <button type="button" aria-pressed={stage === "ideate"} onClick={() => { setStage("ideate"); setOtab("hyps"); }}>Giả thuyết</button>
        <button type="button" aria-pressed={stage === "generate"} onClick={() => { setStage("generate"); setOtab("expr"); }}>Công thức</button>
      </div>
      <section id="lab-data" aria-label="Dữ liệu nguồn" className="research-source">
        <div>
          <h2>Dữ liệu nguồn</h2>
          <p>{workspaceScopeLabel(R.ctx)}{transferable && ' · ' + transferable.source}</p>
          {R.selFields.length ? <details open={selFields.length <= 5 || unavailableFields.length > 0}>
            <summary>{selFields.length}/{R.selFields.length} field dùng được · {R.selDatasets.length} dataset đã chọn · {usedDatasets.size} dataset có field dùng · {categoryLabel}</summary>
            {checkingFields && <p role="status">Đang kiểm tra metadata của các field đã chọn.</p>}
            {!checkingFields && unavailableFields.length>0 && <div role="status">
              <p>{unavailableFields.length} field chưa dùng được trong phạm vi này. Lựa chọn vẫn được giữ.</p>
              <ul>{unavailableFields.map(id=><li key={id}><code>{id}</code> · {
                lookup?.errors.has(id) ? "Không đọc được catalog" : lookup?.fields.some(field=>field.id===id)
                  ? "Dataset nguồn chưa được chọn" : "Chưa có metadata trong catalog của scope này"
              }</li>)}</ul>
            </div>}
            <ul>{selFields.map(field => <li key={field.id}><code>{field.id}</code> <small>{field.dataset_id}</small></li>)}</ul>
          </details> : <p>{R.selFields.length ? "Đang đọc metadata của field đã chọn." : "Chưa chọn field."}</p>}
          <Link to="/data">Chọn field trong Data Explorer</Link>
        </div>
        <div aria-label="Cấu hình AI">
          <h2>Cấu hình AI</h2>
          {!providers ? <p role="status">Đang đọc cấu hình AI…</p> : providers.error
            ? <p role="alert">Chưa đọc được cấu hình AI.</p>
            : !providerName ? <p>Chưa cấu hình nhà cung cấp AI.</p> : <dl>
              <div><dt>Nhà cung cấp ưu tiên</dt><dd>{providerName}</dd></div>
              <div><dt>Model</dt><dd>{model || "Chưa có thông tin model"}</dd></div>
            </dl>}
          <Link to="/settings?section=ai">Cài đặt AI</Link>
        </div>
      </section>
      <div className="dx-split research-columns">
      {/* ── setup ── */}
      <div className="panel" style={{ padding: 14 }}>
        <div className="dx-head">
          <h2>{stage === "ideate" ? "Thiết lập giả thuyết" : "Thiết lập công thức"}</h2>
          <span className="mut">{ctxLine}</span>
          {(rBusy || busy) ? <span className="badge ok" style={{ marginLeft: "auto" }}>{rBusy ? "researching" : "generating"}</span> : null}
        </div>

        {stage === "ideate" && researchError && <p role="alert" className="research-error">{researchError}</p>}
        {stage === "generate" && generationError && <p role="alert" className="research-error">{generationError}</p>}

        <div className="panel-scroll" style={{ paddingRight: 2 }}>
          {stage === "ideate" ? (
            <>
              <label className="fld"><span>Field combination</span>
                <select value={rMode} onChange={(e) => setRMode(e.target.value)}>
                  {RESEARCH_MODES.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
                </select></label>
              <div className="dx-filters" style={{ marginTop: 8 }}>
                <button type="button" className={"pill" + (general ? " on" : "")} aria-pressed={general} onClick={() => setGeneral((v) => !v)}
                  title="Create portable mechanisms now and bind them to selected fields later">General hypotheses{general ? " ✓" : ""}</button>
              </div>
              <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 3 }}>{RESEARCH_MODES.find((m) => m.id === rMode)?.hint}</div>

              <label className="fld" style={{ marginTop: 10 }}>
                <span className="dx-head">Mục tiêu nghiên cứu
                  <button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={autoGoal} disabled={goalBusy}
                    title="Let AI draft a goal from your selected data (or the uploaded paper)">
                    {goalBusy ? <span className="spin" /> : "✦ Auto"}</button></span>
                <textarea aria-label="Mục tiêu nghiên cứu" value={goal} onChange={(e) => setGoal(e.target.value)} style={{ minHeight: 46 }}
                  placeholder="e.g. short-horizon reaction to negative news in liquid names" /></label>

              {savedHyps.length ? <details className="panel" style={{ padding: 10, marginTop: 12 }}>
                <summary style={{ cursor: "pointer", fontWeight: 600 }}>Saved hypotheses ({savedHyps.length})</summary>
                {savedHyps.slice(0, 20).map((x) => <div key={x.id} style={{ display: "flex", gap: 8, padding: "6px 0", borderBottom: "1px solid var(--line)" }}>
                  <span className="mut" style={{ flex: 1, fontSize: "var(--text-label)" }}>#{x.id} {x.hypothesis.idea}</span>
                  <button className="btn ghost sm" onClick={() => openStudio(x.id)}>Studio</button>
                  <button className="btn ghost sm" onClick={() => { setHyps([x.hypothesis]); composeFromHyps([x.hypothesis]); }}>Use</button>
                  <button className="btn ghost sm" onClick={() => { setHyps([x.hypothesis]); setAllowedOps([]); composeFromHyps([x.hypothesis]); toast("Choose operator constraints in Strategy Lab, or generate unconstrained variants."); }}>Explore ops</button>
                </div>)}
              </details> : null}

              <details className="panel" open={!!studioView || !!studioSuggestions.length} style={{ padding: 10, marginTop: 12 }}>
                <summary style={{ cursor: "pointer", fontWeight: 600 }}>Hypothesis Studio · revisions, typed families & notebook</summary>
                <div className="mut" style={{ fontSize: "var(--text-label)", margin: "6px 0" }}>Suggestions below are grounded in selected field metadata but remain speculative until simulation evidence exists.</div>
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  <button className="btn ghost sm" onClick={suggestStudio} disabled={studioBusy || !selFields.length}>{studioBusy ? <span className="spin" /> : "✦ Suggest from selected fields"}</button>
                  {studioView ? <span className="badge ok">Hypothesis #{studioView.hypothesis_id} · {studioView.revisions?.length || 0} revision(s)</span> : null}
                </div>
                {studioSuggestions.length ? <div style={{ marginTop: 8 }}>
                  {studioSuggestions.slice(0, 8).map((h, i) => <div key={i} style={{ borderTop: "1px solid var(--line)", padding: "7px 0" }}>
                    <div style={{ fontSize: "var(--text-label)" }}>{h.idea}</div><div className="mut" style={{ fontSize: "var(--text-label)" }}>{h.evidence_status} · {h.source_fields?.join(", ")}</div>
                    <button className="btn ghost sm" style={{ marginTop: 4 }} onClick={() => saveStudioSuggestion(h)}>Save & inspect</button>
                  </div>)}
                </div> : null}
                {studioView ? <div style={{ marginTop: 10, borderTop: "1px solid var(--line)", paddingTop: 8 }}>
                  <label className="fld"><span>Hypothesis statement</span><textarea value={studioDraft.idea || ""} onChange={e => setStudioDraft((x:any)=>({ ...x, idea:e.target.value }))} /></label>
                  <label className="fld"><span>Mechanism / rationale</span><textarea value={studioDraft.mechanism || ""} onChange={e => setStudioDraft((x:any)=>({ ...x, mechanism:e.target.value }))} /></label>
                  <label className="fld"><span>Falsification criterion</span><textarea value={studioDraft.falsification || ""} onChange={e => setStudioDraft((x:any)=>({ ...x, falsification:e.target.value }))} /></label>
                  <div style={{display:"flex",gap:6,flexWrap:"wrap",alignItems:"center"}}><button className="btn sm" onClick={saveStudioRevision}>Save new revision</button><button className="btn ghost sm" onClick={()=>openStudio(studioView.hypothesis_id)}>Refresh evidence</button><button className="btn ghost sm" onClick={()=>nav(`/graph?hypothesis=${studioView.hypothesis_id}`)}>Open Research Graph</button></div>
                  {decisionSupport?<div className="request-ledger" style={{marginTop:8}}><b>Evidence decision support · {String(decisionSupport.decision||decisionSupport.state||"inconclusive").replace(/_/g, " ")}</b><span>{decisionSupport.rationale||decisionSupport.note||"Descriptive support only; ACE never rewrites the thesis automatically."}</span><span>Measured matches {decisionSupport.evidence?.matched_trials??decisionSupport.basis?.matched_trials??0} · pass rate {decisionSupport.evidence?.explicit_pass_rate==null&&decisionSupport.basis?.explicit_pass_rate==null?"—":`${(100*Number(decisionSupport.evidence?.explicit_pass_rate??decisionSupport.basis?.explicit_pass_rate)).toFixed(1)}%`}</span><div style={{display:"flex",gap:5,flexWrap:"wrap"}}>{[["continue","Continue"],["refine","Needs refinement"],["retire","Retire"],["inconclusive","Inconclusive"]].map(([v,l])=><button key={v} className="btn ghost sm" disabled={decisionBusy} onClick={()=>applyEvidenceDecision(v)}>{l}</button>)}</div></div>:null}
                  {studioView.revisions?.[0] ? <div style={{ marginTop: 8 }}>
                    <div className="mut" style={{ fontSize: "var(--text-label)" }}>Latest revision {studioView.revisions[0].revision} · measured matches {studioView.revisions[0].evidence?.matched_trials || 0} · explicit passes {studioView.revisions[0].evidence?.explicit_passes || 0}</div>
                    <div style={{ marginTop: 6 }}>{(studioView.revisions[0].implementation_families || []).slice(0, 6).map((f:any)=><div key={f.label} style={{ marginBottom: 5 }}><span className="badge">{f.family}</span> <code>{f.skeleton}</code><div className="mut" style={{ fontSize: "var(--text-label)" }}>{f.rationale}</div></div>)}</div>
                  </div> : null}
                  <div className="dx-head" style={{ marginTop: 10 }}><b>Research notebook</b><span className="mut">linked to this hypothesis</span></div>
                  <div className="generation-note-grid"><input value={noteText} onChange={e=>setNoteText(e.target.value)} placeholder="Decision, observation, next test…"/><button className="btn ghost sm" onClick={saveNotebookNote}>Save note</button><input value={noteRef} onChange={e=>setNoteRef(e.target.value)} placeholder="Optional link / screenshot / file reference"/><div className="workspace-controls"><input value={noteRefLabel} onChange={e=>setNoteRefLabel(e.target.value)} placeholder="Reference label" style={{width:130}}/><select value={noteRefKind} onChange={e=>setNoteRefKind(e.target.value)}><option value="link">Link</option><option value="screenshot">Screenshot ref</option><option value="file">File ref</option></select></div></div>
                  {(studioView.notebook || []).slice(0, 6).map((n:any)=><div key={n.id} className="mut" style={{ fontSize: "var(--text-label)", padding: "5px 0", borderBottom:"1px solid var(--line)" }}><b>{n.kind}</b> · {n.body}{(n.links||n.attachments||[]).length?` · refs ${(n.links||n.attachments||[]).length}`:""}</div>)}
                </div> : <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 8 }}>{notebook.length} notebook entries in your local research history.</div>}
              </details>

              <div className="dx-head" style={{ marginTop: 12 }}><b>Research paper</b>
                <span className="mut">optional — extract a mechanism to adapt</span></div>
              <div className="dx-filters" style={{ marginBottom: 6 }}>
                <button type="button" className={"pill" + (community ? " on" : "")} aria-pressed={community} onClick={() => setCommunity((v) => !v)}
                  title="A WorldQuant community paper is mapped strictly to selected datasets and fields.">
                  WorldQuant Community Paper</button>
              </div>
              <div className="workspace-controls">
                <label className="fld" style={{ width: 160 }}><span>Pages · optional</span>
                  <input value={pages} onChange={(e) => setPages(e.target.value)} placeholder="blank = complete paper" title="Leave blank to parse every page. Enter a range only when you intentionally restrict the source." /></label>
                <button className="btn ghost sm" onClick={() => fileRef.current?.click()}>Upload PDF</button>
                <input ref={fileRef} type="file" accept="application/pdf" style={{ display: "none" }}
                  onChange={(e) => { const f = e.target.files?.[0]; if (f) uploadPaper(f); }} />
                {paperName ? <span className="badge ok">{paperName} · {pages.trim() ? `pages ${pages}` : "complete paper"}</span> : null}
                {(paperName || paperText) ? <button className="btn ghost sm" onClick={removePaper} title="Remove the uploaded paper">✕</button> : null}
              </div>
              <textarea value={paperText} onChange={(e) => setPaperText(e.target.value)} style={{ minHeight: 46, marginTop: 8 }}
                placeholder="…or paste the complete paper text here" />

              <details className="panel" style={{ padding: 10, marginTop: 12 }}>
                <summary style={{ cursor: "pointer", fontWeight: 600 }}>Reuse a BRAIN alpha by its thesis</summary>
                <div className="mut" style={{ fontSize: "var(--text-label)", margin: "6px 0" }}>Fetch its code, extract the durable mechanism, then test transferability against your selected field descriptions. Blind field substitution is rejected.</div>
                <div style={{ display: "flex", gap: 8 }}>
                  <input value={alphaId} onChange={(e) => setAlphaId(e.target.value)} placeholder="BRAIN alpha ID" />
                  <button className="btn ghost sm" onClick={fetchAlpha} disabled={alphaBusy}>{alphaBusy ? <span className="spin" /> : "Fetch code"}</button>
                  <button className="btn sm" onClick={replicateAlpha} disabled={alphaBusy || !selFields.length}>{alphaBusy ? <span className="spin" /> : "Curate hypotheses"}</button>
                </div>
                {sourceCode ? <code style={{ display: "block", marginTop: 8, wordBreak: "break-all" }}>{sourceCode}</code> : null}
              </details>

              <div className="workspace-controls" style={{ marginTop: 12 }}>
                <label className="fld" style={{ width: 90 }}><span>Hypotheses</span>
                  <NumberInput min={1} fallback={6} value={hypN} onChange={setHypN} /></label>
                <label className="fld" style={{ width: 84 }}><span>Max Ops</span>
                  <NumberInput min={1} max={12} fallback={6} value={maxOps} onChange={setMaxOps} /></label>
                <button type="button" className={"pill" + (econ ? " on" : "")} aria-pressed={econ} onClick={() => setEcon((v) => !v)}
                  title="An LLM drops hypotheses/expressions with no economic sense.">econ{econ ? " ✓" : ""}</button>
                <button type="button" className="btn" onClick={runResearch}
                  disabled={!mayEdit || !providerName || (!selFields.length && !general) || rBusy || composing}>
                  {rBusy ? "Đang sinh giả thuyết…" : "Sinh giả thuyết"}</button>
              </div>
            </>
          ) : (
            <>
              <div className="dx-filters" style={{ marginBottom: 8 }}>
                <button type="button" className={"pill" + (mode === "single" ? " on" : "")} aria-pressed={mode === "single"} onClick={() => setMode("single")}>Single Field (Deep)</button>
                <button type="button" className={"pill" + (mode === "multi" ? " on" : "")} aria-pressed={mode === "multi"} onClick={() => setMode("multi")}>Multi Field (≤2 Categories)</button>
                <button type="button" className={"pill" + (econ ? " on" : "")} aria-pressed={econ} onClick={() => setEcon((v) => !v)}
                  title="Before showing results, an LLM drops expressions with no economic sense so you don't waste simulations.">econ{econ ? " ✓" : ""}</button>
              </div>
              {mode === "multi" && nCats > 2 &&
                <div className="mut" style={{ fontSize: "var(--text-label)", color: "var(--warn)", marginBottom: 8 }}>
                  {nCats} categories selected — expressions restricted to at most 2 per expression.</div>}
              {allowedOps.length ? (
                <div className="dx-filters" style={{ marginBottom: 8, fontSize: "var(--text-label)",
                  color: "var(--acc)", background: "var(--acc-weak)", border: "1px solid var(--acc-line)", borderRadius: "var(--radius)", padding: "6px 10px" }}>
                  <span>🔒 Constrained to {allowedOps.length} operator(s) from Strategy Lab: <span className="mut" title={allowedOps.join(", ")}>{allowedOps.slice(0, 8).join(", ")}{allowedOps.length > 8 ? "…" : ""}</span></span>
                  <button className="pill sm" style={{ marginLeft: "auto" }} onClick={() => setAllowedOps([])} title="Remove the operator constraint">clear ✕</button>
                </div>) : null}

              <label className="fld"><span>Chỉ dẫn sinh công thức</span>
                <textarea value={prompt} onChange={(e) => setPrompt(e.target.value)} style={{ minHeight: 96 }}
                  placeholder="Describe the economic ideas to explore, or leave blank for grounded auto-generation." /></label>
              <Link to="/operators">Tra chữ ký và ví dụ operator</Link>

              {libPrompts.length > 0 &&
                <div className="dx-filters wrap" style={{ marginTop: 8 }}>
                  <span className="mut" style={{ fontSize: "var(--text-label)" }}>From Library:</span>
                  {libPrompts.slice(0, 8).map((p) => <button type="button" key={p.id} className="pill" title={p.name}
                    onClick={() => { setPrompt(p.body); setPromptHypothesis(""); setHypIds([]); setReqDatasets(p.datasets || []); toast(`Loaded “${p.name}” (#${p.id}).`); }}>
                    {p.name.length > 20 ? p.name.slice(0, 20) + "…" : p.name} <span className="mut">#{p.id}</span></button>)}
                </div>}
              {missingDs.length ? <div className="mut" style={{ fontSize: "var(--text-label)", color: "var(--warn)", marginTop: 8 }}>
                ⚠ This strategy needs data you haven't fetched: <b>{missingDs.join(", ")}</b>. Fetch it in the Data Explorer and select its fields first.
              </div> : null}

              <div className="dx-filters" style={{ marginTop: 8 }}>
                <button className="btn ghost sm" onClick={autoRewrite} disabled={rewriteBusy || busy}
                  title="Compose a rich, self-contained master prompt from whatever's here (or from scratch) — no ideation needed.">
                  {rewriteBusy ? <><span className="spin" /> Composing…</> : "✦ Compose Complex Prompt"}</button>
                <button className="btn ghost sm" onClick={saveToLibrary} disabled={saveBusy || !prompt.trim()}
                  title="Save this instruction to the Prompt Library with its dataset knowledge, reusable later.">
                  {saveBusy ? <><span className="spin" /> Saving…</> : "＋ Save to Library"}</button>
              </div>

              <div style={{ display: "flex", gap: 8, alignItems: "end", marginTop: 10, flexWrap: "wrap" }}>
                <label className="fld" style={{ width: 84 }}><span>Max Ops</span>
                  <NumberInput min={1} max={12} fallback={4} value={maxOps} onChange={setMaxOps} /></label>
                <label className="fld" style={{ width: 84 }}><span>Count</span>
                  <NumberInput min={1} fallback={12} value={n} onChange={setN} /></label>
                <label className="fld" style={{ minWidth: 170 }}><span>Research diversity</span><select value={diversityPolicy} onChange={(e)=>setDiversityPolicy(e.target.value as "quality"|"balanced"|"novelty")}><option value="quality">Quality prior</option><option value="balanced">Balanced Alpha-DNA</option><option value="novelty">Novelty first</option></select></label>
                <label className="fld" style={{ minWidth: 145 }}><span>Novelty {Math.round(Number(noveltyPressure)*100)}%</span><input type="range" min="0" max="1" step="0.05" value={Number(noveltyPressure)} onChange={(e)=>setNoveltyPressure(Number(e.target.value))}/></label>
                <label className="fld" style={{ minWidth: 180 }}><span>Research memory</span><select value={memoryPolicy} onChange={(e)=>setMemoryPolicy(e.target.value as "observe"|"adaptive"|"avoid_failed")}><option value="observe">Observe only</option><option value="adaptive">Adaptive · avoid repeated failures</option><option value="avoid_failed">Strict · skip failed families</option></select></label>
                <label><input type="checkbox" checked={llmOnly} disabled={busy}
                  onChange={ev => setLlmOnly(ev.currentTarget.checked)} /> Chỉ dùng LLM</label>
                <div role="status" className="mut" style={{flexBasis:"100%"}}>
                  {allocation ? <>Suất đề xuất · {Object.entries(allocation.allocations).map(([arm,count]) =>
                    (arm === "llm" ? "LLM" : arm) + " " + count).join(" · ")}
                    {!llmOnly && <div>Đây là mục tiêu phân bổ. Kết quả sau lọc có thể khác số suất.</div>}</>
                    : planError ? <>{planError} <button className="btn sm" onClick={() => retryPlan(x => x+1)}>Tính lại</button></> : "Đang tính phân bổ nguồn…"}
                </div>
                <button type="button" className="btn" onClick={runGen}
                  disabled={!mayEdit || !providerName || !allocation || !selFields.length || !!missingDs.length || busy || composing}>
                  {busy ? "Đang sinh công thức…" : "Sinh công thức"}</button>
              </div>
              {meta.used?.length ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 8 }}>operators this batch: {meta.used.join(", ")}</div> : null}
            </>
          )}
        </div>
      </div>

      {/* ── output ── */}
      <section aria-label="Kết quả Alpha Lab" className="panel" style={{ padding: 14 }}>
        <div className="dx-head">
          <div className="seg">
            <button type="button" className={"seg-btn" + (otab === "hyps" ? " on" : "")} aria-pressed={otab === "hyps"} onClick={() => setOtab("hyps")}>Giả thuyết{hyps.length ? ` (${hyps.length})` : ""}</button>
            <button type="button" className={"seg-btn" + (otab === "expr" ? " on" : "")} aria-pressed={otab === "expr"} onClick={() => setOtab("expr")}>FastExpr{valid.length ? ` (${valid.length})` : ""}</button>
          </div>
          {otab === "hyps" && hyps.length ? <>
            <button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={saveAllHyps}>Save all uniquely</button>
            <button type="button" className={"pill sm" + (sortConf ? " on" : "")} aria-pressed={sortConf} onClick={() => setSortConf((v) => !v)} title="Sort by AI confidence">★ sort</button>
            <button type="button" className="btn sm" onClick={() => composeFromHyps(hyps)} disabled={composing || rBusy || busy || !mayEdit}
              title="Re-compose these hypotheses into the Generate instruction">
              {composing ? "Đang soạn chỉ dẫn…" : "Dùng giả thuyết để soạn chỉ dẫn"}</button>
          </> : null}
          {otab === "expr" && valid.length ? <>
            <span className="mut">{valid.length} hợp lệ · {rejected.length} bị loại · {expressions.length} đã chọn</span>
            <button type="button" className="btn ghost sm" onClick={() => setPicked(expressions.length === valid.length ? [] : valid)}>
              {expressions.length === valid.length ? "Bỏ chọn tất cả" : "Chọn tất cả công thức"}
            </button>
            <button className="btn ghost sm" onClick={() => { navigator.clipboard?.writeText(valid.join("\n")); toast("Copied."); }}>Sao chép công thức hợp lệ</button>
          </> : null}
        </div>

        <div className="panel-scroll">
          {otab === "hyps" ? (
            !hyps.length ? <div className="empty">Giả thuyết sẽ xuất hiện ở đây để bạn đọc và chỉnh trước khi soạn chỉ dẫn.</div> :
              <div className="research-result-list">
                {researchProvider && <p>Giả thuyết từ {researchProvider}. Nội dung có thể chỉnh sửa trước khi soạn chỉ dẫn.</p>}
                {(sortConf ? hyps.map((h, index) => ({ h, index })).sort((a, b) => (b.h.confidence || 0) - (a.h.confidence || 0))
                  : hyps.map((h, index) => ({ h, index }))).map(({ h, index }) => (
                  <div key={index} className="panel" style={{ padding: "10px 12px", boxShadow: "none" }}>
                    <label className="fld"><span>Giả thuyết {index + 1}</span>
                      <textarea value={h.idea} onChange={event => {
                        const idea = event.target.value;
                        setHyps(rows => rows.map((row, i) => i === index ? { ...row, idea } : row));
                      }} />
                    </label>
                    <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 3 }}>{h.mechanism}</div>
                    <div className="dx-filters" style={{ marginTop: 6, marginBottom: 4 }}>
                      {h.confidence ? <span className="badge" style={{ background: "var(--ok-weak)", color: "var(--ok)" }}>{"★".repeat(h.confidence)} {h.confidence}/5</span> : null}
                      {h.sign ? <span className="badge" style={{ background: "var(--acc-weak)", color: "var(--acc)" }}>sign {h.sign}</span> : null}
                      {h.horizon ? <span className="badge" style={{ background: "var(--faint)", color: "var(--mut)" }}>~{h.horizon}d</span> : null}
                      <button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={() => saveHyp(h)}>Save unique</button>
                      {h.expression ? (h.expression_valid === false
                        ? <span className="badge bad" title={(h.expression_issues || []).join(", ")}>invalid expr</span>
                        : <span className="badge ok">valid</span>) : null}
                    </div>
                    {h.falsification ? <div className="mut" style={{ fontSize: "var(--text-label)" }}><b>Falsify:</b> {h.falsification}</div> : null}
                    {h.field_requirements ? <div className="mut" style={{ fontSize: "var(--text-label)" }}><b>Needs:</b> {h.field_requirements}</div> : null}
                    {h.expression ? <code style={{ display: "block", background: "var(--surface-2)", padding: "6px 8px", borderRadius: "var(--radius)" }}>{h.expression}</code> : null}
                  </div>
                ))}
              </div>
          ) : (
            !valid.length && !rejected.length ? <div className="empty">Sinh công thức từ chỉ dẫn của bạn để xem kết quả kiểm FastExpr.</div> :
              <>
                {meta.provider && <p>Công thức từ {meta.provider}</p>}
                {valid.length > 0 && <div className="research-transfer-actions workspace-controls">
                  <button type="button" className="btn ghost sm" disabled={!draft}
                    onClick={() => nav("/simulate", { state: { alphaLabDraft: draft } })}>Xem bản nháp Simulation</button>
                  <button type="button" className="btn ghost sm" disabled={!draft}
                    onClick={() => nav("/evolution", { state: { alphaLabDraft: draft } })}>Xem bản nháp Evolution</button>
                  {draft && <TransferToCampaign market={R.ctx} account={R.accountKey} disabled={!campaignReady}
                    review={draft} source={{ kind: "ALPHA_LAB", expressions, fields: draft.fields, datasets: draft.datasets }} />}
                  {draft && !campaignReady && <p role="status">Danh sách vượt giới hạn nguồn của Chiến dịch Regular.</p>}
                </div>}
                {(meta.used?.length || meta.fields?.length) ? (
                  <div className="dx-filters wrap" style={{ marginBottom: 6, fontSize: "var(--text-label)" }}>
                    <span className="badge" style={{ background: "var(--acc-weak)", color: "var(--acc)" }}>{meta.used?.length || 0} operators</span>
                    <span className="badge" style={{ background: "var(--acc-weak)", color: "var(--acc)" }}>{meta.fields?.length || 0} fields</span>
                    <span className="badge" style={{ background: "var(--faint)", color: "var(--mut)" }}>{seen.length} seen total</span>
                  </div>
                ) : null}
                {valid.map((e, i) => <div key={i} style={{ borderBottom: "1px solid var(--line)", padding: "6px 8px" }}>
                  <div style={{ display: "flex", alignItems: "flex-start", gap: 8 }}>
                    <label className="research-expression">
                      <input type="checkbox" aria-label={`Chọn công thức ${i + 1}`} checked={picked.includes(e)}
                        onChange={event => setPicked(rows => event.target.checked ? [...rows, e] : rows.filter(row => row !== e))} />
                      <span><code>{e}</code><small style={{display:"block"}}>{originLabel(meta.origins?.[e])}</small></span>
                    </label>
                    <button className="btn ghost sm" style={{ flex: "0 0 auto" }} onClick={() => explainOne(i, e)} disabled={explBusy === i}
                      title="Explain the economic idea of this alpha">{explBusy === i ? <span className="spin" /> : (expl[i] ? "Hide" : "Explain")}</button>
                  </div>
                  {expl[i] ? <div className="mut" style={{ fontSize: "var(--text-label)", lineHeight: 1.5, marginTop: 4 }}>{expl[i]}</div> : null}
                </div>)}
                {rejected.length > 0 && <>
                  <div className="dx-head" style={{ marginTop: 10 }}><strong>Công thức bị loại ({rejected.length})</strong></div>
                  {rejected.slice(0, 8).map((r, i) => (
                    <div key={i} style={{ padding: "4px 8px", fontSize: "var(--text-label)" }}>
                      <code className="mut">{r.expr}</code> <span style={{ color: "var(--bad)" }}>{r.issues.join(", ")}</span></div>))}
                </>}
              </>
          )}
        </div>
      </section>
      </div>
    </div>
  );
}
