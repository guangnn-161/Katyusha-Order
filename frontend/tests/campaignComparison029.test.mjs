
import assert from 'node:assert/strict'
import test from 'node:test'
import { viewComparison } from '../src/features/ops_center/campaigns/comparisonModel.mjs'

test('shows fractional credits and does not invent a rate or independent Final', () => {
  const report = viewComparison({ label: 'EXPLORATORY', comparison_available: false,
    physical_received: 70, shared_received: 10, arms: {A: {fresh_credit: 35, pass_credit: .5, pass_per_40: 4/7},
      B: {fresh_credit: 0, pass_credit: 0, pass_per_40: null}}, final: {secret: 42}, delta: .56 })
  assert.equal(report.arms.A.fresh_credit, 35)
  assert.equal(report.arms.A.pass_per_40, 4/7)
  assert.equal(report.arms.B.pass_per_40, null)
  assert.equal(report.final, null)
  assert.equal(report.delta, null)
})
