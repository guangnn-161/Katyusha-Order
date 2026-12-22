import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  RESCUE_TUNER_TABS, buildRescueTunerPath, parseRescueTunerLink, resolveRescueTunerTab,
  buildHistoryBookmarkParams, buildHistoryExportUrl, buildHistoryQueryParams, normalizeHistoryFilters,
  recoverHistoryBookmark, resetHistoryBookmark, resetRescueScope, confirmationIssues, describeRescueStatus,
  executionAvailability, isPreflightEligible, isRetryableItem, isUnexpired, isValidRationale, verifiedRescueLink,
} from '../src/features/rescue_tuner/rescueTunerModel.mjs'

const feature = file => readFileSync(new URL('../src/features/rescue_tuner/' + file, import.meta.url), 'utf8')
const filters = {
  region: 'USA', event_type: 'CONFIRMED', status: 'CONFIRMED',
  from: '2026-01-01T00:00:00.000000Z', to: '2026-02-01T00:00:00.000000Z',
}
const rawFilters = { ...filters, region: ' usa ', status: 'confirmed', from: '2026-01-01T00:00:00Z' }
const cursor = Buffer.from('page two').toString('base64url')
const watermark = Buffer.from('frozen cutoff').toString('base64url')
const tokens = { cursor, watermark }
const emptyTokens = { cursor: null, watermark: null }
const tabs = ['clinic', 'combo', 'settings', 'robustness', 'history']

test('all deep links reload with the bookmark and the base and unknown routes default to Clinic', () => {
  assert.deepEqual(RESCUE_TUNER_TABS.map(({ id }) => id), tabs)
  const search = buildHistoryBookmarkParams(rawFilters, 25, cursor, watermark)
  for (const tab of tabs) {
    const expected = { tab, filters, limit: 25, ...tokens, stale: false }
    assert.deepEqual(parseRescueTunerLink('/rescue-tuner/' + tab, search), expected)
    const href = new URL(buildRescueTunerPath(tab, search), 'https://example.test')
    assert.deepEqual(parseRescueTunerLink(href.pathname, href.search), expected)
  }
  assert.equal(buildRescueTunerPath('clinic'), '/rescue-tuner')
  for (const segment of [undefined, '', null, 'unknown']) assert.equal(resolveRescueTunerTab(segment), 'clinic')
  assert.equal(parseRescueTunerLink('/rescue-tuner').tab, 'clinic')
})

test('account, region and verification changes clear all scoped state and bookmarks', () => {
  const scope = { account: 'a', region: 'USA', verified: true }
  const previous = {
    scope, filters, ...tokens, drafts: { a: 1 }, confirmations: { a: 1 }, cachedResponses: { a: 1 },
  }
  assert.equal(resetRescueScope(previous, { ...scope, region: ' usa ' }), previous)
  for (const next of [
    { ...scope, account: 'b' }, { ...scope, region: 'EUR' }, { ...scope, verified: false },
  ]) {
    assert.deepEqual(resetRescueScope(previous, next), {
      scope: next, filters: normalizeHistoryFilters({ region: next.region }), ...emptyTokens,
      drafts: {}, confirmations: {}, cachedResponses: {},
    })
  }
  assert.deepEqual(resetHistoryBookmark(previous, rawFilters), tokens)
  for (const key of Object.keys(filters)) {
    assert.deepEqual(resetHistoryBookmark(previous, { ...filters, [key]: '' }), emptyTokens, key)
  }
})

test('malformed, expired, mismatched and cross-scope bookmarks return to the same filtered first page', () => {
  const path = '/rescue-tuner/robustness'
  const first = path + '?' + buildHistoryQueryParams(filters, 25)
  const bookmark = parseRescueTunerLink(path, buildHistoryBookmarkParams(filters, 25, cursor, watermark))
  assert.equal(recoverHistoryBookmark(bookmark, watermark), null)
  assert.equal(recoverHistoryBookmark(bookmark, null, 503), null)
  assert.equal(recoverHistoryBookmark(bookmark, null, 400), first)
  assert.equal(recoverHistoryBookmark(bookmark, 'different'), first)
  for (const bad of ['cursor=bad%2Ftoken', 'cursor=AB', 'watermark=' + watermark, 'cursor=YQ&cursor=YQ']) {
    assert.equal(recoverHistoryBookmark(parseRescueTunerLink(path, first.split('?')[1] + '&' + bad)), first)
  }
})

test('CSV and JSON use exactly the paged filters and watermark and exclude cursor and limit', () => {
  const { cursor: sentCursor, limit, ...pageFilters } = Object.fromEntries(buildHistoryQueryParams(rawFilters, 25, cursor))
  assert.equal(sentCursor, cursor)
  assert.equal(limit, '25')
  assert.deepEqual(pageFilters, filters)
  assert.equal(normalizeHistoryFilters({ from: '2026-02-30T00:00:00Z', status: 'invalid' }).from, '')
  for (const format of ['csv', 'json']) {
    const href = new URL(buildHistoryExportUrl(format, rawFilters, watermark), 'https://example.test')
    assert.equal(href.pathname, '/api/rescue-tuner/exports/history')
    assert.deepEqual(Object.fromEntries(href.searchParams), { ...pageFilters, format, watermark })
    assert.equal(buildHistoryExportUrl(format, rawFilters, 'bad/token'), null)
    assert.equal(buildHistoryExportUrl(format, {}, watermark), null)
  }
  assert.equal(buildHistoryExportUrl('xml', filters, watermark), null)
})

test('confirmation binds exact warnings, allowed operation and budget including spent sends', () => {
  const preview = {
    can_confirm: true, mode: 'BRUTE_FORCE', allowed_operations: ['SIMULATE', 'POLL_RECEIPT'],
    send_cap: 8, required_new_sends: 4, warnings: [{ id: 'W1' }, { id: 'W2' }],
  }
  const warnings = ['W2', 'W1']
  assert.deepEqual(confirmationIssues(preview, 6, warnings, 2), [])
  for (const bad of [[], ['W1'], ['W1', 'W2', 'W2'], ['W1', 'other']]) {
    assert.ok(confirmationIssues(preview, 6, bad, 2).length)
  }
  for (const cap of [NaN, -1, 5, 9, 7.5]) assert.ok(confirmationIssues(preview, cap, warnings, 2).length)
  assert.ok(confirmationIssues({ ...preview, can_confirm: false }, 6, warnings, 2).length)
  assert.ok(confirmationIssues({ ...preview, allowed_operations: [] }, 6, [], 2).length)
  assert.deepEqual(confirmationIssues({ ...preview, mode: 'TPE', required_new_sends: null }, 3, warnings, 2), [])
  assert.deepEqual(confirmationIssues({ ...preview, allowed_operations: ['POLL_RECEIPT'] }, 2, [], 2), [])
  assert.equal(isPreflightEligible({ eligible: true, status: 'WARN', blocking_checks_complete: true }), true)
  assert.equal(isPreflightEligible({ eligible: true, status: 'WARN', blocking_checks_complete: false }), false)
})

test('rationales count Unicode code points outside whitespace at the 14/15 boundary', () => {
  const fourteen = 'ặ'.repeat(13) + '𐐀'
  assert.equal(isValidRationale('\u00a0' + fourteen + '\u2003\n'), false)
  assert.equal(isValidRationale(fourteen + '\u2003🧪'), true)
  assert.equal(isValidRationale(' '.repeat(30)), false)
})

test('execution actions reflect known attempts, outstanding receipts, expiry and cap', () => {
  for (const state of ['FAILED', 'CANCELLED']) {
    assert.equal(isRetryableItem(state, [{ state: 'SENT' }, { state }]), true)
    assert.equal(isRetryableItem(state, [{ state }, { state: 'NEEDS_RECONCILE' }]), false)
    assert.equal(isRetryableItem(state, []), false)
  }
  for (const state of ['COMPLETED', 'PENDING', 'SENT', 'RESERVED', 'NEEDS_RECONCILE']) {
    assert.equal(isRetryableItem(state, [{ state }]), false)
  }
  const expires_at = '2026-02-01T00:00:00Z'
  const cutoff = Date.parse(expires_at)
  const subject = {
    status: 'CONFIRMED', confirmation: { expires_at, allowed_operations: ['SIMULATE', 'POLL_RECEIPT'] },
    progress: { PENDING: 1, RESERVED: 0, SENT: 0, NEEDS_RECONCILE: 0 }, budget: { remaining: 1 },
  }
  const available = (patch, reuse = false, now = cutoff - 1) => executionAvailability({ ...subject, ...patch }, reuse, now)
  assert.equal(isUnexpired(expires_at, cutoff - 1), true)
  assert.equal(isUnexpired(expires_at, cutoff), false)
  assert.equal(available({}).next, true)
  assert.equal(available({}).retry, true)
  assert.equal(available({ step: { status: 'RUNNING' } }).retry, false)
  assert.equal(available({ status: 'SEALED' }).close, false)
  const unresolved = available({ progress: { ...subject.progress, SENT: 1 } })
  assert.deepEqual([unresolved.next, unresolved.retry, unresolved.reconcile, unresolved.close], [false, false, true, false])
  assert.equal(available({ budget: { remaining: 0 } }).retry, false)
  assert.equal(available({ budget: { remaining: 0 } }, true).next, true)
  assert.equal(available({}, false, cutoff).next, false)
  for (const [status, tone] of [['PASS', 'ok'], ['FAIL', 'error'], ['INCOMPLETE', 'warn']]) {
    assert.equal(describeRescueStatus(status).tone, tone)
  }
})

test('verified links reject off-origin and mismatched destinations', () => {
  const dossier = '/results?source=all&alpha=A%2B%26B'
  assert.equal(verifiedRescueLink(dossier, 'dossier', 'A+&B'), dossier)
  assert.equal(verifiedRescueLink(dossier, 'dossier', 'other'), null)
  assert.equal(verifiedRescueLink(dossier, 'dossier', null), null)
  for (const invalid of [
    'https://example.test' + dossier, '//example.test' + dossier, dossier + '&alpha=C', dossier + '#x',
    '/results?source=all&alpha=%FF', '/results?source=all&alpha=%00', '/other?source=all&alpha=A',
  ]) assert.equal(verifiedRescueLink(invalid, 'dossier'), null)
  for (const [kind, ui, api] of [
    ['staging', '/submission-hub', '/api/submission-hub/staging/'],
    ['preflight', '/quality-guards', '/api/quality-guards/preflight/'],
  ]) {
    const id = '2ee25a7e-3a3e-4994-81d7-69a01b66837e'
    assert.equal(verifiedRescueLink(ui, kind), ui)
    assert.equal(verifiedRescueLink(api + id, kind), ui)
    assert.equal(verifiedRescueLink(api + '-'.repeat(36), kind), null)
    assert.equal(verifiedRescueLink(api + id + '?other=true', kind), null)
    assert.equal(verifiedRescueLink('//example.test' + ui, kind), null)
  }
})

test('Analyse routing and accessible shell wire four views and a single shared history', () => {
  const app = readFileSync(new URL('../src/app/App.tsx', import.meta.url), 'utf8')
  const shell = feature('RescueComboTuner.tsx')
  for (const pattern of [
    /lazy\(\(\) => import\("\.\.\/features\/rescue_tuner\/RescueComboTuner"\)\)/,
    /"\/rescue-tuner": RescueComboTuner/, /path="\/rescue-tuner\/:tab\?"/,
    /isRescueTunerPath\(pathname\)/, /previousAccount\.current !== account/,
  ]) assert.match(app, pattern)
  for (const pattern of [
    /export default function RescueComboTuner/, /role="tablist"/, /role="tab"/, /aria-selected=/,
    /aria-controls=/, /aria-labelledby=/, /rescueScopeKey\(/, /useSession\(/, /useMarketContext\(/,
    /useRescueQuery<Policy>/, /resolveRescueTunerTab\(/,
  ]) assert.match(shell, pattern)
  for (const key of ['ArrowLeft', 'ArrowRight', 'Home', 'End']) assert.ok(shell.includes(key))
  for (const view of ['ClinicView', 'ComboView', 'SettingsTunerView', 'RobustnessView']) {
    assert.match(shell, new RegExp(view))
    assert.match(feature(view + '.tsx'), /<h2>/)
  }
  assert.equal(shell.match(/<HistoryPanel\b/g)?.length, 1)
})

test('Clinic opens saved evidence and only scans on request; Combo exposes veto evidence', () => {
  const clinic = feature('ClinicView.tsx')
  const combo = feature('ComboView.tsx')
  assert.match(clinic, /void readRecentScans\(scope.region\)/)
  assert.match(clinic, /getRescue<Scan>/)
  assert.match(clinic, /const saved = await scanScope\(scope, includeLow\)/)
  assert.match(clinic, /onClick=\{\(\) => void rescan\(\)\}/)
  assert.match(combo, /vetoThreshold = '0\.70'/)
  assert.match(combo, /child\.comparators\.map/)
  assert.match(combo, /isPreflightEligible\(child\.preflight\)/)
})

test('both lifecycle views expose preview, approval, manual steps, retry, progress and closure', () => {
  const shared = feature('RescueTunerShared.tsx')
  for (const file of ['SettingsTunerView.tsx', 'RobustnessView.tsx']) {
    const source = feature(file)
    for (const token of ['FrozenExpression', 'PreviewCost', '<Approval', '<ExecutionControls',
      '<ExecutionProgress', 'isRetryableItem', 'Close', '/confirm', '/close', '/run-step']) {
      assert.ok(source.includes(token), file + ' ' + token)
    }
    assert.doesNotMatch(source, /useEffect\(/)
    assert.doesNotMatch(source, /\.at\(/)
  }
  for (const pattern of [
    /<pre className="rt-expression">\{plan\.expression\}<\/pre>/, /warning\.id/,
    /onClick=\{\(\) => onConfirm\(parsedCap, warnings\)\}/,
    /onClick=\{\(\) => onStep\('NEXT'\)\}/, /onClick=\{\(\) => onStep\('RECONCILE'\)\}/,
    /Object\.entries\(subject\.progress\)/,
  ]) assert.match(shared, pattern)
  const settings = feature('SettingsTunerView.tsx')
  for (const token of ['TURNOVER_RESCUE_PRESET', 'BRUTE_FORCE', 'TPE', 'field_metadata', 'contexts', 'ranking', '/retry-failed']) {
    assert.ok(settings.includes(token), token)
  }
  const robustness = feature('RobustnessView.tsx')
  for (const token of ['isValidRationale', 'token_start', 'batch_limit', '8', 'variants', 'rules',
    'verdict', '30', 'expires_at', 'valid_for_handoff', 'STAGING_REVIEW']) assert.ok(robustness.includes(token), token)
})

test('History preserves its frozen snapshot and offers scoped CAS/replay and verified links', () => {
  const history = feature('HistoryPanel.tsx')
  for (const pattern of [
    /recoverHistoryBookmark\(/, /buildHistoryQueryParams\(filters, limit, cursor\)/, /buildHistoryBookmarkParams\(/,
    /buildHistoryExportUrl\(format, filters, watermark\)/, /download\('csv'\)/, /download\('json'\)/,
    /<VerifiedLinks links=\{event\} alphaId=\{event\.alpha_id\}/, /command\(scope, 1\)/,
    /\/corrections/, /repeat=\{action\.repeat\}/,
  ]) assert.match(history, pattern)
  assert.match(feature('RescueTunerShared.tsx'), /replay\.current\?\.id \?\? crypto\.randomUUID\(\)/)
  for (const label of ['Chi tiết alpha', 'Staging', 'Preflight']) assert.ok(feature('RescueTunerShared.tsx').includes(label))
  for (const file of ['RescueComboTuner.tsx', 'HistoryPanel.tsx', 'ClinicView.tsx', 'ComboView.tsx',
    'SettingsTunerView.tsx', 'RobustnessView.tsx']) assert.doesNotMatch(feature(file), /dangerouslySetInnerHTML/)
})
