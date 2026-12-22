export type Market = { region: string; universe: string; delay: number; instrument: string }
export type Hypothesis = { idea: string; fields: string[]; sign?: '+' | '-'; horizon?: number;
  mechanism?: string; transformation?: string }
export type Source = {
  kind: 'DATA' | 'STRATEGY' | 'ALPHA_LAB' | 'TEMPLATE' | 'AUTOPILOT' | 'LIBRARY'
  method?: 'SAVED' | 'LOCAL' | 'EXTERNAL' | 'RUNNER'
  fields?: string[]; datasets?: string[]; expressions?: string[]; hypotheses?: Hypothesis[]
  template?: string; seed?: number; saved_ref?: string
}
export type ScopedSource = Source & Omit<Market, 'region'>
export type Plan = { catalog_version: string; sources: ScopedSource[]; datasets?: string[]; pyramid?: string | null;
  limit?: number; per_field?: number; per_template?: number; per_family?: number; clear?: boolean }
export type Handoff = { campaignSource: ScopedSource; account: string; region: string }
export type PendingWrite = { signature: string; requestId: string }
export function campaignTransfer(scope: Market, source: Source, account?: string): {href: string; state: Handoff} | null
export function mergeTransfers(previous: ScopedSource[], source?: ScopedSource | null): ScopedSource[]
export function sourceEdit<T extends { preview: unknown }>(before: T, proposal: Plan | null): T & { proposal: Plan | null }
export function sourceWrite(previous: PendingWrite | null, payload: unknown, makeId: () => string): PendingWrite
