import {useState, type CSSProperties} from "react";
import {layout, selectCell, draftOf, type Entry, type Draft} from "./mapModel.mjs";

type Axis = {label:string;unit:string;bins:{lower:number;upper:number|null}[]}
export type MapData = {map_kind?:string;run_id:string|number;axes:Axis[];elites:Entry[];changes:{before:Entry;after:Entry;cell:number[]}[]}
function range(axis:Axis|undefined,n:number) {
  const interval=axis?.bins[n]
  if(!interval)return String(n)
  const value=(v:number)=>axis?.unit==="ratio"?(v*100)+"%":String(v)
  return value(interval.lower)+(interval.upper==null?" +":" – <"+value(interval.upper))
}
export function EliteMap({map,live,onDraft}:{map?:MapData;live:boolean;onDraft?:(data:Draft)=>void}){
  const [selected,setSelected]=useState<number[]>([])
  const [focus,setFocus]=useState(-1)
  const [copied,setCopied]=useState("")
  const {cells,legacy}=layout(map?.elites??[])
  const [x,y]=map?.axes??[]
  const labelX=x?.label??(live?"Độ phức tạp":"Operators")
  const labelY=y?.label??(live?"Turnover":"Lượt field")
  const scores=cells.flatMap(c=>c?[c.score]:[])
  const lo=Math.min(...scores), hi=Math.max(...scores)
  const active=cells[focus]
  const changes=(map?.changes??[]).filter(c=>c.cell[0]+8*c.cell[1]===focus)
  const adaptive=map?.map_kind==="super_adaptive"
  const title=adaptive?"Điểm tìm kiếm":live?"Fitness đã đo":"Điểm cấu trúc"
  return <section className={'ev-map '+(live?'ev-measured':'')} aria-label={title}>
    <header><h3>{adaptive?'MAP-Elites':live?'Live':'Preview'} <span>· {title}</span></h3><strong>{scores.length}/64</strong></header>
    <div className="ev-axes"><span>↓ {labelY}</span><span>{labelX} →</span></div>
    <div className="ev-grid" role="group" aria-label={title+' 8 × 8'}>
      <span/>
      {Array.from({length:8},(_,i)=><span key={i} title={range(x,i)}>{i}</span>)}
      {Array.from({length:8},(_,row)=><div className="ev-row" key={row}><span title={range(y,row)}>{row}</span>
        {cells.slice(row*8,row*8+8).map((c,col)=>{
          const i=row*8+col
          const label='Ô ('+col+','+row+')'
          const hint=label+' · '+labelX+' '+range(x,col)+' · '+labelY+' '+range(y,row)
          return <button key={i} disabled={!c} aria-pressed={selected.includes(i)} aria-label={label+(c?' · '+title+' '+c.score:' trống')}
            title={hint+(c?' · '+c.details.expression:'')} style={c?{'--fill':(hi===lo?42:18+48*(c.score-lo)/(hi-lo))+'%'} as CSSProperties:{}}
            onFocus={()=>{setFocus(i);setCopied("")}}
            onClick={()=>{setFocus(i);setSelected(selectCell(cells,selected,i))}}>{c?c.score.toFixed(2):''}</button>
        })}</div>)}
    </div>
    {!scores.length?<p>{live?'Chờ kết quả có Fitness và Turnover.':'Xem trước để đánh giá độ mới và độ đơn giản.'}</p>:
     <p>Thấp {lo.toFixed(2)} <i/> {hi.toFixed(2)} cao · Chọn một hoặc nhiều ô</p>}
    {legacy.length>0&&<div role="note">Thiếu tọa độ · chỉ hiển thị danh sách
      {legacy.map((c,i)=><code key={i}>{(c.item??c.details??c).expression??[c.details?.selection??c.selection,c.details?.combo??c.combo].join(" · ")}</code>)}</div>}
    {active&&<div className="ev-inspect">
      <b>Ô ({active.cell.join(',')}) · {title} {active.score.toFixed(3)}</b>
      <p>{labelX} {active.raw_axes?.[0]} [{range(x,focus%8)}] · {labelY} {active.raw_axes?.[1]} [{range(y,Math.floor(focus/8))}]</p>
      {adaptive?<><code>Selection · {active.details.selection}</code><code>Combo · {active.details.combo}</code>
        <p>Fitness {active.details.fitness?.toFixed(3)} · Turnover {((active.details.turnover??0)*100).toFixed(1)}%</p></>:<code>{active.details.expression}</code>}
      <small>#{active.trial_id} · {active.source} · {active.details.method??active.details.mutation} · {Object.entries(active.details.settings??{}).map(([k,v])=>k+' '+v).join(' · ')}</small>
      <details><summary>Lịch sử thay thế ({changes.length})</summary>
        {changes.map(({before,after},i)=><p key={i}>#{before.trial_id} {before.score} → #{after.trial_id} {after.score}<code>{before.details.expression}</code></p>)}
        {!changes.length&&<p>Đại diện đầu tiên. Khi bằng điểm, giữ bản đến trước.</p>}
      </details>
      <div className="ev-actions"><button onClick={async()=>{try{await navigator.clipboard.writeText(active.details.expression);setCopied("Đã sao chép")}catch{setCopied("Hãy chọn và sao chép công thức")}}}>{copied||"Sao chép"}</button>
        {!adaptive&&onDraft&&<button className="ev-primary" disabled={!selected.length} onClick={()=>onDraft(draftOf(cells,selected,map!.run_id))}>Tạo bản nháp ({selected.length})</button>}</div>
    </div>}
  </section>
}
