import assert from 'node:assert/strict';
import { join } from 'node:path';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright-core';
import { campaignId, waitingId, startExecutionFixture } from './katyusha030.execution.fixture.mjs';

const [dist, out] = process.argv.slice(2);
assert.ok(dist && out);
const fixture = await startExecutionFixture(dist);
let browser;
const external = [], errors = [];
const heading = page => page.getByRole('heading', { name: 'System Observer', exact: true });
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  await context.route('**/*', route => {
    if (new URL(route.request().url()).origin === fixture.url) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(14000);
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(fixture.url + fixture.campaignPath);
  await heading(page).waitFor();
  const budget = page.getByRole('region', { name: 'Tình trạng nguồn' });
  await budget.getByText('TWN · TOP500 · D1 · INDUSTRY', { exact: false }).waitFor();
  const diagram = page.getByRole('list', { name: 'Các bước trong chiến dịch' });
  const guard = diagram.getByRole('button', { name: /Quality Guards/ });
  await guard.press('ArrowRight');
  await page.waitForFunction(() => document.activeElement?.textContent?.includes('Pilot'));
  await page.keyboard.press('Space');
  await page.waitForURL(/node=pilot/);
  await page.getByRole('link', { name: /Mở job/, exact: false }).first().click();
  await page.getByRole('region', { name: 'Job chiến dịch' }).waitFor();
  await page.getByRole('link', { name: 'Đóng chi tiết job' }).click();
  await page.getByRole('button', { name: 'Mở kiểm toán và xuất dữ liệu' }).click();
  await page.getByRole('region', { name: 'Bảng kiểm toán đã lọc' }).getByRole('link', { name: 'Biên nhận trong ca' }).first().waitFor();
  await page.getByRole('button', { name: 'Đóng kiểm toán' }).click();
  assert.equal(fixture.changes.length, 0);

  const controls = page.getByRole('region', { name: 'Điều khiển chiến dịch' });
  await controls.getByRole('button', { name: 'Tạm dừng', exact: true }).click();
  let review = page.getByRole('dialog');
  await review.getByText('Tạm dừng chiến dịch', { exact: true }).waitFor();
  assert.equal(fixture.changes.length, 0);
  await page.keyboard.press('Escape');
  await review.waitFor({ state: 'hidden' });
  assert.equal(fixture.changes.length, 0);
  await page.waitForFunction(() => document.activeElement?.textContent?.trim() === 'Tạm dừng');

  const reviewLink = controls.getByRole('button', { name: 'Duyệt quyền đối soát' });
  await reviewLink.click();
  review = page.getByRole('dialog');
  await review.getByText('Duyệt quyền đối soát', { exact: true }).waitFor();
  assert.equal(fixture.changes.length, 0);
  await review.getByRole('button', { name: 'Xác nhận danh sách' }).click();
  await controls.getByRole('button', { name: 'Yêu cầu đối soát' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click();
  await controls.getByText('Biên nhận đến muộn đã được ghi trong fixture.', { exact: true }).waitFor();
  assert.deepEqual(fixture.changes.map(row => row.route), ['approvals', 'reconcile']);
  assert.equal(fixture.changes[0].body.operation, 'RECONCILE_READ');
  assert.equal(fixture.changes[0].body.job_id, waitingId);
  assert.equal(fixture.changes[0].body.region, 'TWN');

  await controls.getByRole('button', { name: 'Duyệt gửi nhóm' }).click();
  await page.getByRole('dialog').waitFor();
  fixture.setMode('throttle');
  await page.getByText(/Nguồn tạm giới hạn.*429/).first().waitFor();
  await page.getByText(/Dữ liệu cũ/).first().waitFor();
  assert.ok(await page.getByRole('button', { name: 'Xác nhận danh sách' }).isDisabled());
  await page.keyboard.press('Escape');
  await controls.getByRole('button', { name: 'Tạm dừng', exact: true }).waitFor();
  assert.ok(await controls.getByRole('button', { name: 'Tạm dừng', exact: true }).isDisabled());
  const throttled = fixture.observerReads.filter(row => row.mode === 'throttle');
  assert.equal(throttled.length, 1);
  await page.locator('main').evaluate(el => { el.scrollTop = 0; });
  await page.screenshot({ path: join(out, 'observer-stale.png'), fullPage: true });

  fixture.setMode('late');
  await budget.getByText(/Đã bỏ qua phản hồi có mốc thấp hơn/).waitFor();
  const late = fixture.observerReads.find(row => row.mode === 'late');
  assert.ok(late.at - throttled[0].at >= 5900);
  assert.match(await budget.innerText(), /Sim mới nhận\s+2/);
  fixture.markReceipt();
  fixture.setMode('reset');
  await page.getByText(/Đã tải lại ảnh trạng thái/).first().waitFor();
  assert.match(await budget.innerText(), /Sim mới nhận\s+3/);
  assert.match(await budget.innerText(), /Suất còn giữ\s+2/);
  await page.goto(fixture.url + fixture.campaignPath);
  await heading(page).waitFor();
  assert.equal(fixture.changes.length, 2);
  await controls.getByRole('button', { name: 'Tạm dừng', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Xác nhận lệnh' }).click();
  await controls.getByRole('button', { name: 'Tiếp tục', exact: true }).waitFor();
  assert.deepEqual(fixture.changes.map(row => row.route), ['approvals', 'reconcile', 'control']);
  assert.equal(fixture.changes[2].body.command, 'PAUSE');
  fixture.setMode('locked');
  await page.getByText('Đang khóa gửi nhóm mới. Đối soát biên nhận vẫn khả dụng.').waitFor();
  assert.ok(await controls.getByRole('button', { name: 'Tiếp tục', exact: true }).isDisabled());
  await page.screenshot({ path: join(out, 'observer.png'), fullPage: true });
  await page.setViewportSize({ width: 375, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  fixture.setMode('expired');
  await page.getByText('Cần phiên ACE đã xác minh tại máy để xem chiến dịch.').waitFor();
  assert.equal(await heading(page).count(), 0);
  const all = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  assert.ok(all.requests.every(request => request.path.startsWith('/api/ops-center/campaigns')));
  assert.equal(fixture.changes.length, 3);

  await page.setViewportSize({ width: 1440, height: 900 });
  const routes = [
    ['/autopilot', 'AutoPilot'], ['/memetic', 'Memetic'], ['/evolution', 'TPE + MAP-Elites'],
    ['/evolution?lab=heuristics', 'Tìm kiếm lân cận & nối đường (VNS / Path Relinking)'], ['/super', 'SuperAlpha'], ['/ops-center', 'Ops Center'],
  ];
  for (const [path, title] of routes) {
    await page.goto(fixture.url + path);
    await page.getByRole('heading', { name: title, exact: true }).waitFor();
  }
  await page.goto(fixture.url + '/simulate');
  await page.locator('.simulation-control-pane textarea').first().fill('rank(fixture_a_000)');
  await page.getByRole('button', { name: /Run (Staged )?Simulation/ }).click();
  const simulation = page.getByRole('dialog', { name: 'Xác nhận mô phỏng' });
  await simulation.getByText('Cấu hình được chọn', { exact: true }).waitFor();
  await simulation.getByRole('button', { name: 'Đóng', exact: true }).click();
  assert.equal(await page.locator('.simulation-control-pane textarea').first().inputValue(), 'rank(fixture_a_000)');
  const after = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  assert.deepEqual(after.effects, all.effects);
  assert.deepEqual(errors, []);
  assert.deepEqual(external, []);
  await writeFile(join(out, 'browser.json'), JSON.stringify({ campaignId, actions: fixture.changes,
    passiveWrites: 0, external: external.length, reads: fixture.observerReads.length,
    tests: ['keyboard', 'evidence link', 'audit', 'cancel', 'approval', 'reconcile', '429 retry delay', 'stale',
      'old snapshot', 'late receipt', 'reload', 'pause', 'admission locked', 'expired', '375 px', 'simulation review'],
    executionScreens: routes.length + 1 }, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
