
export function viewComparison<T extends {
  label: string; comparison_available: boolean; final: unknown; delta: number | null
}>(report: T): T
