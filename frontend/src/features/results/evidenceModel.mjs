export function checkState(test) {
  const value = String(test?.result || test?.status || "").toUpperCase();
  if (value === "WARN") return "WARNING";
  return ["PASS", "FAIL", "WARNING", "ERROR"].includes(value) ? value : "PENDING";
}

export function checkSummary(tests) {
  const counts = { PASS: 0, FAIL: 0, WARNING: 0, PENDING: 0, ERROR: 0 };
  for (const test of tests) counts[checkState(test)]++;
  return counts;
}

export function incompleteEvidence(ev) {
  const latest = ev?.latest_attempt;
  if (latest && (latest.self !== "MEASURED" || latest.production !== "MEASURED")) return true;
  if (ev?.self?.error || ev?.production?.error) return true;
  return !ev?.submission_tests?.length ||
    ev.submission_tests.some(test => ["PENDING", "ERROR"].includes(checkState(test)));
}

export function evidenceReport(result, expected) {
  const summary = result?.summary;
  if (!summary || !summary.checks || !Array.isArray(summary.unresolved) || result.count !== expected) {
    return { warning: true, message: "The evidence job ended without a complete check summary.", unresolved: [] };
  }
  const { complete, checks, unresolved, failed_alphas } = summary;
  const counts = Object.entries(checks).map(([name, count]) => count + " " + name).join(" · ");
  return {
    warning: complete !== expected || !!(checks.ERROR || checks.FAIL || checks.WARNING || checks.PENDING || unresolved.length),
    message: complete + "/" + expected + " alphas fully checked · " + failed_alphas + " with failures · " + counts,
    unresolved,
  };
}
