import { test } from "node:test";
import assert from "node:assert/strict";
import { checkSummary, incompleteEvidence, evidenceReport } from "../src/features/results/evidenceModel.mjs";

test("partial job keeps error, pending, warning and failed gates distinct", () => {
  const tests = ["PASS", "FAIL", "WARNING", "PENDING", "ERROR"].map(result => ({ result }));
  const checks = checkSummary(tests);
  assert.deepEqual(checks, { PASS: 1, FAIL: 1, WARNING: 1, PENDING: 1, ERROR: 1 });
  const unresolved = [{ alpha_id: "Alpha1", checks: ["SELF_CORRELATION ERROR"] }];
  const result = { count: 2, summary: { complete: 1, checks, failed_alphas: 1, unresolved } };
  assert.deepEqual(evidenceReport(result, 2).unresolved, unresolved);
  assert.equal(evidenceReport(result, 2).warning, true);
  assert.equal(evidenceReport({}, 2).warning, true);
  assert.equal(incompleteEvidence({ submission_tests: [tests[4]] }), true);
  assert.equal(incompleteEvidence({ submission_tests: [tests[2]] }), false);
  assert.equal(incompleteEvidence({ submission_tests: [tests[0]],
    latest_attempt: { self: "ERROR", production: "MEASURED" } }), true);
});
