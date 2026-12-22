import {useEffect, useRef, useState} from "react";
import {useLocation, useNavigate, useSearchParams} from "react-router-dom";
import {api} from "../../lib/api";
import {useResearch} from "../../lib/store";
import {DirectionLink, type DirectionHint} from "../ops_center/campaigns/SearchDirections";
import {usePersistentState} from "../../lib/persist";
import {useToast} from "../../lib/toast";
import {HeuristicLab} from "../heuristics/HeuristicLab";
import {CampaignProbeReview} from "../ops_center/campaigns/CampaignProbeReview";
import {probeRef} from "../ops_center/campaigns/links";
import {TemporaryWorkspace} from "../../lib/persist";
import {HEURISTIC_LAB_TITLE, parseStudyIdFromSearch} from "../heuristics/heuristicsModel.mjs";
import {DraftReceiver} from "../memetic/DraftReceiver";
import type {RegularDraft} from "../memetic/model";
import {EliteMap} from "./EliteMap";
import {launchBlock, liveStatus, secondsRemaining, statusText, type LiveStatus} from "./liveModel.mjs";
import type {Draft} from "./mapModel.mjs";
import {PreviewOutput} from "./PreviewOutput";
import {AlphaLabDraftReview} from "../generate/AlphaLabDraftReview";
import {originLabel, selectedOrigins, type OriginMap, type MarketSettings, matchesLabScope, type AlphaLabDraft} from "../generate/researchDraft";
import {ExecutionFacts, ExecutionScope} from "../ExecutionWorkspace";
import "./evolution.css";

const root="/evolution";
const labels:Record<string,string>={explore:"Thăm dò",exploit:"Khai thác",robustness:"Độ bền"};
const fmt=(n?:number)=>n==null?"—":n.toFixed(3);
function domain(text:string){
  return text.split(",").map(v=>v.trim()?Number(v):NaN);
}
function errorOf(data:any){
  if(data?.error)throw new Error(typeof data.error==="string"?data.error:"Kiểm tra lại miền và giới hạn.");
  return data;
}

export function EvolutionLab(){
  const [search,setSearch]=useSearchParams();
  const showHeuristics=search.get("lab")==="heuristics"||!!parseStudyIdFromSearch(search.toString());
  const campaignProbe=probeRef(search);
  const switchMode=(heuristics:boolean)=>{
    if(heuristics===showHeuristics)return;
    setSearch(previous=>{
      const next=new URLSearchParams(previous);
      if(campaignProbe){next.delete("campaign");next.delete("gen1");next.delete("region")}
      if(heuristics)next.set("lab","heuristics");
      else{next.delete("lab");next.delete("study")}
      return next;
    });
  };
  return <>
    <nav className="heuristics heur-header" aria-label="Chế độ Evolution">
      <div className="heur-tabs">
        <button type="button" aria-pressed={!showHeuristics} onClick={()=>switchMode(false)}>TPE + MAP-Elites (Evolution gốc)</button>
        <button type="button" aria-pressed={showHeuristics} onClick={()=>switchMode(true)}>{HEURISTIC_LAB_TITLE}</button>
      </div>
    </nav>
    {campaignProbe ? <CampaignProbeReview key={campaignProbe.draft_id} reference={campaignProbe}
      target={showHeuristics ? "HEURISTICS" : "EVOLUTION"}>
      {draft => showHeuristics ? <HeuristicLab key={draft.id} campaignDraft={draft} /> :
        <TemporaryWorkspace.Provider value={true}>
          <CampaignEvolutionWorkspace key={draft.id} draft={{...draft, draft_id:draft.id, owner:"", target:"evolution"}}/>
        </TemporaryWorkspace.Provider>}
    </CampaignProbeReview> : showHeuristics?<HeuristicLab/>:<OriginalEvolutionLab/>}
  </>
}

function CampaignEvolutionWorkspace({draft}:{draft:RegularDraft}){
  const {ctx,accountKey}=useResearch();
  const identity=[accountKey,ctx.instrument,ctx.region,ctx.delay,ctx.universe,draft.draft_id].join("-");
  const source = draft as RegularDraft & { campaign_id?: string };
  const hint: DirectionHint = source.campaign_id
    ? {kind: "EVOLUTION", origin: "GEN1", source_campaign: source.campaign_id, gen1_draft: draft.draft_id}
    : {kind: "EVOLUTION", origin: "PILOT"};
  return <Workspace key={identity} identity={identity} draft={draft} campaignHint={hint}/>;
}

function OriginalEvolutionLab(){
  const {ctx,accountKey}=useResearch();
  const key=[accountKey,ctx.instrument,ctx.region,ctx.delay,ctx.universe].join("-");
  return <DraftReceiver target="evolution">{draft=><Workspace key={key+(draft?.draft_id??"")} identity={key} draft={draft}/>}</DraftReceiver>
}

function Workspace({identity,draft,campaignHint}:{identity:string;draft?:RegularDraft;campaignHint?:DirectionHint}){
  const R=useResearch(),nav=useNavigate(),{toast}=useToast();
  const location = useLocation();
  const routeDraft = (location.state as { alphaLabDraft?: AlphaLabDraft } | null)?.alphaLabDraft;
  const [incoming,setIncoming]=usePersistentState<AlphaLabDraft|null>("sim:out:"+identity,null)
  const labDraft = routeDraft ?? (draft ? undefined : incoming ?? undefined);
  const [appliedLab, setAppliedLab] = useState("");
  const labMatched = matchesLabScope(labDraft, { account: R.accountKey, market: R.ctx });
  const {instrument,region,delay,universe}=R.ctx;
  const options=R.options.filter(o=>o.instrument===instrument&&o.region===region&&Number(o.delay)===delay)
  const unis=Array.from(new Set(options.flatMap(o=>o.universes)))
  const neuts=Array.from(new Set(options.flatMap(o=>o.neutralizations))).filter(n=>n!=="NONE")
  const [form,save]=usePersistentState("evolution6:"+identity,{
    seeds:draft?.expressions.join("\n")??"",seed:42,count:30,cap:30,reserve:0,concurrency:3,
    speed:"balanced",decays:String(draft?.settings.decay??"2, 4"),truncs:String(draft?.settings.truncation??".08"),
    universes:[draft?.market.universe??universe],neuts:[draft?.settings.neutralization??"INDUSTRY"],
    nan:draft?.settings.nanHandling??"OFF",hypothesis:"",diversity:"balanced",pressure:.35,
    origins:{} as OriginMap,
    source:draft?(draft.source==="probe"?"Memetic · Probe · ":"Memetic · ")+draft.draft_id:"",parent:0
  });
  const [previous,backup]=usePersistentState<typeof form|null>("evolution:backup:"+identity,null)
  const [estimate,offer]=useState<any>(),[preview,setPreview]=useState<any>(),[live,setLive]=useState<any>()
  const [runs,setRuns]=useState<any[]>([]),[flag,setFlag]=useState<LiveStatus>("loading"),[busy,setBusy]=useState("")
  const [reload,setReload]=useState(0), [now,setNow]=useState(Date.now)
  const acting=useRef(false)
  const enabled=flag==="enabled"
  useEffect(()=>{
    if(!estimate)return
    setNow(Date.now())
    const timer=setInterval(()=>setNow(Date.now()),1000)
    return ()=>clearInterval(timer)
  },[estimate])
  const [message,notify]=useState(""),[page,setPage]=useState(1),[rid,open]=useState(0)
  const [chosen,setChosen]=useState<string[]>([]),[filter,setFilter]=useState(""),[strategy,setStrategy]=useState("all")
  const [sourceFields,adopt]=useState<typeof R.fields>()
  const editor=useRef<HTMLTextAreaElement>(null)
  const reportRef=useRef<HTMLElement>(null)
  useEffect(()=>{if(estimate)reportRef.current?.scrollIntoView({block:"nearest"})},[estimate])
  const version=useRef(0)
  const fields=sourceFields??R.fields.filter(f=>draft?draft.fields.some(([ds,id])=>ds===f.dataset_id&&id===f.id):R.selFields.includes(f.id))
  const patch=(p:Partial<typeof form>,clear=true)=>{
    version.current++;save(v=>({...v,...p}));offer(undefined);notify("")
    if(clear){setPreview(undefined);setChosen([])}
  }
  const selectRun=(id:number)=>{setLive(undefined);open(id);setPage(1)}
  const validDomain = form.universes.length && form.neuts.length && form.universes.every(u=>unis.includes(u)) && form.neuts.every(n=>neuts.includes(n))
  useEffect(()=>{
    let active=true
    api.getTimed(root+"/runs",15000).then((data:any)=>{
      if(!active)return
      const status=liveStatus(data)
      setFlag(status)
      if(status==="error"||status==="unauthorized")return
      setRuns(data.runs)
      if(!reload&&data.runs.length&&!draft&&!labDraft)open(data.runs[0].run_id)
    }).catch(()=>{if(active)setFlag("error")})
    return ()=>{active=false}
  },[reload])
  useEffect(()=>{
    if(!rid)return
    let active=true,timer:ReturnType<typeof setTimeout>
    const refresh=async()=>{
      const d:any=await api.get(root+"/runs/"+rid+"/replay?page="+page+"&size=25")
      if(!active)return
      if(d.error){setLive(undefined);notify("Không đọc được ca. Kiểm tra tài khoản hiện tại.");return}
      setLive(d)
      if(d.status==="running")timer=setTimeout(refresh,2500)
    }
    refresh()
    return ()=>{active=false;clearTimeout(timer)}
  },[page,rid,busy])
  const payload=()=>({
    lineage:selectedOrigins(form.seeds.split("\n").map(x=>x.trim()),form.origins),
    expressions:form.seeds.split("\n").map(x=>x.trim()).filter(Boolean),fields,region,delay,instrument,universe,
    universes:form.universes,neutralizations:form.neuts,decays:domain(form.decays),truncations:domain(form.truncs),
    nan_handling:form.nan,candidate_count:form.count,random_seed:form.seed,concurrency:form.concurrency,
    speed_profile:form.speed,max_new:form.cap,robustness_budget:form.reserve,source:form.source,
    ...(form.parent?{parent_run_id:form.parent}:{}),hypothesis:form.hypothesis,
    diversity_policy:form.diversity,novelty_pressure:form.pressure
  })
  const post=async(path:string,body?:unknown)=>errorOf(await api.post(root+path,body))
  const act=async(name:string,task:()=>Promise<void>)=>{
    if(acting.current)return
    acting.current=true
    setBusy(name);notify("")
    try{await task()}catch(e){notify((e as Error).message)}finally{acting.current=false;setBusy("")}
  }
  const compute=(local:boolean)=>act(local?"preview":"estimate",async()=>{
    const args=payload(),v=version.current
    if(!validDomain)throw Error("Chưa xác minh được universe hoặc neutralization. Kiểm tra thị trường.")
    if(!args.expressions.length)throw Error("Nhập công thức Regular trước.")
    if(!fields.length)throw Error("Chọn field trong Data Explorer trước.")
    if(!args.universes.length||!args.neutralizations.length||![...args.decays,...args.truncations].every(Number.isFinite))
      throw Error("Mỗi miền cần ít nhất một giá trị hợp lệ.")
    const d=await post(local?"/preview":"/runs/preview",args)
    if(v!==version.current)return
    if(local){setPreview(d);setChosen([]);if(d.invalid_seeds?.length)notify("Có công thức không hợp lệ. Kiểm tra field và operator.")}
    else offer({...d,formKey:JSON.stringify(args)})
  })
  const blocked=estimate&&launchBlock(flag,estimate,JSON.stringify(payload()),now)
  const launch=()=>act("launch",async()=>{
    const reason=launchBlock(flag,estimate,JSON.stringify(payload()),Date.now())
    if(reason)throw Error(reason)
    const run=await post("/runs",{preview_id:estimate.preview_id,digest:estimate.digest})
    offer(undefined);setRuns(prev=>[run,...prev.filter(r=>r.run_id!==run.run_id)]);selectRun(run.run_id)
  })
  const command=(op:string)=>act(op,async()=>{
    if(op==="branch"||op==="reproduce"){
      const v=version.current
      const pilots=op==="branch"?live.generations.filter((g:any)=>g.phase==="pilot"):[]
      const d=await post("/runs/"+rid+"/"+op,op==="branch"?{generation:pilots[pilots.length-1]?.generation??0}:undefined)
      if(v===version.current)offer({...d,formKey:JSON.stringify(payload())})
    }else await post("/runs/"+rid+"/"+op+"?job_id="+encodeURIComponent(live.job_id))
  })
  const fromMap=(d:Draft)=>{
    const measured=typeof d.parent_run_id==="number"
    const p=measured?live.protocol:null
    if(p&&(p.region!==region||p.delay!==delay||p.instrument!==instrument)){
      notify("Chọn đúng thị trường của ca gốc trước khi tạo bản nháp.");return
    }
    if(p)adopt(p.fields)
    patch({seeds:d.expressions.join("\n"),source:(measured?"Ca #":"")+String(d.parent_run_id)+" · lượt "+d.source.join(", "),
      parent:measured?Number(d.parent_run_id):form.parent,
      ...(p?{universes:p.universes,neuts:p.neutralizations,nan:p.nan_handling,decays:p.decays.join(", "),truncs:p.truncations.join(", ")}:{})},false)
    editor.current?.focus()
    notify("Đã tạo bản nháp từ "+d.expressions.length+" công thức. Chưa gửi mô phỏng.")
  }
  const choices=(key:"universes"|"neuts",items:string[])=>(
    <div className="ev-choices">{[...new Set([...items,...form[key]])].map(v=>
      <button key={v} aria-pressed={form[key].includes(v)} onClick={()=>patch({[key]:form[key].includes(v)?form[key].filter(k=>k!==v):[...form[key],v]})}>{v}</button>)}</div>)
  const number=(k:"seed"|"count"|"cap"|"reserve"|"concurrency",text:string,min:number,max:number)=>
    <label>{text}<input type="number" min={min} max={max} value={form[k]} onChange={e=>patch({[k]:Number(e.target.value)})}/></label>
  const all:any[]=preview?.generated_candidates??[]
  const strategies=[...new Set(all.map(x=>x.strategy||"typed_gp"))]
  const shown=all.filter(x=>(strategy==="all"||x.strategy===strategy)&&[x.expression,x.parent,x.mutation,x.strategy].join(" ").toLowerCase().includes(filter.toLowerCase()))
  const stats=strategies.map(name=>({name,n:all.filter(x=>x.strategy===name).length,score:all.reduce((n,x)=>n+(x.strategy===name?x.preview_score:0),0)}))
  const send=(selected?:string[])=>{
    const rows=selected ?? chosen
    if(!rows.length)return
    const measured = selected !== undefined
    const source = measured ? live?.protocol : undefined
    if(measured && (!source || source.region!==region || Number(source.delay)!==delay || source.instrument!==instrument))
      return notify("Ca đã lưu khác thị trường. Chọn lại đúng phạm vi trước khi bàn giao.")
    const config = source ?? payload()
    const origins:OriginMap={}
    let settings:MarketSettings|undefined
    for(const expression of rows) {
      const child=(measured?live?.survivors:all)?.find((row:any)=>row.expression===expression)
      const s=child?.settings
      if(!s?.universe || !s.neutralization || !Number.isFinite(s.decay) || !Number.isFinite(s.truncation) ||
          (s.region && s.region!==region) || (s.instrument && s.instrument!==instrument) || (s.delay!=null && Number(s.delay)!==delay))
        return notify("Cấu hình ứng viên thiếu hoặc khác thị trường. Kiểm tra lại trước khi bàn giao.")
      const current:MarketSettings={universes:[s.universe],neutralizations:[s.neutralization],
        decay:s.decay,truncation:s.truncation,nan:s.nan_handling ?? config.nan_handling,
        period:s.test_period === "P0Y" ? "P0Y0M0D" : s.test_period || "P0Y0M0D",
        pasteurization:s.pasteurization || "ON",maxTrade:s.max_trade || "OFF"}
      if(settings && JSON.stringify(settings)!==JSON.stringify(current))
        return notify("Các ứng viên khác cấu hình. Hãy chuyển từng nhóm cùng cấu hình sang Simulation.")
      settings=current
      const parent=child?.parent
      const previous=(config.lineage ?? form.origins)?.[parent || expression]
      origins[expression]={id:child?.alpha_id||child?.candidate_id||crypto.randomUUID(), source:"Evolution",
        parent_id:previous?.id, parent, mutation:child?.mutation||child?.strategy, run_id:measured?rid:undefined,
        hypothesis_ids:previous?.hypothesis_ids, provider:previous?.provider, model:previous?.model}
    }
    const handoff:AlphaLabDraft={account:R.accountKey, market:R.ctx, expressions:rows, origins, source:"Evolution",
      version:1, fields:fields.map(f=>f.id), datasets:[...new Set(fields.flatMap(f=>f.dataset_id?[f.dataset_id]:[]))],
      rejected:[],hypothesis:config.hypothesis,settings}
    nav("/simulate",{state:{alphaLabDraft:handoff}})
  }
  const cost=live?.cost
  const labReview = labDraft && <AlphaLabDraftReview draft={labMatched ? labDraft : undefined}
    blocked={labMatched ? undefined : "Bản nháp khác tài khoản hoặc phạm vi thị trường."}
    applied={appliedLab === location.key}
    onApply={() => {
      backup(form); selectRun(0);
      adopt(undefined);
      patch({ seeds: labDraft.expressions.join("\n"), source: labDraft.source ?? "Alpha Lab", parent: 0, origins:labDraft.origins||{},
        universes: [labDraft.market.universe], hypothesis: labDraft.hypothesis ?? "",
        ...(labDraft.settings?{universes:labDraft.settings.universes,neuts:labDraft.settings.neutralizations,
          decays:String(labDraft.settings.decay),truncs:String(labDraft.settings.truncation),nan:labDraft.settings.nan}:{}) });
      if(!routeDraft)setIncoming(null);
      setAppliedLab(location.key);
    }} />;
  if (labDraft && (!labMatched || appliedLab !== location.key)) return labReview;
  return <main className="ev-lab route-workspace">
    <header className="ev-head">
      <div><h1>TPE + MAP-Elites</h1>
        <ExecutionScope scope={live?.protocol ? { ...live.protocol,
          universe: live.protocol.universes?.join(", "), neutralization: live.protocol.neutralizations?.join(", ") } :
          { region, delay, instrument, universe: form.universes.join(", "), neutralization: form.neuts.join(", ") }}>
          <span>{rid ? "Ca #" + rid : "Bản nháp Evolution Regular"}</span>
        </ExecutionScope>
        <DirectionLink region={region} account={R.accountKey} hint={campaignHint ?? {kind:"EVOLUTION", origin:"PILOT"}} />
      </div>
      <div className="ev-actions"><button onClick={()=>nav("/data")}>Data Explorer · {fields.length} field</button>
        <select aria-label="Ca Evolution" value={rid} onChange={e=>selectRun(Number(e.target.value))}>
          <option value={0}>Ca đã lưu</option>{runs.map(r=><option key={r.run_id} value={r.run_id}>#{r.run_id} · {r.run_id===rid&&live?live.status:r.status}</option>)}
        </select></div>
    </header>
    {labReview}
    <div className="ev-body">
      <aside className="ev-form">
        <h3>Cấu hình tìm kiếm</h3>
        {previous && <button className="btn ghost sm" onClick={()=>{patch(previous);backup(null)}}>Khôi phục bản nháp trước</button>}
        {!validDomain && <p role="status">Kiểm tra lại phạm vi · {form.universes.join(", ")} · {form.neuts.join(", ")}
          {!!options.length && <button onClick={()=>patch({universes:[universe],neuts:[neuts.includes("INDUSTRY")?"INDUSTRY":neuts[0]]})}>Dùng phạm vi hiện tại</button>}</p>}
        {!draft&&!!R.evolutionPending.length&&<button className="btn sm" onClick={()=>{
          backup(form);patch({seeds:R.evolutionPending.join("\n"),source:"Bàn giao thủ công",origins:{},parent:0});R.setEvolutionPending([])
        }}>Nhận {R.evolutionPending.length} công thức chưa có thông tin nguồn</button>}
        {Object.values(payload().lineage).map(o=><small key={o.id}>{originLabel(o)}</small>)}
        <label>Công thức đầu vào<textarea ref={editor} value={form.seeds} placeholder="rank(ts_mean(close, 20))" rows={3} onChange={e=>patch({seeds:e.target.value})}/></label>
        {form.source&&<small>Nguồn · {form.source}</small>}
        <div className="ev-pair">{number("seed","Seed",0,2147483647)}{number("count","Ứng viên",4,400)}</div>
        <label>Tốc độ</label><div className="ev-tabs">{["fast","balanced","deep"].map(s=>
          <button key={s} onClick={()=>patch({speed:s})} aria-pressed={form.speed===s}>{s[0].toUpperCase()+s.slice(1)}</button>)}</div>
        <p>{form.speed==="fast"?"1 nhóm":form.speed==="balanced"?"Tối đa 2 nhóm":"Riêng mỗi ứng viên"} cấu hình mỗi thế hệ pilot</p>
        <p role="status" className={enabled?"":"ev-alert"}>{statusText[flag]}</p>
        <button disabled={!!busy||flag==="loading"} onClick={()=>{
          offer(undefined);setFlag("loading");setReload(n=>n+1)
        }}>Tải lại trạng thái Live</button>
        <p>Sau khi xác nhận, hệ thống mới kiểm tra kết quả có thể dùng lại cho từng đề xuất.</p>
        <div className="ev-tabs ev-submit">
          <button disabled={!!busy} className="ev-primary" onClick={()=>compute(true)}>Xem trước · 0 sim</button>
          <button disabled={!!busy||flag==="loading"} onClick={()=>compute(false)}>Dự toán Live</button>
        </div>
        <h3>Miền TPE</h3>
        <label>Universe</label>{choices("universes",unis)}
        <div className="ev-pair">
          <label>Decay<input value={form.decays} onChange={e=>patch({decays:e.target.value})}/></label>
          <label>Truncation<input value={form.truncs} onChange={e=>patch({truncs:e.target.value})}/></label>
        </div>
        <p>Một giá trị để khóa. Dùng dấu phẩy để tách các giá trị.</p>
        <label>Neutralization · luân phiên</label>{choices("neuts",neuts)}
        <h3>Ngân sách Live</h3>
        <div className="ev-pair">{number("cap","Trần mô phỏng mới",1,2000)}{number("reserve","Dành cho độ bền",0,1999)}
          {number("concurrency","Song song",3,8)}
          <label>NaN handling<select value={form.nan} disabled={!!draft} onChange={e=>patch({nan:e.target.value})}><option>ON</option><option>OFF</option></select></label>
        </div>
        <p>Pilot {Math.max(0,form.cap-form.reserve)} · Độ bền {form.reserve} · Tổng {form.cap}</p>
        {form.reserve>0&&form.universes.length*form.neuts.length<2&&<p className="ev-alert">Chọn thêm universe hoặc neutralization để kiểm tra độ bền.</p>}
        <details><summary>Tiêu chí chọn cha và giả thuyết</summary>
          <label>Đa dạng<select value={form.diversity} onChange={e=>patch({diversity:e.target.value})}>{["balanced","performance","novelty"].map(x=><option key={x}>{x}</option>)}</select></label>
          <label>Trọng số độ mới<input type="number" min="0" max="1" step=".05" value={form.pressure} onChange={e=>patch({pressure:Number(e.target.value)})}/></label>
          <label>Giả thuyết<input value={form.hypothesis} onChange={e=>patch({hypothesis:e.target.value})}/></label>
        </details>


      </aside>
      <section className="ev-results">
        <ExecutionFacts facts={[
          ["Quan sát", live?.observations], ["Đã nhận", cost?.accepted], ["Dùng lại", cost?.reused],
          ["Giữ chỗ", cost?.reserved], ["Đang chờ", cost?.pending], ["Chưa rõ", cost?.unknown],
        ]} />
        <p className="ev-line"><b>{(live?.observations??0)<8?"Thăm dò":"TPE đang học"}</b> · Từ 8 quan sát có Fitness hợp lệ, TPE ưu tiên cấu hình tốt và vẫn thử ngẫu nhiên.</p>
        {busy&&<p role="status">Đang xử lý…</p>}{message&&<p role="status" className="ev-alert">{message}</p>}
        {estimate&&<section ref={reportRef} className="ev-offer">
          <h3>Dự toán Live · {estimate.settings.region} D{estimate.settings.delay} {estimate.parent_run_id?"· từ #"+estimate.parent_run_id:""}</h3>
          <p>{estimate.candidates} ứng viên · seed {estimate.random_seed} · {estimate.settings.speed_profile} · song song {estimate.settings.concurrency} · NaN {estimate.settings.nan_handling}</p>
          <code>{estimate.expressions.join("\n")}</code>
          <p>{Object.entries(estimate.domains).map(([k,v])=>k+" "+v).join(" · ")}</p>
          <b>Pilot {estimate.pilot_budget} + độ bền {estimate.robustness_budget} = tối đa {estimate.max_new} lượt mới.</b>
          <p>Hiệu lực còn {secondsRemaining(estimate,now)} giây. Chỉ kiểm tra kết quả dùng lại sau khi xác nhận.</p>
          {blocked&&<p className="ev-alert">{blocked}</p>}
          <div className="ev-actions"><button onClick={()=>offer(undefined)}>Đóng</button>
            <button className="ev-primary" disabled={!!busy||!!blocked} onClick={launch}>Xác nhận chạy Live</button></div>
        </section>}
        {live&&<div className="ev-actions ev-run">
          <strong>#{rid} · {live.status}{live.cursor?.phase?" · "+live.cursor.phase:""} · {cost.accepted}/{live.budget}</strong>
          {live.status==="running"&&!live.command&&<button disabled={!!busy} onClick={()=>command("pause")}>Tạm dừng</button>}
          {["paused","interrupted","reconcile"].includes(live.status)&&<button disabled={!!busy||!enabled||cost.unknown>0} onClick={()=>command("resume")}>{live.command==="cancel"?"Đọc nốt biên nhận":"Tiếp tục"}</button>}
          {live.command!=="cancel"&&!["cancelled","done"].includes(live.status)&&<button disabled={!!busy} onClick={()=>command("cancel")}>Dừng ca</button>}
          <button disabled={!!busy} onClick={()=>command("branch")}>Tạo nhánh</button><button disabled={!!busy} onClick={()=>command("reproduce")}>Lập lại dự toán</button>
          {cost.unknown>0&&<p>Chờ đối soát biên nhận. Không gửi lại nhóm này.</p>}
        </div>}
        <div className="ev-maps">
          <EliteMap key={preview?.map?.run_id??"preview"} map={preview?.map} live={false} onDraft={fromMap}/>
          <EliteMap key={"live-"+rid} map={live?.map} live onDraft={fromMap}/>
        </div>
        {live&&<History data={live} page={page} onPage={setPage} send={send}/>}
        {preview&&<div className="ev-preview"><PreviewOutput {...{preview,previewBusy:busy==="preview",all,shown,chosen,send,filter,setFilter,strategy,setStrategy,strategies,
          fieldCoverage:preview.field_coverage??{},rejectionCounts:preview.rejection_counts??{},strategyState:preview.preview_intelligence?.allocation_state??{},
          mutationStats:stats,setChosen,setPreview,toast}} toggle={(xs:string[],x:string)=>setChosen(xs.includes(x)?xs.filter(v=>v!==x):[...xs,x])}
          setSeeds={(seeds:string)=>patch({seeds})}/></div>}
      </section>
    </div>
  </main>
}

function History({data,page,onPage,send}:{data:any;page:number;onPage:(n:number)=>void;send:(x:string[])=>void}){
  return <section className="ev-history">
    <h3>Lịch sử đề xuất · {data.total}</h3>
     <p>{data.source&&data.source+" · "}Seed {data.random_seed} · {data.cursor?.reason==="quota"?"Quota không đủ cho nhóm kế tiếp. Ca đã tạm dừng.":data.cursor?.reason}</p>
    <div className="ev-actions">{data.generations.map((g:any)=><span key={g.phase+g.generation}>G{g.generation} · {g.phase} · {g.accepted} mới / {g.reused} cũ / {g.pending} chờ / {g.failed} lỗi</span>)}</div>
    <div className="ev-table" role="region" aria-label="Lịch sử trial Evolution" tabIndex={0}><table><thead><tr>{["#","G","Pha","TPE","Đã biết","Công thức","Cấu hình","Fitness","Turnover","Bằng chứng"].map(x=><th key={x}>{x}</th>)}</tr></thead>
      <tbody>{data.trials.map((t:any)=><tr key={t.ordinal}><td>{t.ordinal}</td><td>{t.generation}</td><td>{t.phase}</td>
        <td>{labels[t.mode]}</td><td>{t.observations}</td><td><code>{t.expression}</code></td>
        <td><details><summary>{t.settings.universe} · {t.settings.neutralization} · {t.settings.decay} / {t.settings.truncation}</summary>{JSON.stringify(t.settings)}</details></td>
        <td>{fmt(t.fitness)}</td><td>{fmt(t.turnover)}</td><td>{t.source} · {t.status} {t.reason} {t.alpha_id&&
          <a href={"https://platform.worldquantbrain.com/alpha/"+encodeURIComponent(t.alpha_id)} target="_blank" rel="noreferrer">{t.alpha_id}</a>}</td></tr>)}</tbody></table></div>
    <div className="ev-actions"><button disabled={page<=1} onClick={()=>onPage(page-1)}>Trước</button>
      <span>Trang {page} / {Math.max(1,Math.ceil(data.total/25))}</span><button disabled={page*25>=data.total} onClick={()=>onPage(page+1)}>Sau</button></div>
    {data.survivors.length>0&&<details><summary>Đại diện Pareto · {data.survivors.length}</summary>
      {data.survivors.map((r:any)=><div key={r.expression}><code>{r.expression}</code><button onClick={()=>send([r.expression])}>Mở riêng trong Simulation</button></div>)}
      <button onClick={()=>send(data.survivors.map((r:any)=>r.expression))}>Mở bản sao trong Simulation</button>
    </details>}
  </section>
}
