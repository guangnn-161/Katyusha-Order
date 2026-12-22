export type BotStatus = {
  available:boolean;linked:boolean;masked_recipient:string|null;notifications:boolean;revision:number;
  state:string;receiver_state:string;last_delivery_state:string|null;reason:string;test_id?:string;
};
export type BotAction = "link"|"test"|"unlink"|"notifications";

export class TelegramClient {
  private readonly call:typeof fetch;
  constructor(call:typeof fetch=fetch){this.call=(...args)=>call(...args)}
  private async request(op:BotAction|"status",input?:object):Promise<BotStatus> {
    const response=await this.call("/api/memetic/telegram/"+op,{
      credentials:"same-origin",cache:"no-store",
      method:op==="status"?"GET":op==="notifications"?"PATCH":"POST",
      ...(input && {headers:{"X-Memetic-Request":"1","Content-Type":"application/json"},body:JSON.stringify(input)}),
    });
    if(!response.ok)throw new Error(response.status===409?"Thông tin đã đổi. Làm mới trạng thái.":
      response.status===401?"Đăng nhập lại Katyusha.":"Không kết nối được bot. Có thể tiếp tục trên web.");
    return await response.json();
  }
  status(){return this.request("status")}
  command(state:BotStatus,op:BotAction,enabled?:boolean) {
    return this.request(op,{command_id:crypto.randomUUID(),revision:state.revision,...(op==="notifications"&&{enabled})});
  }
}
