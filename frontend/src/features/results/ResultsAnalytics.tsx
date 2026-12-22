import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { RegularResults } from "../memetic/RegularResults";
import { AlphaDossier } from "./AlphaDossier";
import { AlphaLibrary } from "./AlphaLibrary";
import { WatchlistPanel } from "./WatchlistPanel";
import { libraryReturnPath, LIBRARY_ROUTE, parseResultsRoute } from "./dossierModel.mjs";
import { useLocation, useNavigate, Link, Navigate } from "react-router-dom";
import { api } from "../../lib/api";
import { AlphaCell } from "../../lib/AlphaCell";
import { useToast } from "../../lib/toast";
import { useResearch } from "../../lib/store";
import { waitForJob } from "../../lib/jobs";
import "./results.css";
import { checkSummary, checkState, evidenceReport, incompleteEvidence, type EvidenceReport } from "./evidenceModel.mjs";
import { LedgerPager, LEDGER_PAGE_SIZE } from "../../components/LedgerPager";
import { ResultsInsights } from "./ResultsInsights";
import type { LabInput } from "../generate/researchDraft";
import { useWorkspaceStorage } from "../../lib/persist";

const n=(v:any,d=2)=>v==null?"—":Number(v).toFixed(d);
const corr4=(v:any)=>v==null?"—":Number(v).toFixed(4);
const pc=(v:any)=>v==null?"—":`${(Number(v)*100).toFixed(1)}%`;
const bps=(v:any)=>v==null?"—":`${(Number(v)*10000).toFixed(1)} bp`;
const baseline=(p:any)=>!p||p==="P0Y0M0D"||p==="P0Y";
type RobustnessFeedback={fingerprint:string;message:string;error?:boolean};

function AlphaBrainLink({alphaId}:{alphaId:string}) {
  if (!alphaId) return null;
  return <a className="ra-brain-link" href={"https://platform.worldquantbrain.com/alpha/"+encodeURIComponent(alphaId)}
    target="_blank" rel="noopener noreferrer" aria-label={"Open "+alphaId+" on BRAIN"}
    onClick={event=>event.stopPropagation()}>BRAIN ↗</a>;
}

function metricLabel(key:string) {
  return key.replace(/_/g," ").replace(/([a-z])([A-Z])/g,"$1 $2").replace(/^./,letter=>letter.toUpperCase());
}

function metricValue(value:unknown,key=""):string {
  if (value==null) return "—";
  if (typeof value==="number") {
    if (["returns","turnover","drawdown"].includes(key)) return pc(value);
    if (key==="margin") return bps(value);
    if (key==="bookSize"||key==="longCount"||key==="shortCount"||key==="pnl") return value.toLocaleString();
    return n(value);
  }
  if (Array.isArray(value)) return value.map(item=>metricValue(item)).join(", ") || "—";
  if (typeof value==="object") {
    return Object.entries(value).map(([name,item])=>metricLabel(name)+" "+metricValue(item,name)).join(" · ") || "—";
  }
  return String(value);
}
type Row={alpha_id:string;expr:string;region:string;delay:number;universe:string;neutralization?:string;sharpe:number;fitness:number;turnover:number;returns:number;margin:number;drawdown:number;self_corr:number;prod_corr:number;powerpool_corr:number;tests_failed:number;passed:boolean;reasons:string[];test_period:string;inversion_candidate:boolean;suggested_expression:string;transfer_study_id?:number;evidence?:any;metrics?:Record<string,any>};
const strength=(r:Row)=>Math.abs(r.sharpe||0)*10+Math.abs(r.fitness||0);
const nearPass=(r:Row)=>!r.passed&&!r.inversion_candidate&&(r.sharpe||0)>=1&&(r.fitness||0)>=.6;
function SharpeBar({v}:{v:number|null}){if(v==null)return <span>—</span>;const w=Math.min(100,Math.abs(v)/3*100);return <span className="ra-bar-cell"><i aria-hidden="true" className={v<0?"neg":"pos"} style={{width:`${w}%`}}/><em>{Number(v).toFixed(2)}</em></span>}
function Histogram({rows}:{rows:Row[]}){
 const bins=Array.from({length:12},(_,i)=>-3+i*.5),counts=bins.map(b=>rows.filter(r=>r.sharpe!=null&&r.sharpe>=b&&r.sharpe<b+.5).length),max=Math.max(1,...counts);
 return <svg className="ra-hist" viewBox="0 0 240 56" role="img" aria-label="Sharpe distribution">{counts.map((c,i)=><rect key={i} x={i*20+1} y={40-(c/max)*36} width={18} height={(c/max)*36} className={bins[i]<0?"neg":bins[i]>=1.25?"pass":"mid"}><title>{`Sharpe ${bins[i]} to ${bins[i]+.5}: ${c}`}</title></rect>)}<line x1={120} x2={120} y1={0} y2={42} className="axis"/><text x={1} y={54}>-3</text><text x={114} y={54}>0</text><text x={225} y={54}>+3</text></svg>
}
const useful=(r:Row)=>!!r.alpha_id&&(r.passed||r.inversion_candidate||((r.sharpe||0)>=1&&Math.abs(r.fitness||0)>=.8));
const focus=(r:Row,k:"self"|"production")=>r.evidence?.[k]?.focus ?? (k==="self"?r.self_corr:r.prod_corr);
const evidenceDone=(r:Row)=>!!r.evidence?.submission_tests?.length || !!r.evidence?.latest_attempt;
const measuredAt=(time?:number)=>time?new Date(time*1000).toLocaleString():"date unknown";

export function ResultsAnalytics(){
  const location=useLocation();
  const query=new URLSearchParams(location.search);
  const runId=query.get("run_id")||"";
  const source=query.get("source");
  return source==="all" ? <SharedResults/> :
    source==="memetic"?<RegularResults key={runId} runId={runId}/>:<NativeResults/>;
}

function SharedResults() {
  const location = useLocation();
  const { accountKey, ctx } = useResearch();
  const { alphaRef, studyId, view, watchStatus } = parseResultsRoute(location.search);
  const scope = JSON.stringify([accountKey, ctx.instrument, ctx.region, ctx.universe, ctx.delay]);
  const state = location.state as { libraryScope?: string; libraryReturn?: string } | null;
  if (!accountKey) return <p role="status">Đang xác minh tài khoản cho kho alpha…</p>;
  if (state?.libraryScope && state.libraryScope !== scope) {
    return <Navigate to={LIBRARY_ROUTE} state={{ libraryScope: scope }} replace />;
  }
  if (!state?.libraryScope) {
    return <Navigate to={location.pathname + location.search} state={{ libraryScope: scope }} replace />;
  }
  const back = libraryReturnPath(view === "library" && !alphaRef ? location.pathname + location.search : state.libraryReturn);
  const navState = { libraryScope: scope, libraryReturn: back };
  return <div className="alpha-dossier">
    <nav className="dossier-actions" aria-label="Kho alpha">
      <Link className="btn ghost sm" to={back} state={navState}
        aria-current={!alphaRef && view !== "watchlist" ? "page" : undefined}>Kho alpha chung</Link>
      <Link className="btn ghost sm" to="/results?source=all&view=watchlist" state={navState}
        aria-current={!alphaRef && view === "watchlist" ? "page" : undefined}>Đang theo dõi</Link>
    </nav>
    {alphaRef ? <>
      <Link to={back} state={navState}>← Về kho alpha chung</Link>
      <AlphaDossier alphaRef={alphaRef} studyId={studyId} parentState={navState}/>
    </> : view === "watchlist" ? <WatchlistPanel key={watchStatus} initialStatus={watchStatus} dossierState={navState}/> :
      <AlphaLibrary scope={scope} account={accountKey}/>}
  </div>;
}

function NativeResults(){
 const workspace=useWorkspaceStorage();
 const {toast,toastErr}=useToast(), nav=useNavigate(), R=useResearch();
 const [rows,setRows]=useState<Row[]>([]),[sel,setSel]=useState<Row|null>(null),[q,setQ]=useState(""),[only,setOnly]=useState("useful"),[sort,setSort]=useState("strength"),[region,setRegion]=useState(""),[grouped,setGrouped]=useState(false);
 const [pnl,setPnl]=useState<any>(null),[yearly,setYearly]=useState<any[]>([]),[busy,setBusy]=useState(""),[ledger,setLedger]=useState<any>(null),[holds,setHolds]=useState<any[]>([]),[analysisOpen,setAnalysisOpen]=useState(false),[dossier,setDossier]=useState<any>(null),[diagnostics,setDiagnostics]=useState<any>(null),[families,setFamilies]=useState<any>(null);
  const openRequest=useRef(0);
  const selectedAlpha=useRef("");
  const checking=useRef(false);
  const [checkReport,setCheckReport]=useState<EvidenceReport>();
  const [total,setTotal]=useState<number>();
  const evidenceTask=useRef<AbortController>();
  const [robustnessLocked,setRobustnessLocked]=useState(false);
  const [robustnessFeedback,setRobustnessFeedback]=useState<RobustnessFeedback>();
  useEffect(()=>()=>evidenceTask.current?.abort(),[]);
 const load=async()=>{const [d,l,h,f]=await Promise.all([api.get<any>("/analytics/results?limit=1000"),api.get<any>("/analytics/ledger"),api.get<any>("/analytics/test-period"),api.get<any>("/insights/results")]);setTotal(d.total);setRows(d.results||[]);setLedger(l.error?null:l);setHolds(h.comparisons||[]);setFamilies(f.error?null:f);setSel(s=>s?(d.results||[]).find((x:Row)=>x.alpha_id===s.alpha_id)||s:s)};
 useEffect(()=>{load()},[]);
 useEffect(()=>{if(R.transferStudy)setOnly("transfer")},[R.transferStudy?.id]);
 const view=useMemo(()=>{
  const matched=rows.filter(r=>(only==="all"||only==="transfer"&&!!R.transferStudy&&r.transfer_study_id===R.transferStudy.id||only==="useful"&&useful(r)||only==="negative"&&r.inversion_candidate||only==="passed"&&r.passed||only==="near"&&nearPass(r)||only==="failed"&&!r.passed&&!r.inversion_candidate)&&(!region||r.region===region)&&(`${r.alpha_id} ${r.expr} ${r.region}`).toLowerCase().includes(q.toLowerCase()));
  const sorted=matched.sort((a,b)=>sort==="strength"?strength(b)-strength(a):sort==="sharpe"?(b.sharpe??-99)-(a.sharpe??-99):sort==="recent"?0:(b.fitness??-99)-(a.fitness??-99));
  if(!grouped)return sorted;
  // One row per expression: its strongest configuration, with the number of configurations tested.
  const best=new Map<string,Row&{variants?:number}>();
  for(const r of sorted){const cur=best.get(r.expr);if(!cur)best.set(r.expr,{...r,variants:1});else cur.variants=(cur.variants||1)+1;}
  return [...best.values()];
 },[rows,q,only,sort,region,grouped,R.transferStudy?.id]);
 const regions=useMemo(()=>[...new Set(rows.map(r=>r.region).filter(Boolean))].sort(),[rows]);
 const kpi=useMemo(()=>({total:rows.length,passed:rows.filter(r=>r.passed).length,invert:rows.filter(r=>r.inversion_candidate).length,near:rows.filter(nearPass).length,best:rows.reduce((m,r)=>Math.max(m,Math.abs(r.sharpe||0)),0)}),[rows]);
 const [requestedPage,setPage]=useState(0);
 const page=Math.min(requestedPage,Math.max(0,Math.ceil(view.length/LEDGER_PAGE_SIZE)-1));
 const pageRows=view.slice(page*LEDGER_PAGE_SIZE,(page+1)*LEDGER_PAGE_SIZE);
 useEffect(()=>setPage(0),[q,only,sort,region,grouped,R.transferStudy?.id]);
 const hold=sel?holds.find(x=>x.test_alpha_id===sel.alpha_id):null;
 const transferSummary=useMemo(()=>{if(!R.transferStudy)return null;const rr=rows.filter(x=>x.transfer_study_id===R.transferStudy!.id),groups=new Map<string,Row[]>();rr.forEach(x=>groups.set(x.expr,[...(groups.get(x.expr)||[]),x]));const stable=[...groups.values()].filter(xs=>xs.length>=R.transferStudy!.contexts.length&&xs.every(x=>x.passed)).length,consistent=[...groups.values()].filter(xs=>{const s=xs.map(x=>x.sharpe).filter(x=>x!=null);return s.every(x=>x>=0)||s.every(x=>x<=0)}).length;return{runs:rr.length,families:groups.size,stable,consistent}},[rows,R.transferStudy?.id]);
  async function open(r:Row) {
    if(checking.current)return;
    const request=++openRequest.current;
    selectedAlpha.current=r.alpha_id;
    setAnalysisOpen(false);setSel(r);setBusy("pnl");setPnl(null);setYearly([]);setDossier(null);setDiagnostics(null);
    const [record,normalized]=await Promise.all([
      api.get<any>("/analytics/alpha/"+encodeURIComponent(r.alpha_id)+"/pnl"),
      api.get<any>("/experiments/alpha/"+encodeURIComponent(r.alpha_id)),
    ]);
    if (request!==openRequest.current) return;
    if (!normalized.error) {
      setDossier(normalized);
      if (normalized.fingerprint) {
        const detail=await api.get<any>("/experiments/candidates/"+encodeURIComponent(normalized.fingerprint)+"/diagnostics");
        if (request!==openRequest.current) return;
        if (!detail.error) setDiagnostics(detail);
      }
    }
    setBusy("");
    if (record.error) return toastErr(record.error);
    setPnl(record.pnl);setYearly(record.yearly||[]);
  }
  async function check(ids:string[]) {
    if(checking.current || busy)return;
    ids=[...new Set(ids.filter(Boolean))];
    if(!ids.length)return toast("No useful alpha needs evidence.","warn");
    checking.current=true;
    setBusy("evidence");setCheckReport(undefined);
    try {
      const start=await api.post<{job_id:string}>("/analytics/evidence",{alpha_ids:ids,threshold:.7});
      if(start.error||!start.job_id)return toastErr(start.error||"Could not start evidence checks.");
      const job=await waitForJob(start.job_id,{stopOnLookupError:true});
      if(job.status!=="done")return toastErr(job.error||job.status);
      const report=evidenceReport(job.result,ids.length);
      setCheckReport(report);
      toast(report.message,report.warning?"warn":"ok");
      await load();
      const id=selectedAlpha.current;
      if(id && ids.includes(id)) {
        const normalized=await api.get<any>("/experiments/alpha/"+encodeURIComponent(id));
        if(!normalized.error) {
          setDossier(normalized);
          const detail=await api.get<any>("/experiments/candidates/"+encodeURIComponent(normalized.fingerprint)+"/diagnostics");
          setDiagnostics(detail.error?null:detail);
        }
      }
    } finally {
      checking.current=false;setBusy("");
    }
  }
  async function acquireEvidence(kind?:string,freshBudget=8) {
    if (evidenceTask.current || busy) return;
    const fingerprint=dossier?.fingerprint;
    if (!fingerprint) return toast("No normalized candidate is linked to this alpha.","warn");
    const alphaId=selectedAlpha.current;
    const task=new AbortController();
    evidenceTask.current=task;
    setRobustnessLocked(true);
    const path="/experiments/candidates/"+encodeURIComponent(fingerprint);
    const update=(message:string,error=false)=>{
      if (!task.signal.aborted) setRobustnessFeedback({fingerprint,message,error});
    };
    setBusy(kind?"diag:"+kind:"robustness");
    update("Starting robustness evidence…");
    try {
      const start=await api.post<{job_id:string}>(path+"/robustness",{kind,fresh_budget:freshBudget});
      if (task.signal.aborted) return;
      if (start.error || !start.job_id) {
        const message=start.error||"Could not start robustness evidence.";
        update(message,true);return toastErr(message);
      }
      window.dispatchEvent(new CustomEvent("ace-job-started",{detail:start.job_id}));
      update("Job "+start.job_id+" · waiting for the first update");
      const done=await waitForJob(start.job_id,{
        signal:task.signal,stopOnLookupError:true,
        onUpdate:job=>update("Job "+start.job_id+" · "+(job.message||job.status)),
      });
      if (done.status!=="done") {
        const message="Job "+start.job_id+" · "+(done.error||done.status);
        update(message,true);return toastErr(message);
      }
      const result=done.result;
      const unavailable=(result?.actions||[result]).filter((action:any)=>action?.status==="unavailable");
      const summary=(result?.fresh_calls??result?.fresh_spent??0)+" fresh · "+(result?.cache_hits??0)+" reused";
      const explanation=unavailable.map((action:any)=>metricLabel(action.kind)+" — "+(action.reason||"Unavailable")).join(" · ");
      update(explanation?summary+" · "+explanation:summary);
      const [normalized,detail]=await Promise.all([api.get<any>(path),api.get<any>(path+"/diagnostics")]);
      if (!task.signal.aborted && selectedAlpha.current===alphaId) {
        if (!normalized.error) setDossier(normalized);
        if (!detail.error) setDiagnostics(detail);
      }
    } catch {
      if (!task.signal.aborted) update("Could not read the robustness job result.",true);
    } finally {
      evidenceTask.current=undefined;
      if (!task.signal.aborted) {
        setRobustnessLocked(false);
        setBusy(current=>current==="robustness"||current.startsWith("diag:")?"":current);
      }
    }
  }
 function negate(r:Row){R.setPending([r.suggested_expression||`-(${r.expr})`]);nav("/simulate")}
 function follow(r:Row){nav("/generate",{state:{labInput:{account:R.accountKey,market:R.ctx,source:"Results & Analytics",
    prompt:`Evidence-led follow-up for ${r.expr}. Sharpe ${r.sharpe}, fitness ${r.fitness}, turnover ${r.turnover}. Preserve economic meaning, vary one mechanism at a time, and state a falsification test.`} satisfies LabInput}})}
 function evolve(r:Row){R.setEvolutionPending([r.inversion_candidate?(r.suggested_expression||`-(${r.expr})`):r.expr]);nav("/evolution")}
 async function templateNegation(r:Row){
  const expression=r.suggested_expression||`-(${r.expr})`, d=await api.post<any>("/generate/templatize",{expression});
  if(d.error)return toastErr(d.error);
  localStorage.setItem(workspace.key("tpl:text"),JSON.stringify(d.template||expression));
  localStorage.setItem(workspace.key("tpl:asset-name"),JSON.stringify(`Inversion study · ${r.alpha_id}`));
  nav("/templates");
 }
 function csv(){const h=["alpha_id","expression","region","delay","universe","test_period","sharpe","fitness","returns","turnover","margin","drawdown","self_corr","prod_corr","powerpool_corr","passed"];const esc=(x:any)=>`"${String(x??"").replace(/"/g,'""')}"`;const data=[h.join(","),...view.map(r=>h.map(k=>esc((r as any)[k==="expression"?"expr":k])).join(","))].join("\n");const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([data],{type:"text/csv"}));a.download="ace-evidence.csv";a.click()}
 // Submission checks only make sense for the simulated positive direction.
 // Strong negative rows remain inversion leads until their negation is simulated.
 const potential=rows.filter(r=>useful(r)&&!r.inversion_candidate&&!evidenceDone(r));
 return <div className="ra route-workspace">
  <header className="ra-bar">
   <div className="ra-cards">
    <button className={only==="all"?"on":""} onClick={()=>setOnly("all")}><b>{kpi.total}</b><span>recent results</span></button>
    <button className={only==="passed"?"on":""} onClick={()=>setOnly("passed")}><b>{kpi.passed}</b><span>metric pass · {kpi.total?Math.round(100*kpi.passed/kpi.total):0}%</span></button>
    <button className={only==="negative"?"on":""} onClick={()=>setOnly("negative")}><b>{kpi.invert}</b><span>invert leads</span></button>
    <button className={only==="near"?"on":""} onClick={()=>setOnly("near")} title="Sharpe ≥ 1 and fitness ≥ 0.6 but not passing yet"><b>{kpi.near}</b><span>near pass</span></button>
    <div><b>{kpi.best.toFixed(2)}</b><span>best |Sharpe|</span></div>
    <div><b>{holds.length}</b><span>all holdout pairs</span></div>
    <Histogram rows={rows}/>
   </div>
   <div className="ra-tools"><Link className="btn sm" to="/results?source=all">Kho alpha chung</Link><Link className="btn sm" to="/results?source=memetic">Memetic Regular</Link><input placeholder="Search loaded results" value={q} onChange={e=>setQ(e.target.value)}/><select value={only} onChange={e=>setOnly(e.target.value)}>{R.transferStudy?<option value="transfer">Active transfer study</option>:null}<option value="useful">Potentially useful</option><option value="negative">Negative potential</option><option value="passed">Metric pass</option><option value="failed">Rejected</option><option value="all">All results</option></select><select value={sort} onChange={e=>setSort(e.target.value)}><option value="strength">Strongest |Sharpe| ↓</option><option value="fitness">Fitness ↓</option><option value="sharpe">Sharpe ↓</option><option value="recent">Recent</option></select><label className="ra-toggle"><input type="checkbox" checked={grouped} onChange={e=>setGrouped(e.target.checked)}/>One row per expression</label><button className="btn sm" disabled={!!busy||!potential.length} onClick={()=>check(potential.slice(0,50).map(r=>r.alpha_id))}>{busy==="evidence"?<><span className="spin"/>Checking…</>:`Check useful (${Math.min(potential.length,50)} of ${potential.length})`}</button><button className="btn ghost sm" onClick={csv}>CSV</button></div>
  </header>
  <div className="scope-note">
    {total??ledger?.total_simulated??"—"} stored results · KPIs and filters cover the latest {rows.length} across all regions · {view.length} matching {grouped?"expressions":"results"}.
    {" "}<Link to={LIBRARY_ROUTE+(q.trim()?"&lib_q="+encodeURIComponent(q.trim()):"")}>Search the full alpha library</Link>
  </div>
  {checkReport && <div role="status" className={checkReport.warning?"ra-ledger":"scope-note"}>
    {checkReport.message}
    {!!checkReport.unresolved.length && <details open>
      <summary>{checkReport.unresolved.length} alphas with unresolved checks</summary>
      {checkReport.unresolved.map(item=><div key={item.alpha_id}><b>{item.alpha_id}</b> · {item.checks.join(" · ")}</div>)}
    </details>}
  </div>}
  {families?.trial_count?<div className="ra-ledger">AST-family ledger: {families.trial_count} trials across {families.families?.length||0} displayed structural families. Family counts are used for multiple-testing context; windows/field substitutions do not create fake new families.</div>:null}
  {transferSummary?<div className="ra-ledger">Transfer #{R.transferStudy!.id}: {transferSummary.runs} context runs · {transferSummary.families} expression families · {transferSummary.consistent} direction-consistent · {transferSummary.stable} passed every required context.</div>:null}
  <ResultsInsights onCheck={check} busy={busy}/>
  <div className="ra-chips">{[["useful","Potentially useful"],["passed","Metric pass"],["near","Near pass"],["negative","Invert leads"],["failed","Rejected"],["all","All"]].map(([id,label])=><button key={id} className={only===id?"on":""} onClick={()=>setOnly(id)}>{label}</button>)}
   {regions.length>1?<><i/>{["",...regions].map(rg=><button key={rg||"all"} className={region===rg?"on":""} onClick={()=>setRegion(rg)}>{rg||"All regions"}</button>)}</>:null}</div>
  <div className="ra-main">
   <section className="ra-list">
    <LedgerPager total={view.length} page={page} onPage={setPage}/><div className="ra-scroll table-scroll table-scroll--bounded" role="region" aria-label="Alpha results" tabIndex={0} key={page}><table><thead><tr className="ra-head"><th scope="col">Alpha / configuration</th><th scope="col">Mode</th><th scope="col" className="numeric">Sharpe</th><th scope="col" className="numeric">Fitness</th><th scope="col" className="numeric">Return</th><th scope="col" className="numeric">Turn</th><th scope="col" className="numeric">Margin</th><th scope="col" className="numeric">DD</th><th scope="col" className="numeric">Self</th><th scope="col" className="numeric">Prod</th><th scope="col" className="numeric">Pool</th><th scope="col">Status</th></tr></thead><tbody>{pageRows.map((r,i)=><tr key={`${r.alpha_id}-${i}`} className={`ra-row ${sel?.alpha_id===r.alpha_id?"selected":""}`} onClick={()=>open(r)}>
      <td><div className="ra-alpha"><button type="button" className="alpha-row-trigger" onClick={(event)=>{event.stopPropagation();open(r)}}><b>{r.alpha_id||"local"}{r.transfer_study_id?<i> · transfer #{r.transfer_study_id}</i>:null}</b></button><AlphaBrainLink alphaId={r.alpha_id}/><AlphaCell expr={r.expr} max={52}/><small>{r.region} · D{r.delay} · {r.universe} · {r.neutralization||"—"}{(r as any).variants>1?` · best of ${(r as any).variants} configurations`:""}</small></div></td>
      <td><i className={`mode ${baseline(r.test_period)?"base":"hold"}`}>{baseline(r.test_period)?"Baseline":r.test_period}</i></td><td className="numeric"><SharpeBar v={r.sharpe}/></td><td className="numeric">{n(r.fitness)}</td><td className="numeric">{pc(r.returns)}</td><td className="numeric">{pc(r.turnover)}</td><td className="numeric">{bps(r.margin)}</td><td className="numeric">{pc(r.drawdown)}</td><td className="numeric">{corr4(focus(r,"self"))}</td><td className="numeric">{corr4(focus(r,"production"))}</td><td className="numeric">{corr4(r.powerpool_corr)}</td><td className={r.passed?"good":r.inversion_candidate?"warn":"bad"}>{r.passed?"Metric pass":r.inversion_candidate?"Invert & test":"Rejected"}</td>
    </tr>)}</tbody></table></div>
   </section>
   <aside className="ra-detail">{!sel?<Welcome holds={holds}/>:<Dossier r={sel} pnl={pnl} yearly={yearly} hold={hold} busy={busy} dossier={dossier} diagnostics={diagnostics} acquireRobustness={()=>void acquireEvidence()} runDiagnostic={(kind,budget)=>void acquireEvidence(kind,budget)} robustnessFeedback={robustnessFeedback?.fingerprint===dossier?.fingerprint ? robustnessFeedback : undefined} robustnessLocked={robustnessLocked} check={()=>check([sel.alpha_id])} analyse={()=>setAnalysisOpen(true)} negate={()=>negate(sel)} templateNegation={()=>templateNegation(sel)} follow={()=>follow(sel)} evolve={()=>evolve(sel)}/>}</aside>
  </div>
  {analysisOpen&&sel?<EvidenceDialog r={sel} pnl={pnl} yearly={yearly} hold={hold} busy={busy} onClose={()=>setAnalysisOpen(false)}/>:null}
 </div>
}

function Welcome({holds}:{holds:any[]}){return <div className="ra-empty"><b>Select an alpha to review its complete evidence.</b><span>Each row is evaluated independently against BRAIN self, production, power-pool and submission checks. There is no candidate correlation matrix.</span>{holds.length?<span>{holds.length} baseline/holdout comparison{holds.length===1?" is":"s are"} ready.</span>:<span>For holdout evidence, simulate the same expression and settings once with no test period and once with a test-period preset.</span>}</div>}

function Dossier({r,pnl,yearly,hold,busy,dossier,diagnostics,acquireRobustness,runDiagnostic,robustnessFeedback,robustnessLocked,check,analyse,negate,templateNegation,follow,evolve}:{r:Row;pnl:any;yearly:any[];hold:any;busy:string;dossier:any;diagnostics:any;robustnessFeedback?:RobustnessFeedback;robustnessLocked:boolean;acquireRobustness:()=>void;runDiagnostic:(kind:string,budget:number)=>void;check:()=>void;analyse:()=>void;negate:()=>void;templateNegation:()=>void;follow:()=>void;evolve:()=>void}){
 const ev=r.evidence||{}, tests=ev.submission_tests||[];
 const verdict=readiness(r,pnl,yearly,tests);
 const stats=[['Sharpe',n(r.sharpe)],['Fitness',n(r.fitness)],['Returns',pc(r.returns)],['Turnover',pc(r.turnover)],['Margin',bps(r.margin)],['Drawdown',pc(r.drawdown)]];
 return <><div className="ra-detail-head"><div><b>{r.alpha_id}</b> <AlphaBrainLink alphaId={r.alpha_id}/><span>{baseline(r.test_period)?"Baseline / full in-sample evaluation":`Test-period run · ${r.test_period}`}</span></div><button className="btn sm" disabled={!!busy||!r.alpha_id} onClick={check}>{busy==="evidence"?<span className="spin"/>:null}{evidenceDone(r)?"Refresh evidence":"Check evidence"}</button></div>
  <div className="metric-strip">{stats.map(([a,b])=><span key={a}><small>{a}</small><b>{b}</b></span>)}</div>
  <div className={`submission-verdict ${verdict.tone}`}><div><small>SUBMISSION READINESS</small><b>{verdict.title}</b></div><span>{verdict.detail}</span></div>
  {r.metrics&&Object.keys(r.metrics).some(k=>!['sharpe','fitness','returns','turnover','margin','drawdown'].includes(k))?<div className="all-metrics">{Object.entries(r.metrics).filter(([k])=>!['sharpe','fitness','returns','turnover','margin','drawdown'].includes(k)).map(([k,v])=><span key={k}><small>{metricLabel(k)}</small><b>{metricValue(v,k)}</b></span>)}</div>:null}
  <div className="scope-note">{baseline(r.test_period)?"No test period was used. Judge this run from its reported in-sample metrics; do not describe it as holdout evidence.":hold?`Matched baseline Sharpe ${n(hold.baseline_sharpe)} → holdout ${n(hold.test_sharpe)} · ${hold.sharpe_retention==null?"no retention ratio":pc(hold.sharpe_retention)} · ${hold.assessment}`:"This is a test-period run, but no matching baseline exists yet. Simulate the same expression and configuration without a test period to measure retention."}</div>
  {dossier?<section className="panel" style={{padding:10,boxShadow:"none",margin:"8px 0"}}><div className="dx-head"><b>Normalized evidence dossier</b><span className="mut">{dossier.trials?.length||0} trials · {dossier.lineage?.length||0} lineage edges</span></div><div className="check-summary">{(dossier.evidence||[]).map((e:any)=><span key={`${e.kind}-${e.context_fingerprint}`} className={e.status==="available"?"good":e.status==="unavailable"?"warn":"pending"}><b>{e.status==="available"?"✓":"·"}</b>{e.kind.replace(/_/g," ")}</span>)}</div>{dossier.evidence_debt?.length?<><div className="scope-note">Missing evidence: {dossier.evidence_debt.map((x:any)=>x.kind).join(", ")}</div><button className="btn sm" disabled={!!busy||robustnessLocked||!dossier.fingerprint} onClick={acquireRobustness}>{busy==="robustness"?<><span className="spin"/>Acquiring…</>:"Acquire next robustness evidence"}</button></>:<div className="scope-note">No planned evidence debt remains for this candidate.</div>}{dossier.lineage?.length?<div className="mut" style={{fontSize:"var(--text-label)",marginTop:6}}>Lineage: {dossier.lineage.slice(0,4).map((x:any)=>`${x.operation||x.strategy}: ${String(x.parent_fingerprint||"seed")}→${String(x.child_fingerprint)}`).join(" · ")}</div>:null}</section>:null}
  {robustnessFeedback && <p className="scope-note" role={robustnessFeedback.error?"alert":"status"}>{robustnessFeedback.message}</p>}
  {diagnostics?<ResearchDiagnostics data={diagnostics} busy={busy} locked={robustnessLocked} run={runDiagnostic}/>:null}
  {(ev.train || ev.test) && <details><summary>Train and Test metrics</summary>
    {ev.recovered_from_trial && <div className="scope-note">Recovered {ev.recovered_from_trial.fields.join(", ")} from matching trial #{ev.recovered_from_trial.trial_id}.</div>}
    {["train","test"].map(key=><p key={key}><b>{metricLabel(key)}</b> {metricValue(ev[key])}</p>)}
  </details>}
  <h4>Signed correlation evidence</h4><div className="corr-grid"><Corr title="Self" x={ev.self} fallback={r.self_corr}/><Corr title="Production" x={ev.production} fallback={r.prod_corr}/><Corr title="Power pool" x={{focus:r.powerpool_corr}} fallback={r.powerpool_corr}/></div>
  {ev.latest_attempt && <div className="scope-note">
    Latest refresh {measuredAt(ev.latest_attempt.at)} · Self {ev.latest_attempt.self} · Production {ev.latest_attempt.production}
    <br/>Last measured · Self {measuredAt(ev.measured_at?.self)} · Production {measuredAt(ev.measured_at?.production)}
  </div>}
  {r.inversion_candidate?<div className="invert">The raw direction is negative. The minimum signed correlation is the relevant side. Negation is a new hypothesis and must be simulated.<span><button className="btn sm" onClick={negate}>Simulate negation</button><button className="btn ghost sm" onClick={templateNegation}>Open as template</button></span></div>:null}
  <CheckLedger tests={tests}/>
  {ev.last_success && incompleteEvidence(ev) && <details>
    <summary>Last completed checks</summary>
    {Object.entries(ev.last_success).map(([key,entry]:[string,any])=><div key={key}>
      {key} · {checkState(entry)} · {metricValue(entry.value)} · {measuredAt(entry.updated_at)}
    </div>)}
  </details>}
  <div className="analysis-launch"><div><b>Performance evidence</b><span>{busy==="pnl"?"Loading PnL and yearly data…":pnl?.points?.length?`${pnl.points.length} PnL points · ${yearly.length} yearly records ready`:"No PnL record returned"}</span></div><button className="btn sm" onClick={analyse} disabled={busy==="pnl"}>{busy==="pnl"?<span className="spin"/>:null}Analyse full record</button></div>
  <div className="ra-actions"><button className="btn ghost sm" onClick={follow}>Research follow-up</button><button className="btn ghost sm" onClick={evolve}>Evolution study</button></div>
 </>
}
function ResearchDiagnostics({data,busy,locked,run}:{data:any;busy:string;locked:boolean;run:(kind:string,budget:number)=>void}){
 const dims=data?.decomposed_robustness?.dimensions||[],sens=data?.sensitivity_matrix||{},axes=sens?.axes||{},reg=data?.regime_analysis||{},mreg=data?.market_regime_analysis||{},dbg=data?.expression_debugger||{},fail=data?.failure_analysis||{};
 const evalByPath=new Map<string,any>((dbg?.evaluations||[]).map((x:any)=>[String(x.path_text),x]));
 const action=(kind:string,budget:number,label:string)=><button className="btn ghost sm" disabled={!!busy||locked} onClick={()=>run(kind,budget)}>{busy===`diag:${kind}`?<><span className="spin"/>Running…</>:label}</button>;
 return <section className="panel research-diagnostics" style={{padding:10,boxShadow:"none",margin:"8px 0"}}>
  <div className="dx-head"><div><b>Research diagnostics</b><span className="mut">Measured evidence stays separate from missing evidence and runtime failures.</span></div></div>
  <div className="diag-actions">{action("sensitivity_matrix",12,"Run sensitivity matrix")}{action("regime_analysis",1,"Acquire temporal stability")}{action("market_regime_analysis",1,"Run market regimes")}{action("expression_debugger",6,"Evaluate debugger stages")}</div>
  <div className="robust-grid">{dims.map((x:any)=><span key={x.dimension} className={x.status==="measured"?"good":x.status==="unavailable"?"warn":"pending"}><b>{x.dimension.replace(/_/g," ")}</b><small>{x.status}</small></span>)}</div>
  <details open={!!sens?.cells?.length}><summary>Parameter Sensitivity Lab {sens?.cells?.length?`· ${sens.cells.length} measured cells`:"· not acquired"}</summary>{sens?.cells?.length?<><div className="sensitivity-strip">{(axes.decay_truncation||[]).slice(0,12).map((x:any,i:number)=><span key={i}><small>d{x.setting?.decay} · t{x.setting?.truncation}</small><b>F {n(x.fitness)}</b><i>{x.retention==null?"—":`${(Number(x.retention)*100).toFixed(0)}% retain`}</i></span>)}</div>{["universe","neutralization","lookback"].map(axis=>(axes[axis]||[]).length?<div className="diag-axis" key={axis}><b>{axis}</b>{axes[axis].map((x:any,i:number)=><span key={i}>{axis==="lookback"?`${x.setting?.old}→${x.setting?.new}`:String(x.setting?.[axis]||"")} · F {n(x.fitness)} · {x.retention==null?"no retention":`${(Number(x.retention)*100).toFixed(0)}%`}</span>)}</div>:null)}<div className="scope-note">{sens.methodology}</div></>:<div className="scope-note">Run the local matrix to measure decay × truncation and nearby universe, neutralization and lookback behavior under the same baseline context.</div>}</details>
  <details><summary>Alpha Failure Analyzer</summary>{(fail.explicit_brain_gate_categories||[]).length?<div className="failure-ledger">{fail.explicit_brain_gate_categories.map((x:any)=><div key={x.category}><b>{x.category}</b><span>{(x.reasons||[]).join(" · ")}</span></div>)}</div>:<div className="scope-note">No explicit BRAIN gate failure names are stored for this candidate.</div>}{(fail.runtime_failures||[]).length?<div className="scope-note bad">Operational failures: {fail.runtime_failures.map((x:any)=>`${x.error_class||x.status}: ${x.error||""}`).join(" · ")}</div>:null}{(fail.derived_measurements||[]).map((x:any,i:number)=><div className="scope-note" key={i}>{x.kind.replace(/_/g," ")}: {x.value==null?"measured":n(x.value,3)} · {x.interpretation||x.source}</div>)}{(fail.evidence_gaps||[]).length?<div className="scope-note">Evidence gaps: {fail.evidence_gaps.join(", ")}</div>:null}</details>
  <details open={reg?.year_count>0}><summary>Temporal stability {reg?.year_count?`· ${reg.year_count} years`:"· not acquired"}</summary>{reg?.year_count?<><div className="regime-years">{(reg.years||[]).map((x:any)=><span key={x.year}><b>{x.year}</b><small>S {n(x.sharpe)} · R {pc(x.returns)}</small><i>{x.alpha_performance_band}</i></span>)}</div><div className="mut" style={{fontSize:"var(--text-label)"}}>{reg.methodology}</div></>:<div className="scope-note">Acquire year-by-year BRAIN alpha statistics to measure temporal stability. These bands are not market-regime labels.</div>}</details>
  <details open={mreg?.status==="available"}><summary>Independent Market Regimes {mreg?.status==="available"?`· ${mreg?.series?.benchmark_id||"benchmark"}`:"· not acquired"}</summary>{mreg?.status==="available"?<><div className="scope-note"><b>{mreg.series?.source_name||mreg.series?.benchmark_id}</b> · {mreg.series?.methodology_version} · {mreg.overlap_observations||0} overlapping days · {mreg.start||"?"} → {mreg.end||"?"}</div><div className="regime-years">{Object.entries(mreg.by_regime||{}).sort((a:any,b:any)=>Number(b[1]?.observations||0)-Number(a[1]?.observations||0)).slice(0,12).map(([label,x]:any)=><span key={label}><b>{label.replace(/_/g," ")}</b><small>S {n(x.pnl_implied_sharpe)} · PnL {n(x.pnl,1)}</small><i>{x.observations||0} days · +{pc(x.positive_day_rate)}</i></span>)}</div><div className="mut" style={{fontSize:"var(--text-label)"}}>{mreg.methodology}</div>{Object.keys(mreg.by_macro||{}).length?<div className="scope-note"><b>Macro context:</b> {Object.entries(mreg.by_macro||{}).map(([k,v]:any)=>`${k.replace(/_/g," ")} ${v.observations||0}d · S ${n(v.pnl_implied_sharpe)}`).join(" · ")}</div>:null}<div className="scope-note">{mreg.limitations}</div></>:<div className="scope-note">Configure and activate an independent benchmark series in Transfer Lab for this region. ACE will never infer bull/bear or volatility state from the alpha's own PnL.</div>}</details>
  <details><summary>Expression Debugger · {(dbg?.structure?.nodes||[]).length} AST nodes</summary><div className="debug-tree" role="region" aria-label="Expression debugger nodes" tabIndex={0}>{(dbg?.structure?.nodes||[]).slice(0,30).map((x:any)=>{const ev=evalByPath.get(String(x.path_text));return <div key={`${x.path_text}-${x.index}`} style={{paddingLeft:Math.min(28,Number(x.depth||0)*8)}}><code>{x.path_text}</code><b>{x.type}</b><span>{x.text}</span>{ev?<small>standalone: F {n(ev.fitness)} · S {n(ev.sharpe)}{ev.cache_hit?" · cached":""}</small>:x.is_evaluable_subexpression?<small className="mut">not simulated as a standalone stage</small>:null}</div>})}</div><div className="scope-note">{dbg?.methodology||dbg?.structure?.methodology||"Typed AST inspection is structural only until stage simulations are acquired."}</div></details>
 </section>
}

function CheckLedger({tests}:{tests:any[]}){const groups=checkSummary(tests);return <><h4>BRAIN submission checks</h4><div className="check-summary">{([['PASS',groups.PASS],['FAIL',groups.FAIL],['WARNING',groups.WARNING],['PENDING',groups.PENDING],['ERROR',groups.ERROR]] as any[]).map(([k,v])=><span className={checkClass(k)} key={k}><b>{v}</b>{k.toLowerCase()}</span>)}</div>{tests.length?<div className="checks compact" role="region" aria-label="Submission check results" tabIndex={0}>{tests.map((t:any,i:number)=>{const result=checkState(t);return <div key={i}><b>{String(t.test||t.name||`Check ${i+1}`).replace(/_/g,' ')}</b><span className={checkClass(result)}>{result}</span><small>{checkExplanation(t)}</small></div>})}</div>:<div className="scope-note">Submission checks have not been fetched. Use Check evidence for this alpha.</div>}</>}
function EvidenceDialog({r,pnl,yearly,hold,busy,onClose}:{r:Row;pnl:any;yearly:any[];hold:any;busy:string;onClose:()=>void}){
 const dialog=useRef<HTMLDialogElement>(null);
 useLayoutEffect(()=>{
  const element=dialog.current;
  element?.showModal();
  return ()=>element?.close();
 },[]);
 const tests=r.evidence?.submission_tests||[],d=pnl?.diagnostics||{},cols=yearly.length?Object.keys(yearly[0]).filter(k=>k!=="alpha_id"):[];return <dialog className="evidence-modal" ref={dialog} aria-label={`Evidence analysis for ${r.alpha_id}`} onCancel={e=>{e.preventDefault();onClose()}} onMouseDown={e=>{if(e.target===e.currentTarget)onClose()}}><header><div><span className="eyebrow">FULL PERFORMANCE RECORD</span><h2>{r.alpha_id}</h2><AlphaBrainLink alphaId={r.alpha_id}/></div><button className="btn ghost sm" autoFocus onClick={onClose}>Close</button></header><div className="evidence-modal-body" role="region" aria-label="Full performance record" tabIndex={0}><pre className="evidence-expression"><code>{r.expr}</code></pre><div className="evidence-dialog-kpis">{[['Sharpe',n(r.sharpe)],['Fitness',n(r.fitness)],['Return',pc(r.returns)],['Turnover',pc(r.turnover)],['Margin',bps(r.margin)],['Drawdown',pc(r.drawdown)]].map(([k,v])=><span key={k}><small>{k}</small><b>{v}</b></span>)}</div><section><h3>PnL curve and diagnostics</h3>{busy==="pnl"?<div><span className="spin"/> Loading…</div>:pnl?.points?.length?<><Spark points={pnl.points}/><div className="diag"><span>{d.start} → {d.end}</span><span>{d.calendar_years} calendar years</span><span>{d.observations} observations</span><span>{pc(d.positive_days)} positive days</span><span>{d.longest_loss_streak} day longest loss streak</span><span>PnL-implied Sharpe {n(d.pnl_implied_sharpe)}</span><span>max PnL drawdown {n(pnl.max_drawdown,0)}</span></div></>:<div className="mut">No PnL series returned.</div>}</section><section><h3>Year-by-year in-sample evidence</h3>{yearly.length?<div className="year-scroll dialog-years table-scroll table-scroll--bounded" role="region" aria-label="Yearly performance evidence" tabIndex={0}><table><thead><tr>{cols.map(k=><th key={k}>{k}</th>)}</tr></thead><tbody>{yearly.map((y,i)=><tr key={i}>{cols.map(k=><td className={k.toLowerCase()==="pnl"&&Number(y[k])===0?"bad":""} key={k}>{typeof y[k]==="number"?n(y[k]):String(y[k])}</td>)}</tr>)}</tbody></table></div>:<div className="mut">No yearly record returned.</div>}{hold?<div className="scope-note">Baseline Sharpe {n(hold.baseline_sharpe)} → holdout {n(hold.test_sharpe)} · {hold.sharpe_retention==null?"no retention ratio":pc(hold.sharpe_retention)} · {hold.assessment}</div>:null}</section><section><h3>Correlation</h3><div className="corr-grid"><Corr title="Self" x={r.evidence?.self} fallback={r.self_corr}/><Corr title="Production" x={r.evidence?.production} fallback={r.prod_corr}/><Corr title="Power pool" x={{focus:r.powerpool_corr}} fallback={r.powerpool_corr}/></div></section><section><CheckLedger tests={tests}/></section></div></dialog>}
 
function checkClass(result:string){return result==="PASS"?"good":result==="FAIL"||result==="ERROR"?"bad":result==="WARNING"?"warn":"pending"}
function checkExplanation(t:any){const bits=[] as string[];if(t.value!=null)bits.push(`value ${typeof t.value==="number"?corr4(t.value):metricValue(t.value)}`);if(t.limit!=null)bits.push(`limit ${typeof t.limit==="number"?corr4(t.limit):metricValue(t.limit)}`);if(t.message)bits.push(String(t.message));return bits.join(" · ")||"No numeric detail returned by BRAIN."}
function Corr({title,x,fallback}:{title:string;x:any;fallback:any}){const f=x?.focus??fallback;return <div><b>{title}</b><span>min {corr4(x?.min)}</span><span>max {corr4(x?.max)}</span><strong className={f!=null&&Math.abs(f)>=.7?"bad":"good"}>focus {corr4(f)}</strong></div>}
function readiness(r:Row,pnl:any,yearly:any[],tests:any[]){
 const points=(pnl?.points||[]).map((x:any)=>Number(x.pnl)).filter(Number.isFinite),flat=points.length<2||Math.max(...points)-Math.min(...points)<=1e-9;
 const yearlyPnl=yearly.map((y:any)=>{const k=Object.keys(y).find(x=>x.toLowerCase()==="pnl");return k==null?null:Number(y[k])}).filter((x:any)=>x!=null&&Number.isFinite(x));
 const zeroYears=yearlyPnl.filter((x:any)=>Math.abs(x)<=1e-9).length,brainFail=tests.some((t:any)=>checkState(t)==="FAIL"),brainPending=incompleteEvidence(r.evidence);
 const prod=focus(r,"production"),corrReady=prod!=null&&Number.isFinite(Number(prod)),corrSafe=corrReady&&Math.abs(Number(prod))<.7;
 if(r.inversion_candidate)return{tone:"potential",title:"Potentially useful negative direction",detail:`|Sharpe| ${n(Math.abs(r.sharpe))} and |Fitness| ${n(Math.abs(r.fitness))} meet the 1.00 / 0.80 research floor. Negation may help, but it must be simulated as a separate alpha before submission.`};
 if(!pnl?.points?.length)return{tone:"incomplete",title:"Readiness incomplete",detail:"Load the PnL and yearly record to verify that the curve moves and every reported in-sample year contains nonzero PnL."};
 if(flat||zeroYears)return{tone:"blocked",title:"Not submittable from current evidence",detail:flat?"The returned PnL is flat or has no measurable range.":`${zeroYears} reported year${zeroYears===1?" has":"s have"} zero PnL.`};
 if(!evidenceDone(r)||!tests.length||brainPending||!corrReady)return{tone:"incomplete",title:"Needs complete BRAIN evidence",detail:brainPending?"Some checks are unresolved. Earlier measurements are shown separately.":"Metrics and PnL are usable, but production correlation and the complete submission-check table must be fetched before calling it submittable."};
 if(!r.passed||brainFail||!corrSafe)return{tone:"blocked",title:"Not submittable from current evidence",detail:brainFail?"At least one BRAIN submission check failed.":!corrSafe?`Absolute production correlation ${corr4(Math.abs(Number(prod)))} is at or above 0.7000.`:"One or more metric gates failed."};
 return{tone:"ready",title:"Submittable on the evidence currently available",detail:"Metric gates pass, yearly PnL is nonzero, the PnL is not flat, production correlation is below 0.70 and no fetched BRAIN check failed. BRAIN remains the final authority at submission."};
}
function Spark({points}:{points:any[]}){const ys=points.map(p=>p.pnl),lo=Math.min(...ys),hi=Math.max(...ys),rg=hi-lo||1,path=points.map((p,i)=>`${i/Math.max(1,points.length-1)*500},${70-(p.pnl-lo)/rg*66}`).join(' ');return <svg className="ra-chart" role="img" aria-label="Cumulative PnL curve" viewBox="0 0 500 70" preserveAspectRatio="none"><polyline points={path} fill="none" stroke="var(--acc)" strokeWidth="1.5" vectorEffect="non-scaling-stroke"/></svg>}
