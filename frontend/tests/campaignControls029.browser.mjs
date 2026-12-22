
import assert from 'node:assert/strict'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { chromium } from 'playwright-core'
import { startTerminalFixture } from './terminalUi028.fixture.mjs'

const [dist, evidence, output] = process.argv.slice(2)
assert.ok(dist && evidence && output)
const saved = JSON.parse(await readFile(resolve(evidence), 'utf8'))
const row = { ...saved.result, result: null, state: 'RUNNING' }
const pilot = saved.groups.find(item => item.stage === 'pilot')
const job = { ...pilot, status: 'QUEUED', approval: null, sends: 0, reason: null, wait_until: null,
  members: pilot.members.map(item => ({ ...item, state: 'HELD' })) }
const server = await startTerminalFixture({ port: 0, dist: resolve(dist) })
let browser
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  await ctx.addInitScript(() => localStorage.setItem('ace2-research:fixture-account', JSON.stringify({
    ctx: { region: 'TWN', delay: 1, universe: 'TOP500', instrument: 'EQUITY' },
  })))
  const changes = []
  let external = 0
  await ctx.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== server.url) {
      ++external
      return route.abort()
    }
    const answer = (json, status = 200) => route.fulfill({ status, json })
    if (url.pathname === '/api/data/options' || url.pathname === '/api/data/options/sync') return answer({
      records: [{ region: 'TWN', instrument: 'EQUITY', delay: 1, universes: ['TOP500'], neutralizations: ['INDUSTRY'] }],
    })
    const api = '/api/ops-center/campaigns'
    if (!url.pathname.startsWith(api)) return route.continue()
    const suffix = url.pathname.slice(api.length)
    if (suffix === '/scope') return answer({ region: 'TWN', regions: ['TWN'], account: 'fixture-account', scope_key: 'fixture:TWN' })
    if (suffix === '/bootstrap') return answer({ region: 'TWN', profiles: [], pools: [], offline_available: true,
      durable_available: true, live_available: false, admission_enabled: true })
    if (suffix === '') return answer({ items: [row], cursor: null })
    if (suffix.endsWith('/jobs')) return answer({ campaign: row, durable: true, stop_mode: 'NONE', jobs: [job], admission_enabled: true })
    if (suffix.endsWith('/observer')) return answer({
      campaign: row, durable: true, stop_mode: 'NONE', jobs: [job], admission_enabled: true, scope_key: 'fixture:TWN',
      mode: 'FULL', bookmark: String(row.revision), watermark: row.revision, more: false, rows: [], nodes: [], events: [], funnel: [],
      budget: { received: 0, reused: 0, held: job.members.length, steps: {} },
      source: { updated_at: null, server_at: new Date().toISOString(), age_seconds: null },
      account: { quota: { remaining: null, reason: 'fixture' },
        correlation: { account_slot: 'FREE', account_waiting: 0, hold_reason: null, retry_not_before: null, items: [] },
        independent: { status: 'UNKNOWN', reason: 'fixture', items: [], jobs: [] }, campaigns: [] },
    })
    const body = req.postDataJSON()
    changes.push({ suffix: suffix.split('/').at(-1), body })
    if (suffix.endsWith('/approvals')) {
      assert.equal(body.manifest_digest, job.digest)
      assert.equal(body.job_revision, job.revision)
      assert.equal(body.operation, 'DISPATCH')
      job.status = 'RECEIPT_KNOWN'
      job.revision++
      row.revision++
      return answer(row)
    }
    if (suffix.endsWith('/control')) {
      if (changes.length === 2) return answer({ error: { message: 'Transient response failure' } }, 503)
      if (changes.length === 3) {
        assert.equal(body.request_id, changes[1].body.request_id)
        assert.deepEqual(body, changes[1].body)
        row.state = 'PAUSED'
        row.revision++
        return answer(row)
      }
      row.state = 'DRAINING'
      row.revision++
      return answer({ error: { message: 'Revision changed' } }, 409)
    }
    return answer({ error: { message: 'Unknown test route' } }, 404)
  })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto(server.url + '/ops-center')
  await page.getByRole('tab', { name: 'Chiến dịch Regular' }).click()
  await page.getByRole('button', { name: new RegExp('TWN · RUNNING') }).click()
  await page.getByRole('button', { name: 'Duyệt gửi nhóm' }).click()
  await page.getByRole('region', { name: 'Xác nhận danh sách chính xác' }).waitFor()
  assert.equal(changes.length, 0)
  await page.getByRole('button', { name: 'Xác nhận danh sách' }).click()
  await page.getByRole('button', { name: 'Duyệt đọc biên nhận' }).waitFor()
  await page.getByRole('button', { name: 'Tạm dừng', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click()
  await page.getByRole('button', { name: 'Thử lại lệnh vừa gửi' }).click()
  await page.getByRole('button', { name: 'Tiếp tục', exact: true }).waitFor()
  await page.getByRole('button', { name: 'Dừng sau vòng này' }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click()
  await page.getByText('Một phiên khác đã cập nhật ca.', { exact: false }).waitFor()
  assert.equal(changes.length, 4)
  assert.equal(external, 0)
  assert.deepEqual(errors, [])
  await writeFile(output, JSON.stringify({ passed: true, requests: changes.length, external }, null, 2))
} finally {
  await browser?.close()
  await server.close()
}
