
export function viewComparison(report) {
  const comparable = report.label === 'MATCHED_PILOT' && report.comparison_available === true
  return { ...report, final: comparable ? report.final ?? null : null, delta: comparable ? report.delta ?? null : null }
}
