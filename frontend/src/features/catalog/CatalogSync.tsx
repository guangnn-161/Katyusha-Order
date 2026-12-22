import "../forge/forge.css";
import {useEffect,useMemo,useState} from "react";
import {api} from "../../lib/api";
import {usePersistentState} from "../../lib/persist";
import {useToast} from "../../lib/toast";
import { Link } from "react-router-dom";
import { WorkspaceHeading } from "../ReviewWorkspace";

const toggle=(a:string[],x:string)=>a.includes(x)?a.filter(v=>v!==x):[...a,x];
type SyncSpeed="safe"|"adaptive"|"fast";
type DelayMode="d1"|"d0"|"both";
type SyncStrategy="missing"|"verify"|"all";
type CatalogMethod="regional"|"global";
const delaysFor=(mode:DelayMode)=>mode==="d1"?[1]:mode==="d0"?[0]:[1,0];
const strategyLabel=(s:SyncStrategy)=>s==="missing"?"Incremental":s==="verify"?"Verify & Fill":"Full Refresh";
const strategyCopy=(s:SyncStrategy)=>s==="missing"?"Skip complete local work and fetch only what is missing.":s==="verify"?"Recheck dataset indexes, then fetch only missing fields.":"Re-fetch dataset indexes and fields for the selected scope.";

export function CatalogSync(){
 const {toast,toastErr}=useToast();
 const [matrix,setMatrix]=useState<any>({regions:[]});
 const [runs,setRuns]=useState<any[]>([]);
 const [globalPreview,setGlobalPreview]=useState<any>(null);
 const [regionalPreview,setRegionalPreview]=useState<any>(null);
 const [globalMode,setGlobalMode]=usePersistentState<"all"|"selected">("catalog:global-mode","all");
 const [selectedCategories,setSelectedCategories]=usePersistentState<string[]>("catalog:global-categories",[]);
 const [categoryFilter,setCategoryFilter]=useState("");
 const [syncSpeed,setSyncSpeed]=usePersistentState<SyncSpeed>("catalog:sync-speed","adaptive");
 const [syncStrategy,setSyncStrategy]=usePersistentState<SyncStrategy>("catalog:sync-strategy","missing");
 const [regionalDelay,setRegionalDelay]=usePersistentState<DelayMode>("catalog:regional-delay","d1");
 const [globalDelay,setGlobalDelay]=usePersistentState<DelayMode>("catalog:global-delay","d1");
 const [active,setActive]=usePersistentState("catalog:region","USA");
 const [selected,setSelected]=usePersistentState<string[]>("catalog:contexts",[]);
 const [job,setJob]=usePersistentState("catalog:job","");
 const [busy,setBusy]=useState(false);
 const [progress,setProgress]=useState<any>(null);
 const [resumeRunId,setResumeRunId]=useState("");
 const [lastMethod,setLastMethod]=usePersistentState<CatalogMethod>("catalog:last-method","regional");

 const refreshGlobalPreview=async()=>{
  const ds=delaysFor(globalDelay).join(",");
  const g=await api.get<any>(`/catalog/global-category/preview?refresh_mode=${syncStrategy}&stale_days=30&delays=${ds}`);
  if(!g.error)setGlobalPreview(g);
 };
 const load=async()=>{
  const [m,r]=await Promise.all([api.get<any>("/catalog/matrix"),api.get<any>("/catalog/runs")]);
  if(!m.error)setMatrix(m);
  if(!r.error)setRuns(r.runs||[]);
  await refreshGlobalPreview();
 };
 useEffect(()=>{void load();if(job){setBusy(true);void poll(job)}},[]);
 useEffect(()=>{void refreshGlobalPreview()},[globalDelay,syncStrategy]);
 const region=useMemo(()=>(matrix.regions||[]).find((x:any)=>x.region===active)||(matrix.regions||[])[0],[matrix,active]);
 useEffect(()=>{if(region&&region.region!==active)setActive(region.region)},[region?.region]);
 const chooseRegion=(name:string)=>{setLastMethod("regional");setResumeRunId("");setActive(name);setSelected([]);setRegionalPreview(null)};
 const visibleContexts=useMemo(()=>{
  const allowed=new Set(delaysFor(regionalDelay));
  return (region?.contexts||[]).filter((c:any)=>allowed.has(Number(c.delay)));
 },[region,regionalDelay]);
 const selectedVisible=useMemo(()=>selected.filter(k=>visibleContexts.some((c:any)=>c.key===k)),[selected,visibleContexts]);
 useEffect(()=>{
  setSelected(prev=>prev.filter(k=>visibleContexts.some((c:any)=>c.key===k)));
 },[regionalDelay,active,matrix]);
 useEffect(()=>{
  let cancelled=false;
  const timer=setTimeout(async()=>{
   if(!selectedVisible.length){if(!cancelled)setRegionalPreview(null);return}
   const p=await api.post<any>("/catalog/plan/preview",{contexts:selectedVisible,include_fields:true,refresh_mode:syncStrategy,stale_days:30,sync_speed:syncSpeed});
   if(!cancelled&&!p.error)setRegionalPreview(p);
  },180);
  return()=>{cancelled=true;clearTimeout(timer)};
 },[selectedVisible.join("|"),syncStrategy,syncSpeed]);

 async function poll(id:string){
  let s:any={};
  for(;;){
   s=await api.get<any>(`/catalog/jobs/${id}`);setProgress(s);
   if(s.error||!(["running","cancelling"].includes(String(s.status))))break;
   await new Promise(r=>setTimeout(r,1200));
  }
  setBusy(false);setJob("");await load();
  if(s.status==="done")toast(s.kind==="catalog-global-category"?"Global category sync complete.":"Regional catalog sync complete.","ok");
  else if(s.status==="cancelled")toast("Catalog sync paused.","warn");
  else if(s.error||s.status==="error")toastErr(s.error||s.status);
 }

 async function sync(){
  setLastMethod("regional");
  if(!selectedVisible.length)return toast("Select at least one visible universe scope.","warn");
  setBusy(true);
  const plan=await api.post<any>("/catalog/plan",{contexts:selectedVisible,categories:[],include_fields:true,coverage_min:0,value_min:0,request_budget:0,refresh_mode:syncStrategy,stale_days:30,sync_speed:syncSpeed});
  if(plan.error){setBusy(false);return toastErr(plan.error)}
  const d=await api.post<any>(`/catalog/runs/${plan.run_id}/start`);
  if(d.error){setBusy(false);return toastErr(d.error)}
  setProgress({kind:"catalog-sync",message:`${strategyLabel(syncStrategy)} sync starting…`,sync_speed:syncSpeed});setJob(d.job_id);void poll(d.job_id);
 }

 async function startGlobal(discoverOnly=false){
  setLastMethod("global");
  let preview=globalPreview;
  if(!preview){
   const ds=delaysFor(globalDelay).join(",");
   const fresh=await api.get<any>(`/catalog/global-category/preview?refresh_mode=${syncStrategy}&stale_days=30&delays=${ds}`);
   if(fresh.error)return toastErr(fresh.error);
   preview=fresh;setGlobalPreview(fresh);
  }
  if(!preview?.contexts)return toast("No account-valid catalog scopes are available. Connect or renew your BRAIN session first.","warn");
  const categories=discoverOnly||globalMode==="all"?[]:selectedCategories;
  if(!discoverOnly&&globalMode==="selected"&&!categories.length)return toast("Choose at least one category, or switch to Everything.","warn");
  const known=Number(preview.known_minimum_requests||0).toLocaleString();
  const label=discoverOnly?"discover categories only":globalMode==="selected"?`fetch ${categories.length} selected categor${categories.length===1?"y":"ies"}`:"fetch every category";
  const ok=confirm(`${discoverOnly?"Discover categories":"Start account-wide category fetch"}?\n\nACE will scan ${preview.contexts} ${globalDelay.toUpperCase()==="BOTH"?"D1/D0":globalDelay.toUpperCase()} scope(s) across ${preview.regions} regions and ${label}.\nKnown minimum remote work: ${known} request(s).\nStrategy: ${strategyLabel(syncStrategy)} · Speed: ${syncSpeed.toUpperCase()}.\n\nThe run is resumable. Continue?`);
  if(!ok)return;
  setBusy(true);setProgress({kind:"catalog-global-category",phase:"discovery",message:"Preparing account-wide catalog…",sync_speed:syncSpeed});
  const d=await api.post<any>("/catalog/global-category/start",{refresh_mode:syncStrategy,stale_days:30,coverage_min:0,value_min:0,include_uncategorized:true,categories,discover_only:discoverOnly,sync_speed:syncSpeed,delays:delaysFor(globalDelay)});
  if(d.error){setBusy(false);return toastErr(d.error)}
  setJob(d.job_id);void poll(d.job_id);
 }

 async function resume(id:number){setBusy(true);const d=await api.post<any>(`/catalog/runs/${id}/resume`);if(d.error){setBusy(false);return toastErr(d.error)}setJob(d.job_id);void poll(d.job_id)}
 async function reset(){if(!confirm("Clear the complete local catalog and its sync history?"))return;const d=await api.del<any>("/catalog/reset");d.error?toastErr(d.error):(setSelected([]),await load(),toast("Local catalog reset.","ok"))}

 const allVisible=visibleContexts.map((c:any)=>c.key);
 const knownCategories=(globalPreview?.known_categories||[]);
 const knownCats=knownCategories.slice(0,6);
 const filteredCategories=knownCategories.filter((x:any)=>String(x.category||"").toLowerCase().includes(categoryFilter.trim().toLowerCase()));
 const resumableRuns=useMemo(()=>runs.filter((x:any)=>["paused","error","planned","incomplete"].includes(String(x.status))).sort((a:any,b:any)=>Number(b.id)-Number(a.id)),[runs]);
 const resumeCompatibility=useMemo(()=>{
  const wantedDelays=delaysFor(lastMethod==="global"?globalDelay:regionalDelay).slice().sort();
  const sameDelays=(scope:any)=>{
   const explicit=(scope?.delays||[]).map((x:any)=>Number(x)).filter((x:number)=>x===0||x===1);
   const fromContexts=(scope?.contexts||[]).map((x:any)=>Number(String(x).split("|")[2])).filter((x:number)=>x===0||x===1);
   const actual=[...new Set(explicit.length?explicit:fromContexts)].sort();
   return !actual.length||(actual.length===wantedDelays.length&&wantedDelays.every((d,i)=>actual[i]===d));
  };
  const compatible=resumableRuns.filter((x:any)=>{
   const scope=x.scope||{};const isGlobal=Boolean(scope.global_category_sync);
   if((lastMethod==="global")!==isGlobal||!sameDelays(scope))return false;
   if(isGlobal)return true;
   const regions=[...(scope.regions||[]),...(scope.contexts||[]).map((v:any)=>String(v).split("|")[1])].filter(Boolean);
   return !regions.length||regions.includes(active);
  });
  const compatibleIds=new Set(compatible.map((x:any)=>String(x.id)));
  return {compatible,ordered:[...compatible,...resumableRuns.filter((x:any)=>!compatibleIds.has(String(x.id)))]};
 },[resumableRuns,lastMethod,globalDelay,regionalDelay,active]);
 useEffect(()=>{
  const preferred=resumeCompatibility.compatible[0]||resumableRuns[0];
  if(!preferred){setResumeRunId("");return}
  if(!resumeRunId||!resumableRuns.some((x:any)=>String(x.id)===String(resumeRunId)))setResumeRunId(String(preferred.id));
 },[resumeCompatibility.compatible.map((x:any)=>x.id).join("|"),resumableRuns.map((x:any)=>x.id).join("|"),resumeRunId]);

 const DelayPicker=({value,onChange}:{value:DelayMode,onChange:(x:DelayMode)=>void})=><div className="catalog-delay-picker" role="group" aria-label="Catalog delay"><span>Delay</span>{(["d1","d0","both"] as DelayMode[]).map(x=><button key={x} className={value===x?"active":""} aria-pressed={value===x} disabled={busy} onClick={()=>onChange(x)}>{x==="both"?"Both":x.toUpperCase()}</button>)}</div>;
 const PlanSummary=({p}:{p:any})=>p?<div className="catalog-plan-summary"><span><b>{p.known_remote_requests??p.known_minimum_requests??0}</b> known remote requests</span>{p.complete_contexts!=null?<span><b>{p.complete_contexts}</b> complete scopes skipped</span>:null}{p.known_missing_field_requests!=null?<span><b>{p.known_missing_field_requests}</b> field fetches</span>:null}{p.estimated_remote_work_pct!=null?<span><b>{p.estimated_remote_work_pct}%</b> estimated remote work</span>:null}</div>:null;

 return <div className="catalog-terminal route-workspace">
  <WorkspaceHeading title="Data Catalog" description="Đồng bộ dataset và field theo phạm vi được chọn, rồi mở Data Explorer để đọc độ phủ."
    actions={<Link className="btn ghost" to="/data">Mở Data Explorer</Link>} />
  <header className="terminal-title compact-title catalog-topbar">
   <div className="catalog-top-controls">
    <div className="catalog-strategy-compact" role="group"><span>Strategy</span>{(["missing","verify","all"] as SyncStrategy[]).map(x=><button key={x} className={syncStrategy===x?"active":""} aria-pressed={syncStrategy===x} disabled={busy} onClick={()=>setSyncStrategy(x)} title={strategyCopy(x)}>{strategyLabel(x)}</button>)}</div>
    <div className="catalog-speed-compact" role="group" aria-label="Catalog synchronization speed"><span>Speed</span>{(["safe","adaptive","fast"] as SyncSpeed[]).map(x=><button key={x} className={syncSpeed===x?"active":""} aria-pressed={syncSpeed===x} disabled={busy} onClick={()=>setSyncSpeed(x)}>{x[0].toUpperCase()+x.slice(1)}</button>)}</div>
    {resumableRuns.length?<div className="catalog-resume-control"><select aria-label="Catalog job to resume" value={resumeRunId} onChange={e=>setResumeRunId(e.target.value)}>{resumeCompatibility.ordered.map((x:any)=>{const s=x.scope||{};const rawDelays=(s.delays||[]).length?s.delays:(s.contexts||[]).map((v:any)=>Number(String(v).split("|")[2]));const delays=[...new Set(rawDelays)].filter((d:any)=>d===0||d===1).sort().map((d:any)=>`D${d}`).join("/")||"mixed";const label=s.global_category_sync?"Global":(s.regions?.[0]||String(s.contexts?.[0]||"").split("|")[1]||"Regional");const preferred=resumeCompatibility.compatible.some((r:any)=>String(r.id)===String(x.id));return <option key={x.id} value={String(x.id)}>{preferred?"★ ":""}#{x.id} · {label} · {delays} · {x.status}</option>})}</select><button className="btn sm" disabled={busy||!resumeRunId} onClick={()=>resume(Number(resumeRunId))}>Resume</button></div>:null}
    <div className="catalog-actions"><button className="btn ghost sm" onClick={()=>window.open("/api/catalog/export","_blank")}>Export</button><button className="btn danger sm" onClick={reset}>Reset</button></div>
   </div>
  </header>

  {busy?<section className="catalog-active-progress" role="status"><div><b>{progress?.kind==="catalog-global-category"?"Đồng bộ theo nhóm dữ liệu":"Đồng bộ theo vùng"}</b><small>{progress?.message||"Đang đồng bộ…"}</small></div><div>{progress?.category?<span>Nhóm {progress.category}</span>:null}{progress?.workers?<span>{progress.workers} worker{progress.workers===1?"":"s"}</span>:null}<button className="btn ghost sm" onClick={()=>api.post(`/catalog/jobs/${job}/cancel`)}>Tạm dừng</button></div></section>:null}

  <div className="catalog-methods">
   <section className="catalog-method-card regional">
    <header className="catalog-method-head"><div><span className="eyebrow">METHOD 1 · TARGETED</span><h2>Catalog by Region</h2><p>Choose a region, D1/D0 scope and universes. Incremental mode skips complete dataset and field work.</p></div><div className="catalog-how"><b>How to use</b><span>1. Choose region</span><span>2. Choose D1 / D0 / Both</span><span>3. Select universes</span><span>4. Sync only required work</span></div></header>
    <div className="catalog-workspace method-workspace">
     <aside className="catalog-regions"><div className="section">1 · Region</div><p className="mut">Only account-valid scopes are shown.</p>{(matrix.regions||[]).map((r:any)=><button key={r.region} className={active===r.region?"active":""} aria-pressed={active===r.region} onClick={()=>chooseRegion(r.region)}><b>{r.region}</b><span>{r.ready?"available locally":"choose scopes"}</span><i/></button>)}</aside>
     <div className="catalog-scope">
      <div className="catalog-scope-head"><div><span className="eyebrow">2 · DELAY & UNIVERSES</span><h2>{region?.region||"Choose a region"}</h2></div><DelayPicker value={regionalDelay} onChange={x=>{setLastMethod("regional");setResumeRunId("");setRegionalDelay(x);setSelected([])}}/></div>
      <div className="catalog-strategy-note"><b>{strategyLabel(syncStrategy)}</b><span>{strategyCopy(syncStrategy)}</span></div>
      <div className="catalog-universes">
       <div className="dx-head"><b>{regionalDelay==="both"?"D1 + D0":""+regionalDelay.toUpperCase()} account scopes</b><span className="mut">{visibleContexts.length} available</span><button className="text-action" onClick={()=>setSelected(allVisible)}>Select all visible</button><button className="text-action" onClick={()=>setSelected([])}>Clear</button></div>
       {visibleContexts.map((c:any)=><button key={c.key} aria-pressed={selected.includes(c.key)} onClick={()=>setSelected(toggle(selected,c.key))} className={`${selected.includes(c.key)?"selected ":""}${c.fields_ready?"ready":c.errors?.length?"failed":""}`}><span>D{c.delay}</span><b>{c.universe}</b><small>{c.fields_ready?"datasets + fields ready":c.datasets_ready?"fields missing":"not synchronized"}</small><i>{selected.includes(c.key)?"selected":""}</i></button>)}
      </div>
      <PlanSummary p={regionalPreview}/>
      <footer className="catalog-runbar"><span>{selectedVisible.length} scope{selectedVisible.length===1?"":"s"} selected · {strategyLabel(syncStrategy)} · {syncSpeed}</span><button className="btn catalog-sync-primary" onClick={sync} disabled={busy||!selectedVisible.length}>{busy&&progress?.kind!=="catalog-global-category"?<><span className="spin"/> Synchronizing…</>:"Sync selected regional data"}</button></footer>
     </div>
    </div>
   </section>

   <section className="catalog-method-card global">
    <header className="catalog-method-head"><div><span className="eyebrow">METHOD 2 · ACCOUNT-WIDE</span><h2>Global Category Catalog</h2><p>Crawl only D1, only D0, or both. Incremental mode avoids re-downloading work already complete locally.</p></div><div className="catalog-how"><b>How to use</b><span>1. Choose delay</span><span>2. Choose Everything / Selected</span><span>3. Review planned work</span><span>4. Start resumable crawl</span></div></header>
    <div className="catalog-global-sync redesigned">
     <div className="catalog-global-toolbar"><DelayPicker value={globalDelay} onChange={x=>{setLastMethod("global");setResumeRunId("");setGlobalDelay(x)}}/><span className="catalog-speed-chip">{strategyLabel(syncStrategy)} · {syncSpeed.toUpperCase()}</span></div>
     <div className="catalog-global-copy"><div className="catalog-global-stats"><span><b>{globalPreview?.regions??"–"}</b> regions</span><span><b>{globalPreview?.contexts??"–"}</b> valid scopes</span><span><b>{globalPreview?.known_category_count??"–"}</b> known categories</span><span><b>{globalPreview?.known_dataset_contexts??"–"}</b> dataset/scopes</span><span><b>{globalPreview?.known_minimum_requests??"–"}</b> known requests</span></div>{knownCats.length?<div className="catalog-category-preview">{knownCats.map((x:any)=><span key={x.category}>{x.category} <i>{x.dataset_contexts}</i></span>)}</div>:null}<div className="catalog-global-warning"><b>{strategyLabel(syncStrategy)}.</b> {strategyCopy(syncStrategy)} Exact field work can grow after fresh dataset discovery; completed work remains resumable and deduplicated.</div></div>
     <div className="catalog-global-action">
      <div className="catalog-fetch-mode" role="group"><button className={globalMode==="all"?"active":""} aria-pressed={globalMode==="all"} disabled={busy} onClick={()=>{setLastMethod("global");setGlobalMode("all")}}><b>Everything</b><small>Every discovered category</small></button><button className={globalMode==="selected"?"active":""} aria-pressed={globalMode==="selected"} disabled={busy} onClick={()=>{setLastMethod("global");setGlobalMode("selected")}}><b>Selected categories</b><small>Only chosen field families</small></button></div>
      {globalMode==="selected"?<div className="catalog-category-picker"><input value={categoryFilter} onChange={e=>setCategoryFilter(e.target.value)} aria-label="Filter catalog categories" placeholder="Filter categories…"/><div className="catalog-category-list" role="region" aria-label="Available catalog categories" tabIndex={0}>{filteredCategories.length?filteredCategories.map((x:any)=>{const name=String(x.category),chosen=selectedCategories.includes(name);return <label key={name} className={chosen?"selected":""}><input type="checkbox" checked={chosen} onChange={()=>setSelectedCategories(toggle(selectedCategories,name))}/><span>{name}</span><i>{x.dataset_contexts}</i></label>}):<p>{knownCategories.length?"No matching categories.":"Discover categories first."}</p>}</div><div className="catalog-category-picker-foot"><span>{selectedCategories.length} selected</span><button className="text-action" onClick={()=>setSelectedCategories(knownCategories.map((x:any)=>String(x.category)))}>Select all</button><button className="text-action" onClick={()=>setSelectedCategories([])}>Clear</button></div></div>:null}
      <PlanSummary p={{known_minimum_requests:globalPreview?.known_minimum_requests}}/>
      <button className="btn catalog-sync-primary" disabled={busy||!globalPreview?.contexts||(globalMode==="selected"&&!selectedCategories.length)} onClick={()=>startGlobal(false)}>{globalMode==="selected"?`Fetch ${selectedCategories.length||"selected"} categories`:`Fetch everything · ${globalDelay==="both"?"D1+D0":globalDelay.toUpperCase()}`}</button>
      <button className="btn ghost sm" disabled={busy||!globalPreview?.contexts} onClick={()=>startGlobal(true)} title="One request per region, delay and universe. Data Explorer then fetches each dataset's fields when you select it.">Discover all markets · datasets only (fast)</button>
     </div>
    </div>
   </section>
  </div>
 </div>;
}
