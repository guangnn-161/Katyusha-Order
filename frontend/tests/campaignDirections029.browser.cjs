const assert = require('node:assert/strict')
const { writeFile } = require('node:fs/promises')
const { chromium } = require('playwright-core')

async function run() {
  const [base, , , output] = process.argv.slice(2)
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
    await page.goto(base + '/ops-center/campaigns?region=TWN')
    await page.getByRole('button', { name: 'Tạo chiến dịch' }).click()
    await page.getByRole('combobox', { name: /^Thêm hướng/ }).selectOption('EVOLUTION')
    const direction = page.getByRole('group', { name: 'Evolution Regular', exact: true })
    await direction.getByRole('spinbutton', { name: 'Số đời' }).fill('2')
    await page.getByRole('button', { name: 'Lưu nháp' }).click()
    const ready = page.getByRole('button', { name: /TWN · DRAFT/ })
    await ready.waitFor()
    await page.reload()
    await ready.click()
    assert.equal(await direction.getByRole('spinbutton', { name: 'Số đời' }).inputValue(), '2')
    await page.getByRole('button', { name: 'Xem trước' }).click()
    await page.getByText('EVOLUTION · Tối đa 2 sim · 2 đời').waitFor()
    const list = await context.request.get(base + '/api/ops-center/campaigns?region=TWN')
    const preview = (await list.json()).items.find(item => item.state === 'PREVIEWED')
    assert.equal(preview.preview.limits.search, 2)
    assert.ok(Object.values(preview.preview.limits).reduce((a, b) => a + b) <= preview.preview.budget)
    assert.equal(external, 0)
    assert.deepEqual(errors, [])
    await writeFile(output, JSON.stringify({ preserved_generations: 2, search_reservation: 2, external }, null, 2))
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
