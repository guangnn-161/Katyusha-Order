import { useState } from "react";
import type { Control, Counts, Run } from "./model";

const fmt = (n:number) => n.toLocaleString("vi-VN");
const stamp = (time:number) => new Date(time * 1000).toLocaleString("vi-VN");
const labels:Record<string,string> = {
  READY:"Đã xếp hàng", RUNNING:"Đang chạy", PAUSED:"Tạm dừng", WAITING_AUTH:"Chờ đăng nhập",
  CANCELLED:"Đã dừng", COMPLETED:"Hoàn tất", BUDGET_EXHAUSTED:"Đã hết ngân sách",
  WAITING_COVERAGE:"Chưa có field đạt coverage", MANUAL:"Đã lưu điểm dừng thủ công",
  SESSION_REQUIRED:"Đăng nhập lại đúng tài khoản rồi chọn Tiếp tục", ACCESS_BLOCKED:"BRAIN từ chối quyền truy cập",
  LOCAL_SQLITE_BUSY:"Kho kết quả đang bận", NEEDS_RECONCILIATION:"Cần đối soát trước khi cấp thêm mô phỏng",
  WAITING_RATE:"Chờ giới hạn của BRAIN", WAITING_NETWORK:"Đang chờ kết nối", WAITING_SLOTS:"Đang chờ slot",
  ACCOUNT_BUSY:"Tài khoản đang được sử dụng", WAITING_CATALOG:"Đang chờ danh mục",
  terms:"Probe", candidates:"Ứng viên", pruning:"Bỏ term", mutations:"Mutation",
};
const actions:Record<Control,string> = {
  pause:"Tạm dừng", resume:"Tiếp tục", stop_new:"Hủy ca", stop_after_round:"Dừng sau vòng này",
  handoff:"Chuyển quyền sang Katyusha",
};

function Row({counts:c}:{counts:Counts}) {
  return <tr><th scope="row">{c.cycle ? "Chu kỳ "+c.cycle : "Toàn ca"}</th>
    <td>{fmt(c.closed_rounds)}</td><td>{fmt(c.accepted)}</td><td>{fmt(c.reused)}</td>
    <td>{fmt(c.pending)}</td><td>{fmt(c.reserved)}</td><td>{fmt(c.timed_out)}</td>
    <td>{fmt(c.late)}</td><td><b>{fmt(c.passed)}</b></td></tr>;
}

export function RunProgress({run, canControl, send, busy}:{
  run: Run; canControl:boolean; send:(action:Control)=>void; busy:boolean;
}) {
  const [confirm, setConfirm] = useState<Control|null>(null);
  const p = run.progress;
  const active = ["READY","RUNNING","PAUSED","WAITING_AUTH"].includes(run.state);
  const linked = run.controller === "katyusha";
  const paused = ["PAUSED","WAITING_AUTH"].includes(run.state);
  const health = run.owner_health === "running" ? "Runner đang hoạt động"
    : run.owner_health === "present" ? "Có tiến trình giữ quyền" : "Ca đã lưu";
  function button(action:Control,disabled=false) {
    return <button type="button" disabled={busy || disabled} onClick={() => {
      if (action === "handoff" || action === "stop_new") setConfirm(action);
      else send(action);
    }}>{actions[action]}</button>;
  }
  return <section className="mo-results">
    <header><h2>Chu kỳ {run.cycle} · Vòng {run.cycle_ordinal}/{run.rounds}</h2>
      <code>{run.origin === "katyusha" ? "Katyusha" : "Grand Order"} · {run.run_id.slice(0,12)}</code></header>
    <p role="status">{labels[run.state] ?? run.state} · {run.mode === "continuous" ? "Liên tục" : "Hữu hạn"}
      {active && " · "+health}{run.dataset && " · "+run.dataset}</p>
    <p className="mo-hint">Tài khoản {run.owner} · Cập nhật {stamp(run.updated)} · Đọc lúc {stamp(run.observed_at)}</p>
    {active && run.reason && <p className="mo-warning">{labels[run.reason] ?? run.reason}
      {run.due > 0 && " · Thử lại " + stamp(run.due)}</p>}
    {run.stop && <p className="mo-warning">{run.stop.effective_at ? "Đã dừng" : "Đã lưu lệnh dừng"}
      {run.stop.kind === "after_round" ? " sau vòng thứ "+run.stop.target_ordinal+" của ca" : " cấp mới"}</p>}
    {p && <>
      <p>Slot của ca <strong>{p.run_slots}</strong> · Toàn tài khoản <strong>{p.account_slots}</strong>
        {p.coverage_skips > 0 && " · Bỏ qua "+p.coverage_skips+" nguồn coverage 0"}</p>
      {run.phase && !p.seeds.length && <p className="mo-hint">{labels[run.phase] ?? run.phase}</p>}
      <div className="mo-grid">
        {Object.entries({...p.batches,...p.phases}).map(([name,[done,goal]])=>
          <label key={name}>{labels[name] ?? name} · {fmt(done)}/{fmt(goal)}
            <progress value={done} max={goal || 1}/>
            {p.per_phase[name] && <small>Hàng đợi · {p.per_phase[name].queued} nhóm</small>}
          </label>)}
        {p.seeds.map(s=><label key={s.seed}>Seed {s.seed} · {fmt(s.done)}/{fmt(s.budget)}
          <progress value={s.done} max={s.budget}/></label>)}
      </div>
      <div className="mo-mobile-counts">
        <span>Đã nhận <strong>{fmt(p.total.accepted)}</strong></span>
        <span>Dùng lại <strong>{fmt(p.total.reused)}</strong></span>
        <span>Chờ <strong>{fmt(p.total.pending)}</strong></span>
        <span>PASS <b>{fmt(p.total.passed)}</b></span>
      </div>
      <div className="mo-scroll" tabIndex={0} role="region" aria-label="Số mô phỏng theo chu kỳ"><table className="mo-counts"><thead><tr>
        {["Phạm vi","Vòng xong","Đã nhận","Dùng lại","Chờ","Giữ chỗ","Quá hạn","Đến muộn","PASS"].map(k=><th key={k}>{k}</th>)}
      </tr></thead><tbody><Row counts={p.total}/>
        {p.cycles.slice().reverse().map(c=><Row key={c.cycle} counts={c}/>)}</tbody></table></div>
      <p className="mo-hint">PASS tính theo Alpha ID duy nhất. Sim đã nhận có thể đang chờ hoặc quá hạn.</p>
    </>}
    {active && canControl && <div className="mo-state">
      {linked ? <>
        {paused ? button("resume", run.due > run.observed_at) : button("pause")}
        {button("stop_after_round",!!run.stop)}
        {button("stop_new")}
      </> : button("handoff",run.owner_health==="present")}
    </div>}
    {confirm && active && <div className="mo-warning" role="alert">
      <p>{confirm === "handoff" ? "Chuyển ca đã nhả quyền sang Katyusha và giữ ở trạng thái tạm dừng?"
        : "Hủy ca này và dừng gửi mô phỏng mới? Runner vẫn giữ biên nhận đã có."}</p>
      <div className="mo-state"><button type="button" disabled={busy} onClick={()=>{send(confirm);setConfirm(null);}}>
        Xác nhận</button><button type="button" onClick={()=>setConfirm(null)}>Quay lại</button></div>
    </div>}
  </section>;
}
