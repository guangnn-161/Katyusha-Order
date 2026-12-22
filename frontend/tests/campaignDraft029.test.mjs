import assert from 'node:assert/strict'
import test from 'node:test'
import { reviseDraft, canStart } from '../src/features/ops_center/campaigns/draftModel.mjs'

test('editing invalidates preview but returning to form preserves choices', () => {
  const state = { profile: 'twn', pool: 'pool', budget: 11, mode: 'SINGLE', preview: { digest: 'old' } }
  assert.equal(reviseDraft(state, {}).profile, 'twn')
  const edited = reviseDraft(state, { budget: 12 })
  assert.equal(edited.preview, null)
  assert.equal(edited.pool, 'pool')
})
test('start binds mode, sources, and authorization to the current preview', () => {
  const state = { mode: 'SINGLE', profile: 'twn', pool: 'pool', preview: { digest: 'valid', blocked: [] } }
  assert.equal(canStart(state, true), true)
  for (const item of [{...state, mode:'AB'}, {...state, pool:''}, {...state, preview:{digest:'x',blocked:['EMPTY']}}]) {
    assert.equal(canStart(item, true), false)
  }
  assert.equal(canStart(state, false), false)
})
