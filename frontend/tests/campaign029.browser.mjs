import assert from 'node:assert/strict'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { chromium } from 'playwright-core'
import { startTerminalFixture } from './terminalUi028.fixture.mjs'

const [dist, evidence, output] = process.argv.slice(2)
assert.ok(dist && evidence && output, 'Expected isolated build, synthetic backend output and UI report')
const completed = JSON.parse(await readFile(resolve(evidence), 'utf8'))
assert.equal(completed.result.source, 'SYNTHETIC_FIXTURE')
const server = await startTerminalFixture({ port: 0, dist: resolve(dist) })
let browser
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  await ctx.addInitScript(() => localStorage.setItem('ace2-research:fixture-account', JSON.stringify({
    ctx: { region: 'TWN', delay: 1, universe: 'TOP500', instrument: 'EQUITY' },
  })))
  let external = 0
  const calls = []
  const previews = []
  const api = '/api/ops-center/campaigns'
  let draft
  let selectedPreview
  await ctx.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== server.url) {
      external++
      await route.abort()
      return
    }
    const answer = (json, status = 200) => route.fulfill({ status, json })
    if (url.pathname === '/api/data/options' || url.pathname === '/api/data/options/sync') {
      return answer({ records: [{ region: 'TWN', instrument: 'EQUITY', delay: 1,
        universes: ['TOP500'], neutralizations: ['INDUSTRY'] }] })
    }
    if (!url.pathname.startsWith(api)) return route.continue()
    const suffix = url.pathname.slice(api.length)
    calls.push([req.method(), suffix])
    if (suffix === '/bootstrap') {
      assert.equal(url.searchParams.get('region'), 'TWN')
      return answer({ region: 'TWN', profiles: [{ ref: 'twn-d1', label: 'TWN · TOP500 · D1 · INDUSTRY' }],
        pools: [{ ref: 'twn-sample', label: 'Pool TWN giả lập' }], offline_available: true, live_available: false })
    }
    if (suffix === '') return answer({ items: [], cursor: null })
    const body = req.postDataJSON()
    if (suffix === '/drafts' || suffix.endsWith('/draft')) {
      const revision = (draft?.revision || 0) + 1
      draft = { id: completed.id, region: 'TWN', revision, state: 'DRAFT', draft: body, preview: null, result: null }
      return answer(draft, suffix === '/drafts' ? 201 : 200)
    }
    if (suffix.endsWith('/preview')) {
      draft = { ...draft, state: 'PREVIEWED', revision: draft.revision + 1 }
      selectedPreview = { ...completed.preview, budget: draft.draft.budget, blocked: [],
        digest: String(draft.revision).padStart(64, '0') }
      previews.push(selectedPreview.digest)
      return answer({ ...draft, preview: selectedPreview })
    }
    if (suffix.endsWith('/start')) {
      assert.equal(body.mode, 'OFFLINE')
      assert.equal(body.digest, selectedPreview.digest)
      assert.equal(body.expected_revision, draft.revision)
      return answer(completed, 202)
    }
    return answer({ error: { message: 'Unknown test route' } }, 404)
  })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto(server.url + '/ops-center')
  const tab = page.getByRole('tab', { name: 'Chiến dịch Regular' })
  await tab.click()
  await page.getByRole('button', { name: 'Tạo chiến dịch' }).click()
  await page.getByRole('button', { name: 'Xem trước' }).click()
  await page.getByRole('heading', { name: 'Xem trước chiến dịch' }).waitFor()
  await page.getByRole('button', { name: 'Sửa cấu hình' }).click()
  assert.equal(await page.locator('.campaign029-form').getByRole('combobox').first().inputValue(), 'twn-d1')
  await page.getByLabel('Tổng suất').fill('31')
  await page.getByRole('button', { name: 'Xem trước' }).click()
  await page.getByRole('button', { name: 'Chạy TWN giả lập' }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click()
  await page.getByRole('heading', { name: 'Kết quả TWN giả lập' }).waitFor()
  assert.equal(await page.getByRole('row').filter({ hasText: 'ELIGIBLE' }).count(), 1)
  assert.equal(await page.getByRole('row').filter({ hasText: 'INCOMPLETE' }).count(), 1)
  assert.equal(await page.getByRole('button', { name: /^submit$/i }).count(), 0)
  assert.equal(previews.length, 2)
  assert.notEqual(previews[0], previews[1])
  assert.deepEqual(errors, [])
  assert.equal(external, 0)
  const layout = await page.evaluate(() => ({ viewport: innerWidth, pageWidth: document.documentElement.scrollWidth }))
  assert.ok(layout.pageWidth <= layout.viewport, JSON.stringify(layout))
  await writeFile(output, JSON.stringify({ passed: true, source: 'backend fixture + mock shell', calls, layout, external }, null, 2))
} finally {
  await browser?.close()
  await server.close()
}
