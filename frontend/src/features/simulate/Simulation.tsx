import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch } from "../../lib/store";
import { DraftReceiver } from "../memetic/DraftReceiver";
import type { RegularDraft } from "../memetic/model";
import { usePersistentState, useWorkspaceStorage } from "../../lib/persist";
import { NumberInput } from "../../lib/NumberInput";
import { AlphaCell } from "../../lib/AlphaCell";
import { useToast } from "../../lib/toast";
import { AlphaLabDraftReview } from "../generate/AlphaLabDraftReview";
import { selectedOrigins, originLabel, type OriginMap, type MarketSettings, matchesLabScope, type AlphaLabDraft } from "../generate/researchDraft";
import { ActionDialog, ExecutionFacts, ExecutionScope } from "../ExecutionWorkspace";
import { WorkspaceHeading } from "../ReviewWorkspace";
import { startSimulation } from "./simulationRequest";
import { SimulationReceipts } from "./SimulationReceipts";
import { MyAlphasRerun } from "./MyAlphasRerun";

const num = (v: any) => (v == null ? "—" : (+v).toFixed(3));
type TransferConfig={universes:string[];neutralizations:string[]};

// Simulation + the success gate. Alphas run across the chosen universes/neutralizations;
// each is judged against every gate metric (delay 0 is strict on Sharpe/Fitness). Tags are
// the user's own. Correlations require the (optional) submission check.
//
// All configuration is persisted, so leaving the screen and returning (or a full reload)
// keeps every setting — it never resets to the data-fetch context. A running job is
// reconnected on mount so its live progress reappears instead of vanishing.
export function Simulation() {
  const { search } = useLocation();
  const { accountKey, ctx } = useResearch();
  if (accountKey && new URLSearchParams(search).get("from") === "my-alphas") {
    return <MyAlphasRerun key={accountKey} account={accountKey} />;
  }
  return <DraftReceiver target="simulation">{draft=><SimulationWorkspace key={JSON.stringify([ctx, draft?.draft_id])} draft={draft}/>}</DraftReceiver>;
}

function SimulationWorkspace({draft}:{draft?:RegularDraft}) {
  const R = useResearch();
  const workspace = useWorkspaceStorage();
  const { toast, toastErr } = useToast();
  const location = useLocation();
  const labDraft = (location.state as { alphaLabDraft?: AlphaLabDraft } | null)?.alphaLabDraft;
  const [appliedLab, setAppliedLab] = useState("");
  const labMatched = matchesLabScope(labDraft, { account: R.accountKey, market: R.ctx });

  const profile=[R.accountKey,R.ctx.instrument,R.ctx.region,R.ctx.delay,R.ctx.universe].join("-");
  const [firstProfile]=useState(()=>{
    if(draft)return "";
    const key=workspace.key("sim:original-profile");
    try {
      const original=localStorage.getItem(key);
      if(original)return original;
      localStorage.setItem(key,profile);return profile;
    }catch{return "";}
  });
  const scoped=(name:string)=>firstProfile===profile?"sim:"+name:"sim:profile:"+profile+":"+name;
  const [origins,setOrigins]=usePersistentState<OriginMap>(scoped("origins"),{});
  const [previous,setPrevious]=usePersistentState<{expr:string;settings:MarketSettings;origins:OriginMap}|null>(scoped("previous"),null);
  const [sampleSeed,seedSample]=usePersistentState(scoped("sample-seed"),crypto.getRandomValues(new Uint32Array(1))[0]);
  const [expr, setExpr] = usePersistentState(scoped("expr"), draft?.expressions[0] ?? "");
  const [unis, setUnis] = usePersistentState<string[]>(scoped("unis"), [R.ctx.universe]);
  const [neuts, setNeuts] = usePersistentState<string[]>(scoped("neuts"), [draft?.settings.neutralization ?? "INDUSTRY"]);
  const [decay, setDecay] = usePersistentState(scoped("decay"), draft?.settings.decay ?? 4);
  const [trunc, setTrunc] = usePersistentState(scoped("trunc"), draft?.settings.truncation ?? 0.08);
  const [conc, setConc] = usePersistentState("sim:conc", 3);
  const [multi, setMulti] = usePersistentState("sim:multi", 10);
  const [resourceProfile, setResourceProfile] = usePersistentState<"custom"|"economy"|"balanced"|"aggressive">("sim:resource-profile", "custom");
  const [adaptiveOrchestration, setAdaptiveOrchestration] = usePersistentState("sim:adaptive-orchestration", true);
  const [testPeriod, setTestPeriod] = usePersistentState(scoped("testperiod:v3"), draft ? draft.settings.testPeriod || "P0Y0M0D" : "P3Y0M0D");
  const [gate, setGate] = usePersistentState(scoped("gate"), { sharpe: 1.58, fitness: 1.0, max_turnover: 0.7, max_corr: 0.7 });
  const [winAbove, setWinAbove] = usePersistentState("sim:winabove", 2.0);
  const [checkSub, setCheckSub] = usePersistentState("sim:checksub", false);
  // Exact simulation-cache policy is explicit: fresh BRAIN work, reuse exact hits + simulate misses,
  // or cache-only inspection with zero BRAIN calls.
  const [cachePolicy, setCachePolicy] = usePersistentState<"fresh"|"prefer_cache"|"cache_only">("sim:cache-policy", "fresh");
  const [rangeFrom, setRangeFrom] = usePersistentState(scoped("rangefrom-zero-based"), 0);
  const [rangeTo, setRangeTo] = usePersistentState(scoped("rangeto"), 0);   // 0 = to the end
  const [rnd, setRnd] = usePersistentState(scoped("rnd"), false);           // randomize configs before range
  // engine settings — every one is toggleable and persisted
  const [pasteur, setPasteur] = usePersistentState(scoped("pasteur"), draft?.settings.pasteurization ?? "ON");
  const [nanH, setNanH] = usePersistentState(scoped("nan"), draft?.settings.nanHandling ?? "OFF");
  const [maxTrade, setMaxTrade] = usePersistentState(scoped("maxtrade"), draft?.settings.maxTrade ?? "OFF");
  // tags live in Settings' localStorage keys (shared). Read on mount (picks up Settings edits when
  // navigating here) and written back on change, so Settings and Simulation stay in sync and the
  // saved tag is always what's applied on simulate.
  const [tag, setTag] = useState(() => localStorage.getItem("ace2-tag") || "");
  const [winnerTag, setWinnerTag] = useState(() => localStorage.getItem("ace2-winnertag") || "");
  useEffect(() => { localStorage.setItem("ace2-tag", tag); }, [tag]);
  useEffect(() => { localStorage.setItem("ace2-winnertag", winnerTag); }, [winnerTag]);

  const [busy, setBusy] = useState(false);
  const [intent, setIntent] = useState<{ endpoint: string; payload: Record<string, unknown>; total: number; count: number;
    scopeKey: string; override?: string[] } | null>(null);
  const [prog, setProg] = useState<{ done: number; total: number; msg: string; batchTotal?:number; batchComplete?:number; batchActive?:number; batchQueued?:number; batchFailed?:number; longestActive?:number; inflightConfigs?:number; queuedConfigs?:number; workerTotal?:number; workerActive?:number; configsSucceeded?:number; configsFailed?:number; configsRetried?:number; configsRecovered?:number; throughput?:number; avgBatchSeconds?:number; effectiveBatchSize?:number; effectiveConcurrency?:number; resourceProfile?:string; throttleEvents?:number; waveCount?:number } | null>(null);
  const [res, setRes] = usePersistentState<any | null>(scoped("res"), null);
  const [jobId, setJobId] = usePersistentState<string>(scoped("job"), "");
  const [estimate,setEstimate]=useState<any>(null);
  const transferStudy=R.transferStudy;
  const [transferChoices,setTransferChoices]=useState<Record<string,TransferConfig>>({});
  const [transferOptions,setTransferOptions]=useState<any[]>([]);
  const [transferSheetOpen,setTransferSheetOpen]=useState(false);
  const [lastJob, setLastJob] = usePersistentState(scoped("last-job-id"), "");
  const sending = useRef(false);
  const jobRef = useRef<string>(jobId);
  jobRef.current = jobId;

  const marketOptions = (R.options || []).filter(o => o.instrument === R.ctx.instrument &&
    o.region === R.ctx.region && Number(o.delay) === Number(R.ctx.delay));
  const universes = [...new Set(marketOptions.flatMap(o => o.universes || []))];
  const neutOpts = useMemo<string[]>(() => {
    const recs = (R.options || []).filter((o) => o.instrument === R.ctx.instrument && o.region === R.ctx.region && Number(o.delay) === Number(R.ctx.delay));
    return [...new Set<string>(recs.flatMap((o) => (o.neutralizations || []).map(String)))];
  }, [R.options, R.ctx]);
  useEffect(()=>{if(transferStudy && cachePolicy !== "cache_only")api.get<any>("/regions/info").then(d=>setTransferOptions(d.options||[]))},[transferStudy?.id,cachePolicy]);
  const optionRecords=useMemo(()=>{const merged=new Map<string,any>();for(const raw of [...R.options,...transferOptions]){const instrument=String(raw.instrument||"").trim().toUpperCase(),region=String(raw.region||"").trim().toUpperCase(),delay=Number(raw.delay),key=`${instrument}|${region}|${delay}`,old=merged.get(key)||{instrument,region,delay,universes:[],neutralizations:[]};merged.set(key,{...old,universes:[...new Set([...(old.universes||[]),...(raw.universes||[])])],neutralizations:[...new Set([...(old.neutralizations||[]),...(raw.neutralizations||[])])]})}return[...merged.values()]},[R.options,transferOptions]);
  const transferKey=(region:string,delay:number)=>`${region}|${delay}`;
  const contextUniverses=(region:string,delay:number):string[]=>[...new Set<string>(optionRecords.filter(o=>o.instrument===String(transferStudy?.instrument||R.ctx.instrument).trim().toUpperCase()&&o.region===String(region).trim().toUpperCase()&&Number(o.delay)===delay).flatMap(o=>(o.universes||[]).map(String)))];
  const contextNeuts=(region:string,delay:number):string[]=>[...new Set<string>(optionRecords.filter(o=>o.instrument===String(transferStudy?.instrument||R.ctx.instrument).trim().toUpperCase()&&o.region===String(region).trim().toUpperCase()&&Number(o.delay)===delay).flatMap(o=>(o.neutralizations||[]).map(String)))];
  useEffect(()=>{if(!transferStudy||!optionRecords.length)return;let stored:Record<string,TransferConfig>={};try{stored=JSON.parse(localStorage.getItem(`ace2-transfer-sim:${transferStudy.id}`)||"{}")}catch{}const next:Record<string,TransferConfig>={};for(const ctx of transferStudy.contexts){const key=transferKey(ctx.region,ctx.delay),availableU=contextUniverses(ctx.region,ctx.delay),availableN=contextNeuts(ctx.region,ctx.delay),old=stored[key];const universes=(old?.universes||[ctx.universe]).filter(x=>availableU.includes(x));const neutralizations=(old?.neutralizations||ctx.neutralizations||[]).filter(x=>availableN.includes(x));next[key]={universes:universes.length?universes:[availableU.includes(ctx.universe)?ctx.universe:availableU[0]].filter(Boolean),neutralizations:neutralizations.length?neutralizations:[availableN.includes("INDUSTRY")?"INDUSTRY":availableN[0]].filter(Boolean)}}setTransferChoices(next)},[transferStudy?.id,optionRecords.length]);
  useEffect(()=>{if(transferStudy&&Object.keys(transferChoices).length)localStorage.setItem(`ace2-transfer-sim:${transferStudy.id}`,JSON.stringify(transferChoices))},[transferStudy?.id,transferChoices]);
  const toggleTransfer=(ctxKey:string,kind:keyof TransferConfig,value:string)=>setTransferChoices(prev=>{const row=prev[ctxKey]||{universes:[],neutralizations:[]},current=row[kind],next=current.includes(value)?current.filter(x=>x!==value):[...current,value];return{...prev,[ctxKey]:{...row,[kind]:next}}});
  const transferSettings=transferStudy?.contexts.map(ctx=>({region:ctx.region,delay:ctx.delay,...(transferChoices[transferKey(ctx.region,ctx.delay)]||{universes:[ctx.universe],neutralizations:ctx.neutralizations||[]})}))||[];

  // Gate defaults follow delay (2.69/1.5 at delay 0) — but only re-fetch when the delay
  // actually CHANGES, so a persisted custom gate isn't clobbered on every mount.
  const gateDelay = useRef<number | null>(null);
  useEffect(() => {
    if (gateDelay.current === R.ctx.delay) return;
    gateDelay.current = R.ctx.delay;
    api.get<any>(`/simulate/gate?delay=${R.ctx.delay}`).then((g) =>
      setGate({ sharpe: g.sharpe, fitness: g.fitness, max_turnover: g.max_turnover, max_corr: g.max_corr }));
  }, [R.ctx.delay]);

  const currentSettings=():MarketSettings=>({universes:unis,neutralizations:neuts,decay,truncation:trunc,nan:nanH,
    period:testPeriod,pasteurization:pasteur,maxTrade});
  function loadDraft(text:string, lineage:OriginMap, settings?:MarketSettings) {
    setExpr(text);setOrigins(lineage);
    if(!settings)return;
    setUnis(settings.universes);setNeuts(settings.neutralizations);setDecay(settings.decay);
    setTrunc(settings.truncation);setNanH(settings.nan);setTestPeriod(settings.period || "P0Y0M0D");
    setPasteur(settings.pasteurization || "ON");setMaxTrade(settings.maxTrade || "OFF");
  }
  function rememberDraft(){setPrevious({expr,settings:currentSettings(),origins})}

  // Keep chosen universes valid for the current region without wiping the user's selection:
  // drop any that no longer exist; if none remain, fall back to the context universe.
  useEffect(() => {
    if (!universes.length) return;
    setUnis((prev) => {
      const keep = prev.filter((u) => universes.includes(u));
      return keep.length ? keep : [universes.includes(R.ctx.universe) ? R.ctx.universe : universes[0]];
    });
  }, [R.ctx.region, R.ctx.instrument, R.ctx.delay, R.ctx.universe, JSON.stringify(universes)]);

  // Same for neutralizations: a persisted choice like COUNTRY carries over when you switch to a
  // region that doesn't offer it (e.g. USA), and BRAIN then rejects the whole batch with a 400.
  // Drop any neutralization not offered by the current region/instrument so it can NEVER be sent.
  useEffect(() => {
    if (!neutOpts.length) return;                 // options not loaded yet — don't wipe the choice
    setNeuts((prev) => {
      const keep = prev.filter((n) => neutOpts.includes(n));
      return keep.length ? keep : [neutOpts.includes("INDUSTRY") ? "INDUSTRY" : neutOpts[0]];
    });
  }, [neutOpts]);

  // Reconnect to a job that's still running (survives navigation + reload).
  useEffect(() => {
    if (jobId) { setBusy(true); poll(jobId); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const toggle = (arr: string[], v: string, set: (x: string[]) => void) =>
    set(arr.includes(v) ? arr.filter((x) => x !== v) : [...arr, v]);
  const flip = (v: string, on: string, off: string) => (v === on ? off : on);

  const allExprs = useMemo(()=>{
    const seen=new Set<string>();
    return expr.split("\n").map(s=>s.trim()).filter(value=>{
      const key=value.replace(/\s+/g,"").toLowerCase();
      if(!key||seen.has(key))return false;
      seen.add(key);return true;
    });
  },[expr]);
  const exprs = allExprs;   // range now applies at the CONFIG level (backend), not to expressions
  const transferConfigCount = transferSettings.reduce((sum,x)=>sum+x.universes.length*x.neutralizations.length,0);
  const totalConfigs = allExprs.length * Math.max(1, transferStudy?transferConfigCount:unis.length*Math.max(1,neuts.length));
  const previousTotal=useRef(0);
  useEffect(()=>{const before=previousTotal.current;if(totalConfigs>0&&(rangeTo<=0||rangeTo===before))setRangeTo(totalConfigs);previousTotal.current=totalConfigs},[totalConfigs]);

  // A run stopped by the session guard (expired overnight) can be resumed after login: the same
  // request is re-sent preferring exact cached results, so finished configurations are not re-run.
  const [paused, setPaused] = usePersistentState<{ at: number; endpoint: string; payload: any; results: number } | null>(scoped("paused"), null);
  async function resumePaused() {
    if (!paused || busy || jobId || sending.current) return;
    const local = cachePolicy === "cache_only" || paused.payload.cache_policy === "cache_only";
    if (local && paused.endpoint.includes("/transfer/")) return toast("Transfer cần BRAIN.", "warn");
    const payload = { ...paused.payload, cache_policy: local ? "cache_only" : "prefer_cache" };
    sending.current = true;
    setBusy(true); setRes(null); setProg({ done: 0, total: 0, msg: "resuming…" });
    const start = await startSimulation(paused.endpoint, R.accountKey, payload);
    sending.current = false;
    if (start.error || !start.job_id) { setBusy(false); return toastErr(start.error || "Could not resume."); }
    rememberRun({ endpoint: paused.endpoint, payload });
    setPaused(null); setJobId(start.job_id); jobRef.current = start.job_id;
    window.dispatchEvent(new CustomEvent("ace-job-started", { detail: start.job_id }));
    poll(start.job_id);
  }
  // Persisted so a run that pauses while the workspace is signed out can still be resumed after login.
  const [savedRun] = useState<{ endpoint: string; payload: any } | null>(() => {
    try { return draft ? null : JSON.parse(workspace.read(scoped("last-run")) || "null"); }
    catch { return null; }
  });
  const lastRun = useRef(savedRun);
  const rememberRun = (run: { endpoint: string; payload: any }) => {
    lastRun.current = run;
    if (draft) return;
    try { localStorage.setItem(workspace.key(scoped("last-run")), JSON.stringify(run)); } catch { /* optional */ }
  };

  async function poll(id: string) {
    let s: any = {};
    for (; ;) {
      s = await api.get(`/simulate/jobs/${id}`);
      if (!s.status || !["running", "done", "cancelled", "error", "interrupted"].includes(s.status)) {
        setBusy(false); setProg(null);
        return toastErr("Chưa đọc được ca " + id + ". Kiểm tra lại trạng thái trước khi gửi mới.");
      }
      if (s.total || s.done || s.message) setProg({
        done: s.done || 0, total: s.total || 0, msg: s.message || "working…",
        batchTotal:s.batch_total, batchComplete:s.batch_complete, batchActive:s.batch_active,
        batchQueued:s.batch_queued, batchFailed:s.batch_failed, longestActive:s.longest_active_seconds,
        inflightConfigs:s.inflight_configs, queuedConfigs:s.queued_configs,
        workerTotal:s.worker_total, workerActive:s.worker_active, configsSucceeded:s.configs_succeeded,
        configsFailed:s.configs_failed, configsRetried:s.configs_retried, configsRecovered:s.configs_recovered,
        throughput:s.throughput_per_min, avgBatchSeconds:s.avg_batch_seconds,
        effectiveBatchSize:s.effective_batch_size, effectiveConcurrency:s.effective_concurrency,
        resourceProfile:s.resource_profile, throttleEvents:s.throttle_events, waveCount:s.wave_count,
      });
      if (s.status !== "running") break;
      await new Promise((r) => setTimeout(r, 1400));
    }
    setBusy(false); setProg(null); setJobId(""); setLastJob(id);
    if (s.status === "error") return toastErr(s.error);
    if (!s.result) return;   // job vanished; nothing to show
    setRes(s.result);
    if (autoEvolve && !transferStudy) {
      const winners = [...new Set((s.result.results || []).filter((r: any) => r.passed).map((r: any) => String(r.expr || "")).filter(Boolean))] as string[];
      const sent = lastRun.current?.payload;
      if(winners.length&&sent?.region===R.ctx.region && sent?.delay===R.ctx.delay && sent?.universes?.length){
        const target:AlphaLabDraft={account:R.accountKey,market:R.ctx,source:"Simulation",version:1,
          expressions:winners,rejected:[],fields:R.selFields,datasets:R.selDatasets,
          settings:{universes:sent.universes,neutralizations:sent.neutralizations,decay:sent.decay,
            truncation:sent.truncation,nan:sent.nan_handling,period:sent.test_period},
          origins:Object.fromEntries(winners.map(text=>{
            const alpha=s.result.results.find((r:any)=>r.expr===text&&r.passed)?.alpha_id;
            const origin=sent.lineage?.[text];
            return [text,{...origin,id:alpha||id,source:"Simulation",parent_id:origin?.id,alpha_id:alpha}];
          }))};
        try {localStorage.setItem(workspace.key("sim:out:"+profile),JSON.stringify(target));
          toast(winners.length+" alpha đạt đang chờ duyệt trong Evolution.","ok")}
        catch {toastErr("Không lưu được bản nháp Evolution.")}
      }
    }
    if (s.result.stopped_reason === "session" && lastRun.current) {
      setPaused({ at: Number(s.result.stopped_at || Date.now() / 1000), ...lastRun.current, results: Number(s.result.completed_results ?? (s.result.results || []).length) });
      toastErr("Simulation paused: the BRAIN session expired. Log in, then press Resume — finished configurations are kept.");
    }
    const fresh=Number(s.result.fresh_simulated ?? s.result.simulated ?? 0), reused=Number(s.result.reused ?? 0), coalesced=Number(s.result.coalesced ?? 0), misses=Number(s.result.cache_misses ?? 0);
    const detail=`${fresh} fresh BRAIN simulation${fresh===1?"":"s"}${reused?` · ${reused} reused`:""}${coalesced?` · ${coalesced} joined`:""}${misses?` · ${misses} cache miss${misses===1?"":"es"}`:""}`;
    if (!s.result.results?.length && s.result.errors?.length) {
      return toastErr("Ca " + id + " chưa có kết quả. " + s.result.errors[0]);
    }
    if (s.result.passed) toast(`${s.result.passed} passed · ${detail}.`, "ok");
    else toast(`${detail} · none passed the gate yet.`, "warn");
  }

  // Staged mode: ACE screens each expression on the configuration with the best track record in
  // your history, then broadens only promising ones (and tests strong negatives negated).
  const [simMode, setSimMode] = usePersistentState<"manual" | "staged">("sim:mode", "manual");
  const [stagedBudget, setStagedBudget] = usePersistentState("sim:staged-budget", 0);
  const [stagedBroaden, setStagedBroaden] = usePersistentState("sim:staged-broaden", 2);
  const [stagedBar, setStagedBar] = usePersistentState("sim:staged-bar", 1.0);
  const [stagedPlan, setStagedPlan] = useState<any | null>(null);
  // Auto follow-up: passing alphas get a test-period check in the same job, and can be queued for Evolution.
  const [followUp, setFollowUp] = usePersistentState("sim:follow-up", !draft);
  const [followUpMax, setFollowUpMax] = usePersistentState("sim:follow-up-max", 10);
  const [autoEvolve, setAutoEvolve] = usePersistentState("sim:auto-evolve", false);
  const followUpParams = () => (followUp ? { follow_up_test_period: "P3Y0M0D", follow_up_max: followUpMax } : {});
  const stagedParams = () => ({ budget: stagedBudget, broaden: stagedBroaden, bar_sharpe: stagedBar, bar_fitness: .7, test_negations: true });
  const quoteVersion = useRef(0);
  async function previewStaged() {
    const version = ++quoteVersion.current;
    if (!exprs.length) return toast("Add expressions first.", "warn");
    const d = await api.post<any>("/simulate/staged/plan", { expressions: exprs, region: R.ctx.region, delay: R.ctx.delay, instrument: R.ctx.instrument,
      universes: unis, neutralizations: neuts, cache_policy:cachePolicy, test_period:testPeriod, ...followUpParams(), ...stagedParams() });
    if(version !== quoteVersion.current)return;
    if (d.error) return toastErr(d.error);
    setStagedPlan(d);
  }

  // Results ranked by absolute strength: a strongly negative alpha is a candidate after negation,
  // so it belongs next to strong positive ones rather than at the bottom.
  const [resultSort, setResultSort] = usePersistentState<"strength" | "passed" | "run">("sim:result-sort", "strength");
  const strength = (r: any) => Math.abs(Number(r.sharpe) || 0) * 10 + Math.abs(Number(r.fitness) || 0);
  const sortedResults = (() => {
    const rows = [...(res?.results || [])];
    if (resultSort === "strength") rows.sort((a, b) => strength(b) - strength(a));
    else if (resultSort === "passed") rows.sort((a, b) => Number(!!b.passed) - Number(!!a.passed) || strength(b) - strength(a));
    return rows;
  })();
  const negate = (expr: string) => `-(${expr})`;

  function copyBelowGate() {
    const failed = [...new Set((res?.results || []).filter((r: any) => !r.passed).map((r: any) => String(r.expr || "")).filter(Boolean))] as string[];
    if (!failed.length) return toast("No failed configs to retry.", "warn");
    void navigator.clipboard.writeText(failed.join("\n")).then(
      () => toast("Đã chép công thức chưa đạt. Bản nháp được giữ nguyên."),
      () => toastErr("Không thể sao chép công thức."));
  }
  async function estimateRun(){const version=++quoteVersion.current;if(transferStudy && cachePolicy==="cache_only")return toast("Transfer cần BRAIN.", "warn");if(!exprs.length)return toast("Add expressions first.","warn");if(transferStudy&&transferSettings.some(x=>!x.universes.length||!x.neutralizations.length))return toast("Select at least one universe and neutralization for every transfer context.","warn");const path=transferStudy?"/simulate/transfer/estimate":"/simulate/estimate";const payload=transferStudy?{study_id:transferStudy.id,expressions:exprs,context_settings:transferSettings,neutralizations:neuts,decay,truncation:trunc,test_period:testPeriod,concurrency:conc,limit_of_multi:multi}:{expressions:exprs,region:R.ctx.region,delay:R.ctx.delay,instrument:R.ctx.instrument,universes:unis,neutralizations:neuts,decay,truncation:trunc,test_period:testPeriod,concurrency:conc,limit_of_multi:multi,resource_profile:resourceProfile,adaptive_orchestration:adaptiveOrchestration,cache_policy:cachePolicy,check_submission:checkSub,pasteurization:pasteur,nan_handling:nanH,max_trade:maxTrade,randomize:rnd,random_seed:sampleSeed,range_from:rangeFrom,range_to:rangeTo,
      ...followUpParams(),...stagedParams()};const d=await api.post<any>(!transferStudy && simMode==="staged"?"/simulate/staged/plan":path,payload);if(version!==quoteVersion.current)return;if(d.error)return toastErr(d.error);setEstimate(d)}

  const validScope = !!R.accountKey && unis.length > 0 && neuts.length > 0 &&
    unis.every(u => universes.includes(u)) && neuts.every(n => neutOpts.includes(n));
  const scopeKey = JSON.stringify([R.accountKey, R.ctx, transferStudy?.id, transferSettings, unis, neuts,
    cachePolicy, validScope, expr, rangeFrom, rangeTo, rnd, sampleSeed, pasteur, nanH, maxTrade, checkSub, resourceProfile, adaptiveOrchestration, testPeriod, decay, trunc, conc, multi, gate, simMode, followUpParams(), stagedParams()]);
  const cacheOnly = cachePolicy === "cache_only";
  useEffect(() => {quoteVersion.current++; setEstimate(null); setStagedPlan(null)}, [scopeKey]);
  function run(override?: string[]) {
    if (jobId || queueJob || busy || queueBusy) return toast("Kiểm tra ca đang xử lý trước.", "warn");
    if (transferStudy && cacheOnly) return toast("Transfer cần BRAIN. Cache Only đang bật.", "warn");
    if (!transferStudy && !validScope) return toast("Chưa xác minh đủ market, universe và neutralization.", "warn");
    const list = override && override.length ? override : exprs;
    if (!list.length) return toast("Add expressions (from Generation, or paste).", "warn");
    if (!transferStudy&&(!unis.length || !neuts.length)) return toast("Pick at least one universe and neutralization.", "warn");
    if (transferStudy&&transferSettings.some(x=>!x.universes.length||!x.neutralizations.length)) return toast("Pick at least one universe and neutralization for every transfer context.","warn");
    // Quota estimate: configs = expr × universes × neutralizations, then the config range/randomize.
    const total = list.length * Math.max(1,transferStudy?transferConfigCount:unis.length*neuts.length);
    const staged = simMode === "staged" && !transferStudy;
    const eff = staged ? total : Math.max(0, Math.min(rangeTo > 0 ? rangeTo : total, total) - Math.max(0, rangeFrom));
    if(!eff)return toast("The config range is empty. Set To above From.","warn");
    const endpoint=transferStudy?"/simulate/transfer/run":staged?"/simulate/staged/run":"/simulate/run";
    const payload=transferStudy?{study_id:transferStudy.id,expressions:list,context_settings:transferSettings,neutralizations:neuts,decay,truncation:trunc,test_period:testPeriod,concurrency:conc,limit_of_multi:multi,randomize:rnd,range_from:rangeFrom,range_to:rangeTo,pasteurization:pasteur,nan_handling:nanH,max_trade:maxTrade,unit_handling:"VERIFY",min_sharpe:gate.sharpe,min_fitness:gate.fitness,max_turnover:gate.max_turnover,max_corr:gate.max_corr,tag,winner_tag:winnerTag,check_submission:checkSub}:{expressions:list,region:R.ctx.region,delay:R.ctx.delay,instrument:R.ctx.instrument,universes:unis,neutralizations:neuts,decay,truncation:trunc,test_period:testPeriod,concurrency:conc,limit_of_multi:multi,randomize:rnd,range_from:rangeFrom,range_to:rangeTo,pasteurization:pasteur,nan_handling:nanH,max_trade:maxTrade,unit_handling:"VERIFY",min_sharpe:gate.sharpe,min_fitness:gate.fitness,max_turnover:gate.max_turnover,max_corr:gate.max_corr,tag,winner_tag:winnerTag,tag_winners_above:winAbove,check_submission:checkSub,cache_policy:cachePolicy,resource_profile:resourceProfile,adaptive_orchestration:adaptiveOrchestration};
    const body = transferStudy ? { ...payload, cache_policy: cachePolicy } : { ...payload, random_seed:sampleSeed,
      lineage:selectedOrigins(list, origins), ...followUpParams(), ...(staged ? {...stagedParams(), range_from:0,range_to:0,randomize:false} : {}) };
    setIntent({ endpoint, payload: body, total, count: eff, scopeKey, override });
  }
  async function sendIntent() {
    if (!intent || intent.scopeKey !== scopeKey || busy || jobId || sending.current) return;
    sending.current = true;
    const { endpoint, payload, override } = intent;
    setIntent(null);
    if (override) setExpr(override.join("\n"));
    localStorage.setItem("ace2-tag", tag); localStorage.setItem("ace2-winnertag", winnerTag);
    setBusy(true); setRes(null); setProg({ done: 0, total: 0, msg: "starting…" });
    const start = await startSimulation(endpoint, R.accountKey, payload);
    sending.current = false;
    if (start.error || !start.job_id) { setBusy(false); return toastErr(start.error || "Could not start."); }
    rememberRun({ endpoint, payload }); setPaused(null);
    setJobId(start.job_id);
    jobRef.current=start.job_id;
    window.dispatchEvent(new CustomEvent("ace-job-started",{detail:start.job_id}));
    poll(start.job_id);
  }

  async function stop() { const id=jobRef.current||jobId;if(id){const d=await api.post<any>(`/meta/jobs/${id}/cancel`);if(d.error)toastErr(d.error);else toast("Stopping simulation…","warn");} }

  // ── cross-region sweep ──────────────────────────────────────────────────────────────
  const allRegions = R.regions(R.ctx.instrument);
  // Walk-forward runs the SAME region at delay 1 AND delay 0, so it's only meaningful when this
  // region actually offers both delays.
  const regionDelays = R.delays(R.ctx.instrument, R.ctx.region);
  const hasBothDelays = regionDelays.includes(0) && regionDelays.includes(1);
  const [sweepRegions, setSweepRegions] = usePersistentState<string[]>("sim:sweepregions", []);
  const [transferContexts,setTransferContexts]=useState<any[]>([]);
  const [sweepBusy, setSweepBusy] = useState(false);
  const [sweepProg, setSweepProg] = useState("");
  const [sweepRes, setSweepRes] = usePersistentState<any[] | null>("sim:sweepres", null);
  useEffect(()=>{const q=`dataset_ids=${encodeURIComponent(R.selDatasets.join(","))}&field_ids=${encodeURIComponent(R.selFields.join(","))}&instrument=${encodeURIComponent(R.ctx.instrument)}`;api.get<any>(`/catalog/transfer?${q}`).then(d=>!d.error&&setTransferContexts(d.contexts||[]))},[R.selDatasets.join("|"),R.selFields.join("|"),R.ctx.instrument]);
  const compatibleRegions=[...new Set(transferContexts.map((x:any)=>x.region))].filter(x=>x!==R.ctx.region) as string[];

  async function runSweep() {
    if (cacheOnly) return;
    if (!exprs.length) return toast("Add expressions to sweep.", "warn");
    if (!sweepRegions.length) return toast("Pick target regions to sweep.", "warn");
    setSweepBusy(true); setSweepRes(null); setSweepProg("starting…");
    const start = await startSimulation("/simulate/sweep", R.accountKey, {
      cache_policy: cachePolicy,
      expressions: exprs, regions: sweepRegions, delay: R.ctx.delay, instrument: R.ctx.instrument,
      neutralizations: neuts, decay, truncation: trunc, concurrency: conc, limit_of_multi: multi, tag, winner_tag: winnerTag,
      home_region: R.ctx.region,
    });
    if (start.error || !start.job_id) { setSweepBusy(false); return toastErr(start.error || "Could not start."); }
    setLastJob(start.job_id);
    let s: any = {};
    for (; ;) { s = await api.get(`/simulate/jobs/${start.job_id}`); if (s.message) setSweepProg(`${s.message}${s.total ? ` · ${s.done}/${s.total}` : ""}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1600)); }
    setSweepBusy(false); setSweepProg("");
    if (s.status !== "done") return toastErr(s.error || s.status);
    setSweepRes(s.result?.regions || []);
    const passed = (s.result?.regions || []).reduce((a: number, r: any) => a + (r.passed || 0), 0);
    toast(`Swept ${sweepRegions.length} region(s) · ${passed} passed the gate.`, passed ? "ok" : "warn");
  }

  // ── batch queue (run several expression sets sequentially, unattended) ───────────────
  type Batch = { label: string; expressions: string[]; item_id?: string; settings?: Record<string, any> };
  const [queue, setQueue] = usePersistentState<Batch[]>("sim:queue", []);
  const [queueBusy, setQueueBusy] = useState(false);
  const [queueReview, setQueueReview] = useState(false);
  const [queueRes, setQueueRes] = usePersistentState<any[] | null>("sim:queueres", null);
  const [ledger, setLedger] = usePersistentState<{job: string; last: string; assigned: Record<string, string>}>(
    "sim:queue-jobs", { job: "", last: "", assigned: {} });
  const queueJob = ledger.job;
  function pinned(b: Batch) {
    const s = b.settings;
    return !!b.item_id && !!R.accountKey && s?.account === R.accountKey && !!s?.region &&
      s?.delay != null && !!s?.universes?.length && !!s?.neutralizations?.length && !!s?.cache_policy;
  }
  const ready = queue.filter(b => pinned(b) && !ledger.assigned[b.item_id!]);
  const budget = ready.reduce((n, b) => n + (cacheOnly || b.settings!.cache_policy === "cache_only" ?
    0 : b.expressions.length * b.settings!.universes.length * b.settings!.neutralizations.length), 0);
  function describe(b: Batch) {
    if (!pinned(b)) return "Thiếu cấu hình hoặc sai tài khoản · đã khóa, cần đối chiếu";
    const s = b.settings!;
    return [s.instrument, s.region, "D" + s.delay, s.universes.join(", "), s.neutralizations.join(", "),
      "decay " + s.decay, "trunc " + s.truncation, s.test_period, s.cache_policy].join(" · ");
  }
  function enqueue() {
    if (!exprs.length || !validScope || transferStudy) return toast("Kiểm tra công thức và phạm vi trước.", "warn");
    const settings = {
      account: R.accountKey, instrument: R.ctx.instrument, region: R.ctx.region, delay: R.ctx.delay,
      universes: [...unis], neutralizations: [...neuts], decay, truncation: trunc, test_period: testPeriod,
      concurrency: conc, limit_of_multi: multi, pasteurization: pasteur, nan_handling: nanH, max_trade: maxTrade,
      unit_handling: "VERIFY", min_sharpe: gate.sharpe, min_fitness: gate.fitness, max_turnover: gate.max_turnover,
      max_corr: gate.max_corr, tag, winner_tag: winnerTag, tag_winners_above: winAbove, check_submission: checkSub,
      cache_policy: cachePolicy, resource_profile: resourceProfile, adaptive_orchestration: adaptiveOrchestration,
    };
    const item_id = crypto.randomUUID();
    setQueue(q => [...q, { item_id, label: R.ctx.region + " · " + exprs.length + " expr · #" + (q.length + 1),
      expressions: [...exprs], settings }]);
    toast("Đã lưu cấu hình riêng cho batch.");
  }
  async function pollQueue(id: string) {
    setQueueBusy(true);
    for (;;) {
      const s = await api.get<any>("/simulate/jobs/" + id);
      if (s.status === "running") {
        await new Promise(r => setTimeout(r, 1800));
        continue;
      }
      setQueueBusy(false);
      if (!["done", "cancelled", "error", "interrupted"].includes(s.status)) {
        return toastErr("Mất trạng thái ca " + id + ". Đã giữ mã ca để đọc lại.");
      }
      setLedger(old => old.job === id ? { ...old, job: "" } : old);
      const rows = s.result?.batches || [];
      setQueueRes(rows);
      if (s.result?.not_started) toast("Chưa xử lý " + s.result.not_started + " batch. Kiểm tra ca " + id + ".", "warn");
      if (s.status !== "done") return toastErr(s.error || s.status);
      if (rows.some((b: any) => b.error || b.reconcile_required || Object.keys(b.failure_summary || {}).length))
        return toast("Có batch lỗi hoặc cần đối soát. Kiểm tra biên nhận trước khi chạy tiếp.", "warn");
      toast("Đã kiểm tra hàng đợi.", "ok");
      return;
    }
  }
  useEffect(() => { if (queueJob) void pollQueue(queueJob); }, [queueJob]);
  async function runQueue() {
    if (!queueReview || !ready.length || queueBusy || queueJob || sending.current || jobId || busy) return;
    sending.current = true;
    setQueueBusy(true);
    const start = await startSimulation("/simulate/batch", R.accountKey, {
      batches: ready, cache_policy: cacheOnly ? "cache_only" : "fresh",
    });
    sending.current = false;
    setQueueReview(false);
    if (start.error || !start.job_id) {
      setQueueBusy(false);
      return toastErr(start.error || "Chưa nhận được mã ca.");
    }
    const assigned = { ...ledger.assigned };
    for (const b of ready) {
      // Inspecting a live batch locally does not consume its live intent.
      if (!cacheOnly || b.settings!.cache_policy === "cache_only") assigned[b.item_id!] = start.job_id;
    }
    setLedger({ job: start.job_id, last: start.job_id, assigned });
    setQueueRes(null);
    window.dispatchEvent(new CustomEvent("ace-job-started", { detail: start.job_id }));
  }

  const [wfBusy, setWfBusy] = useState(false);
  const [wfRes, setWfRes] = usePersistentState<any[] | null>("sim:wfres", null);
  async function runWalkForward() {
    if (cacheOnly) return;
    if (!exprs.length) return toast("Add expressions first.", "warn");
    setWfBusy(true); setWfRes(null);
    const start = await startSimulation("/simulate/walkforward", R.accountKey, {
      cache_policy: cachePolicy,
      expressions: exprs, regions: [R.ctx.region], instrument: R.ctx.instrument, neutralizations: neuts,
      decay, truncation: trunc, concurrency: conc, limit_of_multi: multi, tag, winner_tag: winnerTag,
    });
    if (start.error || !start.job_id) { setWfBusy(false); return toastErr(start.error || "Could not start."); }
    setLastJob(start.job_id);
    let s: any = {}; for (; ;) { s = await api.get(`/simulate/jobs/${start.job_id}`); if (s.status !== "running") break; await new Promise((r) => setTimeout(r, 1600)); }
    setWfBusy(false);
    if (s.status !== "done") return toastErr(s.error || s.status);
    setWfRes(s.result?.delays || []);
    toast("Walk-forward complete (delay 1 & 0).", "ok");
  }

  const Pill = ({ on, label, onClick, title }: { on: boolean; label: string; onClick: () => void; title?: string }) =>
    <button type="button" className={"pill" + (on ? " on" : "")} aria-pressed={on} onClick={onClick} title={title}>{label}</button>;

  const labReview = labDraft && <AlphaLabDraftReview draft={labMatched ? labDraft : undefined}
    blocked={labMatched ? undefined : "Bản nháp khác tài khoản hoặc phạm vi thị trường."}
    applied={appliedLab === location.key}
    onApply={() => {
      const next=labDraft.settings;
      if(!universes.includes(labDraft.market.universe) || next && (next.universes.some(u=>!universes.includes(u)) ||
        next.neutralizations.some(n=>!neutOpts.includes(n)))) return toast("Chờ xác minh danh mục và kiểm tra phạm vi bản nháp.","warn");
      rememberDraft();loadDraft(labDraft.expressions.join("\n"),labDraft.origins||{},next);
      if(!next)setUnis([labDraft.market.universe]);
      setEstimate(null);
      setAppliedLab(location.key);
    }} />;
  if (labDraft && (!labMatched || appliedLab !== location.key)) return labReview;
  return (
    <div className="simulation-workspace route-workspace">
      <div className="simulation-commandbar">
        <WorkspaceHeading title="Simulation" description="Cấu hình mô phỏng, xem nhóm và theo dõi tiến độ Staged."
          actions={<button type="button" className="btn ghost sm" onClick={estimateRun}>Dự toán và hàng đợi</button>} />
        <ExecutionScope scope={{ ...R.ctx, universe: unis.join(', '), neutralization: neuts.join(', ') }}>
          <span>{exprs.length} công thức · Batch {multi} · Song song {conc}</span>
        </ExecutionScope>
      </div>
      {labReview}
      {previous && <button className="btn ghost sm" onClick={()=>{loadDraft(previous.expr,previous.origins,previous.settings);setPrevious(null)}}>Khôi phục bản nháp trước</button>}
      {!draft&&!labDraft&&!!R.pending.length&&<button className="btn sm" onClick={()=>{
        rememberDraft();loadDraft(R.pending.join("\n"),{});R.setPending([])
      }}>Nhận {R.pending.length} công thức chờ · dùng cấu hình hiện tại</button>}
      {!!Object.keys(origins).length&&<details><summary>Nguồn và công thức cha</summary>
        <ol>{exprs.map(x=><li key={x}>{originLabel(origins[x])}</li>)}</ol></details>}
      {intent && <ActionDialog title="Xác nhận mô phỏng" blocked={intent.scopeKey !== scopeKey}
        close={() => setIntent(null)} confirm={() => void sendIntent()}>
        <ExecutionScope scope={{ ...R.ctx, universe: unis.join(', '), neutralization: neuts.join(', ') }} />
        {transferStudy && <ul>{transferSettings.map(item => <li key={item.region + ':' + item.delay}>
          {item.region} · D{item.delay} · {item.universes.join(', ')} · {item.neutralizations.join(', ')}
        </li>)}</ul>}
        <ExecutionFacts facts={[
          ['Chế độ', intent.endpoint.includes('/staged/') ? 'Staged' : transferStudy ? 'Nhiều phạm vi' : 'Chạy trực tiếp'],
          [intent.endpoint.includes('/staged/')?'Không gian cấu hình':'Cấu hình được chọn', intent.endpoint.includes('/staged/') ? String(intent.total) : intent.count + '/' + intent.total], ['Batch', multi], ['Nhóm song song', conc],
          ['Cache', cachePolicy], ['Kiểm điều kiện nộp', checkSub ? 'Bật' : 'Tắt'],
        ]} />
        {!transferStudy && <p>{cacheOnly ? 'Chỉ dùng cache · 0 sim mới' : <>
          {intent.endpoint.includes('/staged/') && <>Staged · ngân sách chính {stagedBudget || "tự động"} · </>}
          {followUp && !/^P3Y(0M)?(0D)?$/.test(testPeriod) ? "Follow-up tối đa "+followUpMax+" sim" : "Không thêm sim Follow-up"}
          {!intent.override && estimate?.max_new_simulations!=null && <> · Tổng tối đa {estimate.max_new_simulations} sim mới</>}
        </>}</p>}
        {intent.scopeKey !== scopeKey && <p role="status">Phạm vi đã đổi. Mở lại xác nhận để kiểm tra cấu hình mới.</p>}
      </ActionDialog>}
      {/* settings */}
      <div className="panel simulation-control-pane">
        <div className="dx-head simulation-pane-head"><b>Configuration</b>
          <span className="mut">{transferStudy?`${transferStudy.contexts.length}-context transfer study`: `${R.ctx.region} · D${R.ctx.delay}`} · {exprs.length}{exprs.length !== allExprs.length ? ` of ${allExprs.length}` : ""} expr</span>
          {busy ? <span className="badge ok" style={{ marginLeft: "auto" }}>running</span> : null}</div>
        {transferStudy?<div className="cost-readout"><b>{transferStudy.mode==="regions"?"Cross-region":"D0/D1"} automatic mode · {transferStudy.contexts.length} contexts · {transferStudy.selected_field_ids.length} common fields</b><span>Choose the simulation universes and neutralizations independently below. The shared fields remain fixed.</span></div>:null}
        {paused&&!busy?<div className="cost-readout" role="alert"><b>Paused at {new Date(paused.at*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})}: the BRAIN session expired. {paused.results} result{paused.results===1?"":"s"} saved.</b><span>Log in from the session badge, then Resume. Finished configurations are reused from the local cache; only the rest go to BRAIN.</span><span><button className="btn sm" onClick={()=>void resumePaused()}>Resume</button> <button className="btn ghost sm" onClick={()=>setPaused(null)}>Dismiss</button></span></div>:null}
        {estimate?<div className="cost-readout"><b>{estimate.expressions} công thức · {estimate.priors ? "Staged tối đa " : "Đã chọn "}{estimate.configurations} cấu hình</b><span>{cacheOnly ? "0 sim mới · " : ""}{estimate.max_new_simulations != null ? "Tối đa "+estimate.max_new_simulations+" sim mới (gồm "+estimate.follow_up_limit+" Follow-up) · " : ""}{estimate.new_configurations!=null && <>{estimate.new_configurations} thiếu cache · {estimate.reusable??0} khớp cache · </>}cache policy {cachePolicy.replace("_"," ")}</span></div>:null}
        <label className="fld"><span>Expressions (One Per Line — From Generation)</span>
          <textarea value={expr} onChange={(e) => setExpr(e.target.value)} style={{ minHeight: 92 }} /></label>

        {!transferStudy?<><label style={{ fontSize: "var(--text-label)", color: "var(--mut)", marginTop: 8, display: "block" }}>Universes</label><div className="dx-filters wrap">{universes.map((u) => <button type="button" key={u} className={"pill" + (unis.includes(u) ? " on" : "")} aria-pressed={unis.includes(u)} onClick={() => toggle(unis, u, setUnis)}>{u}</button>)}</div><label style={{ fontSize: "var(--text-label)", color: "var(--mut)" }}>Neutralizations</label><div className="dx-filters wrap">{neutOpts.map((nu) =><button type="button" key={nu} className={"pill" + (neuts.includes(nu) ? " on" : "")} aria-pressed={neuts.includes(nu)} onClick={() => toggle(neuts, nu, setNeuts)}>{nu}</button>)}</div></>:<><div className="transfer-config-summary"><div>{transferSettings.map(x=><button type="button" key={transferKey(x.region,x.delay)} onClick={()=>setTransferSheetOpen(true)} title={`Configure ${x.region} D${x.delay}`}><b>{x.region} D{x.delay}</b>{x.universes.length}U × {x.neutralizations.length}N <i>›</i></button>)}</div><button className="btn sm" onClick={()=>setTransferSheetOpen(true)}>Configure all markets ({transferStudy.contexts.length})</button></div>{transferSheetOpen?<div className="transfer-sheet-backdrop" onMouseDown={()=>setTransferSheetOpen(false)}><aside className="transfer-sheet" onMouseDown={e=>e.stopPropagation()}><header><div><b>Transfer simulation configurations</b><span>Select one or more universes and neutralizations for every region or delay. Choices save automatically.</span></div><button className="btn ghost sm" onClick={()=>setTransferSheetOpen(false)}>Done</button></header><div className="transfer-sim-grid">{transferStudy.contexts.map((ctx:any,i:number)=>{const key=transferKey(ctx.region,ctx.delay),choice=transferChoices[key]||{universes:[ctx.universe],neutralizations:ctx.neutralizations||[]},availableU=contextUniverses(ctx.region,ctx.delay),availableN=contextNeuts(ctx.region,ctx.delay);return <section key={key}><header><i>{i+1}</i><b>{ctx.region} · D{ctx.delay}</b><span>{choice.universes.length*choice.neutralizations.length} configs / expression</span></header><label>Universes</label><div className="sheet-select-actions"><button onClick={()=>setTransferChoices(v=>({...v,[key]:{...choice,universes:availableU}}))}>All</button><button onClick={()=>setTransferChoices(v=>({...v,[key]:{...choice,universes:[ctx.universe]}}))}>Reference only</button></div><div className="dx-filters wrap">{availableU.map(u=><button type="button" key={u} className={"pill"+(choice.universes.includes(u)?" on":"")} aria-pressed={choice.universes.includes(u)} onClick={()=>toggleTransfer(key,"universes",u)}>{u}</button>)}</div><label>Neutralizations</label><div className="sheet-select-actions"><button onClick={()=>setTransferChoices(v=>({...v,[key]:{...choice,neutralizations:availableN}}))}>All</button></div><div className="dx-filters wrap">{availableN.map(n=><button type="button" key={n} className={"pill"+(choice.neutralizations.includes(n)?" on":"")} aria-pressed={choice.neutralizations.includes(n)} onClick={()=>toggleTransfer(key,"neutralizations",n)}>{n}</button>)}</div>{!availableU.length||!availableN.length?<small className="bad">Account options are unavailable for this context. Refresh the BRAIN session and reopen this sheet.</small>:null}</section>})}</div></aside></div>:null}</>}

        <div className="simulation-parameter-grid">
          <label className="fld"><span>Decay</span><NumberInput min={0} fallback={4} value={decay} onChange={setDecay} /></label>
          <label className="fld"><span>Truncation</span><NumberInput step="0.01" min={0} fallback={0.08} value={trunc} onChange={setTrunc} /></label>
          <label className="fld"><span>Concurrency (1–8)</span><NumberInput min={1} max={8} fallback={3} value={conc} onChange={setConc} /></label>
          <label className="fld"><span>Multi-batch (2–10)</span><NumberInput min={2} max={10} fallback={10} value={multi} onChange={setMulti} /></label>
          <label className="fld" title="In-sample test period. Accepts P0Y0M0D, shorthand like P1Y or P0Y6M, or a bare number as years (1 → P1Y0M0D).">
            <span>Test period</span>
            <select value={testPeriod} onChange={(e) => setTestPeriod(e.target.value)}>{draft?.settings.testPeriod && !["P0Y0M0D","P1Y0M0D","P2Y0M0D","P3Y0M0D"].includes(draft.settings.testPeriod) && <option value={draft.settings.testPeriod}>{draft.settings.testPeriod} · Memetic</option>}<option value="P0Y0M0D">Full period (baseline)</option><option value="P1Y0M0D">Hold out 1 year</option><option value="P2Y0M0D">2-year test period</option><option value="P3Y0M0D">Hold out 3 years</option><option value="P4Y0M0D">Hold out 4 years</option><option value="P5Y0M0D">Hold out 5 years</option><option value="P6Y0M0D">Hold out 6 years</option></select></label>
          <label className="fld"><span>Sharpe ≥ {R.ctx.delay === 0 ? "(D0)" : ""}</span><NumberInput step="0.01" min={0} fallback={0} value={gate.sharpe} onChange={(v) => setGate({ ...gate, sharpe: v })} /></label>
          <label className="fld"><span>Fitness ≥</span><NumberInput step="0.1" min={0} fallback={0} value={gate.fitness} onChange={(v) => setGate({ ...gate, fitness: v })} /></label>
        </div>

        {!transferStudy ? <><div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 10 }}>Resource Policy · How ACE Sends Work</div>
        <div className="dx-filters wrap">
          {(["custom","economy","balanced","aggressive"] as const).map(p=><button type="button" key={p} className={"pill"+(resourceProfile===p?" on":"")} aria-pressed={resourceProfile===p} onClick={()=>setResourceProfile(p)} title={p==="custom"?"Use the manual concurrency and batch-size controls exactly as caps.":p==="economy"?"Lower concurrency and smaller batches; no automatic resubmission.":p==="balanced"?"Moderate adaptive concurrency/batching for normal research.":"Higher bounded concurrency with more BRAIN capacity."}>{p[0].toUpperCase()+p.slice(1)}</button>)}
          <button type="button" className={"pill"+(adaptiveOrchestration?" on":"")} aria-pressed={adaptiveOrchestration} onClick={()=>setAdaptiveOrchestration(v=>!v)} title="When enabled, ACE may cautiously grow or shrink batch size/concurrency inside the selected policy based on measured latency, failures and throttling. It never exceeds the policy cap.">Adaptive orchestration{adaptiveOrchestration?" ✓":""}</button>
        </div>
        <div className="sim-resource-help"><b>What this means</b><span><strong>Custom</strong> uses your manual concurrency and multi-batch caps. <strong>Economy</strong> is the gentlest. <strong>Balanced</strong> is the normal choice. <strong>Aggressive</strong> allows more parallel work.</span><small>Resource policy changes batching and concurrency. Lost receipts require reconciliation. It never changes expressions, market settings, gates, Sharpe or Fitness.</small></div>
        {estimate?.resource_plan ? <div className="mut" style={{fontSize: "var(--text-label)",marginTop:5}}>Estimated fresh work: <b>{estimate.resource_plan.fresh_configurations}</b> unique configs · initial <b>{estimate.resource_plan.initial_batches}</b> batches / <b>{estimate.resource_plan.initial_waves}</b> wave(s) · batch ×{estimate.resource_plan.initial_batch_size} · conc {estimate.resource_plan.initial_concurrency}</div>:null}</>:null}

        <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 10 }}>Engine Settings</div>
        <div className="dx-filters wrap">
          <Pill on={pasteur === "ON"} label={`Pasteurization: ${pasteur}`} onClick={() => setPasteur((v) => flip(v, "ON", "OFF"))}
            title="Aligns each alpha to the universe used at simulation time." />
          <Pill on={nanH === "ON"} label={`NaN handling: ${nanH}`} onClick={() => setNanH((v) => flip(v, "ON", "OFF"))}
            title="ON treats NaN as 0; OFF leaves gaps as missing." />
          <Pill on={maxTrade === "ON"} label={`Max trade: ${maxTrade}`} onClick={() => setMaxTrade((v) => flip(v, "ON", "OFF"))}
            title="Caps per-instrument trading when ON." />
          <span className="pill on" style={{ cursor: "default" }} title="Unit handling is always VERIFY (enforces dimensional consistency).">Unit handling: VERIFY</span>
        </div>

        <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 10 }}>Tags (Your Own) & Checks</div>
        <div className="simulation-tag-grid">
          <label className="fld"><span>Tag Every Alpha</span><input value={tag} onChange={(e) => setTag(e.target.value)} placeholder="e.g. my_news" /></label>
          <label className="fld"><span>Winner Tag</span><input value={winnerTag} onChange={(e) => setWinnerTag(e.target.value)} placeholder="e.g. my_winner" /></label>
          <label className="fld"><span>Winner |fit| ≥</span><NumberInput step="0.1" min={0} fallback={2} value={winAbove} onChange={setWinAbove} style={{ width: 80 }} /></label>
        </div>
        <div className="dx-filters" style={{ marginTop: 8 }}>
          <button type="button" className={"pill" + (checkSub ? " on" : "")} aria-pressed={checkSub} onClick={() => setCheckSub((v) => !v)}
            title="Runs BRAIN's submission checks so self/prod/powerpool correlations join the gate. Slower.">Correlation & Submission Checks</button>
          {!transferStudy || cacheOnly?<><button type="button" className={"pill" + (cachePolicy === "fresh" ? " on" : "")} aria-pressed={cachePolicy === "fresh"} onClick={() => setCachePolicy("fresh")}
            title="Always send the selected configurations to BRAIN. Existing exact local trials are not reused.">Cache: Fresh</button>
          <button type="button" className={"pill" + (cachePolicy === "prefer_cache" ? " on" : "")} aria-pressed={cachePolicy === "prefer_cache"} onClick={() => setCachePolicy("prefer_cache")}
            title="Reuse exact completed trials and send only cache misses to BRAIN.">Cache: Prefer</button>
          <button type="button" className={"pill" + (cachePolicy === "cache_only" ? " on" : "")} aria-pressed={cachePolicy === "cache_only"} onClick={() => setCachePolicy("cache_only")}
            title="Never contact BRAIN. Return only exact completed local trials and report missing configurations.">Cache: Only</button></>:null}
        </div>

        {simMode==="staged" && !transferStudy ? <p>Staged tự chọn cấu hình theo ngân sách. Khoảng chỉ số và trộn ngẫu nhiên chỉ áp dụng khi chạy trực tiếp.</p> : <>
        <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 10 }}>
          Simulate A Range Of Configs (Of {totalConfigs} = {allExprs.length} expr × {transferStudy?`${transferConfigCount} transfer settings`:`${unis.length} univ × ${neuts.length} neut`})</div>
        <div className="simulation-range-grid">
          <label className="fld"><span>From index (0-based)</span><NumberInput min={0} fallback={0} value={rangeFrom} onChange={setRangeFrom} /></label>
          <label className="fld"><span>To index (exclusive)</span><NumberInput min={1} max={Math.max(1,totalConfigs)} fallback={Math.max(1,totalConfigs)} value={rangeTo||totalConfigs} onChange={setRangeTo} /></label>
          <button className="btn ghost sm" onClick={() => { setRangeFrom(0); setRangeTo(totalConfigs); }}>All</button>
        </div>
        <div className="dx-filters" style={{ marginTop: 6 }}>
          <button type="button" className={"pill" + (rnd ? " on" : "")} aria-pressed={rnd} onClick={() => { seedSample(crypto.getRandomValues(new Uint32Array(1))[0]); setRnd(!rnd); }}
            title="Shuffle ALL configs (expr × universe × neutralization) before applying the range — so the range is a RANDOM sample of the whole config space, not the first N in order.">Randomize configs{rnd ? " ✓" : ""}</button>
        </div></>}

        {!transferStudy ? <div className="cost-readout">
          <b>Simulation mode</b>
          <span className="dx-filters" style={{ margin: "4px 0" }}>
            <button type="button" className={"pill" + (simMode === "manual" ? " on" : "")} aria-pressed={simMode === "manual"} onClick={() => setSimMode("manual")} title="Every expression × every selected universe × neutralization">Manual</button>
            <button type="button" className={"pill" + (simMode === "staged" ? " on" : "")} aria-pressed={simMode === "staged"} onClick={() => setSimMode("staged")} title="ACE chooses configurations from your results history and broadens only promising expressions">Staged (auto)</button>
          </span>
          {simMode === "staged" ? <>
            <span>Stage 1 screens each expression on the selected universe/neutralization with the best track record in your history. Stage 2 tries promising ones (passed, or |Sharpe| ≥ bar) in the next-best configurations and tests strong negatives negated. Every result improves the next run's choices.</span>
            <span className="dx-filters" style={{ alignItems: "center", gap: 8 }}>
              <label className="mut" style={{ fontSize: "var(--text-label)" }}>Budget <NumberInput min={0} fallback={0} value={stagedBudget} onChange={setStagedBudget} placeholder="auto" style={{ width: 70 }} /></label>
              <label className="mut" style={{ fontSize: "var(--text-label)" }}>Broaden to <NumberInput min={0} max={10} fallback={2} value={stagedBroaden} onChange={setStagedBroaden} style={{ width: 50 }} /> more configs</label>
              <label className="mut" style={{ fontSize: "var(--text-label)" }}>Promote at |Sharpe| ≥ <NumberInput min={0} fallback={1} value={stagedBar} onChange={setStagedBar} style={{ width: 55 }} /></label>
              <button className="btn ghost sm" onClick={() => void previewStaged()}>Preview plan</button>
            </span>
            {stagedPlan ? <span>Screen on <b>{stagedPlan.priors?.[0]?.universe} / {stagedPlan.priors?.[0]?.neutralization}</b> ({stagedPlan.priors?.[0]?.evidence ?? 0} prior results) · Tối đa <b>{stagedPlan.max_new_simulations}</b> sim mới, gồm tối đa {stagedPlan.follow_up_limit} Follow-up</span> : null}
          </> : null}
        </div> : null}
        {!transferStudy ? <div className="dx-filters" style={{ alignItems: "center", gap: 10, margin: "4px 0" }}>
          <label className="mut" style={{ fontSize: "var(--text-label)" }} title="After the run, the strongest passing alphas are re-simulated with a 3-year test period in the same job"><input type="checkbox" checked={followUp} onChange={(e) => setFollowUp(e.target.checked)} /> Follow up passing alphas with a 3-year test period (up to <NumberInput min={1} max={100} fallback={10} value={followUpMax} onChange={setFollowUpMax} style={{ width: 50 }} />)</label>
          <label className="mut" style={{ fontSize: "var(--text-label)" }}><input type="checkbox" checked={autoEvolve} onChange={(e) => setAutoEvolve(e.target.checked)} /> Queue passing alphas for Evolution</label>
        </div> : null}
        <div className="simulation-runbar">
          <button className="btn simulation-run-primary" onClick={() => run()} disabled={busy || !!jobId || queueBusy || !!queueJob || (transferStudy ? cacheOnly : !validScope)}>
            {busy ? <><span className="spin" /> Simulating…</> : simMode === "staged" && !transferStudy ? "▶ Run Staged Simulation" : "▶ Run Simulation"}</button>
          {busy ? <button className="btn ghost" onClick={stop}>Stop</button> : null}
        </div>
        {prog ? <div className="simulation-progress-card">
          <div className="mut" style={{ fontSize: "var(--text-label)" }}><span className="spin" /> {prog.msg}</div>
          {prog.batchTotal ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 5, display: "flex", gap: 10, flexWrap: "wrap" }}>
            <span><b>{prog.batchComplete ?? 0}/{prog.batchTotal}</b> batches complete</span>
            <span><b>{prog.batchActive ?? 0}</b> active{prog.inflightConfigs != null ? ` (${prog.inflightConfigs} cấu hình ACE đang xử lý)` : ""}</span>
            <span><b>{prog.batchQueued ?? 0}</b> queued{prog.queuedConfigs != null ? ` (${prog.queuedConfigs} sims)` : ""}</span>
            {prog.batchFailed ? <span style={{ color: "var(--bad)" }}><b>{prog.batchFailed}</b> failed</span> : null}
            <span><b>{prog.done}/{prog.total}</b> completed results</span>
            {prog.longestActive ? <span title="Wall-clock time since the currently longest-running active BRAIN batch was submitted. This is not an ETA and not seconds per alpha.">longest active <b>{prog.longestActive}s</b></span> : null}
          </div> : (prog.total ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 4 }}>{prog.done}/{prog.total} terminal configs</div> : null)}
          {(prog.effectiveConcurrency||prog.configsRetried||prog.throughput) ? <div className="simulation-telemetry" style={{ marginTop: 7 }}>
            <div className="panel" style={{padding:"6px 8px"}}><span className="mut">Workers</span><br/><b>{prog.workerActive??0}/{prog.workerTotal??prog.effectiveConcurrency??0}</b></div>
            <div className="panel" style={{padding:"6px 8px"}}><span className="mut">Geometry</span><br/><b>×{prog.effectiveBatchSize??multi} · C{prog.effectiveConcurrency??conc}</b></div>
            <div className="panel" style={{padding:"6px 8px"}}><span className="mut">Throughput</span><br/><b>{prog.throughput??0}/min</b></div>
            <div className="panel" style={{padding:"6px 8px"}}><span className="mut">Recovery</span><br/><b>{prog.configsRetried??0}</b> retries · <b>{prog.configsRecovered??0}</b> recovered</div>
          </div>:null}
        </div> : null}
      </div>

      {/* results */}
      <div className="panel simulation-results-pane">
        <div className="dx-head simulation-pane-head"><b>Results</b>
          {res ? <span className="mut">{res.passed} passed · {res.fresh_simulated ?? res.simulated ?? 0} fresh{res.reused ? ` · ${res.reused} reused` : ""}{res.coalesced ? ` · ${res.coalesced} joined` : ""}</span> : null}
          {res && res.results?.some((r: any) => !r.passed) ?
            <button className="btn ghost sm" style={{ marginLeft: "auto" }} onClick={copyBelowGate} disabled={busy}>
              Chép {[...new Set(res.results.filter((r: any) => !r.passed).map((r: any) => r.expr))].length} công thức chưa đạt</button> : null}
          {res ? <button className="btn ghost sm" style={res.results?.some((r: any) => !r.passed) ? undefined : { marginLeft: "auto" }}
            onClick={() => { setRes(null); toast("Cleared the results panel."); }} disabled={busy}
            title="Clear these results from this panel only — nothing on BRAIN or your saved data is touched">Clear</button> : null}
          {res?.results?.length ? <select aria-label="Sort results" value={resultSort} onChange={(e) => setResultSort(e.target.value as any)} >
            <option value="strength">Strongest first (|Sharpe|)</option><option value="passed">Passed first</option><option value="run">Run order</option></select> : null}</div>
        <div className="simulation-evidence">
          {res && <div className="cost-readout">
            <b>{res.configs ?? 0} dự kiến · {res.completed_results ?? res.results?.length ?? 0} có kết quả · {Math.max(0,(res.configs??0)-(res.completed_results??res.results?.length??0))} chưa có kết quả</b>
            {res.receipts ? <span>{res.receipts.batches} batch · {res.receipts.parent_errors} lỗi cha · {res.receipts.parents} ID cha · {res.receipts.children} ID con · {res.receipts.rejected} con lỗi · {res.receipts.unresolved} chưa rõ</span>
            : !!res.orchestration && <span>{res.orchestration.submitted_batches} batch đã xử lý · {res.orchestration.submitted_batches === 1 && res.failure_summary?.brain_batch_rejected ? "1 batch lỗi · " : ""}chưa có dữ liệu biên nhận</span>}
          </div>}
          {res?.follow_up?.skipped === "same_period" ? <p>Đã dùng cùng kỳ thử, bỏ qua Follow-up.</p> : res?.follow_up ? <div className="cost-readout" style={{ marginBottom: 8 }}><b>Follow-up · {res.follow_up.held_up} of {res.follow_up.tested} passing alpha(s) held up with a {String(res.follow_up.test_period).replace("P","").replace("Y0M0D"," year")} test period</b>
            {!!res.follow_up.cache_misses && <span>Thiếu {res.follow_up.cache_misses} cấu hình trong cache</span>}
            <span>{(res.follow_up.results || []).slice(0, 5).map((r: any) => `${r.passed ? "✓" : "✗"} ${String(r.expr || "").slice(0, 40)} (Sharpe ${num(r.sharpe)})`).join(" · ")}</span></div> : null}
          {res?.staged ? <div className="cost-readout" style={{ marginBottom: 8 }}><b>Staged run · {res.staged.simulations} simulations instead of {res.staged.manual_equivalent} ({res.staged.saved} saved)</b>
            <span>Screened {res.staged.screened} on {res.staged.anchor?.universe} / {res.staged.anchor?.neutralization} · broadened {res.staged.broadened} · {res.staged.negations} negation test(s)</span></div> : null}
          {res?.orchestration ? <div style={{fontSize: "var(--text-label)",background:"var(--bg-2)",border:"1px solid var(--line)",borderRadius: "var(--radius)",padding:"7px 9px",marginBottom:8,display:"flex",gap:10,flexWrap:"wrap"}}>
            <span><b>{String(res.orchestration.profile||"custom")}</b> orchestration</span>
            <span>{res.orchestration.waves??0} wave(s)</span>
            <span>{res.orchestration.submitted_batches??0} BRAIN batch(es)</span>
            <span>{res.orchestration.retried_configs??0} retry attempt(s)</span>
            <span>{res.orchestration.recovered_configs??0} recovered</span>
            {res.orchestration.throughput_per_min!=null?<span>{res.orchestration.throughput_per_min} configs/min</span>:null}
          </div>:null}
          {(jobId || lastJob) && <SimulationReceipts cacheOnly={cacheOnly} key={jobId || lastJob} job={jobId || lastJob} />}
          {jobId && !busy && <button className="btn sm" onClick={() => { setBusy(true); void poll(jobId); }}>Đọc lại ca {jobId}</button>}
          {res && res.errors?.length ? (
            <div style={{ fontSize: "var(--text-label)", color: "var(--bad)", background: "var(--bad-weak)", borderRadius: "var(--radius)", padding: "8px 10px", marginBottom: 8 }}>
              <b>{Math.max(0, (res.configs ?? 0) - (res.completed_results ?? res.results?.length ?? 0))} config(s) did not produce a result.</b>
              {res.failure_summary && Object.keys(res.failure_summary).length ? <div style={{display:"flex",gap:6,flexWrap:"wrap",marginTop:5}}>{Object.entries(res.failure_summary).map(([kind,n]:any)=><span className="badge bad" key={kind} title={res.failure_examples?.[kind]||kind}>{String(kind).replace(/_/g, " ")}: {n}</span>)}</div>:null}
              <div style={{marginTop:5}}>Representative reasons:</div>
              <ul style={{ margin: "3px 0 0 16px", padding: 0 }}>
                {res.errors.slice(0, 6).map((e: string, i: number) => <li key={i}>{e}</li>)}
              </ul>
            </div>) : null}
          {!res ? <div className="empty">Run a simulation. Each alpha is judged against every gate metric; a green ✓ means it passed all of them.</div> :
            !res.results?.length ? <div className="empty">Chưa có kết quả để đánh giá. Kiểm tra cache và biên nhận của ca.</div> :
              <div className="table-scroll" role="region" aria-label="Simulation results" tabIndex={0}><table><thead><tr><th></th><th>Alpha</th><th className="numeric">Sharpe</th><th className="numeric">Fit</th><th className="numeric">Turn</th><th>Uni / Neut</th><th>Why Not</th></tr></thead>
                <tbody>{sortedResults.map((r: any, i: number) => (
                  <tr key={i}>
                    <td>{r.passed ? <span className="badge ok">✓ Pass</span> : <span className="badge bad">✗ Fail</span>}
                      {!r.passed && Number(r.sharpe) <= -1 ? <div><span className="badge warn" title="Strong in the opposite direction: test the negated expression">invert</span>
                        <button className="btn ghost sm" style={{ marginTop: 2 }} disabled={busy} onClick={() => run([negate(r.expr)])}>Test −</button></div> : null}</td>
                    <td>{r.alpha_id ? <a href={`https://platform.worldquantbrain.com/alpha/${r.alpha_id}`} target="_blank" rel="noopener"><code>{r.alpha_id}</code></a> : <span title="Alpha ID unavailable" aria-label="Alpha ID unavailable">—</span>}
                      <div className="sub" style={{ marginTop: 2 }}><AlphaCell expr={r.expr} max={44} /></div></td>
                    <td className="numeric">{num(r.sharpe)}</td><td className="numeric">{num(r.fitness)}</td><td className="numeric">{r.turnover == null ? <span title="Turnover unavailable" aria-label="Turnover unavailable">—</span> : (r.turnover * 100).toFixed(0) + "%"}</td>
                    <td className="mut" style={{ fontSize: "var(--text-label)" }}>{r.universe}<br />{r.neutralization}</td>
                    <td className="mut" style={{ fontSize: "var(--text-label)" }}>{(r.reasons || []).join(", ")}</td>
                  </tr>))}</tbody></table></div>}
          {res?.transfer_evidence?.length?<><div className="section" style={{marginTop:12}}>Transferability evidence</div><div className="table-scroll" role="region" aria-label="Transferability evidence" tabIndex={0}><table><thead><tr><th>Expression</th><th className="numeric">Contexts</th><th className="numeric">Passed</th><th>Direction</th><th className="numeric">Sharpe range</th></tr></thead><tbody>{res.transfer_evidence.map((x:any)=><tr key={x.expression}><td><AlphaCell expr={x.expression} max={42}/></td><td className="numeric">{x.contexts_tested}/{transferStudy?.contexts.length}</td><td className="numeric">{x.contexts_passed}</td><td className={x.direction_consistent?"good":"bad"}>{x.direction_consistent?"consistent":"sign changed"}</td><td className="numeric">{num(x.min_sharpe)} → {num(x.max_sharpe)}</td></tr>)}</tbody></table></div></>:null}

          {!transferStudy?<>
          <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 14 }}>Cross-Region Sweep</div>
          <div className="mut" style={{ fontSize: "var(--text-label)", marginBottom: 6 }}>Run the same {exprs.length} expression(s) across other regions to diversify fast. Each region first has its <b>datafields verified against BRAIN</b> (in a valid universe); regions missing a field are skipped, not guessed.</div>
          {compatibleRegions.length?<div className="dx-head" style={{marginBottom:6}}><span className="badge ok">{compatibleRegions.length} catalog-compatible region(s)</span><button className="btn ghost sm" onClick={()=>setSweepRegions(compatibleRegions)}>Select compatible</button></div>:<div className="mut" style={{fontSize: "var(--text-label)",marginBottom:6}}>Sync the selected datasets and fields in other regions to identify exact local transfer candidates.</div>}
          <div className="dx-filters wrap">
            {allRegions.filter((rg) => rg !== R.ctx.region).map((rg) =>
              <button type="button" key={rg} aria-pressed={sweepRegions.includes(rg)} title={compatibleRegions.includes(rg)?"Selected datasets and fields exist here in the local catalog":"BRAIN will verify fields before simulation"} className={"pill" + (sweepRegions.includes(rg) ? " on" : "")} onClick={() => setSweepRegions((x) => x.includes(rg) ? x.filter((y) => y !== rg) : [...x, rg])}>{rg}{compatibleRegions.includes(rg)?" ✓":""}</button>)}
          </div>
          <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
            <button className="btn ghost sm" onClick={runSweep} disabled={cacheOnly || sweepBusy || busy}>{sweepBusy ? <><span className="spin" /> Sweeping…</> : "▶ Run Cross-Region Sweep"}</button>
          </div>
          {sweepProg ? <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 6 }}><span className="spin" /> {sweepProg}</div> : null}
          {sweepRes ? <div className="table-scroll" role="region" aria-label="Cross-region sweep results" tabIndex={0}><table><thead><tr><th>Region</th><th>Universe / neutralization</th><th className="numeric">Passed</th><th className="numeric">Simulated</th></tr></thead>
            <tbody>{sweepRes.map((rg: any, i: number) => (
              <tr key={i}><td><b>{rg.region}</b></td><td className="mut">{rg.universe || "—"}<br/>{(rg.neutralizations||[]).join(", ")}</td>
                <td className="numeric" style={{ color: rg.passed ? "var(--ok)" : undefined }}>{rg.error || rg.skipped ? "—" : rg.passed}</td>
                <td className="numeric mut" style={{ fontSize: "var(--text-label)" }}>
                  {rg.error ? <span style={{ color: "var(--bad)" }}>{rg.error}</span>
                    : rg.skipped ? <span style={{ color: "var(--warn)" }}>skipped · missing {(rg.missing || []).join(", ")}</span>
                      : rg.simulated}</td></tr>))}</tbody></table></div> : null}

          </>:null}
          <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 14 }}>Batch Queue (Run Sequentially, Unattended)</div>
          <div className="dx-filters">
            <button className="btn ghost sm" onClick={enqueue} disabled={!validScope || !!transferStudy || queueBusy}>+ Add Current ({exprs.length})</button>
            <button className="btn ghost sm" onClick={() => { if (window.confirm("Xóa bản nháp trong hàng đợi?")) { setQueue([]); setQueueRes(null); } }} disabled={!queue.length || queueBusy || !!queueJob}>Clear Queue</button>
            <button className="btn sm" onClick={() => setQueueReview(true)} disabled={queueBusy || !!queueJob || busy || !!jobId || !ready.length}>
              {queueBusy ? "Đang xử lý…" : "▶ Run Queue (" + ready.length + ")"}
            </button>
          </div>
          {queueReview && <ActionDialog title="Xác nhận Batch Queue" pending={queueBusy}
            close={() => setQueueReview(false)} confirm={() => void runQueue()}>
            <p>{R.accountKey} · {ready.length}/{queue.length} batch · tối đa {budget} cấu hình mới trên BRAIN, trước khi loại trùng.</p>
            <p>Mỗi batch chạy toàn bộ công thức theo cấu hình đã lưu. Không chạy Staged hoặc Follow-up.</p>
            {cacheOnly && <b>Cache Only áp dụng cho tất cả batch. Không gửi BRAIN.</b>}
            <ol>{ready.map(b => <li key={b.item_id}>{b.label} · {describe(b)}</li>)}</ol>
          </ActionDialog>}
          {!!queue.length && <div className="mut" style={{ fontSize: "var(--text-label)", marginTop: 4 }}>
            {queue.map((b, i) => <div key={b.item_id || i}><strong>{i + 1}. {b.label}</strong> · {describe(b)}
              {b.item_id && ledger.assigned[b.item_id] && <b> · Đã giao ca {ledger.assigned[b.item_id]}</b>}
              <details><summary>Xem {b.expressions.length} công thức</summary>
                <ol>{b.expressions.map((expr, idx) => <li key={idx}><code style={{ overflowWrap: "anywhere" }}>{expr}</code></li>)}</ol>
              </details>
            </div>)}
          </div>}
          {ledger.last && <SimulationReceipts cacheOnly={cacheOnly} key={ledger.last} job={ledger.last} />}
          {queueJob && !queueBusy && <button className="btn sm" onClick={() => void pollQueue(queueJob)}>Đọc lại ca {queueJob}</button>}
          {queueRes ? <div className="table-scroll" role="region" aria-label="Batch queue results" tabIndex={0}><table><thead><tr><th>Batch</th><th className="numeric">Passed</th><th className="numeric">Simulated</th></tr></thead>
            <tbody>{queueRes.map((b: any, i: number) => (
              <tr key={i}><td>{b.label}
                {!!b.cache_misses && <div>Thiếu cache · {b.cache_misses}</div>}
                {!!b.reused && <div>Dùng lại · {b.reused}</div>}
                {!!b.duplicates && <div>Trùng · {b.duplicates}</div>}
                {b.reconcile_required && <div role="alert">Cần đối soát</div>}
                {b.errors?.map((error: string) => <div key={error}>{error}</div>)}
              </td><td className="numeric" style={{ color: b.passed ? "var(--ok)" : undefined }}>{b.error || b.skipped ? "—" : b.passed}</td>
                <td className="numeric mut">{b.error ? <span style={{ color: "var(--bad)", fontSize: "var(--text-label)" }}>{b.error}</span> : b.skipped || b.simulated}</td></tr>))}</tbody></table></div> : null}

          {!transferStudy&&hasBothDelays ? <>
          <div className="section" style={{ fontSize: "var(--text-label)", color: "var(--mut)", textTransform: "uppercase", letterSpacing: ".5px", marginTop: 14 }}>Walk-Forward (Both Delays)</div>
          <div className="mut" style={{ fontSize: "var(--text-label)", marginBottom: 6 }}>Run the expressions at delay 1 AND delay 0 in {R.ctx.region} — an alpha that passes both is far more robust.</div>
          <button className="btn ghost sm" onClick={runWalkForward} disabled={cacheOnly || wfBusy || busy}>{wfBusy ? <><span className="spin" /> Running…</> : "▶ Walk-Forward Check"}</button>
          {wfRes ? <div className="table-scroll" role="region" aria-label="Walk-forward results" tabIndex={0}><table><thead><tr><th className="numeric">Delay</th><th>Universe</th><th className="numeric">Passed</th><th className="numeric">Simulated</th></tr></thead>
            <tbody>{wfRes.map((d: any, i: number) => (
              <tr key={i}><td className="numeric"><b>D{d.delay}</b></td><td className="mut">{d.universe || "—"}</td>
                <td className="numeric" style={{ color: d.passed ? "var(--ok)" : undefined }}>{d.error || d.skipped ? "—" : d.passed}</td>
                <td className="numeric mut">{d.error ? <span style={{ color: "var(--bad)", fontSize: "var(--text-label)" }}>{d.error}</span> : d.skipped ? <span style={{ fontSize: "var(--text-label)" }}>{d.skipped}</span> : d.simulated}</td></tr>))}</tbody></table></div> : null}
          </> : null}
        </div>
      </div>
    </div>
  );
}
