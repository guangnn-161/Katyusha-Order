const assert = require('node:assert/strict')
const { writeFile } = require('node:fs/promises')
const { chromium } = require('playwright-core')

async function run() {
  const [base, campaign, , output] = process.argv.slice(2)
  const browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] })
  try {
    const context = await browser.newContext()
    let external = 0
    await context.route('**/*', route => {
      if (new URL(route.request().url()).origin !== base) { external++; return route.abort() }
      return route.continue()
    })
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.goto(base + '/ops-center/campaigns?' + new URLSearchParams({ region: 'TWN', campaign }))
    const view = page.getByRole('region', { name: 'Phân bổ suất mô phỏng' })
    await view.getByRole('link', { name: 'Vòng 2', exact: true }).click()
    await view.getByRole('heading', { name: 'Ảnh chốt vòng 2' }).waitFor()
    await view.getByText('5 / 5', { exact: true }).waitFor()
    await view.getByText('2 / 5', { exact: true }).waitFor()
    await page.reload()
    await view.getByRole('heading', { name: 'Ảnh chốt vòng 2' }).waitFor()
    const endpoint = base + '/api/ops-center/campaigns/' + campaign + '/allocations'
    const matching = await context.request.get(endpoint + '?region=TWN&round=2')
    assert.equal(matching.status(), 200)
    const body = await matching.json()
    assert.equal(body.items.length, 1)
    assert.equal(body.items[0].basis, 'TRAIN_RATE')
    assert.equal(body.items[0].exploration_reserved, 3)
    assert.deepEqual(body.settlements, [{ round: 2, received: 13, held: 0, released: 0 }])
    await view.getByText(/Cuối vòng có 13 sim thực nhận/).waitFor()
    assert.equal((await context.request.get(endpoint + '?region=TWN&round=13')).status(), 400)

    await page.goto(base + '/ops-center/campaigns?region=TWN')
    await page.getByRole('button', { name: 'Tạo chiến dịch' }).click()
    await page.getByRole('combobox', { name: /^Thêm hướng/ }).selectOption('EVOLUTION')
    await page.getByRole('combobox', { name: 'Chính sách' }).selectOption('ADAPTIVE')
    assert.equal(await page.getByRole('spinbutton', { name: 'Suất giữ cho khám phá (%)' }).inputValue(), '20')
    await page.getByRole('combobox', { name: 'Chính sách' }).selectOption('FIXED')
    assert.equal(await page.getByRole('spinbutton', { name: 'Suất giữ cho khám phá (%)' }).count(), 0)
    await page.getByRole('button', { name: 'Xem trước' }).click()
    await page.getByText(/Cố định theo trọng số · 2 vòng/).waitFor()
    const list = await context.request.get(base + '/api/ops-center/campaigns?region=TWN')
    assert.equal((await list.json()).items.find(item => item.state === 'PREVIEWED').preview.allocation.mode, 'FIXED')
    assert.equal(external, 0)
    assert.deepEqual(errors, [])
    await writeFile(output, JSON.stringify({ digest: body.items[0].digest, reload: true, preview: 'FIXED', external }, null, 2))
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
