
import assert from 'node:assert/strict'
import test from 'node:test'
import { campaignQuery, campaignSearch, localCampaignPath, mergeObserver, observerStale, scopeIssue } from
  '../src/features/ops_center/campaigns/observerModel.mjs'

const campaign = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const job = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

test('campaign scope separates session, grant, permission and missing campaign errors', () => {
  assert.equal(scopeIssue('SESSION_EXPIRED').action, 'login')
  assert.equal(scopeIssue('PROFILE_MISSING').action, 'login')
  assert.equal(scopeIssue('SNAPSHOT_MISSING').action, 'sync')
  assert.equal(scopeIssue('ACCOUNT_CHANGED').action, 'sync')
  assert.equal(scopeIssue('SESSION_CHANGED').action, 'login')
  assert.equal(scopeIssue('SCOPE_UNAVAILABLE').action, 'regions')
  assert.equal(scopeIssue('NOT_FOUND'), null)
  assert.equal(scopeIssue('__proto__'), null)
})

test('observer query retains its own filters and drops unknown or unscoped values', () => {
  assert.equal(campaignSearch('?campaign=' + campaign + '&job=' + job + '&region=TWN&node=ladder&token=hidden'),
    'campaign=' + campaign + '&region=TWN&node=ladder&job=' + job)
  assert.equal(campaignQuery('?job=' + job).job, undefined)
  assert.equal(campaignQuery('?campaign=' + campaign + '&round=-1').round, undefined)
  assert.equal(localCampaignPath('/ops-center/campaigns'), true)
  assert.equal(localCampaignPath('/ops-center/jobs'), false)
})

test('polling merges event pages, resets on a gap and rejects old-scope replies', () => {
  const first = { scope_key: 'first', bookmark: 'b1', events: [{cursor: 2}], mode: 'FULL' }
  assert.deepEqual(mergeObserver(first, { ...first, mode: 'DELTA', events: [{cursor: 3}, {cursor: 2}] }, 'first')
    .events.map(item => item.cursor), [2, 3])
  assert.deepEqual(mergeObserver(first, { ...first, mode: 'RESET', events: [{cursor: 4}] }, 'first').events, [{cursor: 4}])
  assert.equal(mergeObserver(first, {...first, scope_key: 'second'}, 'first'), null)
  assert.equal(observerStale(6000, 1000), true)
  assert.equal(observerStale(5999, 1000), false)
})
