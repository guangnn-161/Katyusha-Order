
const assert = require('node:assert/strict')
const { writeFile } = require('node:fs/promises')
const { chromium } = require('playwright-core')

async function run() {
  const [base, campaign, , output] = process.argv.slice(2)
  const browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } })
    let external = 0
    await context.route('**/*', route => {
      if (new URL(route.request().url()).origin !== base) { external++; return route.abort() }
      return route.continue()
    })
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    const endpoint = '/api/ops-center/campaigns/' + campaign + '/reports?region=TWN'
    const response = await context.request.get(base + endpoint)
    assert.equal(response.status(), 200, await response.text())
    const saved = await response.json()
    assert.equal(saved.physical_received, 70)
    assert.equal(saved.arms.A.received, 40)
    assert.equal(saved.arms.B.received, 40)
    assert.equal(saved.arms.A.fresh_credit, 35)
    assert.equal(saved.arms.B.pass_credit, .5)
    await page.goto(base + '/ops-center/campaigns?campaign=' + campaign + '&region=TWN')
    const panel = page.getByRole('region', { name: 'Đối chứng A/B', exact: true })
    await panel.getByRole('heading', { name: 'Đối chứng A/B TWN giả lập' }).waitFor()
    await panel.getByRole('row', { name: /Mẫu số sim quy đổi 35 35/ }).waitFor()
    await panel.getByText(/Sharpe A/).waitFor()
    await panel.getByRole('link', { name: 'Xem sổ nhóm nhánh A' }).click()
    await page.waitForURL(/arm=A/)
    const count = await context.request.get(base + endpoint + '&version=1')
    assert.deepEqual(await count.json(), saved)
    await page.getByRole('link', { name: 'Danh sách chiến dịch' }).click()
    await page.getByRole('button', { name: 'Tạo chiến dịch' }).click()
    await page.getByRole('combobox', { name: /^Quy trình/ }).selectOption('AB')
    assert.equal(await page.getByLabel('Tổng suất').inputValue(), '40')
    await page.getByRole('button', { name: 'Xem trước' }).click()
    await page.getByText(/Toàn ca tối đa 80 sim vật lý/).waitFor()
    await page.getByRole('button', { name: 'Chạy TWN giả lập' }).click()
    await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click()
    await page.getByRole('region', { name: 'Đối chứng A/B', exact: true }).getByText(/Tạm tính/).waitFor()
    assert.ok(!page.url().includes(campaign), 'Start must open its own campaign.')
    assert.equal(external, 0)
    assert.deepEqual(errors, [])
    await writeFile(output, JSON.stringify({ passed: true, physical: saved.physical_received,
      shared: saved.shared_received, per_arm: [saved.arms.A.received, saved.arms.B.received],
      version: saved.version, external }, null, 2))
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
