import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useResearch } from "../../lib/store";
import { DirectionLink } from "../ops_center/campaigns/SearchDirections";
import { MemeticClient, type Capabilities, type CheckJob, type CheckPreview, type RegularResult,
  type ResultPage, type Scope } from "./model";
import { styles } from "./styles";

const status:Scope = {pass:"PASS đã ghi",submitted:"Đã submit",corr_only:"Chỉ còn corr",failed:"FAIL",
  pending:"Đang chờ",unverified:"Thiếu bằng chứng",timed_out:"Quá hạn",late:"Đến muộn",reused:"Dùng lại"};
const phases:Scope = {terms:"Probe", candidates:"Ứng viên", mutations:"Mutation", pruning:"Bỏ term"};
const inputs = [["q","Alpha ID / công thức"],["run_id","Mã ca"],["region","Region"],["universe","Universe"],
  ["dataset","Dataset bất kỳ nguồn"],["date_from","Từ ngày"],["date_to","Đến ngày"],["profile","Profile"],["worker_id","Mã vòng"]];
const choices:Record<string,Scope> = {status,phase:phases,method:{legacy:"Memetic cũ",neworder:"Neworder"},delay:{"0":"D0","1":"D1"}};
const num = (v?:number|null)=>typeof v==="number" && Number.isFinite(v)?v.toFixed(3):"—";
const message = (e:unknown)=>e instanceof Error ? e.message : "Không đọc được kết quả.";
const resource = (row:RegularResult)=>row.run_id ?
  <Link title={row.run_id} to={"/memetic?run="+encodeURIComponent(row.run_id)}>{row.run_id.slice(0,12)}</Link> : "—";
const value = (r:RegularResult, name:string)=>num(r.checks[name+"_CORRELATION"]?.value);

function Detail({row,open,openProbeSeeds,busy}:{row:RegularResult;
  open:(target:"simulation"|"evolution")=>void;openProbeSeeds:()=>void;busy:boolean}) {
  const reasons=[row.pending_reason,row.fallback,...(Array.isArray(row.notes)?row.notes:[])].filter(Boolean);
  return <section className="mo-results rr-info" aria-label="Chi tiết alpha">
    <header><h2>{row.alpha_id || "Chưa có Alpha ID"} · {resource(row)}</h2>
      <div className="mo-state">
        <button disabled={busy || !row.expression} onClick={()=>open("simulation")}>Mở trong Simulation</button>
        {row.phase==="terms" && <button className="mo-main" disabled={busy} onClick={openProbeSeeds}>
          Chọn term tốt cho Evolution
        </button>}</div></header>
    {row.phase==="terms" && <p className="mo-hint">Tối đa 4 term có PnL, cùng profile và cấu hình, một term mỗi field. Xếp theo Fitness rồi Sharpe.</p>}
    <code>{row.expression}</code>
    <p>{row.sources.join(" × ")} · {row.fields.map(pair=>pair.join("/")).join(" · ")}</p>
    <p>{status[row.status]} · {row.verdict || "Chưa chốt"} · {row.submitted?"Đã submit":"Chưa ghi nhận submit"}
      {row.reused && " · Dùng lại"}{row.recheck && " · Recheck "+row.recheck}</p>
    {reasons.length>0 && <p className="mo-warning">{reasons.join(" · ")}</p>}
    <details><summary>PnL đã lưu · {row.pnl?.length || 0} ngày</summary>
      {row.pnl?.length ? <pre>{row.pnl.map(([date,v])=>date+"   "+v).join("\n")}</pre>:<p>Chưa có chuỗi PnL tại máy.</p>}
    </details>
    <details open><summary>Kiểm tra BRAIN</summary><dl className="mo-metrics">
      {Object.entries(row.checks).map(([name,g])=><div key={name}><dt>{name}</dt>
        <dd>{g.result} {g.value!=null?num(g.value):""}</dd></div>)}</dl></details>
    {Object.entries({"Nguồn và dấu từng term":row.terms,"Quan hệ cha–con":row.lineage,"Cấu hình":row.settings,
      "Ước tính tại máy":row.estimates,"Số đo BRAIN":row.measurements,"Định danh":{run:row.run_id,worker:row.worker_id,
        group:row.group_id,profile:row.profile,origin:row.origin,key:row.key,payload:row.payload_key}}).map(([name,data])=>
      <details key={name}><summary>{name}</summary><pre>{JSON.stringify(data,null,2)}</pre></details>)}
  </section>;
}

export function RegularResults({runId}:{runId:string}) {
  const [api]=useState(()=>new MemeticClient());
  const R=useResearch(), nav=useNavigate();
  const [cap,setCap]=useState<Capabilities|null>(null);
  const [query,setQuery]=useState<Scope>({run_id:runId});
  const [filters,setFilters]=useState(query);
  const [cursor,setCursor]=useState(0);
  const [revision,refresh]=useState(0);
  const [page,setPage]=useState<ResultPage|null>(null);
  const [detail,setDetail]=useState<RegularResult|null>(null);
  const [preview,setPreview]=useState<CheckPreview|null>(null);
  const [job,setJob]=useState<CheckJob|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState("");
  const epoch=useRef(0);
  const running=job?.status==="RUNNING";
  const dirty=query!==filters;
  function fail(e:unknown) {
    const msg=message(e);
    setError(msg);
    setPreview(null);
    if (msg.includes("phiên")) {
      setPage(null);setDetail(null);setJob(null);setCap(null);R.setRegularDraft(null);
    }
  }
  useEffect(()=>{
    let alive=true;
    api.capabilities().then(data=>{if(alive)setCap(data)}).catch(e=>{if(alive)fail(e)});
    return ()=>{alive=false;epoch.current++};
  },[api]);
  useEffect(()=>{
    if (!cap) return;
    const id=++epoch.current;
    setPage(null);setDetail(null);setPreview(null);
    api.results(filters,cursor).then(data=>{
      if(id!==epoch.current)return;
      if(data.items.some(r=>r.owner!==cap.owner))throw Error("Dữ liệu khác phiên.");
      setPage(data);
    }).catch(e=>{if(id===epoch.current)fail(e)});
  },[filters,cursor,revision,cap]);
  useEffect(()=>{
    if (!cap?.auto_recovery || busy) return;
    let alive=true,timer=0;
    const poll=async()=>{
      try {
        const state=await api.checkStatus();
        if(!alive)return;
        setJob(state);
        if(state.status==="RUNNING")timer=window.setTimeout(poll,3000);
        else if(running)refresh(n=>n+1);
      }catch(e){ if(alive)fail(e); }
    };
    void poll();
    return ()=>{alive=false;window.clearTimeout(timer)};
  },[cap,busy,running,revision]);
  async function act(fn:()=>Promise<void>) {
    if(busy)return;
    setBusy(true);setError("");
    try {await fn()} catch(e){fail(e)} finally{setBusy(false)}
  }
  function change(key:string,v:string) {
    setQuery({...query,[key]:v});setPreview(null);
  }
  function apply(scope:Scope){
    const next=Object.fromEntries(Object.entries(scope).filter(([,v])=>v.trim()).map(([k,v])=>[k,v.trim()]));
    setQuery(next);setFilters(next);setCursor(0);setError("");setPreview(null);
  }
  const handoff=(target:"simulation"|"evolution",source:"results"|"probe"="results")=>act(async()=>{
    if (!detail) return;
    const d=await api.saveDraft({source,target,key:detail.key});
    if(d.owner!==cap?.owner || d.target!==target)throw Error("Khác phiên hoặc đích.");
    R.setRegularDraft({draft_id:d.draft_id,owner:d.owner,target});
    nav(target==="simulation"?"/simulate":"/evolution");
  });

  return <div className="mo-screen rr">
    <style>{styles+`
      .rr form{display:grid;gap:9px;grid-template-columns:repeat(auto-fit,minmax(min(152px,100%),1fr))}
      .rr form label{display:grid;gap:4px;color:var(--mut);font-size:12px;min-width:0}
      .rr .rr-actions{grid-column:1/-1;display:flex;gap:8px;flex-wrap:wrap}
      .rr .rr-info,.rr pre,.rr section{overflow-wrap:anywhere;min-width:0}
      .rr pre{white-space:pre-wrap;max-height:220px;overflow:auto}
      .rr .mo-scroll{max-height:55vh;overflow:auto}
      .rr table{white-space:nowrap;font-variant-numeric:tabular-nums}
      .rr th{position:sticky;top:0;background:var(--surface-2)}
      .rr tr[aria-selected=true]{background:var(--surface-2)}
      .rr a,.mo-screen a{color:var(--acc)}
      .rr .mo-scroll td:last-child{white-space:normal;min-width:125px}
    `}</style>
    <header className="mo-title"><div><small>RESULTS / REGULAR · {cap?.offline?"OFFLINE":cap?.owner}</small>
      <h1>Kết quả Memetic</h1>
      <DirectionLink region={R.ctx.region} account={R.accountKey} hint={{ kind: "MEMETIC_NEWORDER", origin: "GEN1" }} />
    </div>
      <div className="mo-state"><Link to="/results?source=all">Kho alpha chung</Link>
        <Link to="/results">Results Katyusha</Link><Link to="/memetic">Mở Memetic</Link></div>
    </header>
    <section className="mo-results">
      <form onSubmit={e=>{e.preventDefault();if(!busy)apply(query)}}>
        {inputs.map(([key,label])=><label key={key}>{label}
          <input type={key.startsWith("date_")?"date":"text"} disabled={busy} value={query[key]||""}
            onChange={e=>change(key,e.target.value)}/></label>)}
        {Object.entries(choices).map(([k,list])=><label key={k}>
          {({status:"Trạng thái",phase:"Pha",method:"Phương pháp",delay:"Delay"} as Scope)[k]}
          <select disabled={busy} value={query[k]||""} onChange={e=>change(k,e.target.value)}>
            <option value="">Tất cả</option>{Object.entries(list).map(([key,label])=>
              <option key={key} value={key}>{label}</option>)}</select></label>)}
        <div className="rr-actions">
          <button className="mo-main" disabled={busy}>Áp dụng bộ lọc</button>
          <button type="button" disabled={busy} onClick={()=>apply({...query,phase:"terms",status:""})}>Probe đời đầu</button>
          <button type="button" disabled={busy} onClick={()=>apply({})}>Xóa lọc</button>
          <button type="button" disabled={busy || !page || dirty || !cap?.auto_recovery || (!!job?.id && job.status!=="DONE")}
            onClick={()=>void act(async()=>setPreview(await api.checkPreview(filters)))}>Xem trước recheck corr</button>
        </div>
      </form>
      {dirty && <p className="mo-warning">Áp dụng bộ lọc để cập nhật bảng và phạm vi recheck.</p>}
      {cap && !cap.auto_recovery && <p>Chế độ chỉ đọc · Recheck chưa bật.</p>}
      {preview && <aside><h2>{preview.sorted_alpha_ids.length} Alpha ID đủ điều kiện</h2>
        <p>Chỉ đọc check còn thiếu corr. WARNING được giữ, FAIL hoặc thiếu gate khác sẽ bị loại.</p>
        <pre>{preview.sorted_alpha_ids.join(" · ")}</pre>
        <div className="mo-state">
          <button className="mo-main" disabled={busy || !preview.sorted_alpha_ids.length || dirty}
            onClick={()=>void act(async()=>{setJob(await api.confirmChecks(preview));setPreview(null);refresh(n=>n+1)})}>Xác nhận recheck</button>
          <button disabled={busy} onClick={()=>setPreview(null)}>Hủy</button>
        </div>
      </aside>}
      {job?.id && <div role="status">
        <b>Recheck · {job.status}</b> · Đã đọc {job.checked}/{job.total} · Đủ corr {job.with_values} · Còn thiếu {job.missing}
        {" · "}{job.attempts} lượt · Bỏ qua {job.counts.SKIPPED || 0} {job.note}
        {job.due>Date.now()/1000 && job.status!=="DONE" && " · Chờ tới "+new Date(job.due*1000).toLocaleTimeString("vi-VN")}
        {job.status!=="DONE" && <button disabled={busy} onClick={()=>void act(async()=>setJob(
          await api.commandChecks(job.id,running?"pause":"resume")))}>{running?"Tạm dừng":"Tiếp tục recheck"}</button>}
      </div>}
    </section>
    {error && <p className="mo-warning" role="alert">{error}</p>}
    {!page && !error && <p>Đang đọc lịch sử đã lưu…</p>}
    {page && <section className="mo-results">
      <header><h2>{page.total} bản ghi · {page.unique_ids} Alpha ID · {page.runs} ca</h2>
        <span>{page.passed} PASS đã ghi · {page.submitted} đã submit</span></header>
      <p className="mo-hint">Ngày theo giờ Việt Nam. PASS là kết luận đã lưu khi đánh giá. Recheck chỉ bổ sung bằng chứng.</p>
      {!!page.total && <div className="mo-scroll"><table>
        <thead><tr>{["Chi tiết","Alpha ID","Ca","Ngày","Thị trường","Pha","Phương pháp","H","Sharpe","Fitness","Self","Prod","Trạng thái","Nguồn"].map(x=><th key={x}>{x}</th>)}</tr></thead>
        <tbody>{page.items.map(r=><tr key={r.key} aria-selected={detail?.key===r.key}>
          <td><button disabled={busy} onClick={()=>void act(async()=>{
            const id=epoch.current;
            const d=await api.result(r.key);
            if(d.key!==r.key || d.owner!==cap?.owner)throw Error("Dữ liệu khác phiên.");
            if(id===epoch.current)setDetail(d);
          })}>Xem {r.key.slice(0,6)}</button></td>
          <td>{r.alpha_id && r.alpha_url && !cap?.offline ?
            <a href={r.alpha_url} target="_blank" rel="noreferrer">{r.alpha_id}</a>:r.alpha_id||"Chưa có ID"}</td>
          <td>{resource(r)}</td><td>{r.date}</td>
          <td>{r.market.region} · {r.market.universe} · D{r.market.delay}</td>
          <td>{phases[r.phase]||r.phase}</td><td>{choices.method[r.method]||"—"}</td>
          <td>{num(r.H)}</td><td>{num(r.measurements.sharpe)}</td><td>{num(r.measurements.fitness)}</td>
          <td>{value(r,"SELF")}</td><td>{value(r,"PROD")}</td><td>{status[r.status]||r.status}
            {r.submitted && " · Đã submit"}{r.reused && " · Dùng lại"}</td>
          <td>{r.sources.join(" × ")}</td>
        </tr>)}</tbody>
      </table></div>}
      {page.total===0 ? <p>Không có kết quả trong phạm vi này.</p>:<div className="mo-state">
        <button disabled={busy || cursor===0} onClick={()=>setCursor(Math.max(0,cursor-25))}>Trang trước</button>
        {cursor+1}–{cursor+page.items.length} / {page.total}
        <button disabled={busy || page.next_cursor==null} onClick={()=>setCursor(page.next_cursor!)}>Trang sau</button>
      </div>}
    </section>}
    {detail && <Detail row={detail} open={handoff} openProbeSeeds={()=>void handoff("evolution","probe")} busy={busy}/>}
  </div>;
}
