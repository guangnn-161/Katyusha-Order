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
    await page.addInitScript(() => {
      if (!sessionStorage.getItem('us6-test-transfer')) {
        sessionStorage.setItem('us6-test-transfer', '1')
        history.replaceState({ ...history.state, usr: {
          account: 'fixture-account', region: 'TWN',
          campaignSource: { kind: 'ALPHA_LAB', universe: 'TOP500', delay: 1, instrument: 'EQUITY',
            expressions: ['rank(close)', 'rank(news_vec)'] },
        }}, '')
      }
    })
    await page.goto(base + '/ops-center/campaigns?region=TWN')
    await page.getByText('Alpha Lab · 2', { exact: false }).waitFor()
    const builder = page.getByRole('group', { name: 'Nguồn đề xuất' })
    await builder.getByRole('textbox', { name: 'Field', exact: true }).fill('close, zero_field')
    await builder.getByRole('button', { name: 'Thêm field từ catalog' }).click()
    await page.getByRole('button', { name: 'Lưu nháp', exact: true }).click()
    const summary = builder.getByText('1 đề xuất · 2 bị loại · 0 dự phòng', { exact: true })
    await summary.click()
    await builder.getByText('rank(close) · Alpha Lab, Data Explorer', { exact: true }).waitFor()
    await builder.getByText('zero_field · Coverage bằng 0', { exact: true }).waitFor()
    const saved = await context.request.get(base + '/api/ops-center/campaigns?region=TWN')
    const row = (await saved.json()).items.find(item => item.state === 'DRAFT')
    assert.equal(row.draft.proposal_pool.candidates.length, 1)
    await page.reload()
    await page.getByRole('button', { name: 'TWN · DRAFT · ' + row.id.slice(0, 8) }).click()
    await page.getByRole('heading', { name: 'Tiếp tục bản nháp Regular' }).waitFor()
    await page.getByRole('button', { name: 'Xem trước' }).click()
    await page.getByText('1 đề xuất hợp lệ · 2 bị loại · 0 dự phòng').waitFor()
    await page.getByRole('button', { name: 'Sửa cấu hình', exact: true }).click()
    assert.equal(await page.getByRole('button', { name: 'Chạy TWN giả lập' }).count(), 0)
    assert.equal(external, 0)
    assert.deepEqual(errors, [])
    await writeFile(output, JSON.stringify({ accepted: 1, rejected: 2, origins: 2, external }, null, 2))
  } finally { await browser.close() }
}

run().catch(error => { console.error(error); process.exitCode = 1 })
