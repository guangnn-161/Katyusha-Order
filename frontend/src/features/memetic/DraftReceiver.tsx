import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useResearch } from "../../lib/store";
import { TemporaryWorkspace } from "../../lib/persist";
import { MemeticClient, draftConflicts, type DraftRef, type RegularDraft } from "./model";
import { styles } from "./styles";

type Props={target:"simulation"|"evolution"; children:(draft?:RegularDraft)=>ReactNode};

export function DraftReceiver({target,children}:Props) {
  const {regularDraft}=useResearch();
  if(regularDraft?.target!==target) return children();
  return <Review key={regularDraft.draft_id} request={regularDraft} target={target}>{children}</Review>;
}

function Review({request,target,children}:Props & {request:DraftRef}) {
  const R=useResearch();
  const [data,setData]=useState<RegularDraft>();
  const [error,setError]=useState("");
  const [applied,apply]=useState(false);
  useEffect(()=>{
    let active=true;
    new MemeticClient().openDraft(request.draft_id,request.owner,target)
      .then(d=>{if(active)setData(d)})
      .catch(e=>{if(active)setError(e.message)});
    return ()=>{active=false};
  },[request,target]);

  const problems=data ? draftConflicts(data,R.ctx):[];
  const s=data?.settings;
  if (data && s) {
    const matches=R.options.filter(o=>o.instrument==="EQUITY" && o.region===data.market.region &&
      Number(o.delay)===data.market.delay && o.universes.includes(data.market.universe));
    if(R.transferStudy)problems.push("Đóng nghiên cứu chuyển vùng trước khi dùng bản nháp.");
    if(R.ctx.instrument!=="EQUITY" || !matches.some(o=>o.neutralizations.includes(s.neutralization)))
      problems.push("Chưa xác nhận được universe và neutralization trong danh mục hiện tại.");
    if(target==="evolution") {
      if(data.source==="results")
        problems.push("Bản nháp này dùng luồng chuyển cũ. Chọn term probe đời đầu để làm cha mẹ Evolution.");
      if(!["ON","OFF"].includes(s.nanHandling) || s.pasteurization!=="ON" || (s.maxTrade || "OFF")!=="OFF" ||
         !["P0Y","P0Y0M0D"].includes(s.testPeriod || "P0Y"))
        problems.push("Evolution dùng NaN ON hoặc OFF, Pasteurization ON, Max Trade OFF và P0Y. Bản nháp khác cấu hình này.");
      if(data.fields.some(([ds,id])=>!R.fields.some(f=>f.dataset_id===ds && f.id===id)))
        problems.push("Mở các field nguồn trong Data Explorer để xác minh trước khi dùng Evolution.");
    }
  }
  const ready=data && !problems.length;
  useEffect(()=>{if(!ready)apply(false)},[ready]);
  return <>
    <div className="mo-screen">
      <style>{styles}</style>
      <section>
        <header><h2>Bản nháp Memetic · {target==="simulation"?"Simulation":"Evolution"}</h2>
          <button onClick={()=>R.setRegularDraft(null)}>Đóng bản nháp</button>
        </header>
        {error && <p role="alert">{error}</p>}
        {!data && !error && <p>Đang kiểm tra tài khoản và nguồn…</p>}
        {data && s && <>
          <small>{data.market.region} · D{data.market.delay} · {data.market.universe} · {s.neutralization}
            {" · "}Decay {s.decay} · NaN {s.nanHandling} · Phiên bản {data.revision}</small>
          {data.source==="probe" && <p>{data.expressions.length} term probe từ kho Memetic</p>}
          <code style={{display:"block",whiteSpace:"pre-wrap",overflowWrap:"anywhere"}}>{data.expressions.join("\n")}</code>
          <p>{data.fields.length} field · {data.fields.map(p=>p.join("/")).join(" · ")}</p>
          <details><summary>Cấu hình và nguồn</summary>
            <code>{JSON.stringify(data.settings)}</code><p><code>{data.parent_ids.join(" · ")}</code></p>
          </details>
          {problems.map(p=><p role="alert" className="mo-warning" key={p}>{p}</p>)}
          <div className="mo-state">
            <Link to="/results?source=memetic">Về Results</Link>
            {data.source==="probe" && problems.some(p=>p.includes("field nguồn")) &&
              <Link to="/data" onClick={()=>{
                if(!R.transferStudy) {
                  R.setCtx({...data.market,instrument:"EQUITY"});
                  R.setSelDatasets(data.datasets);
                }
              }}>Mở Data Explorer để xác minh field nguồn</Link>}
            {!R.transferStudy && (R.ctx.instrument!=="EQUITY" || Object.entries(data.market).some(([k,v])=>R.ctx[k as keyof typeof R.ctx]!==v)) &&
              <button onClick={()=>R.setCtx({...data.market,instrument:"EQUITY"})}>Dùng thị trường nguồn</button>}
            {!applied && <button className="mo-main" disabled={!ready} onClick={()=>apply(true)}>Nạp vào trình sửa</button>}
          </div>
          <p className="mo-hint">Chỉ sửa trên bản sao tạm. Nạp công thức không gửi mô phỏng.</p>
        </>}
      </section>
    </div>
    {data && applied && ready && <TemporaryWorkspace.Provider value={true}>{children(data)}</TemporaryWorkspace.Provider>}
  </>;
}
