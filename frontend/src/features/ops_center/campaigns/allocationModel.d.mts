export type AllocationInput = {
  direction: number; kind?: string; hypothesis?: string; signal?: string; reserve?: boolean;
  passed?: number; total?: number; capacity?: number; sample_count?: number; families?: string[]; reasons?: string[];
}
export type AllocationGrant = { direction: number; explore: number; exploit: number; grant_reasons?: string[] }
export function allocationLink(campaign: string, region: string, round: number): string
export function allocationRows(snapshot: { grants: AllocationGrant[]; directions?: AllocationInput[] }):
  (AllocationGrant & AllocationInput & { score: [number, number] | null; granted: number })[]
