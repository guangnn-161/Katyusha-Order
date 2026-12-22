export type Entry = {
  cell:[number,number];raw_axes:[number,number];score:number;trial_id:number;source:string;
  details:{expression:string;selection?:string;combo?:string;fitness?:number;turnover?:number;method?:string;settings?:Record<string,unknown>;generation?:number;mutation?:string};
}
export type Draft = {parent_run_id:number|string;expressions:string[];source:number[]}
export function layout(rows:unknown[]): {cells:(Entry|null)[];legacy:Record<string,any>[]}
export function selectCell(cells:(Entry|null)[],selection:number[],i:number):number[]
export function draftOf(cells:(Entry|null)[],selection:number[],id:string|number):Draft
