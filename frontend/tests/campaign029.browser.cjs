
const assert = require('node:assert/strict')
const { writeFile } = require('node:fs/promises')
const { dirname, join } = require('node:path')
const { chromium } = require('playwright-core')

async function auditExport(page, panel, format) {
  const downloadPromise = page.waitForEvent('download')
  await panel.getByRole('button', { name: 'Tải ' + format.toUpperCase(), exact: true }).click()
  const download = await downloadPromise
  assert.ok(download.suggestedFilename().endsWith('.' + format))
  const stream = await download.createReadStream()
  const chunks = []
  for await (const chunk of stream) chunks.push(chunk)
  return Buffer.concat(chunks).toString('utf8')
}

async function auditUi(browser, base, campaign, output) {
  const context = await browser.newContext({ acceptDownloads: true })
  let external = 0
  await context.route('**/*', route => {
    if (new URL(route.request().url()).origin !== base) { external++; return route.abort() }
    return route.continue()
  })
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const home = base + '/ops-center/campaigns?' + new URLSearchParams({ campaign, region: 'TWN' })
  await page.goto(home + '&node=generated&audit=observer')
  const panel = page.getByRole('region', { name: 'Kiểm toán chiến dịch', exact: true })
  const count = panel.locator('[data-audit-count]')
  await count.waitFor()
  assert.equal(await count.getAttribute('data-audit-count'), '54')
  await panel.getByRole('button', { name: 'Trang tiếp', exact: true }).click()
  await count.waitFor()
  const visible = await panel.locator('[data-audit-id]').evaluateAll(rows => rows.map(row => row.dataset.auditId))
  assert.equal(visible.length, 4)
  const json = JSON.parse(await auditExport(page, panel, 'json'))
  const csv = (await auditExport(page, panel, 'csv')).replace(/^\uFEFF/, '')
  const ids = csv.trimEnd().split(/\r?\n/).slice(1).map(line => line.split(',')[0])
  assert.deepEqual(ids, json.items.map(row => row.id))
  assert.deepEqual(visible, ids.slice(-4))
  assert.ok(json.items.some(row => row.expression === '-rank(close)'))
  assert.ok(csv.includes("'-rank(close)"))
  assert.equal(json.report.cost.scope.received, 2)
  assert.equal(json.report.cost.campaign.received, 1)
  assert.equal(json.report.cost.tokens, null)
  assert.equal(json.report.repairs.failed, 1)

  await page.goto(home + '&audit=history')
  await panel.getByRole('button', { name: 'Lưu phiên bản hiện tại' }).click()
  await page.waitForURL(/version=1/)
  const first = JSON.parse(await auditExport(page, panel, 'json'))
  assert.equal(first.version, 1)
  await context.request.get(base + '/fixture-observer/action/correction')
  const unchanged = JSON.parse(await auditExport(page, panel, 'json'))
  assert.deepEqual(unchanged.items, first.items)
  await panel.getByRole('combobox', { name: 'Phiên bản' }).selectOption('')
  await panel.getByRole('button', { name: 'Lưu phiên bản hiện tại' }).click()
  await page.waitForURL(/version=2/)
  const amended = JSON.parse(await auditExport(page, panel, 'json'))
  assert.ok(amended.items.some(row => row.status === 'CORRECTED' && row.previous_id))
  await panel.getByRole('button', { name: 'Mở bản trước 1' }).click()
  await page.waitForURL(/version=1/)
  assert.deepEqual(JSON.parse(await auditExport(page, panel, 'json')).items, first.items)
  assert.equal(external, 0)
  assert.deepEqual(errors, [])
  const proofDir = dirname(output)
  await Promise.all([
    writeFile(join(proofDir, 'filtered-audit.csv'), '\uFEFF' + csv),
    writeFile(join(proofDir, 'filtered-audit.json'), JSON.stringify(json, null, 2)),
    writeFile(join(proofDir, 'audit-original.json'), JSON.stringify(first, null, 2)),
    writeFile(join(proofDir, 'audit-correction.json'), JSON.stringify(amended, null, 2)),
  ])
  await writeFile(output, JSON.stringify({ items: ids.length, csv_same_ids: true, archived_versions: 2,
    failed_repairs: json.report.repairs.failed, physical: json.report.cost.scope.received, external }, null, 2))
}

async function releaseUi(base, campaign, candidate, output) {
  const proofDir = dirname(output)
  const { launchNativeEdgeZoom } = await import('./nativeEdgeZoom.mjs')
  const { context, page, setZoom } = await launchNativeEdgeZoom(proofDir)
  try {
    let external = 0
    await context.route('**/*', route => {
      if (new URL(route.request().url()).origin !== base) { external++; return route.abort() }
      return route.continue()
    })
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    const home = base + '/ops-center/campaigns?region=TWN'
    const observer = home + '&campaign=' + campaign
    const dossier = page.getByRole('navigation').getByRole('link', { name: 'Về chiến dịch Regular' })
    const matrix = []
    await page.goto(observer)
    for (const theme of ['dark', 'light']) {
      for (const density of ['standard', 'comfortable']) {
        await page.evaluate(({ theme, density }) => {
          localStorage.setItem('ace2-theme', theme)
          localStorage.setItem('ace2:ui:density', density)
        }, { theme, density })
        for (const [width, height, zoom] of [[1280, 720, 1], [1440, 900, 1], [1920, 1080, 1], [1280, 720, 2]]) {
          await page.setViewportSize({ width, height })
          await page.goto(observer)
          assert.equal(await setZoom(zoom), zoom)
          await page.waitForFunction(expected => innerWidth === expected, width / zoom)
          await page.getByRole('heading', { name: 'System Observer', exact: true }).waitFor()
          const diagram = page.getByRole('list', { name: 'Các bước trong chiến dịch' })
          await diagram.getByRole('button', { name: /Quality Guards/ }).press('ArrowRight')
          assert.match(await page.evaluate(() => document.activeElement.textContent), /Pilot/)
          assert.ok(await page.evaluate(() => {
            const style = getComputedStyle(document.activeElement)
            return document.activeElement.matches(':focus-visible') && style.outlineStyle !== 'none' &&
              Number.parseFloat(style.outlineWidth) >= 1
          }))
          await page.keyboard.press('Space')
          await page.waitForURL(/node=pilot/)
          const measure = async surface => {
            const result = await page.evaluate(() => {
              const root = document.documentElement
              const main = document.querySelector('main')
              return { width: innerWidth, height: innerHeight, document_width: root.scrollWidth,
                main_width: main.scrollWidth, main_client_width: main.clientWidth,
                dpr: devicePixelRatio, theme: root.dataset.theme, density: root.dataset.density }
            })
            const label = [surface, theme, density, width, height, zoom].join('/')
            assert.equal(result.width, width / zoom, label)
            assert.equal(result.height, height / zoom, label)
            assert.equal(result.dpr, zoom, label)
            assert.ok(result.document_width <= result.width, label + ' document ' + JSON.stringify(result))
            assert.ok(result.main_width <= result.main_client_width + 1, label + ' main ' + JSON.stringify(result))
            assert.equal(result.theme, theme, label)
            assert.equal(result.density, density, label)
            return result
          }
          const observerLayout = await measure('observer')
          await page.goto(observer + '&audit=observer')
          const table = page.getByRole('region', { name: 'Bảng kiểm toán đã lọc', exact: true })
          await table.waitFor()
          assert.equal(await table.getAttribute('tabindex'), '0')
          const auditLayout = await measure('audit')
          await page.goto(observer + '&node=ladder&candidate=' + candidate)
          await dossier.waitFor()
          const dossierLayout = await measure('dossier')
          matrix.push({ theme, density, width, height, zoom, observer: observerLayout, audit: auditLayout, dossier: dossierLayout })
        }
      }
    }
    await context.request.get(base + '/fixture-observer/action/admission-off')
    await page.goto(home)
    const create = page.getByRole('button', { name: 'Tạo chiến dịch', exact: true })
    await create.waitFor()
    assert.ok(await create.isDisabled())
    await page.getByText(/Ca đã lưu vẫn xem và đối soát được/).waitFor()
    await page.getByRole('button', { name: /TWN · COMPLETED/ }).click()
    await page.getByRole('heading', { name: 'System Observer', exact: true }).waitFor()
    assert.equal(external, 0)
    assert.deepEqual(errors, [])
    await writeFile(output, JSON.stringify({ external, page_errors: errors.length, admission_closed: true,
      keyboard: 'ArrowRight, visible focus, Space', matrix }, null, 2))
  } finally { await context.close() }
}

async function run() {
  const [base, campaign, candidate, output] = process.argv.slice(2)
  assert.ok(base && campaign && candidate && output)
  if (process.argv.includes('--release')) return releaseUi(base, campaign, candidate, output)
  const browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  try {
    if (process.argv.includes('--audit')) {
      await auditUi(browser, base, campaign, output)
      return
    }
    const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
    const errors = [], paths = []
    let external = 0
    const fetches = new Set()
    let maxParallel = 0
    await context.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== base) { ++external; return route.abort() }
      paths.push(url.pathname)
      return route.continue()
    })
    const page = await context.newPage()
    const responses = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('response', response => {
      const url = new URL(response.url())
      if (url.pathname.startsWith('/api/')) responses.push([url.pathname, response.status()])
    })
    page.on('request', request => {
      if (new URL(request.url()).pathname.endsWith('/observer')) {
        fetches.add(request)
        maxParallel = Math.max(maxParallel, fetches.size)
      }
    })
    const drop = request => fetches.delete(request)
    page.on('requestfinished', drop)
    page.on('requestfailed', drop)
    const path = '/ops-center/campaigns?campaign=' + campaign + '&region=TWN'
    const t0 = Date.now()
    await page.goto(base + path)
    try {
      await page.getByRole('heading', { name: 'System Observer' }).waitFor({ timeout: 10000 })
    } catch (error) {
      console.error(JSON.stringify({ path: new URL(page.url()).pathname, errors, responses,
        body: (await page.locator('body').innerText()).slice(0, 1200) }))
      throw error
    }
    assert.equal(await page.getByRole('heading', { name: 'Bảng tiến độ' }).count(), 1)
    const diagram = page.getByRole('list', { name: 'Các bước trong chiến dịch' })
    const guard = diagram.getByRole('button', { name: /Quality Guards/ })
    await guard.focus()
    await guard.press('ArrowRight')
    assert.match(await page.evaluate(() => document.activeElement?.textContent), /Pilot/)
    await page.keyboard.press('Enter')
    await page.waitForURL(/node=pilot/)
    await page.reload()
    await page.getByRole('heading', { name: 'System Observer' }).waitFor()
    assert.match(page.url(), /node=pilot/)
    const detail = page.getByRole('region', { name: 'Chi tiết bước và liên kết hồ sơ' })
    await detail.getByRole('link', { name: 'Mở job' }).first().click()
    await page.getByRole('heading', { name: 'Job chiến dịch', exact: true }).waitFor()
    assert.match(page.url(), /node=pilot/)
    await page.getByRole('link', { name: 'Đóng chi tiết job' }).click()
    await page.getByRole('heading', { name: 'System Observer' }).waitFor()

    await page.goto(base + path + '&node=ladder&candidate=' + candidate)
    await page.getByRole('navigation').getByRole('link', { name: 'Về chiến dịch Regular' }).waitFor()
    await page.getByRole('navigation').getByRole('link', { name: 'Về chiến dịch Regular' }).click()
    await page.getByRole('heading', { name: 'System Observer' }).waitFor()
    assert.match(page.url(), /node=ladder/)
    const before = Date.now()
    await context.request.get(base + '/fixture-observer/action/event')
    await page.getByText('Mốc vừa ghi', { exact: true }).waitFor({ timeout: 5000 })
    const latency = Date.now() - before

    await context.request.get(base + '/fixture-observer/action/down')
    await page.getByText('Dữ liệu cũ', { exact: false }).waitFor({ timeout: 10000 })
    await context.request.get(base + '/fixture-observer/action/up')
    await page.getByText('Đã đọc ảnh trạng thái', { exact: false }).waitFor({ timeout: 5000 })
    const delay = 31500 - (Date.now() - t0)
    if (delay > 0) await new Promise(resolve => setTimeout(resolve, delay))
    assert.equal(await page.getByRole('heading', { name: 'System Observer' }).count(), 1)
    const layout = await page.evaluate(() => ({ viewport: innerWidth, width: document.documentElement.scrollWidth }))
    assert.ok(layout.width <= layout.viewport)
    await context.request.get(base + '/fixture-observer/action/rotate')
    await page.getByText('Phiên hoặc quyền xem chiến dịch đã đổi.', { exact: true }).waitFor({ timeout: 5000 })
    assert.equal(await page.getByRole('heading', { name: 'Phễu nghiên cứu' }).count(), 0)
    const forbidden = /^[/]api[/](session|data[/]options|update|account-research|meta[/]jobs)/
    assert.deepEqual(paths.filter(path => forbidden.test(path)), [])
    assert.deepEqual(errors, [])
    assert.equal(external, 0)
    assert.equal(maxParallel, 1)
    await writeFile(output, JSON.stringify({ passed: true, elapsed_ms: Date.now() - t0, latency_ms: latency,
      max_polling_requests: maxParallel, external, layout }, null, 2))
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
