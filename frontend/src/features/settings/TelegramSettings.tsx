import {useEffect,useState} from "react";
import "./telegram.css";
import {TelegramClient,type BotAction,type BotStatus} from "./telegram";
import { WorkspaceHeading } from "../ReviewWorkspace";

const states:Record<string,string>={
  CONFIG_UNAVAILABLE:"Không đọc được cấu hình Grand Order của người dùng Windows hiện tại.",
  OWNER_OR_PRIVATE_CHAT:"Kiểm tra BRAIN ID và chat riêng trong Grand Order.",
  SOURCE_CHANGED:"Cấu hình nguồn đã thay đổi. Liên kết lại để tiếp tục.",
  REGULAR_DISABLED:"Memetic đang ở chế độ chỉ đọc.",
  LISTENING:"Đang nhận lệnh",EXTERNAL:"Tiến trình khác giữ quyền nhận lệnh",
  CONFLICT:"Xung đột nhận lệnh",OFFLINE:"Mất kết nối",STOPPED:"Chưa nhận lệnh",
  ACKED:"Telegram đã nhận",UNKNOWN:"Chưa rõ tin đã tới. Hệ thống sẽ không tự gửi lại.",
  SENDING:"Đang gửi",PENDING:"Đang chờ",VOID:"Đã thu hồi",FAILED:"Không gửi được",
};

export function TelegramSettings(){
  const [api]=useState(()=>new TelegramClient());
  const [info,setInfo]=useState<BotStatus>();
  const [busy,setBusy]=useState(false);
  const [note,setNote]=useState("");
  const [refresh,setRefresh]=useState(0);
  const recipient = info?.masked_recipient;
  const privateChat = recipient && /^••••\d{2,4}$/.test(recipient) ? recipient : null;
  useEffect(()=>{
    let active=true;
    if(busy)return;
    api.status().then(s=>{if(active)setInfo(s)}).catch(()=>{if(active){
      setInfo(undefined);setNote("Chưa đọc được trạng thái. Đăng nhập lại hoặc tiếp tục dùng web.");
    }});
    return ()=>{active=false};
  },[api,refresh,busy]);

  async function act(op:BotAction){
    if(!info || busy)return;
    setBusy(true);setNote("");
    try{
      const result=await api.command(info,op,!info.notifications);
      setInfo(result);
      if(op==="test")setNote(result.last_delivery_state==="ACKED"
        ?"Đã gửi thẻ thử. Bạn có 5 phút để thử các nút trong chat riêng."
        :"Thẻ thử có hiệu lực 5 phút. Làm mới trạng thái để kiểm tra kết quả gửi.");
    }catch(e){setNote(e instanceof Error?e.message:"Không thể cập nhật Telegram.")}
    finally{setBusy(false)}
  }
  return <section className="settings-card settings-card-wide tg-settings" aria-label="Telegram" aria-busy={busy}>
    <WorkspaceHeading level={2} title="Telegram"
      description="Gia hạn phiên ACE và xem tiến độ qua chat riêng đã liên kết."
      actions={<button className="btn ghost" disabled={busy} onClick={()=>{setNote("");setRefresh(x=>x+1)}}>Làm mới trạng thái</button>} />
    <p><code>/status</code> Tổng quan ACE · <code>/jobs</code> Tác vụ đang chạy · <code>/quota</code> Hạn mức đã lưu</p>
    <p><code>/health</code> Kết nối · <code>/renew</code> Gia hạn BRAIN · <code>/help</code> Hướng dẫn</p>
    <p className="tg-info">Khi phiên còn dưới 10 phút, bot nhắc xác thực. Bấm Hủy để ngừng nhắc cho phiên đó. Bạn tự xác minh sinh trắc học trên BRAIN.</p>
    {info && <>
      <dl>
        <div><dt>Chat riêng</dt><dd><h3 className={info.linked?"tg-linked":""}>
          {info.linked?"Đã liên kết":"Chưa liên kết"}{info.linked && privateChat && " · "+privateChat}
        </h3></dd></div>
        <div><dt>Nhận lệnh</dt><dd>{states[info.receiver_state]||"Chưa rõ"}</dd></div>
        <div><dt>Tin gần nhất</dt><dd>{states[info.last_delivery_state||""]||"Chưa có"}</dd></div>
      </dl>
      {info.reason && <p role="alert">{states[info.reason]||"Kiểm tra cấu hình nguồn."}</p>}
      {info.linked && <div>
        <label><input type="checkbox" checked={info.notifications} disabled={busy}
           onChange={()=>void act("notifications")}/> Nhận thông báo chủ động</label>
        <p className="tg-info">Nhận tin về Simulation, Batch Queue, Evolution, SuperAlpha, Memetic và Orchestrator. Khi tắt, bạn vẫn có thể dùng các lệnh và yêu cầu thẻ xác thực.</p>
      </div>}
    </>}
    <div className="tg-actions">
      {info?.linked?<button className="btn primary" disabled={busy} onClick={()=>void act("test")}>Gửi thẻ thử</button>:
        <button className="btn primary" disabled={busy || !info?.available} onClick={()=>void act("link")}>Liên kết bot đã cấu hình</button>}
      {(info?.linked || info?.state==="RELINK_REQUIRED") &&
        <button className="btn ghost" disabled={busy} onClick={()=>void act("unlink")}>Ngắt liên kết Katyusha</button>}
    </div>
    <p className="tg-status" role="status">{busy?"Đang kiểm tra…":note}</p>
    <p className="tg-info">Thẻ thử không đăng nhập BRAIN. Ngắt liên kết chỉ thu hồi quyền Telegram của Katyusha và giữ nguyên cấu hình gốc.</p>
  </section>;
}
