import assert from 'node:assert/strict'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { chromium } from 'playwright-core'
import { startTerminalFixture } from './terminalUi028.fixture.mjs'

const [dist, evidence, output] = process.argv.slice(2)
assert.ok(dist && evidence && output)
const data = JSON.parse(await readFile(resolve(evidence), 'utf8'))
assert.equal(data.campaign.result.source, 'SYNTHETIC_FIXTURE')
const { campaign, dossier, drafts } = data
const market = drafts.EVOLUTION.market
const source = {
  campaign_id: campaign.id, candidate_id: dossier.dossier_key, region: market.region,
}
const server = await startTerminalFixture({ port: 0, dist: resolve(dist) })
let browser
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  await ctx.addInitScript(market => localStorage.setItem('ace2-research:fixture-account', JSON.stringify({
    ctx: { ...market, instrument: 'EQUITY' }, selDatasets: ['pv1'],
  })), market)
  const reads = [], unexpected = [], errors = []
  await ctx.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== server.url) {
      unexpected.push(url.origin)
      return route.abort()
    }
    const answer = (json, status = 200) => route.fulfill({ status, json })
    const path = url.pathname
    if (/recheck|\/simulations(?:\/|$)|\/submit(?:\/|$)/.test(path) ||
        req.method() !== 'GET' && /\/api\/(?:evolve|heuristics|ops-center\/campaigns)/.test(path)) {
      unexpected.push(path)
      return answer({ error: 'Unexpected mutation' }, 400)
    }
    if (path === '/api/data/options' || path === '/api/data/options/sync') {
      return answer({ records: [{ ...market, instrument: 'EQUITY', universes: [market.universe],
        neutralizations: [drafts.EVOLUTION.settings.neutralization] }] })
    }
    if (path === '/api/catalog/fields') {
      return answer({fields: [{id: 'close', dataset_id: 'pv1', type: 'MATRIX'}], catalog: {fields_ready: true}})
    }
    if (path === '/api/memetic/library') {
      return answer({ items: [{ ...market, alpha_id: null, alpha_url: null, alpha_type: 'REGULAR',
        dossier_key: 'campaign:' + dossier.dossier_key, campaign_dossier: source, expression: dossier.overview.expression,
        sources: ['campaign'], records: [], status: 'done' }], total: 1, next_offset: null })
    }
    const root = '/api/ops-center/campaigns'
    if (!path.startsWith(root)) return route.continue()
    reads.push(path + url.search)
    assert.equal(url.searchParams.get('region'), market.region)
    if (path === root) return answer({items: [campaign], cursor: null})
    if (path === root + '/bootstrap') return answer({region: market.region, profiles: [], pools: [], offline_available: false, live_available: false})
    if (path.endsWith('/candidates/' + dossier.dossier_key)) return answer(dossier)
    for (const [target, draft] of Object.entries(drafts)) {
      if (path.endsWith('/probe-drafts/' + draft.id)) {
        assert.equal(url.searchParams.get('target'), target)
        return answer(draft)
      }
    }
    return answer({error: {message: 'Fixture endpoint unavailable'}}, 404)
  })
  const page = await ctx.newPage()
  page.on('pageerror', err => errors.push(err.message))
  await page.goto(server.url + '/results?source=all')
  await page.getByRole('link', {name: 'Chi tiết chiến dịch'}).click()
  await page.getByRole('heading', {name: /^Hồ sơ alpha/}).waitFor()
  await page.getByRole('tab', {name: 'PnL và hiệu năng'}).click()
  await page.getByText('Ngày trùng nhau 3').first().waitFor()
  await page.getByRole('tab', {name: 'Check BRAIN'}).click()
  await page.getByRole('row', {name: /SELF_CORRELATION/}).waitFor()
  assert.equal(await page.getByRole('button', {name: 'Recheck correlation'}).count(), 0)
  await page.reload()
  await page.getByRole('heading', {name: /^Hồ sơ alpha/}).waitFor()
  async function openCampaign() {
    await page.getByRole('link', {name: 'Về chiến dịch Regular', exact: true}).click()
    await page.getByRole('button', {name: /TWN · COMPLETED/}).click()
  }
  await openCampaign()
  await page.getByRole('link', {name: 'Mở nháp Evolution', exact: true}).click()
  await page.getByRole('heading', {name: 'Nháp Gen1 · Evolution'}).waitFor()
  await page.getByRole('button', {name: 'Nạp term vào trình sửa'}).click()
  const seeds = await page.getByRole('textbox', {name: 'Công thức đầu vào'}).inputValue()
  assert.equal(seeds, drafts.EVOLUTION.expressions.join('\n'))
  await openCampaign()
  await page.getByRole('link', {name: 'Mở nháp 022', exact: true}).click()
  await page.getByRole('heading', {name: 'Nháp Gen1 · Tìm kiếm lân cận & nối đường (VNS / Path Relinking)'}).waitFor()
  await page.getByRole('button', {name: 'Nạp term vào trình sửa'}).click()
  await page.getByText('Term probe · đã chọn 1', {exact: true}).waitFor()
  assert.deepEqual(unexpected, [])
  assert.deepEqual(errors, [])
  await writeFile(output, JSON.stringify({passed:true, readCount:reads.length, requests:reads,
    evolutionSeed:seeds, heuristicsTerms:1, nativeStarts:0, legacyRechecks:0}, null, 2))
} finally {
  await browser?.close()
  await server.close()
}
