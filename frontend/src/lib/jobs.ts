import { useEffect, useRef, useState } from "react";
import { api } from "./api";

export interface AceJob {
  id:string; trace_id?:string; kind:string; status:string; message?:string;
  total?:number; done?:number; result?:any; error?:string|null; created?:number;
}
export const terminal=(s?:string)=>["done","error","failed","cancelled","interrupted"].includes(String(s||""));

export async function getJob(id:string){ return api.get<AceJob>(`/meta/jobs/${id}`); }
export async function cancelJob(id:string){ return api.post<{cancelled:boolean}>(`/meta/jobs/${id}/cancel`); }

/** SSE-first waiter. EventSource wakes an immediate canonical job read; polling is a fallback
 * for browsers/proxies that suppress local SSE. */
export function waitForJob(id:string,{onUpdate,interval=5000,signal,stopOnLookupError=false}:{onUpdate?:(j:AceJob)=>void;interval?:number;signal?:AbortSignal;stopOnLookupError?:boolean}={}):Promise<AceJob>{
  return new Promise((resolve,reject)=>{
    let closed=false,timer:number|undefined,es:EventSource|null=null;
    const close=()=>{closed=true;if(timer)window.clearInterval(timer);es?.close();signal?.removeEventListener("abort",abort)};
    const abort=()=>{close();reject(new DOMException("Aborted","AbortError"))}; signal?.addEventListener("abort",abort);
    const read=async()=>{
      if(closed)return;
      const j=await getJob(id);
      if(closed)return;
      if(j.error&&!j.status){
        if(stopOnLookupError&&[401,403,404].includes(j.httpStatus??0)){
          close();resolve({...j,id,status:"error"});
        }
        return;
      }
      onUpdate?.(j);
      if(terminal(j.status)){close();resolve(j)}
    };
    try{
      es=new EventSource(`/api/experiments/jobs/${encodeURIComponent(id)}/events`);
      es.onmessage=read; es.addEventListener("progress",read); es.addEventListener("done",read); es.addEventListener("error",read);
      es.addEventListener("cancelled",read); es.addEventListener("interrupted",read); es.addEventListener("terminal",read);
    }catch{/* fallback timer below */}
    read();timer=window.setInterval(read,interval);
  });
}

export function useRecentJobs(limit=40){
  const [jobs,setJobs]=useState<AceJob[]>([]);const sources=useRef<Map<string,EventSource>>(new Map());
  const [ready, setReady] = useState(false);
  useEffect(()=>{
    let alive=true;let timer:number;
    const load=async()=>{const d=await api.get<{jobs:AceJob[]}>(`/meta/jobs?limit=${limit}`);if(!alive||d.error)return;const rows=d.jobs||[];setJobs(rows);setReady(true);
      const running=new Set(rows.filter(j=>!terminal(j.status)).map(j=>j.id));
      for(const [id,src] of sources.current)if(!running.has(id)){src.close();sources.current.delete(id)}
      for(const id of running){if(sources.current.has(id))continue;try{const src=new EventSource(`/api/experiments/jobs/${encodeURIComponent(id)}/events`);const wake=()=>load();src.onmessage=wake;["progress","done","error","cancelled","interrupted","terminal"].forEach(e=>src.addEventListener(e,wake));sources.current.set(id,src)}catch{}}
    };
    const wake=()=>load();window.addEventListener("ace-job-started",wake);load();timer=window.setInterval(load,10000);
    return()=>{alive=false;window.clearInterval(timer);window.removeEventListener("ace-job-started",wake);for(const src of sources.current.values())src.close();sources.current.clear()};
  },[limit]);
  return {jobs,ready,refresh:async()=>{const d=await api.get<{jobs:AceJob[]}>(`/meta/jobs?limit=${limit}`);if(!d.error){setJobs(d.jobs||[]);setReady(true)}}};
}
