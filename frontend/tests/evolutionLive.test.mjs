import test from 'node:test'
import assert from 'node:assert/strict'
import {liveStatus, launchBlock, secondsRemaining} from '../src/features/evolve/liveModel.mjs'

test('Evolution distinguishes explicit server decisions, auth and missing responses', () => {
  assert.equal(liveStatus({live_enabled:true,runs:[]}), 'enabled')
  assert.equal(liveStatus({live_enabled:false,runs:[]}), 'disabled')
  assert.equal(liveStatus({httpStatus:401,error:'Unauthorized'}), 'unauthorized')
  for (const response of [null, {}, {error:'network'}, {live_enabled:'true',runs:[]}]) {
    assert.equal(liveStatus(response), 'error')
  }
})

test('only a fresh sealed offer matching the current form can launch', () => {
  const offer = {formKey:'a', expires_at:1000, preview_id:'p', digest:'d'}
  assert.equal(secondsRemaining(offer, 999001), 1)
  assert.equal(launchBlock('enabled',offer,'a',999001), '')
  for (const flag of ['loading','disabled','unauthorized','error']) {
    assert.ok(launchBlock(flag,offer,'a',999001))
  }
  assert.ok(launchBlock('enabled',offer,'b',999001))
  assert.ok(launchBlock('enabled',offer,'a',1000000))
  assert.ok(launchBlock('enabled',{...offer,digest:''},'a',999001))
  assert.ok(launchBlock('enabled',{...offer,expires_at:null},'a',999001))
})
