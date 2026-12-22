import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { startFixture, fixtureRegion, fixtureCampaignId } from './katyusha030.fixture.mjs';
import { OPS_CENTER_TABS, buildOpsCenterPath } from '../src/features/ops_center/opsCenterModel.mjs';
import { QUALITY_GUARDS_TABS, buildQualityGuardsPath } from '../src/features/quality_guards/qualityGuardsModel.mjs';
import { RESCUE_TUNER_TABS, buildRescueTunerPath } from '../src/features/rescue_tuner/rescueTunerModel.mjs';
import { SUBMISSION_HUB_TABS, buildSubmissionHubPath } from '../src/features/submission_hub/submissionHubModel.mjs';

const [dist, out] = process.argv.slice(2);
const fixture = await startFixture(dist);
const screens = join(out, 'reader-screens');
await mkdir(screens, { recursive: true });
const smoke = [], reads = [], outside = [], blocked = [], errors = [];
let browser;
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  await context.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== fixture.url) { outside.push(url.origin); return route.abort(); }
    const bootSync = request.method() === 'POST' && ['/api/account-research/sync', '/api/data/options/sync'].includes(url.pathname);
    if (request.method() !== 'GET' && !bootSync) { blocked.push(url.pathname); return route.abort(); }
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', error => errors.push(error.message));
  const open = path => page.goto(fixture.url + path);
  const heading = name => page.getByRole('heading', { name, exact: true });
  for (const [tabs, path] of [
    [OPS_CENTER_TABS, buildOpsCenterPath], [QUALITY_GUARDS_TABS, buildQualityGuardsPath],
    [RESCUE_TUNER_TABS, buildRescueTunerPath], [SUBMISSION_HUB_TABS, buildSubmissionHubPath],
  ]) {
    for (const tab of tabs) {
      const entry = path(tab.id);
      await open(entry);
      const active = page.getByRole('tab', { name: tab.label, exact: true, selected: true });
      await active.waitFor();
      await page.locator('[role="tabpanel"]:visible').waitFor();
      const panel = await active.getAttribute('aria-controls');
      assert.equal(await page.locator('[role="tabpanel"]:visible').getAttribute('id'), panel);
      smoke.push({ path: entry, tab: tab.id, label: tab.label, panel });
    }
  }
  for (const [id, title] of [
    ['workspace', 'Nhãn nghiên cứu'], ['session', 'Phiên ACE'], ['display', 'Hiển thị'],
    ['ai', 'AI & Models'], ['telegram', 'Telegram'], ['about', 'Phiên bản ACE Studio'],
  ]) {
    const path = '/settings?section=' + id;
    await open(path);
    await heading(title).waitFor();
    smoke.push({ path, label: title });
  }
  await open('/forge');
  await heading('AutoPilot').waitFor();
  smoke.push({ path: '/forge', label: 'AutoPilot' });
  const heuristicTitle = 'Tìm kiếm lân cận & nối đường (VNS / Path Relinking)';
  await open('/evolution');
  await page.getByRole('button', { name: heuristicTitle, exact: true }).press('Enter');
  await heading(heuristicTitle).waitFor();
  assert.equal(new URL(page.url()).searchParams.get('lab'), 'heuristics');
  await page.getByText('Mã kỹ thuật 022', { exact: true }).waitFor();
  await page.getByText('Tìm biến thể quanh các alpha tốt và khám phá các công thức trung gian giữa hai alpha đầu vào.',
    { exact: true }).waitFor();
  const studyType = page.getByLabel(/^Loại ca/);
  await studyType.selectOption({ label: 'So sánh A/B' });
  assert.equal(await studyType.inputValue(), 'ab');
  const allocation = page.getByLabel(/^Phân bổ nhánh B/);
  await allocation.selectOption({ label: 'Phân bổ thích nghi' });
  assert.equal(await allocation.inputValue(), 'adaptive');
  smoke.push({ path: '/evolution?lab=heuristics', label: heuristicTitle });
  await open('/super');
  await page.getByRole('button', { name: 'Adaptive Search · TPE + MAP-Elites' }).press('Enter');
  await page.locator('section[aria-label="Adaptive Search"]').waitFor();
  smoke.push({ path: '/super', label: 'Adaptive Search' });
  await open('/results?source=all&view=watchlist');
  await heading('Alpha đang theo dõi').first().waitFor();
  smoke.push({ path: '/results?source=all&view=watchlist', label: 'Watchlist' });

  const observer = '/ops-center/campaigns?region=' + fixtureRegion + '&campaign=' + fixtureCampaignId;
  for (const [name, path, title, evidence] of [
    ['overview', '/', 'Tổng quan', [page.getByText('Dữ liệu giả lập', { exact: true }).first(),
      page.getByRole('progressbar', { name: 'Sim mới đã nhận trong trần ca' })]],
    ['campaigns', '/ops-center/campaigns?region=USA', 'Chiến dịch Regular', [
      page.getByRole('button', { name: 'Tạo chiến dịch', exact: true }), page.getByText(/Đang khóa tạo ca mới và gửi nhóm/)]],
    ['observer', observer, 'System Observer', [page.getByRole('list', { name: 'Các bước trong chiến dịch' }).getByRole('button', { name: /Quality Guards/ }),
      page.getByText('Dữ liệu giả lập', { exact: true }).first()]],
    ['settings-ai', '/settings?section=ai', 'AI & Models', [
      page.getByText(/Tải model trực tuyến và kiểm tra kết nối chỉ chạy khi bạn yêu cầu/),
      page.getByRole('button', { name: 'Test selected provider' })]],
    ['settings-display', '/settings?section=display', 'Hiển thị', [
      page.getByLabel('Giao diện', { exact: true }), page.getByLabel('Mật độ', { exact: true })]],
  ]) {
    await open(path);
    await heading(title).waitFor();
    for (const signal of evidence) await signal.waitFor();
    const snapshot = await page.locator('main').first().ariaSnapshot();
    const artifact = name + '.png';
    await page.screenshot({ path: join(screens, artifact) });
    reads.push({ name, path, title, screenshot: artifact, snapshot });
  }
  const log = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  assert.deepEqual(log.effects, []);
  assert.deepEqual(outside, []);
  assert.deepEqual(blocked, []);
  assert.deepEqual(errors, []);
  await writeFile(join(out, 'routes.json'), JSON.stringify({ smoke, reads, outside, blocked, errors,
    effects: log.effects.length, browser: browser.version() }, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
