import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../../lib/api";
import { useResearch } from "../../lib/store";
import { useToast } from "../../lib/toast";
import { buildDossierUrl } from "../results/dossierModel.mjs";
import { myAlphasRerunKey, myAlphasRerunRoute, type RerunGroup } from "../simulate/MyAlphasRerun";

import { useStoredState } from "../../lib/useStoredState";
import { LedgerPager, LEDGER_PAGE_SIZE } from "../../components/LedgerPager";

type Any = Record<string, any>;


export function MyAlphas(){
  const nav=useNavigate(),R=useResearch(),{toast,toastErr}=useToast();
  const accountKey = "ace2:my-alphas:" + R.accountKey + ":";
  const [data,setData]=useState<Any>({alphas:[],regions:[]}),[busy,setBusy]=useState(false);
  const [query,setQuery]=useStoredState("ace2:my-alphas:query",""),[alphaType,setAlphaType]=useStoredState("ace2:my-alphas:alphaType","all"),[region,setRegion]=useStoredState("ace2:my-alphas:region","all"),[delay,setDelay]=useStoredState("ace2:my-alphas:delay","all"),[universe,setUniverse]=useStoredState("ace2:my-alphas:universe","all"),[status,setStatus]=useStoredState("ace2:my-alphas:status","all");
  const [selected,setSelected]=useStoredState<string[]>(accountKey + "selected",[]);

  const load=async()=>{const d=await api.get<Any>("/my-alphas");if(d.error)return toastErr(d.error);setData(d)};
  useEffect(()=>{load()},[]);
  const [syncJob,setSyncJob]=useStoredState(accountKey + "sync-job", "");
  useEffect(()=>{
    if(!syncJob)return;
    let alive=true, timer:number;
    setBusy(true);
    const poll=async()=>{
      const j=await api.get<Any>(`/meta/jobs/${syncJob}`);
      if(!alive)return;
      if(j.status && !["queued","running"].includes(j.status)){
        setSyncJob("");setBusy(false);
        if(j.status==="done"){await load();if(alive)toast(`My Alphas updated · ${j.result?.fetched||0} submitted alpha(s).`,"ok")}
        else toastErr(j.error||j.status);
        return;
      }
      timer=window.setTimeout(poll,2500);
    };
    void poll();
    return()=>{alive=false;window.clearTimeout(timer)};
  },[syncJob]);
  async function syncAll(){
    setBusy(true);
    const d=await api.post<Any>("/my-alphas/sync",{mode:"all"});
    if(d.error||!d.job_id){setBusy(false);return toastErr(d.error||"Could not start sync")}
    setSyncJob(d.job_id);
  }

  const alphas=(data.alphas||[]) as Any[];
  const regions=useMemo(()=>[...new Set(alphas.map(x=>x.region).filter(Boolean))].sort(),[alphas]);
  const delays=useMemo(()=>[...new Set(alphas.filter(x=>region==="all"||x.region===region).map(x=>Number(x.delay)))].sort(),[alphas,region]);
  const universes=useMemo(()=>[...new Set(alphas.filter(x=>(region==="all"||x.region===region)&&(delay==="all"||Number(x.delay)===Number(delay))).map(x=>x.universe).filter(Boolean))].sort(),[alphas,region,delay]);
  const statuses=useMemo(()=>[...new Set(alphas.map(x=>x.status).filter(Boolean))].sort(),[alphas]);
  const rows=useMemo(()=>alphas.filter(x=>(alphaType==="all"||String(x.type||"").toUpperCase()===alphaType)&&(region==="all"||x.region===region)&&(delay==="all"||Number(x.delay)===Number(delay))&&(universe==="all"||x.universe===universe)&&(status==="all"||x.status===status)&&`${x.id} ${x.type||""} ${x.expression} ${x.region} ${x.universe} ${x.status} ${(x.fields||[]).join(" ")}`.toLowerCase().includes(query.toLowerCase())),[alphas,alphaType,region,delay,universe,status,query]);
  const [requestedPage,setPage]=useStoredState("ace2:my-alphas:page",0);
  const page=Math.min(requestedPage,Math.max(0,Math.ceil(rows.length/LEDGER_PAGE_SIZE)-1));
  const pageRows=rows.slice(page*LEDGER_PAGE_SIZE,(page+1)*LEDGER_PAGE_SIZE);
  const selectedIds=useMemo(()=>new Set(selected),[selected]);
  const filterKey=JSON.stringify([query,alphaType,region,delay,universe,status]);
  const [lastFilter,setLastFilter]=useState(filterKey);
  if(lastFilter!==filterKey){setLastFilter(filterKey);setPage(0)}
  const chosen=alphas.filter(x=>selectedIds.has(x.id));
  const rerunnable=chosen.filter(x=>x.expression);
  const toggle=(id:string)=>setSelected(s=>s.includes(id)?s.filter(x=>x!==id):[...s,id]);
  const selectVisible=()=>setSelected([...new Set([...selected,...pageRows.map(x=>x.id)])]);
  function regionalSettings(alpha:Any):RerunGroup["settings"] | null{
    const original=alpha.settings||{};
    const instrument=String(original.instrument||"EQUITY").toUpperCase();
    const reg=String(alpha.region||original.region||"").toUpperCase();
    const sameRegion=(R.options||[]).filter(o=>String(o.instrument).toUpperCase()===instrument&&String(o.region).toUpperCase()===reg);
    if(!reg||!sameRegion.length)return null;
    const requestedDelay=Number(original.delay??alpha.delay??1);
    const delays=[...new Set(sameRegion.map(o=>Number(o.delay)))].sort((a,b)=>a-b);
    const d=delays.includes(requestedDelay)?requestedDelay:(delays[0]??requestedDelay);
    const delayRows=sameRegion.filter(o=>Number(o.delay)===d);
    const universes=[...new Set(delayRows.flatMap(o=>(o.universes||[]).map(String)))];
    const requestedUniverse=String(original.universe||alpha.universe||"");
    const resolvedUniverse=universes.includes(requestedUniverse)?requestedUniverse:(universes[0]||"");
    const neutralizations=[...new Set(delayRows.flatMap(o=>(o.neutralizations||[]).map(String)))];
    const requestedNeutralization=String(original.neutralization||"INDUSTRY");
    const resolvedNeutralization=neutralizations.includes(requestedNeutralization)?requestedNeutralization:(neutralizations.includes("INDUSTRY")?"INDUSTRY":neutralizations[0]||"");
    if(!resolvedUniverse||!resolvedNeutralization)return null;
    return {instrument,region:reg,delay:d,universes:[resolvedUniverse],neutralizations:[resolvedNeutralization],decay:Number(original.decay??4),truncation:Number(original.truncation??.08),pasteurization:original.pasteurization||"ON",nan_handling:original.nan_handling||"OFF",unit_handling:original.unit_handling||"VERIFY",max_trade:original.max_trade||"OFF",test_period:"P3Y0M0D"};
  }
  function regionalQueue(items:Any[]){
    const groups=new Map<string,RerunGroup>(),skipped:string[]=[];
    for(const alpha of items){
      const settings=regionalSettings(alpha);
      if(!settings){skipped.push(alpha.id);continue}
      const key=JSON.stringify(settings),g=groups.get(key)||{label:`${settings.region} D${settings.delay} · ${settings.universes[0]}`,expressions:[],alpha_ids:[],settings};
      g.expressions.push(alpha.expression);g.alpha_ids.push(alpha.id);groups.set(key,g);
    }
    return {queue:[...groups.values()],skipped};
  }
  function handoffToSimulation(items:Any[]){
    if(!R.accountKey){toast("Chưa xác định tài khoản hiện tại.","warn");return false}
    const reruns=items.filter(x=>x.expression);
    if(!reruns.length){toast("Select at least one alpha with a rerunnable expression.","warn");return false}
    const {queue,skipped}=regionalQueue(reruns);
    if(!queue.length){toast("No selected alpha has simulation settings available in its own region.","warn");return false}
    if(skipped.length)toast(`${skipped.length} alpha(s) skipped because no valid settings exist in their own region.`,"warn");
    try {
      sessionStorage.setItem(myAlphasRerunKey(R.accountKey),JSON.stringify({queue}));
    } catch {
      toast("Không lưu được nhóm Rerun trong phiên trình duyệt.","warn");return false;
    }
    nav(myAlphasRerunRoute);
    return true;
  }
  function toSimulation(){void handoffToSimulation(rerunnable)}
  function toEvolution(){if(!rerunnable.length)return toast("Select rerunnable alphas first.","warn");R.setEvolutionPending(rerunnable.map(x=>x.expression));nav("/evolution")}
  async function copyIds(){if(!chosen.length)return toast("Select alphas first.","warn");await navigator.clipboard.writeText(chosen.map(x=>x.id).join("\n"));toast(`Copied ${chosen.length} alpha id(s).`,"ok")}

  return <div className="my-alphas-page route-workspace">
    <header className="my-alphas-hero"><div><span className="eyebrow">YOUR SUBMITTED BRAIN RESEARCH</span><h1>My Alphas</h1><p>One local ledger for your submitted alphas across the full available history. Filter by market, select a research family, then rerun safely inside each alpha's own region, evolve, or copy IDs for external work.</p></div><div className="my-alphas-sync"><span><b>{data.count||0}</b> locally indexed</span><small>{data.last_sync?.updated_at?`Last full fetch ${new Date(data.last_sync.updated_at*1000).toLocaleString()}`:"Full history not fetched yet"}</small><button className="btn" disabled={busy} onClick={syncAll}>{busy?<><span className="spin"/> Fetching all…</>:"Fetch / refresh all submitted alphas"}</button></div></header>

    <section className="my-alphas-toolbar">
      <input value={query} onChange={e=>setQuery(e.target.value)} placeholder="Search alpha id, expression, field…"/>
      <select value={alphaType} onChange={e=>setAlphaType(e.target.value)}><option value="all">Regular + Super</option><option value="REGULAR">Regular alphas</option><option value="SUPER">Super alphas</option></select>
      <select value={region} onChange={e=>{setRegion(e.target.value);setDelay("all");setUniverse("all")}}><option value="all">All regions</option>{regions.map(x=><option key={x}>{x}</option>)}</select>
      <select value={delay} onChange={e=>{setDelay(e.target.value);setUniverse("all")}}><option value="all">All delays</option>{delays.map(x=><option key={x} value={String(x)}>D{x}</option>)}</select>
      <select value={universe} onChange={e=>setUniverse(e.target.value)}><option value="all">All universes</option>{universes.map(x=><option key={x}>{x}</option>)}</select>
      <select value={status} onChange={e=>setStatus(e.target.value)}><option value="all">All submitted statuses</option>{statuses.map(x=><option key={x}>{x}</option>)}</select>
      <span className="my-alphas-visible">{rows.length} matching</span>
    </section>

    <section className="my-alphas-actions">
      <div><b>{selected.length} selected</b><small>{rerunnable.length} have expressions that ACE can rerun</small></div>
      <button className="btn ghost sm" onClick={selectVisible}>Select page</button><button className="btn ghost sm" onClick={()=>setSelected([...new Set([...selected,...rows.map(x=>x.id)])])}>Select all matches</button><button className="btn ghost sm" onClick={()=>setSelected([])}>Clear</button>
      <span className="my-alphas-regional-note">Reruns are locked to each alpha's own region and only use simulation settings available in that region.</span>
      <button className="btn" onClick={toSimulation} disabled={!rerunnable.length}>Review Rerun · 3-year test</button>
      <button className="btn ghost" onClick={toEvolution} disabled={!rerunnable.length}>Send to Evolution</button>
      <button className="btn ghost sm" onClick={copyIds} disabled={!chosen.length}>Copy IDs</button>
    </section>

    <LedgerPager total={rows.length} page={page} onPage={setPage}/>
    <section className="my-alphas-table-wrap table-scroll table-scroll--bounded" role="region" aria-label="Submitted alpha ledger" tabIndex={0} key={page}><table className="my-alphas-table"><thead><tr><th><input type="checkbox" aria-label="Select all alphas on this page" checked={!!pageRows.length&&pageRows.every(x=>selectedIds.has(x.id))} onChange={e=>e.target.checked?selectVisible():setSelected(s=>s.filter(id=>!pageRows.some(x=>x.id===id)))}/></th><th>Alpha</th><th>Type</th><th>Market</th><th>Status</th><th>Sharpe</th><th>Fitness</th><th>Turnover</th><th>Created</th><th></th></tr></thead><tbody>{pageRows.map(x=><tr key={x.id} className={selectedIds.has(x.id)?"selected":""}><td><input type="checkbox" aria-label={`Select alpha ${x.id}`} checked={selectedIds.has(x.id)} onChange={()=>toggle(x.id)}/></td><td><a href={"https://platform.worldquantbrain.com/alpha/" + encodeURIComponent(x.id)} target="_blank" rel="noreferrer">{x.id}</a><code title={x.expression}>{x.expression||`${x.type||"alpha"} · expression unavailable`}</code><small>{(x.datasets||[]).join(" · ")}</small></td><td><span className={"badge alpha-type "+(String(x.type).toUpperCase()==="SUPER"?"super":"regular")}>{String(x.type||"unknown").toUpperCase()}</span></td><td><b>{x.region||"—"}</b><small>{x.delay == null ? "—" : "D" + x.delay} · {x.universe || "—"}</small></td><td><span className="badge">{x.status||"submitted"}</span></td><td>{fmt(x.metrics?.sharpe)}</td><td>{fmt(x.metrics?.fitness)}</td><td>{fmt(x.metrics?.turnover)}</td><td>{x.created_at?new Date(x.created_at*1000).toLocaleDateString():"—"}</td><td><Link to={buildDossierUrl(x.id)}>Hồ sơ</Link> <button className="text-action" disabled={!x.expression} onClick={()=>{setSelected([x.id]);void handoffToSimulation([x])}}>Rerun</button></td></tr>)}</tbody></table>{!rows.length?<div className="terminal-empty">No locally indexed submitted alphas match these filters. Use <b>Fetch / refresh all submitted alphas</b> to populate the complete ledger.</div>:null}</section>
  </div>
}
function fmt(v:any){return v==null?"—":Number(v).toFixed(3)}
