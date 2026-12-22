export type LiveStatus = 'loading' | 'enabled' | 'disabled' | 'unauthorized' | 'error'
export function liveStatus(response: unknown): LiveStatus
export const statusText: Record<LiveStatus, string>
export function secondsRemaining(offer: unknown, now: number): number
export function launchBlock(status: LiveStatus, offer: unknown, formKey: string, now: number): string
