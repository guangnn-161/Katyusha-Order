export type Study = {optimizer_id:number;job_id:string;status?:string}
export type DraftOptions = {decays:string;truncations:string;budget:string;random_seed:string;max_turnover:string;max_corr:string;test_period:string}
export function superKey(owner:string,name:string):string
export function restoreStudy(saved:Study|null,runs:Study[]):Study|null
export function adaptiveRequest(draft:DraftOptions): null | {
  decays:number[];truncations:number[];budget:number;random_seed:number;max_turnover:number;max_corr:number;test_period:string
}
