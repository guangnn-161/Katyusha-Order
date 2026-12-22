export interface PreviewCheck { digest: string; blocked: string[] }
export function reviseDraft<T extends { preview: PreviewCheck | null }>(form: T, changes: Partial<T>): T
export function canStart(form: { mode: string; profile: string; pool: string; preview: PreviewCheck | null }, offlineAvailable: boolean): boolean
