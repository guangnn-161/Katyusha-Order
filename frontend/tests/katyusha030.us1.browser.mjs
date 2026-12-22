import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { COMMAND_REGISTRY } from '../src/app/commandRegistry.mjs';
import { startFixture, fixtureCampaignId, fixtureRegion } from './katyusha030.fixture.mjs';

const [phase, dist, out] = process.argv.slice(2);
assert.ok(['baseline', 'mvp'].includes(phase) && dist && out);
const baseline = phase === 'baseline';
const release = process.argv.includes('--release');
const fixture = await startFixture(dist);
let browser;
const external = [], errors = [];
const bootSyncs = new Set(['/api/account-research/sync', '/api/data/options/sync']);
const campaignsPath = '/ops-center/campaigns?region=' + fixtureRegion;
const observerPath = campaignsPath + '&campaign=' + fixtureCampaignId;
const log = async context => (await context.request.get(fixture.url + '/__fixture/log')).json();
const head = (page, title) => page.getByRole('heading', { name: title, exact: true });
async function open(page, path, name) {
  await page.goto(fixture.url + path);
  await head(page, name).first().waitFor({ timeout: 12000 });
}
async function measureNavigation(page) {
  // Each destination is opened once before timing. Record click-to-screen time inside the browser.
  const samples = [];
  const sequence = [
    ['/generate', 'Alpha Lab'], ['/memetic', 'Memetic'], ['/simulate', 'Simulation'],
    ['/results', 'Results & Analytics'], ['/data', 'Data Explorer'], ['/settings', 'Settings'],
  ];
  for (let repeat = 0; repeat < 5; repeat++) {
    for (const [path, title] of sequence) {
      const link = page.getByRole('navigation', { name: 'Workspaces' }).locator('a[href="' + path + '"]');
      await link.evaluate(element => element.addEventListener('click', () => {
        window.aceTimingStart = performance.now();
      }, { once: true, capture: true }));
      await link.click();
      const ready = await page.waitForFunction(({ path, title }) => {
        const main = document.querySelector('main.shell-content');
        if (location.pathname !== path || main?.getAttribute('aria-label') !== title || !main.firstElementChild) return;
        const state = main.querySelector('.route-loading, [role="status"], h1, .ra-bar, .route-workspace, .mo-title');
        if (!state || !state.getClientRects().length || typeof window.aceTimingStart !== 'number') return;
        const elapsed = performance.now() - window.aceTimingStart;
        delete window.aceTimingStart;
        return elapsed;
      }, { path, title });
      const ms = Number((await ready.jsonValue()).toFixed(2));
      if (repeat > 0) samples.push({ path, title, ms });
    }
  }
  const withinSecond = samples.filter(sample => sample.ms <= 1000).length;
  assert.ok(samples.length >= 20 && withinSecond / samples.length >= 0.95, JSON.stringify(samples));
  return { samples, withinSecond, maxMs: Math.max(...samples.map(sample => sample.ms)) };
}

async function assertFits(page) {
  const size = await page.evaluate(() => {
    const header = document.querySelector('.header');
    return { vw: innerWidth, sw: document.documentElement.scrollWidth,
      headerWidth: header?.clientWidth, headerScroll: header?.scrollWidth };
  });
  assert.ok(size.sw <= size.vw && (size.headerWidth ?? 0) >= (size.headerScroll ?? 0), JSON.stringify(size));
}

try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  await ctx.route('**/*', route => {
    if (new URL(route.request().url()).origin === fixture.url) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  const page = await ctx.newPage();
  page.on('pageerror', error => errors.push(error.message));
  const overviewName = baseline ? 'System Overview' : 'Tổng quan';
  await open(page, '/', overviewName);
  let navigation = page.getByRole('navigation', { name: 'Workspaces' });
  await navigation.locator('a[href="/operators"]').waitFor();
  const targets = await navigation.locator('a').evaluateAll(links => links.map(a => a.getAttribute('href')));
  assert.equal(COMMAND_REGISTRY.length, 24);
  assert.ok(COMMAND_REGISTRY.every(command => targets.includes(command.path)));
  const found = [];
  let timing;
  if (!baseline) {
    assert.match(await page.locator('.header').innerText(), /Dữ liệu giả lập/);
    assert.ok(targets.includes('/ops-center/campaigns'));
    await page.getByRole('progressbar', { name: 'Sim mới đã nhận trong trần ca' }).waitFor();
    assert.equal(await page.getByRole('progressbar').getAttribute('value'), '28');
    assert.equal(await page.getByRole('progressbar').getAttribute('max'), '40');
  }
  await page.screenshot({ path: join(out, 'overview.png'), fullPage: true });
  if (!baseline) {
    if (release) {
      timing = await measureNavigation(page);
      await open(page, '/', overviewName);
    }
    const quickLinks = page.getByRole('region', { name: 'Lối vào nghiên cứu' });
    for (const [label, pathname] of [['Alpha Lab', '/generate'], ['Memetic', '/memetic'],
      ['Chiến dịch Regular', '/ops-center/campaigns'], ['Kho alpha chung', '/results']]) {
      const link = quickLinks.getByRole('link', { name: label, exact: true });
      await link.click();
      assert.equal(new URL(page.url()).pathname, pathname);
      found.push(label);
      await open(page, '/', overviewName);
    }
    const observer = page.getByRole('link', { name: 'Mở System Observer' }).first();
    await observer.click();
    assert.equal(new URL(page.url()).searchParams.get('campaign'), fixtureCampaignId);
    await head(page, 'System Observer').waitFor();
    found.push('System Observer');
    await open(page, '/', overviewName);
    const control = page.getByRole('button', { name: 'Open Command Bar' });
    await control.press('Enter');
    const query = page.getByRole('dialog', { name: 'Command Bar' }).getByRole('combobox');
    await query.fill('giả thuyết');
    await page.getByRole('option').filter({ hasText: 'Strategy Lab' }).waitFor();
    await query.press('Escape');
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Open Command Bar');
    await page.keyboard.press('Control+k');
    await query.fill('Orchestrator');
    await page.getByRole('option').filter({ hasText: 'Chiến dịch Regular' }).waitFor();
    await query.press('Enter');
    await head(page, 'Chiến dịch Regular').waitFor();
    assert.equal(new URL(page.url()).pathname, campaignsPath.split('?')[0]);
    await open(page, '/', overviewName);
    await page.setViewportSize({ width: 375, height: 844 });
    await assertFits(page);
    const menu = page.getByRole('button', { name: 'Open navigation' });
    await menu.press('Enter');
    navigation = page.getByRole('navigation', { name: 'Workspaces' });
    await navigation.getByRole('link', { name: 'Chiến dịch Regular' }).waitFor();
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Open navigation');
    await page.screenshot({ path: join(out, 'overview-narrow.png') });
    await page.setViewportSize({ width: 1440, height: 900 });
  }
  const before = (await log(ctx)).requests.length;
  await open(page, campaignsPath, 'Chiến dịch Regular');
  assert.ok(await page.getByRole('button', { name: 'Tạo chiến dịch' }).isDisabled());
  if (!baseline) await page.screenshot({ path: join(out, 'campaigns.png'), fullPage: true });
  await open(page, observerPath, 'System Observer');
  await page.screenshot({ path: join(out, 'observer.png'), fullPage: true });
  await assertFits(page);
  let records = await log(ctx);
  const cold = records.requests.slice(before);
  assert.ok(cold.every(req => req.path.startsWith('/api/ops-center/campaigns')), JSON.stringify(cold));
  if (!baseline) {
    await ctx.request.post(fixture.url + '/__fixture/state', { data: { scenario: 'empty' } });
    await open(page, campaignsPath, 'Chiến dịch Regular');
    await page.getByText('Chưa có chiến dịch đã lưu.', { exact: true }).waitFor();
    assert.ok(await page.getByRole('button', { name: 'Tạo chiến dịch' }).isDisabled());
    await ctx.request.post(fixture.url + '/__fixture/state', { data: { session: 'signed_out' } });
    await page.goto(fixture.url + campaignsPath);
    await page.getByText('Cần phiên ACE đã xác minh tại máy để xem chiến dịch.').waitFor();
    records = await log(ctx);
  }
  assert.deepEqual(records.effects, []);
  assert.ok(records.requests.every(r => ['GET', 'HEAD'].includes(r.method) || r.method === 'POST' && bootSyncs.has(r.path)),
    JSON.stringify(records.requests.filter(r => !['GET', 'HEAD'].includes(r.method))));
  assert.deepEqual(errors, []);
  assert.deepEqual(external, []);
  const result = { canonicalRoutes: COMMAND_REGISTRY.length, found, external: external.length,
    passiveEffects: records.effects.length, campaignReads: cold.length,
    reads: records.requests.filter(r => ['GET', 'HEAD'].includes(r.method)).length,
    catalogSyncs: records.requests.filter(r => r.method === 'POST' && r.path === '/api/data/options/sync').length,
    metricsSyncs: records.requests.filter(r => r.method === 'POST' && r.path === '/api/account-research/sync').length,
    browserVersion: browser.version(), narrow: !baseline, timing,
    actionsFromOverview: found.map(destination => ({ destination, actions: 1 })) };
  await writeFile(join(out, 'browser.json'), JSON.stringify(result, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
