/** Tiny dependency-free runtime guards for data crossing HTTP/SSE boundaries. */
export const isRecord=(x:unknown):x is Record<string,unknown>=>typeof x==="object"&&x!==null&&!Array.isArray(x);
export const isString=(x:unknown):x is string=>typeof x==="string";
export const isNumber=(x:unknown):x is number=>typeof x==="number"&&Number.isFinite(x);
export const isArray=<T>(x:unknown,guard:(v:unknown)=>v is T):x is T[]=>Array.isArray(x)&&x.every(guard);

export interface RuntimeJob { id:string;kind:string;status:string;message?:string;total?:number;done?:number;trace_id?:string }
export function isRuntimeJob(x:unknown):x is RuntimeJob{
  return isRecord(x)&&isString(x.id)&&isString(x.kind)&&isString(x.status)&&
    (x.message===undefined||isString(x.message))&&(x.total===undefined||isNumber(x.total))&&(x.done===undefined||isNumber(x.done));
}
export function readJobs(x:unknown):RuntimeJob[]{
  if(!isRecord(x)||!Array.isArray(x.jobs))return [];
  return x.jobs.filter(isRuntimeJob);
}
