export type EvidenceReport = {
  warning: boolean;
  message: string;
  unresolved: {alpha_id:string; checks:string[]}[];
};
export function checkState(test: unknown): string;
export function checkSummary(tests: unknown[]): Record<string,number>;
export function incompleteEvidence(evidence: unknown): boolean;
export function evidenceReport(result: unknown, expected: number): EvidenceReport;
