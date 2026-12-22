import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { startResultsFixture } from './katyusha030.results.fixture.mjs';

const [dist, out] = process.argv.slice(2);
const fixture = await startResultsFixture(dist);
const errors = [], outside = [], writes = [], checks = [];
let browser;
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  await context.route('**/*', route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== fixture.url) { outside.push(url.origin); return route.abort(); }
    if (req.method() !== 'GET') {
      writes.push(req.method() + ' ' + url.pathname);
      if (!['/api/data/options/sync', '/api/account-research/sync'].includes(url.pathname)) return route.abort();
    }
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(6000);
  page.on('pageerror', error => errors.push(error.message));
  const label = title => page.getByLabel(title, { exact: true });
  const apply = () => page.getByRole('button', { name: 'Áp dụng bộ lọc' }).click();
  const rows = () => page.getByRole('region', { name: 'Danh sách alpha', exact: true });
  const returnLibrary = () => page.getByRole('link', { name: 'Về kho alpha chung' }).click();
  await page.goto(fixture.url + '/results?source=all');
  await page.getByRole('heading', { name: 'Kho alpha chung', exact: true }).waitFor();
  await label('Region').fill('TWN');
  await label('Universe').fill('TOP500');
  await label('Từ ngày').fill('2026-12-01');
  await label('Đến ngày').fill('2026-12-31');
  await label('Nguồn').selectOption('memetic_legacy');
  await label('Delay').selectOption('1');
  await label('Trạng thái').selectOption('corr_only');
  await apply();
  await rows().getByText('twn-sample-01', { exact: true }).waitFor();
  assert.equal(await rows().getByRole('row').count(), 51);
  assert.equal(new URL(page.url()).searchParams.get('source'), 'all');
  assert.equal(new URL(page.url()).searchParams.get('lib_source'), 'memetic_legacy');
  await page.getByRole('button', { name: 'Trang sau' }).click();
  const result = rows().getByRole('row').filter({ hasText: 'twn-sample-51' });
  await result.getByText('twn-sample-51', { exact: true }).waitFor();
  assert.equal(await rows().getByRole('row').count(), 3);
  assert.equal(await result.getByRole('link', { name: 'twn-sample-51' }).getAttribute('href'),
    'https://platform.worldquantbrain.com/alpha/twn-sample-51');
  assert.equal(await result.getByText('0.000', { exact: true }).count(), 2);
  assert.match(await result.innerText(), /Chờ corr/);
  const bookmark = page.url();
  await result.getByRole('link', { name: 'Chi tiết alpha' }).click();
  await page.getByRole('tab', { name: 'Check BRAIN' }).click();
  const ledger = page.getByRole('region', { name: 'Kiểm tra BRAIN' });
  await ledger.getByText('WARNING', { exact: true }).waitFor();
  assert.match(await ledger.getByRole('row').filter({ hasText: 'SELF_CORRELATION' }).innerText(), /\b0\b/);
  assert.match(await ledger.getByRole('row').filter({ hasText: 'PROD_CORRELATION' }).innerText(), /PENDING/);
  await page.getByRole('tab', { name: 'PnL và hiệu năng' }).click();
  await page.getByText('Train', { exact: true }).first().waitFor();
  await page.getByText('2021-01-01', { exact: false }).first().waitFor();
  await page.getByRole('tab', { name: 'Nguồn gốc' }).click();
  await page.getByRole('link', { name: 'library:twn-sample-01', exact: true }).click();
  await page.getByRole('heading', { name: /Hồ sơ alpha library:twn-sample-01/ }).waitFor();
  await returnLibrary();
  assert.equal(page.url(), bookmark);
  await rows().getByText('twn-sample-51', { exact: true }).waitFor();
  assert.equal(await label('Trạng thái').inputValue(), 'corr_only');
  await page.goBack();
  await page.getByRole('heading', { name: /Hồ sơ alpha library:twn-sample-01/ }).waitFor();
  await page.goForward();
  await rows().getByText('twn-sample-51', { exact: true }).waitFor();
  checks.push('Filters, page 2, Dossier, parent lineage and browser history');
  assert.equal(fixture.sent.length, 0);
  const showExport = () => page.getByRole('button', { name: 'Xem phạm vi xuất' }).click();
  const dialog = page.getByRole('dialog', { name: 'Xuất kho alpha' });
  await label('ID hoặc công thức').fill('chưa áp dụng');
  assert.ok(await page.getByRole('button', { name: 'Xem phạm vi xuất' }).isDisabled());
  await label('ID hoặc công thức').fill('');
  await showExport();
  await dialog.getByText(/52 alpha/).waitFor();
  assert.match(await dialog.innerText(), /TWN.*TOP500/s);
  assert.equal(fixture.sent.length, 0);
  for (const format of ['csv', 'json']) {
    const downloaded = page.waitForEvent('download');
    await dialog.getByRole('button', { name: 'Tải ' + format.toUpperCase() }).click();
    const file = await downloaded;
    const data = await readFile(await file.path(), 'utf8');
    assert.equal(file.suggestedFilename(), 'katyusha-alphas.' + format);
    const ids = format === 'csv' ? data.trim().split(/\r?\n/).slice(1).map(line => line.split(',')[0]) :
      JSON.parse(data).items.map(item => item.alpha_id);
    assert.deepEqual(ids, fixture.sent[0].ids);
    assert.equal(ids.length, 52);
    assert.equal(ids[0], 'twn-sample-01');
    assert.equal(fixture.sent.at(-1).offset, undefined);
    assert.equal(fixture.sent.at(-1).status, 'corr_only');
  }
  await page.screenshot({ path: join(out, 'export-preview.png') });
  fixture.denyExport(403);
  await dialog.getByRole('button', { name: 'Tải CSV' }).click();
  await dialog.getByRole('alert').getByText('Phiên hoặc quyền xuất không còn hiệu lực.').waitFor();
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'hidden' });
  assert.equal(fixture.sent.length, 2);
  checks.push('Preview, whole filtered CSV/JSON, permission denial and Escape');
  for (const [state, id] of [['pass', 'twn-pass'], ['fail', 'twn-fail'], ['warning', 'twn-warning'],
      ['pending', 'twn-pending'], ['unverified', 'twn-unverified']]) {
    await label('Trạng thái').selectOption(state);
    await apply();
    await rows().getByText(id, { exact: true }).waitFor();
    assert.equal(await rows().getByRole('row').count(), 2);
  }
  checks.push('PASS, FAIL, WARNING, pending, missing and numeric zero');
  await rows().getByRole('link', { name: 'Chi tiết alpha' }).first().click();
  await page.evaluate(() => {
    const key = 'ace2-research:fixture-account';
    const saved = JSON.parse(localStorage.getItem(key));
    localStorage.setItem(key, JSON.stringify({ ...saved, ctx: { ...saved.ctx, region: 'KOR', universe: 'TOP500' } }));
  });
  await page.reload();
  await rows().getByText('twn-sample-01', { exact: true }).waitFor();
  assert.equal(new URL(page.url()).searchParams.get('alpha'), null);
  assert.equal(await label('Trạng thái').inputValue(), '');
  checks.push('Changing workspace market invalidates the previous bookmark');
  await label('Trạng thái').selectOption('corr_only');
  await apply();
  await rows().getByText('twn-sample-01', { exact: true }).waitFor();
  await rows().getByRole('link', { name: 'Chi tiết alpha' }).first().click();
  fixture.switchAccount();
  await page.reload();
  await page.getByText('other-account', { exact: true }).waitFor();
  assert.equal(new URL(page.url()).searchParams.get('lib_status'), null);
  assert.equal(new URL(page.url()).searchParams.get('alpha'), null);
  assert.equal(await label('Region').inputValue(), '');
  await page.getByRole('link', { name: 'Đang theo dõi', exact: true }).click();
  await page.getByRole('heading', { name: 'Alpha đang theo dõi' }).waitFor();
  checks.push('Switch account drops old filter and dossier before reads');

  const screens = [
    ['/quality-guards', 'Quality Guards & Radar', ['Preflight', 'Cách ly', 'Direction Radar', 'IS-Status Ladder', 'Phân loại lỗi']],
    ['/rescue-tuner', 'Rescue Combo Tuner', ['Phòng khám Alpha', 'Tổ hợp', 'Tối ưu settings', 'Kiểm định độ bền', 'Lịch sử']],
    ['/ops-center', 'Ops Center', ['Overfit và chế độ thị trường', 'Tri thức và ROI', 'MCP và Osmosis', 'Lịch sử']],
    ['/osmosis', 'Osmosis Allocator', ['Hiện trạng', 'Lập phương án', 'So sánh', 'Áp dụng & đối soát', 'Lịch sử']],
    ['/submission-hub', 'Submission Hub', ['OS Pool & Local Corr', 'Power Pool & ATOM Inbox',
      'Kho Chờ Nộp & 17-Pyramid', 'Genius 6D & What-If', 'Lịch sử & Xuất']],
    ['/portfolio', 'Portfolio Lab', []], ['/my-alphas', 'My Alphas', []], ['/graph', 'Research Graph', []],
  ];
  let tabs = 0;
  for (const [path, name, labels] of screens) {
    await page.goto(fixture.url + path);
    await page.getByRole('heading', { name, exact: true }).waitFor();
    for (const label of labels) {
      const tab = page.getByRole('tab', { name: label, exact: true });
      await tab.click();
      await page.waitForFunction(id => {
        const panel = document.getElementById(id);
        return panel && !panel.hidden;
      }, await tab.getAttribute('aria-controls'));
      assert.equal(await tab.getAttribute('aria-selected'), 'true');
      tabs++;
    }
  }
  checks.push('Guard, Rescue, Ops, Osmosis, Submission Hub, Portfolio, My Alphas and Graph read-only smoke');

  await page.setViewportSize({ width: 375, height: 844 });
  await page.goto(fixture.url + '/results?source=all');
  await rows().getByText('other-account', { exact: true }).waitFor();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.screenshot({ path: join(out, 'results-narrow.png') });
  const log = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  for (const kind of ['near-miss', 'negation', 'field-gap']) {
    assert.ok(log.requests.some(req => req.method === 'GET' && req.path === `/api/rescue-tuner/clinic/${kind}/scans` &&
      req.status === 200 && req.query.limit === '1'), `Missing read of saved ${kind} scan`);
  }
  assert.equal(log.effects.length, 0);
  assert.deepEqual(outside, []);
  assert.deepEqual(errors, []);
  assert.deepEqual([...new Set(writes)].filter(path =>
    !['POST /api/data/options/sync', 'POST /api/account-research/sync'].includes(path)), []);
  await writeFile(join(out, 'browser.json'), JSON.stringify({ checks, csv: 52, json: 52, outside, errors,
    tabs, screens: screens.length, fixture_effects: log.effects.length, browser: browser.version() }, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
