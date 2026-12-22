import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { researchFixture as sample, startFixture } from './katyusha030.fixture.mjs';

const [dist, out] = process.argv.slice(2);
assert.ok(dist && out);
const browser = await chromium.launch({ ...(process.argv[4]?{executablePath:process.argv[4]}:{channel:'msedge'}), headless:true,
  args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
const syncs = new Set(['/api/account-research/sync', '/api/data/options/sync']);
const provider = new Set(['/api/research/run', '/api/generate/rewrite', '/api/generate/run', '/api/strategy/field-intel']);
const results = [];

async function verify(mode, exercise) {
  const fixture = await startFixture(dist, undefined, mode);
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  const requests = [], external = [], errors = [];
  await context.route('**/*', route => {
    if (new URL(route.request().url()).origin === fixture.url) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(error.message));
  const log = async () => (await (await context.request.get(fixture.url + '/__fixture/log')).json()).requests;
  try {
    await exercise(page, fixture.url, log);
    requests.push(...await log());
    assert.deepEqual(errors, []);
    assert.deepEqual(external, []);
    const writes = requests.filter(row => row.method === 'POST' && !syncs.has(row.path));
    const preview = row => /^\/api\/ops-center\/campaigns\/[^/]+\/preview$/.test(row.path);
    assert.ok(writes.every(row => provider.has(row.path) || row.path === '/api/generate/plan' || row.path === '/api/evolution/preview' || row.path === '/api/ops-center/campaigns/drafts' || preview(row)), JSON.stringify(writes));
    results.push({ mode, reads: requests.filter(row => row.method === 'GET').length,
      llm: writes.filter(row => provider.has(row.path)).map(row => row.path),
      draftWrites: writes.filter(row => row.path === '/api/ops-center/campaigns/drafts').length,
      previews: writes.filter(preview).length, external: external.length });
  } finally {
    await context.close();
    await fixture.close();
  }
}

async function selectField(page, base, strategy = false) {
  await page.goto(base + '/data');
  await page.getByRole('checkbox', { name: 'Select dataset ' + sample.dataset }).check();
  await page.getByRole('checkbox', { name: 'Select field ' + sample.field }).check();
  await page.getByRole('button', { name: strategy ? /Strategy Lab/ : /Alpha Lab/ }).click();
  if (strategy) return;
  await page.getByRole('heading', { name: 'Alpha Lab', exact: true }).waitFor();
  await page.getByRole('region', { name: 'Dữ liệu nguồn' }).getByText(sample.field, { exact: true }).waitFor();
}

try {
  await verify('missing', async (page, base, log) => {
    await selectField(page, base);
    await page.getByText('Chưa cấu hình nhà cung cấp AI.', { exact: true }).waitFor();
    assert.ok(await page.getByRole('link', { name: 'Cài đặt AI' }).isVisible());
    assert.ok(await page.getByRole('button', { name: 'Sinh giả thuyết' }).isDisabled());
    assert.ok(!(await log()).some(row => provider.has(row.path)));
  });
  for (const [mode, reason] of [['error', 'Fixture provider temporarily unavailable.'],
    ['empty', 'Nhà cung cấp không trả về giả thuyết.']]) {
    await verify(mode, async (page, base, log) => {
      await selectField(page, base);
      await page.getByText(sample.model, { exact: true }).waitFor();
      await page.getByRole('textbox', { name: 'Mục tiêu nghiên cứu' }).fill('Check post-announcement drift');
      await page.getByRole('button', { name: 'Sinh giả thuyết' }).click();
      await page.getByRole('alert').filter({ hasText: reason }).waitFor();
      assert.equal(await page.getByRole('textbox', { name: 'Mục tiêu nghiên cứu' }).inputValue(), 'Check post-announcement drift');
      assert.equal((await log()).filter(row => provider.has(row.path)).length, 1);
      await page.reload();
      assert.equal(await page.getByRole('textbox', { name: 'Mục tiêu nghiên cứu' }).inputValue(), 'Check post-announcement drift');
    });
  }
  await verify('strategy', async (page, base, log) => {
    await selectField(page, base, true);
    await page.getByRole('button', { name: /Analyse Fields/ }).click();
    await page.getByRole('button', { name: /Compose.*Alpha Lab/ }).click();
    assert.match(await page.getByRole('textbox', { name: 'Chỉ dẫn sinh công thức' }).inputValue(), /fixture_a_000/);
    await page.getByText(/Constrained to 2 operator/).waitFor();
    await page.getByRole('region', { name: 'Dữ liệu nguồn' }).getByText(sample.field, { exact: true }).waitFor();
    assert.deepEqual((await log()).filter(row => provider.has(row.path)).map(row => row.path), ['/api/strategy/field-intel']);
  });
  await verify('handoff', async (page, base, log) => {
    await selectField(page, base);
    await page.getByText(sample.model, { exact: true }).waitFor();
    assert.ok(!(await log()).some(row => provider.has(row.path)));
    await page.getByRole('textbox', { name: 'Mục tiêu nghiên cứu' }).fill('Fundamental quality persistence');
    await page.getByRole('button', { name: 'Sinh giả thuyết' }).click();
    await page.getByRole('textbox', { name: 'Giả thuyết 1' }).fill('Edited hypothesis for persistence');
    await page.getByRole('button', { name: 'Dùng giả thuyết để soạn chỉ dẫn' }).click();
    assert.match(await page.getByRole('textbox', { name: 'Chỉ dẫn sinh công thức' }).inputValue(), /Edited hypothesis/);
    await page.getByRole('button', { name: 'Sinh công thức', exact: true }).click();
    await page.getByRole('checkbox', { name: 'Chọn công thức 1' }).check();
    await page.getByText('Unknown field: unavailable_field', { exact: true }).waitFor();
    await page.locator('.shell-content').evaluate(node => { node.scrollTop = 0; });
    await page.screenshot({ path: join(out, 'alpha-lab.png'), fullPage: true });
    await page.setViewportSize({ width: 375, height: 844 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth &&
      document.querySelector('.research-columns').getBoundingClientRect().right <= innerWidth));
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.getByRole('button', { name: 'Xem bản nháp Simulation' }).click();
    let transfer = page.getByRole('region', { name: 'Bản nháp từ Alpha Lab' });
    await transfer.getByText(sample.expressions[0], { exact: true }).waitFor();
    assert.equal(await transfer.getByText(sample.expressions[1], { exact: true }).count(), 0);
    await page.getByRole('button', { name: 'Dùng trong biểu mẫu' }).click();
    assert.equal(await page.locator('main textarea').first().inputValue(), sample.expressions[0]);

    await page.goBack();
    await page.getByRole('button', { name: 'Xem bản nháp Evolution' }).click();
    transfer = page.getByRole('region', { name: 'Bản nháp từ Alpha Lab' });
    await transfer.getByText(sample.expressions[0], { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Dùng trong biểu mẫu' }).click();
    assert.equal(await page.getByRole('textbox', { name: 'Công thức đầu vào' }).inputValue(), sample.expressions[0]);
    await page.getByRole('button',{name:'Xem trước · 0 sim'}).click();
    await page.getByRole('checkbox',{name:'select 1',exact:true}).check();
    await page.getByRole('button',{name:'Send 1 selected to Simulation'}).click();
    const evolved=page.getByRole('region',{name:'Bản nháp từ Evolution'});
    await evolved.getByText('rank(close)',{exact:true}).waitFor();
    await evolved.getByText(/INDUSTRY.*decay 4.*trunc 0.08/).waitFor();
    await evolved.getByRole('button',{name:'Dùng trong biểu mẫu'}).click();
    assert.equal(await page.locator('main textarea').first().inputValue(),'rank(close)');
    await page.goBack();
    await page.waitForURL('**/evolution*');
    await page.evaluate(() => {
      const state = history.state;
      history.replaceState({ ...state, usr: { ...state.usr,
        alphaLabDraft: { ...state.usr.alphaLabDraft, market: { ...state.usr.alphaLabDraft.market, delay: 0 } } } }, '');
    });
    await page.reload();
    await page.getByRole('alert').filter({ hasText: 'Bản nháp khác tài khoản hoặc phạm vi thị trường.' }).waitFor();
    assert.equal(await page.getByRole('button', { name: 'Dùng trong biểu mẫu' }).count(), 0);

    await page.goBack();
    await page.getByRole('link', { name: 'Xem bản nháp Chiến dịch Regular' }).click();
    transfer = page.getByRole('region', { name: 'Bản nháp từ Alpha Lab' });
    await transfer.getByText(sample.expressions[0], { exact: true }).waitFor();
    await page.screenshot({ path: join(out, 'handoff-regular.png'), fullPage: true });
    assert.ok(!(await log()).some(row => row.path.endsWith('/drafts')));
    await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/campaigns/drafts') && response.ok()),
      page.getByRole('button', { name: 'Lưu nháp', exact: true }).click(),
    ]);
    await page.getByText('Đã lưu bản nháp. Có thể mở lại từ danh sách ca.', { exact: true }).waitFor();
    const records = await log();
    const llm = records.filter(row => provider.has(row.path));
    assert.deepEqual(llm.map(row => row.path), ['/api/research/run', '/api/generate/rewrite', '/api/generate/run']);
    assert.equal(llm[0].body.fields[0].id, sample.field);
    assert.equal(llm[0].body.region, 'USA');
    assert.equal(llm[2].body.universe, 'TOP3000');
    const saved = records.find(row => row.path.endsWith('/drafts')).body.proposal_plan.sources[0];
    assert.deepEqual(saved.expressions, [sample.expressions[0]]);
    assert.deepEqual(saved.fields, [sample.field]);
    assert.deepEqual(saved.datasets, [sample.dataset]);
    assert.equal(saved.universe, 'TOP3000');
    assert.equal(saved.kind, 'ALPHA_LAB');
    await writeFile(join(out, 'draft-payload.json'), JSON.stringify(saved, null, 2));
    await page.getByRole('button', { name: 'Xem trước', exact: true }).click();
    await page.getByText('Bản xem thử chỉ xác nhận bản nháp.', { exact: true }).waitFor();
    assert.ok(await page.getByRole('button', { name: /chạy/i }).isDisabled());
  });
  await writeFile(join(out, 'browser.json'), JSON.stringify({ results }, null, 2));
} finally {
  await browser.close();
}
