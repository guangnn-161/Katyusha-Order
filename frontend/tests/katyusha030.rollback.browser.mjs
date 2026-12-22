import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { startFixture, fixtureCampaignId, fixtureRegion } from './katyusha030.fixture.mjs';

const [dist, baseline, out] = process.argv.slice(2);
assert.ok(dist && baseline && out);
const fixture = await startFixture(dist);
const observer = '/ops-center/campaigns?region=' + fixtureRegion + '&campaign=' + fixtureCampaignId;
const url = new URL(observer, fixture.url);
const api = '/api/ops-center/campaigns/' + fixtureCampaignId + '/observer?region=' + fixtureRegion;
const screens = join(out, 'screens');
await mkdir(screens, { recursive: true });
const hash = body => createHash('sha256').update(body).digest('hex');
const shots = [
  ['overview', '/', 'Tổng quan', 'System Overview'],
  ['campaigns', '/ops-center/campaigns?region=' + fixtureRegion, 'Chiến dịch Regular', 'Chiến dịch Regular'],
  ['observer', observer, 'System Observer', 'System Observer'],
];
const stages = [], comparisons = {}, outside = [], blocked = [], errors = [];
let browser;
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  await context.route('**/*', route => {
    const request = route.request();
    const dest = new URL(request.url());
    if (dest.origin !== fixture.url) { outside.push(dest.origin); return route.abort(); }
    const sync = request.method() === 'POST' && ['/api/account-research/sync', '/api/data/options/sync'].includes(dest.pathname);
    if (request.method() !== 'GET' && !sync) { blocked.push(dest.pathname); return route.abort(); }
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  page.on('pageerror', error => errors.push(error.message));
  for (const [label, bundle, titleField] of [
    ['candidate', dist, 2], ['baseline', baseline, 3], ['restored', dist, 2],
  ]) {
    await fixture.switchBundle(bundle);
    const file = await readFile(join(bundle, 'index.html'), 'utf8');
    const reference = [...file.matchAll(/(?:src|href)="(\/assets\/[^"]+)"/g)].map(match => match[1]);
    assert.ok(reference.some(location => location.endsWith('.js')));
    const assets = {};
    for (const location of reference) {
      const response = await context.request.get(fixture.url + location);
      assert.equal(response.status(), 200);
      assets[location] = hash(await response.body());
      assert.equal(assets[location], hash(await readFile(join(bundle, location.slice(1)))));
    }
    const stageShots = label === 'restored' ? shots.slice(-1) : shots;
    for (const row of stageShots) {
      const [screen, path] = row;
      await page.goto(fixture.url + path);
      const heading = page.getByRole('heading', { name: row[titleField], exact: true }).first();
      await heading.waitFor();
      if (screen === 'overview' && label !== 'baseline') await page.getByRole('progressbar', { name: 'Sim mới đã nhận trong trần ca' }).waitFor();
      await page.evaluate(() => document.fonts.ready);
      const measure = await heading.evaluate(h1 => {
        const run = document.querySelector('.campaign029-local');
        const root = run || document.querySelector('.shell-content');
        const bounds = root.getBoundingClientRect();
        return {
          viewport: [innerWidth, innerHeight], documentWidth: document.documentElement.scrollWidth,
          workWidth: Math.round(bounds.width), titleSize: parseFloat(getComputedStyle(h1).fontSize),
          title: h1.textContent.trim(), navWidth: Math.round(document.querySelector('.shell > aside')?.getBoundingClientRect().width || 0),
        };
      });
      if (label !== 'restored') {
        const image = label + '-' + screen + '.png';
        await page.screenshot({ path: join(screens, image), animations: 'disabled' });
        (comparisons[screen] ??= {})[label] = { image, ...measure };
      }
    }
    assert.equal(new URL(page.url()).pathname, url.pathname);
    assert.equal(new URL(page.url()).searchParams.get('campaign'), fixtureCampaignId);
    const response = await context.request.get(fixture.url + api);
    assert.equal(response.status(), 200);
    const { scope_key, campaign, budget, watermark } = await response.json();
    stages.push({ label, indexSha256: hash(file), assets, scope_key, campaign, budget, watermark });
  }
  const [candidate, previous, restored] = stages;
  assert.notEqual(candidate.indexSha256, previous.indexSha256);
  assert.deepEqual(candidate.assets, restored.assets);
  for (const stage of stages) {
    assert.deepEqual(stage.campaign, candidate.campaign);
    assert.deepEqual(stage.budget, candidate.budget);
    assert.equal(stage.scope_key, candidate.scope_key);
    assert.equal(stage.watermark, candidate.watermark);
  }
  const log = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  assert.deepEqual(log.effects, []);
  assert.deepEqual(outside, []);
  assert.deepEqual(blocked, []);
  assert.deepEqual(errors, []);
  await writeFile(join(out, 'rollback.json'), JSON.stringify({ stages, comparisons, outside, blocked, errors,
    effects: log.effects.length, browser: browser.version() }, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
