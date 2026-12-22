import assert from 'node:assert/strict'
import test from 'node:test'

import { campaignTransfer, mergeTransfers, sourceEdit, sourceWrite } from '../src/features/ops_center/campaigns/sourceModel.mjs'

const scope = { region:'TWN', universe:'TOP500', delay:1, instrument:'EQUITY' }
const alpha = { kind:'ALPHA_LAB', expressions:['rank(close)'], ...scope }

test('carries proposals across the route without sending them in the URL', () => {
  const result = campaignTransfer(scope, alpha)
  assert.equal(result.href, '/ops-center/campaigns?region=TWN')
  assert.deepEqual(result.state.campaignSource.expressions, ['rank(close)'])
  assert.equal(campaignTransfer(scope, {kind:'UNKNOWN'}), null)
})

test('retains old sources and rejects unapproved external transfers', () => {
  assert.deepEqual(mergeTransfers([alpha], alpha), [alpha])
  const saved = { template: null, method: 'SAVED', fields: [], hypotheses: [], ...alpha }
  assert.deepEqual(mergeTransfers([saved], alpha), [saved])
  assert.deepEqual(mergeTransfers([alpha], { ...alpha, kind:'TEMPLATE' }).map(x=>x.kind), ['ALPHA_LAB','TEMPLATE'])
  assert.equal(campaignTransfer(scope, { ...alpha, method:'EXTERNAL' }), null)
})

test('edits invalidate preview and retries retain the exact request identity', () => {
  const proposal = { sources:[alpha], catalog_version:'v1' }
  const before = { preview:'old', proposal:null }
  assert.equal(sourceEdit(before, proposal).preview, null)
  const first = sourceWrite(null, proposal, ()=>'one')
  assert.deepEqual(sourceWrite(first, proposal, ()=>'two'), first)
  assert.equal(sourceWrite(first, {...proposal,catalog_version:'v2'}, ()=>'two').requestId, 'two')
})
