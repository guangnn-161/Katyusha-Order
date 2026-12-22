import {useEffect,useRef,useState} from "react"
import {Link} from "react-router-dom"
import {api} from "../../lib/api"
import {usePersistentState} from "../../lib/persist"
import {EliteMap,type MapData} from "../evolve/EliteMap"
import "../evolve/evolution.css"
import {
  buildPreviewRequest,canConfirmLive,defaultHeuristicForm,dossierLinkUrl,mapSuperEvidenceState,
  type Execution,type Preview,type Schedule,type Study as HeuristicStudy,type SuperControl,type SuperEvidenceState,
} from "../heuristics/heuristicsModel.mjs"
import {buildDossierUrl} from "../results/dossierModel.mjs"
import {adaptiveRequest,restoreStudy,superKey,type DraftOptions,type Study} from "./adaptiveModel.mjs"
import {ExecutionFacts,ExecutionScope} from "../ExecutionWorkspace"

type Context={selections:string[];combos:string[];own_only:boolean;selection_limit:number;selection_handling:string;
  region:string;delay:number;instrument:string;universes:string[];neutralizations:string[]}
type Estimate={preview_id:string;digest:string;protocol:Context;combinations:number;duplicates:number;
  reusable:number;pending:number;new_cap:number;enabled:boolean;input:string}
type ComboCheck={expr:string;ok:boolean;issues:{code:string;message?:string}[]}
type Row={ordinal:number;source:string;status:string;rank:number|null;selection:string;combo:string;
  settings:Record<string,string|boolean|number>;method:string;observations:number;fitness:number|null;
  search_score:number|null;turnover:number|null;alpha_id?:string;dossier_key?:string;id?:string;reasons?:string[];error?:string}
type Report=Study&{evaluated:number;budget:number;fresh_calls:number;cache_hits:number;pending:number;
  missing:number;observations:number;history:Row[];map:MapData;reason?:string;total:number;page:number;size:number;
  protocol:Context&{random_seed:number}}
const path="/super/adaptive-search"
const defaults:DraftOptions={budget:"24",random_seed:"0",decays:"4, 10, 20",truncations:"0.04, 0.08, 0.12",
  max_turnover:"0.7",max_corr:"0.7",test_period:"P0Y"}
const fields:Record<keyof DraftOptions,string>={budget:"Ngân sách · 1–500",random_seed:"Seed",decays:"Decay",
  truncations:"Truncation",test_period:"Kỳ thử",max_turnover:"Turnover tối đa",max_corr:"Corr tối đa"}
const reasons:Record<string,string>={estimate_changed:"Dự toán đã thay đổi, cần xem lại trước khi chạy",busy:"Tài khoản đang bận hoặc có lượt cần đối soát",budget:"Đã dùng hết ngân sách",exhausted:"Đã thử hết tổ hợp",session:"Phiên đã thay đổi",
  cancelled:"Đã dừng",pending:"Có lượt trước cần đối soát",unknown:"Chưa xác nhận kết quả, cần đối soát",
  rejected:"Yêu cầu bị từ chối",error:"Lỗi xử lý",interrupted:"Ca bị gián đoạn"}
const number=(n:number|null)=>n==null?"—":n.toFixed(3)
const failure=(error:unknown)=>typeof error==="string"?error:"Kiểm tra lại Selection, Combo và các tham số."
const size=25

export function AdaptiveSearch({owner,context}:{owner:string;context:Context}) {
  const [draft,setDraft]=usePersistentState(superKey(owner,"domain"),defaults)
  const [check,setCheck]=usePersistentState(superKey(owner,"corr"),false)
  const [saved,setSaved]=usePersistentState<Study|null>(superKey(owner,"adaptive"),null)
  const [runs,setRuns]=useState<Study[]>([])
  const [enabled,setEnabled]=useState<boolean>()
  const [estimate,setEstimate]=useState<Estimate>()
  const [report,setReport]=useState<Report>()
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState("")
  const [comboError,setComboError]=useState<{input:string;checks:ComboCheck[]}>()
  const [page,setPage]=useState(1)
  const [order,setOrder]=useState("history")
  const [reload,setReload]=useState(0)
  const lock=useRef(false)
  const options=adaptiveRequest(draft)
  const body={...context,...options,check_submission:check}
  const key=JSON.stringify(body)
  const offer=estimate?.input===key&&options?estimate:null
  const current=restoreStudy(saved,runs)
  const active=report?.status==="running"
  const valid=options&&context.selections.length&&context.combos.length&&context.universes.length&&
    context.neutralizations.length&&context.selection_limit>=10
  useEffect(()=>{setEstimate(undefined)},[key])
  useEffect(()=>{
    let closed=false
    api.get<{enabled:boolean;runs:Study[]}>(path).then(r=>{
      if(closed) return
      if(r.error) {setRuns([]);setReport(undefined);setError(failure(r.error));return}
      setRuns(r.runs);setEnabled(r.enabled)
    })
    return ()=>{closed=true}
  },[reload])
  const rid=current?.optimizer_id,jid=current?.job_id
  useEffect(()=>{
    if(!rid||!jid) return
    let closed=false, timer:number
    async function read(){
      const data=await api.get<Report>(path+"/"+rid+"?order="+order+"&page="+page+"&size="+size)
      if(closed)return
      if(data.error||data.job_id!==jid||data.optimizer_id!==rid) {
        setReport(undefined);setError(failure(data.error??"Mã ca không trùng khớp."));return
      }
      setReport(data)
      if(data.status==="running"){
        const job=await api.get<Study>("/super/jobs/"+jid)
        if(closed)return
        if(job.error||job.optimizer_id!==rid){setError(failure(job.error??"Không xác nhận được job."));return}
        timer=window.setTimeout(read,2000)
      }
    }
    void read()
    return ()=>{closed=true;window.clearTimeout(timer)}
  },[rid,jid,page,order,reload])

  function open(study:Study|null){
    setError("");setReport(undefined);setPage(1);setOrder("history");setSaved(study)
  }
  async function action(kind:"preview"|"confirm"|"stop"){
    if(lock.current)return
    lock.current=true;setBusy(true);setError("")
    setComboError(undefined)
    try{
      if(kind==="preview"){
        setEstimate(undefined)
        const result=await api.post<Estimate>(path+"/preview",body)
        if(result.error){
          setError(failure(result.error))
          if(result.error==="Invalid COMBO expression"){
            const checked=await api.post<{combo:ComboCheck[]}>("/super/validate",{selections:[],combos:body.combos})
            if(!checked.error)setComboError({input:key,checks:checked.combo||[]})
          }
          return
        }
        setEstimate({...result,input:key})
      }else if(kind==="confirm"&&offer?.enabled){
        const start=await api.post<Study>(path,{preview_id:offer.preview_id,digest:offer.digest})
        if(start.error)return setError(failure(start.error))
        setEstimate(undefined);setRuns(old=>[start,...old.filter(r=>r.optimizer_id!==start.optimizer_id)])
        open(start)
      }else if(kind==="stop"&&current){
        const result=await api.post("/super/jobs/"+jid+"/cancel?optimizer_id="+rid)
        if(result.error)return setError(failure(result.error))
        setReload(n=>n+1)
      }
    }finally{lock.current=false;setBusy(false)}
  }
  return <section className="sa-search" aria-label="Adaptive Search">
    <div className="panel sa-form">
      <div className="sa-head"><b>3 · Miền tìm kiếm</b><span className="mut">TPE bắt đầu sau 8 mẫu hợp lệ · Phân cách các giá trị bằng dấu phẩy</span></div>
      <div className="sa-options">
        {(Object.keys(fields) as (keyof DraftOptions)[]).map(name=>
          <label className="fld" key={name}><span>{fields[name]}</span>
            <input value={draft[name]} onChange={e=>setDraft({...draft,[name]:e.target.value})} disabled={busy}/>
          </label>)}
      </div>
      <div className="sa-head">
        <label><input type="checkbox" checked={check} onChange={e=>setCheck(e.target.checked)}/> Kiểm tra tương quan</label>
        {!valid&&<span role="note">Chọn thị trường, nhập đủ biểu thức và tham số hợp lệ. Selection Limit tối thiểu 10.</span>}
        <button className="btn" disabled={!valid||busy||!!active} onClick={()=>action("preview")}>Xem dự toán</button>
      </div>
      {enabled===false&&<p className="mut">Đang tắt chạy Adaptive. Bạn có thể xem dự toán và lịch sử.</p>}
      {offer&&<section className="sa-offer" aria-label="Dự toán">
        <ExecutionScope scope={{...offer.protocol,universe:offer.protocol.universes?.join(", "),
          neutralization:offer.protocol.neutralizations?.join(", ")}} />
        <div className="sa-head"><b>{offer.combinations} tổ hợp · {offer.duplicates} trùng</b>
          <span>{offer.reusable} có thể dùng lại · {offer.pending} chờ đối soát</span>
          <strong>Tối đa {offer.new_cap} lượt mới</strong>
          <button className="btn" disabled={!offer.enabled||!enabled||busy||!!active} onClick={()=>action("confirm")}>Xác nhận chạy</button>
        </div>
        <details><summary>Kiểm tra cấu hình đã chốt</summary><pre>{JSON.stringify(offer.protocol,null,2)}</pre></details>
      </section>}
      {error&&<p role="alert">{error}</p>}
      {comboError?.input===key&&comboError.checks.some(row=>!row.ok)&&<ul aria-label="Chi tiết lỗi COMBO">
        {comboError.checks.map((row,index)=>!row.ok&&<li key={index}>
          Dòng {index+1} · <code>{row.expr}</code> · {row.issues.map(issue=>issue.message||issue.code).join(" · ")}
        </li>)}
      </ul>}
    </div>
    <div className="sa-head">
      <label>Ca đã lưu <select value={rid??""} disabled={busy} onChange={e=>open(runs.find(r=>r.optimizer_id===Number(e.target.value))??null)}>
        <option value="">Chọn ca</option>
        {runs.map(r=><option key={r.optimizer_id} value={r.optimizer_id}>#{r.optimizer_id} · {r.job_id}</option>)}
      </select></label>
      <button className="btn ghost sm" onClick={()=>{setError("");setReload(n=>n+1)}}>Tải lại</button>
      {report&&<><span role="status">{active?"Đang chạy":reasons[report.reason??""]??report.status}</span>
        <span className="mut">{report.protocol.region} · D{report.protocol.delay} · seed {report.protocol.random_seed}</span>
        {active&&<button className="btn ghost" disabled={busy} onClick={()=>action("stop")}>Dừng ca #{rid}</button>}</>}
    </div>
    {report&&<div className="sa-counts"><ExecutionFacts facts={[
      ["Đánh giá", report.evaluated+"/"+report.budget], ["Mới", report.fresh_calls],
      ["Dùng lại", report.cache_hits], ["Chờ đối soát", report.pending],
      ["Thiếu số đo", report.missing], ["Mẫu học", report.observations],
    ]} /></div>}
    <div className="sa-results">
      <section className="panel sa-history">
        <div className="sa-head">
          <div className="sa-modes">{["history","rank"].map((v,i)=>
            <button key={v} aria-pressed={order===v} onClick={()=>{setPage(1);setOrder(v)}}>{i?"Xếp hạng":"Lịch sử đề xuất"}</button>)}</div>
          <span className="mut">{report?.total??0} lượt</span>
        </div>
        <p className="mut">{order==="rank"?"Ưu tiên qua bộ lọc, sau đó xếp theo Fitness giảm dần.":"Điểm tìm kiếm bằng Fitness trừ phần turnover vượt ngưỡng."}</p>
        {!report?<p>Chọn ca đã lưu hoặc xem dự toán để bắt đầu.</p>:<>
          <div className="sa-table" role="region" tabIndex={0} aria-label="Chi tiết đề xuất"><table><thead><tr><th>Lượt</th><th>Hạng</th><th>Đề xuất</th><th>Fitness</th><th>Điểm</th><th>Nguồn</th></tr></thead>
          <tbody>{report.history.map(r=>{
            const dossierRef=r.alpha_id||r.dossier_key||(r.status==="done"&&r.id)
            return <tr key={r.ordinal}><td>{r.ordinal}</td><td>{r.rank??"—"}</td>
            <td><details><summary>{({explore:"Thăm dò",tpe:"TPE",random:"Ngẫu nhiên",enumerate:"Tổ hợp mới"} as Record<string,string>)[r.method]??r.method} · {r.observations} mẫu</summary>
              <code>Selection · {r.selection}</code><code>Combo · {r.combo}</code>
              <code>{Object.entries(r.settings).map(([k,v])=>k+" "+v).join(" · ")}</code>
              {r.error||r.reasons?.join(" · ")} {r.alpha_id&&<a target="_blank" rel="noopener" href={"https://platform.worldquantbrain.com/alpha/"+r.alpha_id}>{r.alpha_id}</a>}
              {dossierRef&&<>{" · "}<Link to={buildDossierUrl(dossierRef)}>Chi tiết alpha</Link></>}
            </details></td>
            <td>{number(r.fitness)}</td><td>{number(r.search_score)}</td>
            <td>{r.source==="cache"?"Dùng lại":r.status==="done"?"Mới":r.status}</td>
          </tr>})}</tbody></table></div>
          <div className="sa-head"><button className="btn ghost sm" disabled={page<=1} onClick={()=>setPage(p=>p-1)}>Trước</button>
            <span>Trang {page} / {Math.max(1,Math.ceil(report.total/size))}</span>
            <button className="btn ghost sm" disabled={page*size>=report.total} onClick={()=>setPage(p=>p+1)}>Sau</button>
          </div>
        </>}
      </section>
      <EliteMap key={rid??"empty"} live map={report?.map??{run_id:0,map_kind:"super_adaptive",axes:[
        {label:"Selection",unit:"count",bins:[]},{label:"Combo",unit:"count",bins:[]}],elites:[],changes:[]}}/>
    </div>
    <SuperComparison key={owner} owner={owner} context={context}/>
  </section>
}

const studiesPath="/heuristics/studies"
const comparisonArms=["super_grid","super_adaptive"] as const
const evidenceLabels:Record<SuperEvidenceState,string>={
  matched:"Khớp cohort",
  missing_components:"Thiếu bằng chứng component",
  context_mismatch:"Sai bối cảnh/profile",
  cohort_mismatch:"Sai cohort",
}
const controlFields={
  component_scope_id:"Phạm vi component (component_scope_id)",
  expected_component_count:"Số component kỳ vọng",
  cohort_rule:"Quy tắc cohort",
  trial_cap:"Giới hạn trial mỗi nhánh",
  seed:"Seed",
  catalog_snapshot_id:"Catalog snapshot ID",
}
const phases={train:"Train",validation:"Validation",final_is:"Final IS"} as const
type ScheduleWindows=Omit<Schedule,"send_batches">
type ComparisonControl=SuperControl&{varied_candidates:string[];expected_component_ids?:string[];eligible_component_ids?:string[]}

function SuperComparison({owner,context}:{owner:string;context:Context}){
  const [factor,setFactor]=useState<SuperControl["factor"]>("combo")
  const [fixed,setFixed]=useState("")
  const [componentIds,setComponentIds]=useState({combo:"",selection:""})
  const [universe,setUniverse]=useState("")
  const [neutralization,setNeutralization]=useState("")
  const [execution,setExecution]=useState<Execution>("offline")
  const [confirmed,setConfirmed]=useState(false)
  const [draft,setDraft]=useState({
    component_scope_id:"",expected_component_count:"",cohort_rule:"",trial_cap:"20",seed:"0",catalog_snapshot_id:"",
  })
  const [windows,setWindows]=useState<ScheduleWindows>({
    train:{start:"",end:""},validation:{start:"",end:""},final_is:{start:"",end:""},
  })
  const [preview,setPreview]=useState<{data:Preview;control:ComparisonControl;key:string}>()
  const [studyId,setStudyId]=useState("")
  const [study,setStudy]=useState<HeuristicStudy>()
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState("")
  const lock=useRef(false)

  const selections=Array.from(new Set(context.selections.map(value=>value.trim()).filter(Boolean)))
  const combos=Array.from(new Set(context.combos.map(value=>value.trim()).filter(Boolean)))
  const fixedOptions=factor==="combo"?selections:combos
  const candidates=factor==="combo"?combos:selections
  const fixedExpression=fixedOptions.includes(fixed)?fixed:fixedOptions[0]??""
  const profile={
    region:context.region,delay:context.delay,instrument:context.instrument,
    universe:context.universes.includes(universe)?universe:context.universes[0]??"",
    neutralization:context.neutralizations.includes(neutralization)?neutralization:context.neutralizations[0]??"",
    settings:{},
  }
  const key=JSON.stringify([draft,windows,profile,factor,fixedExpression,candidates,componentIds[factor],execution])
  const offer=preview?.key===key?preview:undefined
  const gate=canConfirmLive(offer?.data,confirmed,Boolean(owner.trim()))
  const idField=factor==="combo"?"expected_component_ids":"eligible_component_ids"
  const fixedLabel=factor==="combo"?"Selection":"Combo"
  const variedLabel=factor==="combo"?"Combo":"Selection"
  const loadedId=study?.study_id
  const status=study?.status

  useEffect(()=>{
    if(!loadedId||!status||!["queued","running","reconciling","waiting_brain","waiting_auth"].includes(status))return
    const url=studiesPath+"/"+encodeURIComponent(loadedId)
    let closed=false
    let timer:number
    async function refresh(){
      try{
        const result=await api.get<HeuristicStudy>(url)
        if(closed)return
        if(result.error)throw new Error(failure(result.error))
        if(result.study_id!==loadedId)throw new Error("Mã ca đối chứng không trùng khớp.")
        setStudy(result)
        if(result.status===status)timer=window.setTimeout(refresh,2000)
      }catch(err){
        if(!closed)setError(err instanceof Error?err.message:failure(err))
      }
    }
    timer=window.setTimeout(refresh,2000)
    return ()=>{closed=true;window.clearTimeout(timer)}
  },[loadedId,status])

  async function action(kind:"preview"|"confirm"|"load"){
    if(lock.current)return
    lock.current=true;setBusy(true);setError("")
    try{
      if(kind==="preview"){
        setPreview(undefined);setConfirmed(false)
        const ids=Array.from(new Set(componentIds[factor].split(/[\s,]+/).filter(Boolean)))
        if(!ids.length||!candidates.length)throw new Error("Nhập ID component và thêm biểu thức vào miền tìm kiếm.")
        const cap=Number(draft.trial_cap)
        const base=defaultHeuristicForm(profile)
        const request=buildPreviewRequest({
          ...base,study_type:"super_ab",mode:"super_adaptive",baseline_mode:"super_grid",
          arm_id:"super_adaptive",baseline_arm_id:"super_grid",execution,comparison_factor:factor,seed:Number(draft.seed),
          catalog_snapshot_id:draft.catalog_snapshot_id,
          schedule:{...windows,send_batches:execution==="live"
            ?comparisonArms.map(arm_id=>({arm_id,batch:1,max_alphas:cap})):[]},
          brain_sim_cap:execution==="live"?cap:0,shortlist_cap:cap,
          super_control:{factor,fixed_expression:fixedExpression,component_scope_id:draft.component_scope_id,
            expected_component_count:Number(draft.expected_component_count),cohort_rule:draft.cohort_rule,trial_cap:cap},
        })
        if(request.study_type!=="super_ab")return
        const control={...request.super_control,varied_candidates:candidates,[idField]:ids}
        const result=await api.post<Preview>(studiesPath+"/preview",{...request,super_control:control})
        if(result.error)throw new Error(failure(result.error))
        if(result.inputs.study_type!=="super_ab")throw new Error("Dự toán không thuộc ca đối chứng SuperAlpha.")
        setPreview({data:result,control:{...control,...result.inputs.super_control},key})
        return
      }
      const id=kind==="load"?studyId.trim():offer?.data.study_id
      if(!id)return
      if(kind==="confirm"){
        const confirmation=canConfirmLive(offer?.data,confirmed,Boolean(owner.trim()))
        if(!confirmation.ok)throw new Error(confirmation.reason)
      }
      const result=kind==="confirm"&&offer
        ?await api.post<HeuristicStudy>(studiesPath,{preview_id:offer.data.preview_id,digest:offer.data.digest,confirm_live:confirmed})
        :await api.get<HeuristicStudy>(studiesPath+"/"+encodeURIComponent(id))
      if(result.error)throw new Error(failure(result.error))
      if(result.study_id!==id||result.preview.inputs.study_type!=="super_ab")throw new Error("Mã ca đối chứng không trùng khớp.")
      setStudy(result);setStudyId(result.study_id)
      if(kind==="confirm"){setPreview(undefined);setConfirmed(false)}
    }catch(err){setError(err instanceof Error?err.message:failure(err))}
    finally{lock.current=false;setBusy(false)}
  }

  return <details className="panel sa-form">
    <summary><b>Đối chứng lưới hữu hạn (Finite Grid vs TPE + MAP-Elites)</b></summary>
    <form onSubmit={e=>{e.preventDefault();void action("preview")}}>
      <fieldset disabled={busy} onChange={()=>{setPreview(undefined);setConfirmed(false)}}>
        <legend>Cấu hình đối chứng</legend>
        <div className="sa-options">
          <label className="fld"><span>Biến so sánh</span>
            <select value={factor} onChange={e=>{setFactor(e.target.value as SuperControl["factor"]);setFixed("")}}>
              <option value="combo">Combo</option><option value="selection">Selection</option>
            </select>
          </label>
          <label className="fld"><span>{fixedLabel} cố định</span>
            <select value={fixedExpression} onChange={e=>setFixed(e.target.value)}>
              {!fixedOptions.length&&<option value="">Thêm {fixedLabel} vào miền tìm kiếm</option>}
              {fixedOptions.map(value=><option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <label className="fld"><span>Universe</span>
            <select value={profile.universe} onChange={e=>setUniverse(e.target.value)}>
              {context.universes.map(value=><option key={value}>{value}</option>)}
            </select>
          </label>
          <label className="fld"><span>Neutralization</span>
            <select value={profile.neutralization} onChange={e=>setNeutralization(e.target.value)}>
              {context.neutralizations.map(value=><option key={value}>{value}</option>)}
            </select>
          </label>
          <label className="fld"><span>{idField}</span>
            <textarea required value={componentIds[factor]} placeholder="Phân cách ID bằng dấu phẩy hoặc xuống dòng"
              onChange={e=>setComponentIds({...componentIds,[factor]:e.target.value})}/>
          </label>
          {(Object.keys(controlFields) as (keyof typeof draft)[]).map(name=><label className="fld" key={name}>
            <span>{controlFields[name]}</span>
            <input required value={draft[name]} onChange={e=>setDraft({...draft,[name]:e.target.value})}/>
          </label>)}
          <label className="fld"><span>Chế độ</span><select value={execution} onChange={e=>setExecution(e.target.value as Execution)}>
            <option value="offline">Offline</option><option value="live">Live</option>
          </select></label>
        </div>
        <p className="mut">{candidates.length} ứng viên {variedLabel} từ miền tìm kiếm · {context.region} · D{context.delay}</p>
        <div className="sa-options">
          {(Object.keys(phases) as (keyof ScheduleWindows)[]).map(phase=><fieldset key={phase}>
            <legend>{phases[phase]}</legend>
            {(["start","end"] as const).map(edge=><label className="fld" key={edge}>
              <span>{edge==="start"?"Từ ngày":"Đến ngày"}</span>
              <input type="date" required value={windows[phase][edge]}
                onChange={e=>setWindows({...windows,[phase]:{...windows[phase],[edge]:e.target.value}})}/>
            </label>)}
          </fieldset>)}
        </div>
        <button type="submit" className="btn" disabled={!fixedExpression||!candidates.length}>Xem trước</button>
      </fieldset>
    </form>
    {offer&&<section className="sa-offer" aria-label="Dự toán đối chứng">
      <p><strong>{fixedLabel} cố định</strong> <code>{offer.control.fixed_expression}</code></p>
      <details open><summary>Ứng viên {variedLabel} ({offer.control.varied_candidates.length})</summary>
        <ul>{offer.control.varied_candidates.map(value=><li key={value}><code>{value}</code></li>)}</ul>
      </details>
      <p>{offer.control.expected_component_count} component kỳ vọng · Giới hạn {offer.control.trial_cap} trial mỗi nhánh · Xem trước dùng 0 mô phỏng</p>
      <p>Digest đã niêm phong <code>{offer.data.digest}</code></p>
      {offer.data.inputs.execution==="live"&&<label>
        <input type="checkbox" checked={confirmed} disabled={busy} onChange={e=>setConfirmed(e.target.checked)}/> Xác nhận chạy live trên BRAIN
      </label>}
      {!gate.ok&&<p className="mut">{gate.reason}</p>}
      <button className="btn" disabled={busy||!gate.ok} onClick={()=>action("confirm")}>Xác nhận đối chứng</button>
    </section>}
    <form className="sa-head" onSubmit={e=>{e.preventDefault();void action("load")}}>
      <label>Mã ca đối chứng <input required value={studyId} onChange={e=>setStudyId(e.target.value)} disabled={busy}/></label>
      <button className="btn ghost sm" disabled={busy||!studyId.trim()}>Tải ca</button>
    </form>
    {error&&<p role="alert">{error}</p>}
    {study&&<SuperComparisonResults study={study}/>}
  </details>
}

function SuperComparisonResults({study}:{study:HeuristicStudy}){
  const input=study.preview.inputs
  if(input.study_type!=="super_ab")return null
  const trials=study.candidates.filter(trial=>trial.kind==="SUPER")
  return <section aria-label="Bảng kết quả và trial đối chứng">
    <div className="sa-head"><b>Bảng kết quả &amp; trial đối chứng</b>
      <span role="status">{study.status_reason||study.status}</span>
    </div>
    <div className="sa-counts">{input.arms.map(arm=>{
      const accepted=study.ledger.entries.filter(entry=>
        (entry.fresh_credit_by_arm[arm.arm_id]??0)>0 ||
        (entry.state==="received"&&entry.arm_ids.includes(arm.arm_id))).length
      return <div key={arm.arm_id}><span>{arm.mode} · Đã chấp nhận</span><b>{accepted} / {input.super_control.trial_cap}</b></div>
    })}</div>
    {trials.length?<div className="sa-table" role="region" tabIndex={0} aria-label="Trial đối chứng"><table>
      <thead><tr><th>Nhánh</th><th>Selection</th><th>Combo</th><th>Component đã xác minh</th><th>Bằng chứng</th><th>Hồ sơ</th></tr></thead>
      <tbody>{trials.map(trial=>{
        const evidence=mapSuperEvidenceState(trial.super_trial??{
          evidence_state:"missing_components",expected_component_count:input.super_control.expected_component_count,
          verified_component_count:0,reason:trial.reason,
        })
        const incomplete=evidence.verified_component_count<evidence.expected_component_count
        return <tr key={trial.candidate_id}>
          <td>{trial.arm_ids.join(", ")||"—"}</td>
          <td><code>{trial.super_trial?.selection??trial.selection??"—"}</code></td>
          <td><code>{trial.super_trial?.combo??trial.combo??"—"}</code></td>
          <td>{evidence.verified_component_count} / {evidence.expected_component_count}
            <code>{trial.super_trial?.verified_component_ids.join(", ")||"—"}</code>
          </td>
          <td><strong className="badge">{evidenceLabels[evidence.evidence_state]}</strong>
            {(incomplete||evidence.evidence_state!=="matched")&&<div>{evidence.reason||trial.reason||"Chưa có lý do từ hệ thống."}</div>}
          </td>
          <td><Link to={dossierLinkUrl(trial.alpha_id||trial.candidate_id,study.study_id)}>Chi tiết alpha</Link></td>
        </tr>
      })}</tbody>
    </table></div>:<p className="mut">Chưa có trial đối chứng.</p>}
  </section>
}
