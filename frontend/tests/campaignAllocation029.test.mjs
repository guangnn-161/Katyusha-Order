import assert from 'node:assert/strict'
import test from 'node:test'
import { allocationLink, allocationRows } from '../src/features/ops_center/campaigns/allocationModel.mjs'
import { campaignQuery } from '../src/features/ops_center/campaigns/observerModel.mjs'

test('allocation links retain the campaign and frozen round', () => {
  const campaign = 'd402b043-de1d-4c51-96c2-f6a90187e491'
  const link = allocationLink(campaign, 'TWN', 2)
  assert.deepEqual(campaignQuery(link.split('?')[1]), {
    campaign, region: 'TWN', round: '2', node: 'allocation',
  })
})

test('unknown evidence stays unknown and an assessed zero stays zero', () => {
  const rows = allocationRows({grants: [
    {direction: 0, total: 0, passed: 0, explore: 2, exploit: 0},
    {direction: 1, total: 4, passed: 0, explore: 0, exploit: 6},
  ]})
  assert.deepEqual(rows.map(row => row.score), [null, [0,4]])
  assert.deepEqual(rows.map(row => row.granted), [2,6])
  assert.deepEqual(allocationRows({grants: []}), [])
})
