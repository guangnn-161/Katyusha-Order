
export type CampaignSelect = Partial<Record<'campaign' | 'region' | 'arm' | 'lab' | 'round' | 'family' |
  'status' | 'node' | 'job' | 'candidate' | 'draft' | 'version' | 'audit', string>>

export function localCampaignPath(path: string): boolean
export function scopeIssue(reason?: string): { action: 'sync' | 'login' | 'regions'; message: string } | null
export function campaignQuery(raw: string | URLSearchParams): CampaignSelect
export function campaignSearch(raw: string | URLSearchParams): string
export function mergeObserver<T extends {scope_key: string; mode: string; watermark: number; events: {cursor: number}[]}>(
  before: T | null, reply: T, scopeKey: string): T | null
export function observerStale(now: number, lastSuccess: number | null): boolean
