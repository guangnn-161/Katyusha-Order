import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  HISTORY_EVENT_TYPES,
  HISTORY_STATUSES,
  QUALITY_GUARDS_TABS,
  buildHistoryBookmarkParams,
  buildHistoryExportUrl,
  buildHistoryQueryParams,
  buildQualityGuardsPath,
  describeQualityStatus,
  formatCoverageGap,
  formatEvidenceValue,
  formatSignedMargin,
  hasAsciiDigit,
  isStaleHistoryBookmark,
  isWeakSignalText,
  normalizeBookmark,
  normalizeHistoryFilters,
  normalizeHistoryLimit,
  parseQualityGuardsLink,
  preserveCasDraft,
  qualityRegion,
  resetHistoryScope,
  resolveQualityGuardsTab,
  sanitizeWeakSignalText,
  verifiedDossierUrl,
} from '../src/features/quality_guards/qualityGuardsModel.mjs'

const readFeature = file => readFileSync(new URL('../src/features/quality_guards/' + file, import.meta.url), 'utf8')

test('quality forms follow the active region and require acknowledgment for a local override', () => {
  for (const region of ['TWN', 'HKG', 'TWN']) {
    assert.deepEqual(qualityRegion(region), { market: region, region, mismatch: false })
  }
  const selection = { market: 'TWN', region: 'USA' }
  assert.deepEqual(qualityRegion(' twn ', selection), { market: 'TWN', region: 'USA', mismatch: true })
  assert.deepEqual(qualityRegion('HKG', selection), { market: 'HKG', region: 'HKG', mismatch: false })
  for (const view of ['PreflightView', 'LadderView', 'RadarView']) {
    const source = readFeature(view + '.tsx')
    assert.match(source, /useQualityRegion\(\)/)
    assert.match(source, /<fieldset[\s\S]*<QualityRegionSelect[\s\S]*<\/fieldset>/)
    assert.doesNotMatch(source, /useState\('USA'\)/)
  }
  assert.match(readFeature('QualityGuardsShared.tsx'), /mismatch &&[\s\S]*type="checkbox" required/)
})
const history = readFeature('HistoryPanel.tsx')
const app = readFileSync(new URL('../src/app/App.tsx', import.meta.url), 'utf8')
const tabViews = {
  preflight: 'PreflightView',
  quarantine: 'QuarantineView',
  radar: 'RadarView',
  ladder: 'LadderView',
  failures: 'FailuresView',
}

const filters = {
  region: 'USA', event_type: 'PREFLIGHT_RUN', status: 'WARN', alpha_id: 'Alpha_1',
  from: '2026-01-01T00:00:00Z', to: '2026-02-01T00:00:00Z',
}
const rawFilters = { ...filters, region: ' usa ', alpha_id: ' Alpha_1 ', from: ' ' + filters.from }
const cursor = 'cursor_page-two'
const watermark = 'snapshot_cutoff'
const emptyBookmark = { cursor: null, watermark: null }

test('five direct links resolve, preserve search on tab navigation, and default to Preflight', () => {
  assert.deepEqual(QUALITY_GUARDS_TABS.map(({ id }) => id), Object.keys(tabViews))
  const search = buildHistoryBookmarkParams(filters, 25, cursor, watermark)
  for (const tab of Object.keys(tabViews)) {
    assert.equal(resolveQualityGuardsTab(tab), tab)
    assert.equal(parseQualityGuardsLink('/quality-guards/' + tab, search).tab, tab)
    const path = buildQualityGuardsPath(tab, search)
    const [pathname, query] = path.split('?')
    assert.equal(pathname, tab === 'preflight' ? '/quality-guards' : '/quality-guards/' + tab)
    assert.deepEqual(parseQualityGuardsLink(pathname, query), {
      tab, filters, limit: 25, cursor, watermark, stale: false,
    })
  }
  for (const segment of [undefined, null, '', 'unknown', 3]) {
    assert.equal(resolveQualityGuardsTab(segment), 'preflight')
    assert.equal(buildQualityGuardsPath(segment), '/quality-guards')
  }
  assert.equal(parseQualityGuardsLink('/quality-guards').tab, 'preflight')
  assert.equal(parseQualityGuardsLink('/quality-guards/unknown').tab, 'preflight')
})

test('verdicts, ladder outcomes and radar signals have readable labels and tones', () => {
  for (const [status, label, tone] of [
    ['PASS', 'Đạt', 'ok'], ['WARN', 'Cảnh báo', 'warn'], ['REJECT', 'Bị loại', 'error'],
    ['STRICT_REJECT', 'Chặn theo quy tắc', 'error'], ['QUARANTINED', 'Bị cách ly', 'error'],
    ['FAIL', 'Không đạt', 'error'], ['NOT_EVALUATED', 'Chưa đánh giá', 'muted'],
    ['CONDITION_INACTIVE', 'Điều kiện không áp dụng', 'muted'],
    ['GREEN', 'Tiếp tục nghiên cứu', 'ok'], ['YELLOW', 'Theo dõi', 'warn'],
    ['RED', 'Cân nhắc dừng', 'error'], ['DEAD', 'Tín hiệu dừng', 'error'],
  ]) {
    assert.deepEqual(describeQualityStatus(status), { label: status + ' · ' + label, tone })
  }
  assert.deepEqual(describeQualityStatus(null), { label: 'Thiếu bằng chứng', tone: 'muted' })
  assert.deepEqual(describeQualityStatus('FUTURE_STATUS'), { label: 'FUTURE_STATUS', tone: 'muted' })
  assert.match(readFeature('QualityGuardsShared.tsx'), /data-tone=\{tone\}>\{label\}/)
})

test('missing evidence and coverage gaps stay distinct from observed zero or false', () => {
  for (const value of [null, undefined, '', NaN, Infinity, -Infinity]) {
    assert.equal(formatEvidenceValue(value), 'Thiếu bằng chứng')
    assert.equal(formatEvidenceValue(value, 'Thiếu mẫu'), 'Thiếu bằng chứng · Thiếu mẫu')
  }
  assert.equal(formatEvidenceValue(0, 'Thiếu mẫu'), '0')
  assert.equal(formatEvidenceValue(false), 'false')
  assert.equal(formatEvidenceValue({ count: 0, verified: false }), '{"count":0,"verified":false}')
  const gap = {
    kind: 'operator', symbol: 'custom_rank', span_start: 0, span_end: 11, reason: 'Chưa có chữ ký',
  }
  assert.equal(formatCoverageGap(gap), 'operator · custom_rank [0, 11) · Chưa có chữ ký')
  assert.match(readFeature('PreflightView.tsx'), /formatCoverageGap\(gap\)/)
})

test('ladder margins preserve direction, exact zero and missing values', () => {
  for (const [value, label] of [[0.125, '+0.125'], [-0.125, '-0.125'], [0, '0'], [-0, '0']]) {
    assert.equal(formatSignedMargin(value), label)
  }
  for (const value of [null, undefined, NaN, Infinity, '0.125']) {
    assert.equal(formatSignedMargin(value), 'Thiếu bằng chứng')
  }
  assert.match(readFeature('LadderView.tsx'), /formatSignedMargin\(step\.margin\)/)
})

test('CAS conflict reload updates the expected revision and preserves the typed reason', () => {
  const draft = Object.freeze({ reason: '  Bằng chứng đã được kiểm tra.  ', expected_revision: 3, ttl_hours: 6 })
  assert.deepEqual(preserveCasDraft(draft, 4), { ...draft, expected_revision: 4 })
  assert.deepEqual(preserveCasDraft(draft, 0), { ...draft, expected_revision: 0 })
  for (const revision of [undefined, null, '4', -1, 0.5, Number.MAX_SAFE_INTEGER + 1]) {
    assert.deepEqual(preserveCasDraft(draft, revision), { ...draft, expected_revision: null })
  }
  assert.equal(draft.expected_revision, 3)
  const quarantine = readFeature('QuarantineView.tsx')
  assert.match(quarantine, /error\.status === 409\)\s*\{\s*setConflict\(true\)\s*reload\(\)/)
  assert.match(quarantine, /preserveCasDraft\(\{ reason \}, row\.revision\)/)
  assert.match(quarantine, /value=\{reason\}/)
})

test('weak-signal labels and interpretations render without ASCII digits', () => {
  const prose = '  Sharpe thấp trên mẫu quan sát.  '
  assert.equal(hasAsciiDigit(prose), false)
  assert.equal(isWeakSignalText(prose), true)
  assert.equal(sanitizeWeakSignalText(prose), prose.trim())
  for (const digit of '0123456789') {
    assert.equal(hasAsciiDigit('Bậc ' + digit), true)
    assert.equal(isWeakSignalText('Bậc ' + digit), false)
    assert.equal(sanitizeWeakSignalText('Bậc ' + digit), 'Thiếu diễn giải định tính hợp lệ.')
  }
  for (const input of [null, undefined, '', ' ', 4]) {
    assert.equal(isWeakSignalText(input), false)
    assert.doesNotMatch(sanitizeWeakSignalText(input), /[0-9]/)
  }
  const view = readFeature('FailuresView.tsx')
  const section = view.match(/aria-label="Kênh tín hiệu yếu">([\s\S]*?)<\/section>/)?.[1]
  assert.ok(section)
  assert.doesNotMatch(section.replace(/<\/?h3>/g, '').replace('signals.length > 0', ''), /[0-9]/)
  assert.match(section, /sanitizeWeakSignalText\(weakLabels\[signal\.check_code\]\)/)
  assert.match(section, /sanitizeWeakSignalText\(signal\.interpretation\)/)
})

test('history normalizes the exact same filters across first page, continuation and bookmarks', () => {
  assert.ok(HISTORY_EVENT_TYPES.includes('CORRECTION'))
  assert.ok(HISTORY_STATUSES.includes('NOT_EVALUATED'))
  assert.deepEqual(normalizeHistoryFilters(rawFilters), filters)
  assert.deepEqual(normalizeHistoryFilters({ region: false, status: 'UNKNOWN', event_type: 'unknown' }), {
    region: '', event_type: '', status: '', alpha_id: '', from: '', to: '',
  })
  for (const value of [0, 201, 1.5, '1e2', 'abc', null]) assert.equal(normalizeHistoryLimit(value), 50)
  for (const value of [1, ' 25 ', 200]) assert.equal(normalizeHistoryLimit(value), Number(value))
  for (const value of ['', 'a+b', 'a/b', 'a=', {}, 'a'.repeat(2049)]) assert.equal(normalizeBookmark(value), null)
  assert.equal(normalizeBookmark('a'.repeat(2048)), 'a'.repeat(2048))
  assert.deepEqual(Object.fromEntries(buildHistoryQueryParams(rawFilters, 25)), { ...filters, limit: '25' })
  assert.deepEqual(Object.fromEntries(buildHistoryQueryParams(rawFilters, 25, cursor)), {
    ...filters, limit: '25', cursor,
  })
  assert.deepEqual(Object.fromEntries(buildHistoryBookmarkParams(rawFilters, 25, cursor, watermark)), {
    ...filters, limit: '25', cursor, watermark,
  })
  assert.equal(buildHistoryBookmarkParams(filters, 25, null, watermark).has('watermark'), false)
})

test('scope changes clear both tokens and stale bookmarks restart cleanly', () => {
  const previous = { account: 'account-a', filters, cursor, watermark }
  assert.deepEqual(resetHistoryScope(previous, { account: 'account-a', filters: rawFilters }), { cursor, watermark })
  assert.deepEqual(resetHistoryScope(previous, { ...previous, account: 'account-b' }), emptyBookmark)
  for (const key of Object.keys(filters)) {
    const next = { ...previous, filters: { ...filters, [key]: '' } }
    assert.deepEqual(resetHistoryScope(previous, next), emptyBookmark, key)
  }
  for (const search of ['?cursor=bad%2Fcursor', '?watermark=orphan', '?cursor=valid&watermark=']) {
    assert.equal(isStaleHistoryBookmark(parseQualityGuardsLink('/quality-guards', search)), true)
  }
  const bookmark = { cursor, watermark }
  assert.equal(isStaleHistoryBookmark(bookmark, undefined, 400), true)
  assert.equal(isStaleHistoryBookmark({ cursor, watermark: null }, undefined, 400), true)
  assert.equal(isStaleHistoryBookmark(bookmark, 'different_cutoff', 200), true)
  assert.equal(isStaleHistoryBookmark(bookmark, watermark, 200), false)
  assert.equal(isStaleHistoryBookmark(bookmark, undefined, 503), false)
  assert.equal(isStaleHistoryBookmark(emptyBookmark, undefined, 400), false)
  assert.match(history, /isStaleHistoryBookmark\(bookmark, page\.data\?\.watermark/)
  assert.match(history, /if \(stale\) startFresh\(true\)/)
  assert.match(history, /setSearchParams\(buildHistoryQueryParams\(nextFilters, nextLimit\)\)/)
  assert.match(app, /previousAccount\.current !== account/)
  assert.match(app, /if \(changedAccount\)[\s\S]*?search = [\s\S]*?: "";\s*navigate\(\{ pathname: location\.pathname, search \}, \{ replace: true, state: null \}\)/)
})

test('CSV and JSON export only the current filters and frozen watermark', () => {
  for (const format of ['csv', 'json']) {
    const href = buildHistoryExportUrl(format, { ...rawFilters, cursor, limit: 25 }, watermark)
    const url = new URL(href, 'https://katyusha.test')
    assert.equal(url.origin, 'https://katyusha.test')
    assert.equal(url.pathname, '/api/quality-guards/exports/history')
    assert.deepEqual(Object.fromEntries(url.searchParams), { ...filters, format, watermark })
    assert.equal(buildHistoryExportUrl(format, filters, null), null)
    assert.equal(buildHistoryExportUrl(format, filters, 'invalid/token'), null)
    assert.match(history, new RegExp(`<button[^>]+onClick=\\{\\(\\) => download\\('${format}'\\)\\}>Tải ${format.toUpperCase()}</button>`))
  }
  assert.equal(buildHistoryExportUrl('xml', filters, watermark), null)
  assert.match(history, /const watermark = bookmark\.watermark \?\? page\.data\?\.watermark/)
  assert.match(history, /buildHistoryBookmarkParams\(filters, limit, nextCursor, frozenWatermark\)/)
  assert.match(history, /buildHistoryExportUrl\(format, filters, watermark\)/)
})

test('Chi tiết alpha requires a supplied relative dossier URL for the exact alpha', () => {
  for (const [alpha_id, encoded] of [['Alpha_1-2', 'Alpha_1-2'], ['A+1', 'A%2B1']]) {
    const dossier_url = '/results?source=all&alpha=' + encoded
    assert.equal(verifiedDossierUrl({ alpha_id, dossier_url }), dossier_url)
  }
  for (const dossier_url of [
    undefined, null, 'https://other.test/results?source=all&alpha=Alpha_1',
    '//other.test/results?source=all&alpha=Alpha_1', 'javascript:alert(1)',
    '/results?source=mine&alpha=Alpha_1', '/results?source=all', '/results?source=all&alpha=Other',
    '/results?source=all&alpha=Alpha_1&alpha=Other', '/results?source=all&alpha=Alpha_1#x',
    '/results?source=all&alpha=Alpha_1%26other', '/results?source=all&alpha=%FF',
  ]) assert.equal(verifiedDossierUrl({ alpha_id: 'Alpha_1', dossier_url }), null, String(dossier_url))
  assert.equal(verifiedDossierUrl({ alpha_id: null, dossier_url: '/results?source=all&alpha=Alpha_1' }), null)
  assert.equal(verifiedDossierUrl(null), null)
  assert.match(history, /const url = verifiedDossierUrl\(event\)[\s\S]*?\{url && <> · <Link to=\{url\}>Chi tiết alpha/)
})

test('the lazy shell wires all views, accessible keyboard tabs and one shared History panel', () => {
  const shell = readFeature('QualityGuardsRadar.tsx')
  assert.match(app, /const QualityGuardsRadar = lazy\(\(\) => import\("\.\.\/features\/quality_guards\/QualityGuardsRadar"\)\)/)
  assert.match(app, /"\/quality-guards": QualityGuardsRadar/)
  assert.match(app, /<Route path="\/quality-guards\/:tab\?" element=\{<QualityGuardsRadar \/>\}/)
  assert.match(shell, /export default function QualityGuardsRadar\(/)
  assert.match(shell, /role="tablist" aria-label=/)
  assert.match(shell, /role="tab" aria-selected=\{tab === id\} aria-controls=/)
  assert.match(shell, /tabIndex=\{tab === id \? 0 : -1\}/)
  assert.match(shell, /role="tabpanel"\s+aria-labelledby=/)
  for (const key of ['ArrowLeft', 'ArrowRight', 'Home', 'End']) assert.ok(shell.includes(`case '${key}'`))
  assert.match(shell, /const View = views\[id\][\s\S]*?\{tab === id && <View \/>\}/)
  assert.equal(shell.match(/<HistoryPanel\s*\/>/g)?.length, 1)
  assert.match(shell, /<\/section>\s*\}\)\}\s*<HistoryPanel/)
  const sources = [app, shell, history]
  for (const [tab, view] of Object.entries(tabViews)) {
    assert.match(shell, new RegExp(`\\b${tab}: ${view}\\b`))
    const source = readFeature(view + '.tsx')
    assert.match(source, new RegExp(`export function ${view}\\(`))
    assert.match(source, /<h2>/)
    sources.push(source)
  }
  for (const source of sources) assert.doesNotMatch(source, /dangerouslySetInnerHTML|\binnerHTML\s*=|insertAdjacentHTML/)
  assert.match(history, /path\('\/history', eventId\)/)
  assert.match(history, /postQuality<Correction\['response'\]>\(eventPath \+ '\/corrections', body\)/)
  assert.match(history, /evidence_ref: parseEvidenceRef\(reference\)/)
})
