import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { startFixture } from './katyusha030.fixture.mjs';

const [dist, out, executablePath] = process.argv.slice(2);
const fixture = await startFixture(dist, { scenario: 'wide' });
const outside = [], unexpected = [], errors = [], profiles = [];
const sync = new Set(['/api/account-research/sync', '/api/data/options/sync']);
const expressions = Array.from({ length: 48 }, (_, i) => 'rank(ts_mean(fixture_a_000, ' + (i + 2) + '))');
const results = expressions.map((expr, i) => ({
  expr, alpha_id: 'offline-' + i, sharpe: 1.5, fitness: 1.1, passed: true, turnover: .2,
  universe: 'TOP3000', neutralization: 'INDUSTRY',
}));
const queues = Array.from({ length: 18 }, (_, i) => ({
  label: 'Offline batch ' + (i + 1), expressions: expressions.slice(i, i + 1),
}));
let browser;
try {
  browser = await chromium.launch({
    ...(executablePath ? { executablePath } : { channel: 'msedge' }),
    headless: true, args: ['--disable-background-networking', '--disable-sync', '--no-first-run'],
  });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  await context.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== fixture.url) { outside.push(url.origin); return route.abort(); }
    if (request.method() !== 'GET' && !(request.method() === 'POST' && sync.has(url.pathname))) {
      unexpected.push(request.method() + ' ' + url.pathname);
      return route.abort();
    }
    return route.continue();
  });
  await context.addInitScript(({ expressions, results, queues }) => {
    const store = (name, value) => localStorage.setItem('ace2:workspace:fixture-account:sim:' + name, JSON.stringify(value));
    store('expr', expressions.join('\n'));
    store('res', { passed: results.length, fresh_simulated: results.length, results });
    store('queue', queues);
  }, { expressions, results, queues });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', error => errors.push(error.message));
  const shell = page.locator('main.shell-content');
  const position = () => shell.evaluate(node => ({
    top: node.scrollTop, room: node.scrollHeight - node.clientHeight,
    viewport: innerWidth, document: document.documentElement.scrollWidth,
    dpr: devicePixelRatio, appZoom: getComputedStyle(document.documentElement).zoom,
  }));

  await page.goto(fixture.url + '/catalog');
  await page.getByRole('heading', { name: 'Data Catalog', exact: true }).waitFor();
  const control = await shell.boundingBox();
  await page.mouse.move(control.x + 24, control.y + 110);
  await page.mouse.wheel(0, 380);
  await page.waitForFunction(() => document.querySelector('.shell-content').scrollTop > 0);
  const catalog = await position();

  for (const [width, height] of [[1440, 900], [1280, 720], [375, 844]]) {
    await page.setViewportSize({ width, height });
    await page.goto(fixture.url + '/simulate');
    await page.getByRole('heading', { name: 'Simulation', exact: true }).waitFor();
    const table = page.getByRole('region', { name: 'Simulation results', exact: true });
    assert.equal(await table.getByRole('row').count(), results.length + 1);
    const lastBatch = page.getByText('18. Offline batch 18', { exact: true });
    await lastBatch.waitFor({ state: 'attached' });
    const before = await position();
    assert.equal(before.dpr, 1);
    assert.equal(before.appZoom, '1');
    assert.equal(before.document, before.viewport);

    const start = await (width > 1180 ? table : shell).boundingBox();
    await page.mouse.move(start.x + Math.min(75, start.width / 2), start.y + 36);
    await page.mouse.wheel(0, 420);
    try {
      await page.waitForFunction(top => document.querySelector('.shell-content').scrollTop > top, before.top, { timeout: 2300 });
    } catch {
      const panes = await page.locator('.simulation-workspace, .simulation-results-pane, .simulation-results-pane .table-scroll').evaluateAll(elements =>
        elements.map(element => ({ classes: element.className, overflow: getComputedStyle(element).overflowY,
          height: element.clientHeight, scrollHeight: element.scrollHeight, scrollTop: element.scrollTop })));
      assert.fail('Mouse wheel did not scroll Simulation workspace: ' + JSON.stringify({ width, height, before, after: await position(), catalog, panes }));
    }
    const scrolled = await position();
    const ready = () => lastBatch.evaluate(element => {
      const rect = element.getBoundingClientRect();
      const main = element.closest('.shell-content').getBoundingClientRect();
      return rect.top >= main.top && rect.bottom <= Math.min(main.bottom, innerHeight);
    });
    const wheelDistance = 850;
    const wheelLimit = Math.ceil(scrolled.room / wheelDistance) + 2;
    for (let attempt = 0; attempt < wheelLimit && !(await ready()); attempt++) {
      const prior = await position();
      if (prior.top >= prior.room - 1) break;
      await page.mouse.wheel(0, wheelDistance);
      await page.waitForFunction(top => document.querySelector('.shell-content').scrollTop > top,
        prior.top, { timeout: 1500 });
    }
    assert.ok(await ready(), 'Last Batch Queue row is not visible after wheeling');
    const after = await position();
    profiles.push({ width, height, before: before.top, firstWheel: scrolled.top, batchVisibleAt: after.top, scrollRoom: after.room });
  }
  const log = await (await context.request.get(fixture.url + '/__fixture/log')).json();
  assert.deepEqual(log.effects, []);
  assert.deepEqual(outside, []);
  assert.deepEqual(unexpected, []);
  assert.deepEqual(errors, []);
  const report = { browser: browser.version(), catalog, profiles, formulas: expressions.length, results: results.length,
    queueRows: queues.length, outside, unexpected, errors };
  await writeFile(join(out, 'simulation-scroll.json'), JSON.stringify(report, null, 2));
  console.log(JSON.stringify(report));
} finally {
  await browser?.close();
  await fixture.close();
}
