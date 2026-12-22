const assert = require('node:assert/strict');
const { mkdir, writeFile } = require('node:fs/promises');
const { join } = require('node:path');

const [dist, out] = process.argv.slice(2);
assert.ok(dist && out);
const probe = process.argv.includes('--probe');
const release = process.argv.includes('--release');
const sizes = [[375, 844, 1], [768, 900, 1], [844, 390, 1], [1280, 720, 1], [1440, 900, 1], [1280, 720, 2]];
const pending = '.route-loading, .auth-checking';
const main = 'main.shell-content';
const allowedReads = new Set(['GET', 'HEAD']);
const writes = new Set(['POST /api/data/options/sync', 'POST /api/account-research/sync']);

async function measure(page, selector) {
  return page.locator(selector).evaluate(surface => {
    const root = document.documentElement;
    const header = document.querySelector('.shell > .header');
    const oversized = [...surface.querySelectorAll('*')].filter(el => {
      if (el.clientWidth <= 0 || el.scrollWidth <= el.clientWidth + 2) return false;
      const scroll = getComputedStyle(el).overflowX;
      return scroll === 'visible';
    }).slice(0, 12).map(el => [el.tagName, String(el.className).slice(0, 100), el.clientWidth, el.scrollWidth]);
    return {
      width: innerWidth, height: innerHeight, dpr: devicePixelRatio, appZoom: getComputedStyle(root).zoom,
      visualScale: visualViewport.scale, document: root.scrollWidth, surface: surface.scrollWidth,
      client: surface.clientWidth, header: header?.scrollWidth, headerClient: header?.clientWidth,
      theme: root.dataset.theme, density: root.dataset.density, oversized,
    };
  });
}

async function checkFocus(locator) {
  await assert.doesNotReject(() => locator.evaluate(el => {
    if (document.activeElement !== el || !el.matches(':focus-visible')) throw Error('No visible keyboard focus');
    const style = getComputedStyle(el);
    if (style.outlineStyle === 'none' || parseFloat(style.outlineWidth) < 2) throw Error('Focus outline missing');
    const bounds = el.getBoundingClientRect();
    const container = el.closest('dialog, main');
    const visible = container?.getBoundingClientRect();
    const left = Math.max(0, visible?.left ?? 0);
    const top = Math.max(0, visible?.top ?? 0);
    const right = Math.min(innerWidth, visible?.right ?? innerWidth);
    const bottom = Math.min(innerHeight, visible?.bottom ?? innerHeight);
    if (bounds.left < left - 1 || bounds.top < top - 1 || bounds.right > right + 1 || bounds.bottom > bottom + 1) {
      throw Error('Focus outside viewing area ' + JSON.stringify({ bounds, left, right, top, bottom }));
    }
    const hit = document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    if (hit !== el && !el.contains(hit)) throw Error('Focus covered by ' + hit?.className);
  }), 'Focused control must be outlined and on screen');
}

async function renderedColors(locator, focus = false) {
  return locator.evaluate((element, inspectFocus) => {
    const style = getComputedStyle(element);
    const ink = inspectFocus ? style.outlineColor : style.color;
    const start = inspectFocus && parseFloat(style.outlineOffset) >= 0 ? element.parentElement : element;
    for (let layer = start; layer; layer = layer.parentElement) {
      const fill = getComputedStyle(layer).backgroundColor;
      if (fill !== 'rgba(0, 0, 0, 0)') return { ink, fill };
    }
    throw Error('No painted backdrop for contrast sample');
  }, focus);
}

async function mainTest() {
  const { startFixture, releaseWorkspaces } = await import('./katyusha030.fixture.mjs');
  const { startExecutionFixture } = await import('./katyusha030.execution.fixture.mjs');
  const { launchNativeEdgeZoom } = await import('./nativeEdgeZoom.mjs');
  const { DISPLAY_STORAGE_KEYS } = await import('../src/lib/terminalPreferences.mjs');
  const { auditTerminalContrast, computedContrastRatio } = await import('../src/styles/terminalContrast.mjs');
  await mkdir(out, { recursive: true });
  const fixture = await startFixture(dist, { scenario: 'wide' }, 'handoff');
  const execution = await startExecutionFixture(dist);
  const offline = new Set([fixture.url, execution.url]);
  const requests = [], errors = [], matrix = [], failures = [], keyboard = [], runtimeContrast = [];
  let context;
  const baseCampaign = '/ops-center/campaigns?region=USA';
  const storyPages = [
    ['Overview', '/', main, null, 'Tổng quan'], ['Data Explorer', '/data', main, null, 'Data Explorer'],
    ['Alpha Lab', '/generate', main, null, 'Alpha Lab'], ['Simulation', '/simulate', main, null, 'Simulation'],
    ['Memetic', '/memetic', main, null, 'Memetic'], ['Evolution', '/evolution', main, null, 'TPE + MAP-Elites'],
    ['Results', '/results', main], ['Ops Center', '/ops-center', main, null, 'Ops Center'],
    ['Campaigns', baseCampaign, 'main', null, 'Chiến dịch Regular'],
    ['System Observer', execution.campaignPath, 'main', execution.url, 'System Observer'],
    ['Audit', execution.campaignPath + '&audit=observer', 'main', execution.url, 'System Observer'],
    ['Sign-in', '/', '.auth-landing', null, 'Sign in to continue', 'signed_out'],
    ['Renewal', '/', '.login-renew[open]', null, 'Renew your BRAIN session', 'renewal'],
  ];
  const pages = release ? [
    ...Object.entries(releaseWorkspaces).map(([path, [name, root]]) =>
      [path === '/' ? 'Overview' : name, path, main + ' > ' + root, null, path === '/results' ? null : name]),
    ...storyPages.slice(-2),
  ] : storyPages;
  const evidence = async (name, task) => {
    try { await task(); keyboard.push(name); }
    catch (error) { failures.push({ name, error: error.message }); }
  };
  try {
    const browser = await launchNativeEdgeZoom(out, {
      reducedMotion: 'reduce', hasTouch: true, permissions: ['clipboard-read', 'clipboard-write'],
    });
    context = browser.context;
    const { page, setZoom } = browser;
    page.setDefaultTimeout(6000);
    const cdp = await context.newCDPSession(page);
    const engine = await cdp.send('Browser.getVersion');
    page.on('pageerror', error => errors.push(error.message));
    await context.route('**/*', route => {
      const request = route.request();
      const url = new URL(request.url());
      if (offline.has(url.origin) && (allowedReads.has(request.method()) || writes.has(request.method() + ' ' + url.pathname))) {
        return route.continue();
      }
      requests.push({ method: request.method(), url: request.url() });
      return route.abort();
    });
    let state = 'signed_in';
    async function setState(session) {
      if (session === state) return;
      const response = await context.request.post(fixture.url + '/__fixture/state', { data: { session } });
      assert.ok(response.ok());
      state = session;
    }
    async function open(path, origin = fixture.url) {
      await page.goto(origin + path, { waitUntil: 'domcontentloaded' });
      await page.waitForFunction(selector => Array.from(document.querySelectorAll(selector)).every(element =>
        !element.getClientRects().length || getComputedStyle(element).visibility === 'hidden'), pending);
    }
    const themes = probe ? ['dark'] : ['dark', 'light'];
    const densities = probe ? ['standard'] : ['standard', 'comfortable'];
    for (const theme of themes) for (const density of densities) {
      for (const origin of offline) {
        await open('/', origin);
        await page.evaluate(({ keys, theme, density }) => {
          localStorage.setItem(keys.theme, theme);
          localStorage.setItem(keys.density, density);
        }, { keys: DISPLAY_STORAGE_KEYS, theme, density });
      }
      for (const [width, height, zoom] of (probe ? [sizes[0], sizes[2], sizes[5]] : sizes)) {
        await page.setViewportSize({ width, height });
        await setState('signed_in');
        const currentZoom = new Map();
        for (const [name, path, surface, host, title, session = 'signed_in'] of pages) {
          const label = [name, theme, density, width + '×' + height, zoom * 100 + '%'].join(' / ');
          const origin = host || fixture.url;
          try {
            await setState(session);
            await open(path, origin);
            if (currentZoom.get(origin) !== zoom) {
              assert.equal(await setZoom(zoom), zoom);
              currentZoom.set(origin, zoom);
            }
            if (title) await page.getByRole('heading', { name: title, exact: true }).waitFor();
            if (name === 'Audit') await page.getByRole('region', { name: 'Bảng kiểm toán đã lọc' }).waitFor();
            if (path === '/results') await page.getByRole('button', { name: 'View full alpha expression' }).first().waitFor();
            await page.locator(surface).waitFor();
            await page.waitForFunction(expected => innerWidth === expected, width / zoom);
            await page.evaluate(() => document.fonts.ready);
            const values = await measure(page, surface);
            if (release) {
              const bottom = await page.locator(surface).evaluate(el => {
                const scroller = el.closest('.shell-content');
                if (scroller) {
                  scroller.scrollTop = scroller.scrollHeight;
                  return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
                }
                window.scrollTo(0, document.documentElement.scrollHeight);
                return scrollY + innerHeight >= document.documentElement.scrollHeight - 1;
              });
              assert.ok(bottom, 'Bottom of workspace is unreachable');
            }
            matrix.push({ name, theme, density, width, height, zoom, values });
            assert.deepEqual([values.width, values.height, values.dpr, values.visualScale, values.appZoom,
              values.theme, values.density], [width / zoom, height / zoom, zoom, 1, '1', theme, density]);
            assert.ok(values.document <= values.width && values.surface <= values.client + 1 &&
              (values.header ?? 0) <= (values.headerClient ?? 0) + 1, JSON.stringify(values));
            if (theme === 'dark' && density === 'standard' && name === 'System Observer' && zoom === 2) {
              await page.screenshot({ path: join(out, 'observer-edge-200.png') });
            }
            if (theme === 'light' && density === 'comfortable' && name === 'Overview' && width === 375) {
              await page.screenshot({ path: join(out, 'overview-edge-375.png') });
            }
          } catch (error) { failures.push({ name: label, error: error.message }); }
        }
        await setState('signed_in');
      }
    }
    await page.setViewportSize({ width: 1280, height: 720 });
    await open('/');
    assert.equal(await setZoom(2), 2);
    await evidence('Drawer: keyboard focus, Escape and return', async () => {
      const drawer = page.getByRole('button', { name: 'Open navigation' });
      await page.keyboard.press('Tab');
      await checkFocus(drawer);
      assert.ok((await drawer.boundingBox()).height >= 44, 'Navigation touch target below 44 CSS px');
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog');
      await dialog.waitFor();
      await checkFocus(dialog.getByRole('button', { name: 'Close navigation' }));
      assert.match(await dialog.ariaSnapshot(), /dialog "Workspace navigation"/);
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
      await page.waitForFunction(() => document.activeElement?.ariaLabel === 'Open navigation');
      await checkFocus(drawer);
    });
    await evidence('Command Bar: keyboard search, Escape and return', async () => {
      const opener = page.getByRole('button', { name: 'Open Command Bar' });
      await opener.focus();
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog');
      await dialog.waitFor();
      await checkFocus(dialog.getByRole('combobox'));
      await page.keyboard.type('DATA');
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
      await page.waitForFunction(() => document.activeElement?.ariaLabel === 'Open Command Bar');
      await checkFocus(opener);
    });
    await evidence('Review tabs: arrow moves focus and reveals the target', async () => {
      await page.setViewportSize({ width: 375, height: 844 });
      await open('/ops-center');
      assert.equal(await setZoom(1), 1);
      const strip = page.getByRole('tablist', { name: 'Ops Center' });
      const first = strip.getByRole('tab').first();
      await first.focus();
      const last = strip.getByRole('tab').last();
      await page.keyboard.press('End');
      await checkFocus(last);
      assert.ok(await strip.evaluate(el => el.scrollLeft > 0), 'Tab strip did not reveal the last tab');
    });
    await evidence('Review table: keyboard scroll stays inside the region', async () => {
      await open(execution.campaignPath + '&audit=observer', execution.url);
      assert.equal(await setZoom(1), 1);
      const region = page.getByRole('region', { name: 'Bảng kiểm toán đã lọc' });
      await region.waitFor();
      assert.match(await region.getAttribute('aria-describedby'), /./);
      await region.focus();
      await checkFocus(region);
      await page.keyboard.press('ArrowRight');
      await page.waitForFunction(() => document.activeElement.scrollLeft > 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollLeft), 0);
    });
    await evidence('Observer at 200%: keyboard filter and dialog Escape restore focus', async () => {
      await page.setViewportSize({ width: 1280, height: 720 });
      await open(execution.campaignPath, execution.url);
      assert.equal(await setZoom(2), 2);
      const filters = page.locator('details.observer-filters');
      const filter = filters.locator('summary');
      await filter.focus();
      await page.keyboard.press('Enter');
      const arm = filters.getByRole('combobox').first();
      await arm.waitFor();
      await arm.press('ArrowDown');
      await page.waitForURL(/arm=SINGLE/);
      const pause = page.getByRole('button', { name: 'Tạm dừng', exact: true });
      await pause.focus();
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog', { name: 'Tạm dừng chiến dịch' });
      await dialog.waitFor();
      await checkFocus(dialog.getByRole('button', { name: 'Đóng', exact: true }));
      await page.keyboard.press('Tab');
      await checkFocus(dialog.getByRole('button', { name: 'Xác nhận lệnh' }));
      const screenshot = await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
      await writeFile(join(out, 'observer-dialog-edge-200.png'), Buffer.from(screenshot.data, 'base64'));
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
      await checkFocus(pause);
    });
    await evidence('Long alpha: full expression, Escape collapse and focus return', async () => {
      await page.setViewportSize({ width: 375, height: 844 });
      await open('/results');
      assert.equal(await setZoom(1), 1);
      const expand = page.getByRole('button', { name: 'View full alpha expression' }).first();
      await expand.waitFor();
      await expand.focus();
      await page.keyboard.press('Enter');
      const collapse = page.getByRole('button', { name: 'Collapse alpha expression' }).first();
      await checkFocus(collapse);
      const code = page.locator('.alpha-cell[data-expanded=true] code').first();
      const expression = await code.textContent();
      assert.ok(expression.length > 300 && !expression.endsWith('…'));
      await page.keyboard.press('Tab');
      await checkFocus(page.locator('.alpha-cell[data-expanded=true]').getByRole('button', { name: 'Copy the full alpha' }));
      await page.keyboard.press('Enter');
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()), expression);
      await page.screenshot({ path: join(out, 'results-edge-375.png') });
      await page.keyboard.press('Escape');
      await collapse.waitFor({ state: 'hidden' });
      await checkFocus(expand);
    });
    const tokenContrast = auditTerminalContrast();
    for (const item of tokenContrast) assert.deepEqual(item.failures, []);
    for (const theme of themes) await evidence('Computed contrast: ' + theme, async () => {
      await open('/');
      await page.evaluate(({ key, theme }) => localStorage.setItem(key, theme), { key: DISPLAY_STORAGE_KEYS.theme, theme });
      await open('/');
      const primary = page.getByRole('link', { name: 'Chiến dịch Regular', exact: true }).first();
      const ghost = page.locator('.overview-links').getByRole('link', { name: 'Alpha Lab' });
      async function sample(name, locator, minimum, focus = false) {
        const colors = await renderedColors(locator, focus);
        const ratio = computedContrastRatio(colors.ink, colors.fill);
        runtimeContrast.push({ theme, name, minimum, ratio, ...colors });
        assert.ok(ratio >= minimum, `${theme} ${name}: ${ratio.toFixed(2)} < ${minimum}`);
      }
      await sample('Primary text', primary, 4.5);
      await primary.hover();
      await sample('Hovered primary text', primary, 4.5);
      await primary.focus();
      await sample('Focus inside filled primary action', primary, 3, true);
      await ghost.hover();
      await sample('Hovered ghost text', ghost, 4.5);
      await ghost.focus();
      await sample('Focus around ghost action', ghost, 3, true);
      await sample('Preview state text', page.locator('.workspace-environment'), 4.5);
      await open(execution.campaignPath, execution.url);
      await page.evaluate(({ key, theme }) => localStorage.setItem(key, theme), { key: DISPLAY_STORAGE_KEYS.theme, theme });
      await page.reload();
      const diagram = page.getByRole('list', { name: 'Các bước trong chiến dịch' });
      const step = diagram.getByRole('button', { name: /Quality Guards/ });
      await step.focus();
      await page.keyboard.press('Space');
      await page.waitForURL(/node=guard/);
      await sample('Selected Observer step text', step, 4.5);
      const badge = page.locator('.review-badge[data-tone="warn"]').first();
      await sample('Observer warning text', badge, 4.5);
      const pause = page.getByRole('button', { name: 'Tạm dừng', exact: true });
      await pause.focus();
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog', { name: 'Tạm dừng chiến dịch' });
      const confirm = dialog.getByRole('button', { name: 'Xác nhận lệnh' });
      await dialog.waitFor();
      await page.keyboard.press('Tab');
      await checkFocus(confirm);
      await sample('Observer confirmation text', confirm, 4.5);
      await sample('Focus around Observer confirmation', confirm, 3, true);
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
    });
    await evidence('Forced colors and reduced motion keep the keyboard indicator', async () => {
      await page.emulateMedia({ forcedColors: 'active', reducedMotion: 'reduce' });
      await open('/');
      const drawer = page.getByRole('button', { name: 'Open navigation' });
      await drawer.focus();
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog');
      await dialog.waitFor();
      await checkFocus(dialog.getByRole('button', { name: 'Close navigation' }));
      const media = await dialog.evaluate(el => ({
        forced: matchMedia('(forced-colors: active)').matches,
        reduced: matchMedia('(prefers-reduced-motion: reduce)').matches,
        name: getComputedStyle(el).animationName, motion: document.documentElement.dataset.motion,
      }));
      assert.deepEqual(media, { forced: true, reduced: true, name: 'none', motion: 'reduce' });
      await page.keyboard.press('Escape');
    });
    const terminalLog = await (await context.request.get(fixture.url + '/__fixture/log')).json();
    const executionLog = await (await context.request.get(execution.url + '/__fixture/log')).json();
    const report = {
      engine: engine.product, edge: engine.userAgent.match(/Edg\/[\d.]+/)?.[0],
      profiles: matrix.length, pages: pages.map(([name]) => name), failure_count: failures.length,
      keyboard, runtimeContrast, tokenContrast, errors, blocked: requests,
      fixture_effects: terminalLog.effects.length + executionLog.effects.length,
      campaign_changes: execution.changes.length,
      nativeZoom: matrix.filter(row => row.zoom === 2).length,
    };
    await Promise.all([
      writeFile(join(out, 'layout-matrix.json'), JSON.stringify({ matrix, failures }, null, 2)),
      writeFile(join(out, 'browser.json'), JSON.stringify(report, null, 2)),
    ]);
    console.log(JSON.stringify(report));
    if (failures.length) console.error(JSON.stringify(failures.slice(0, 16), null, 2));
    assert.deepEqual(errors, []);
    assert.deepEqual(requests, []);
    assert.equal(report.fixture_effects + report.campaign_changes, 0);
    assert.equal(failures.length, 0);
    if (release) {
      assert.equal(matrix.length, 624);
      assert.equal(report.nativeZoom, 104);
    }
  } finally {
    await context?.close();
    await Promise.all([fixture.close(), execution.close()]);
  }
}

mainTest().catch(error => { console.error(error); process.exitCode = 1; });
