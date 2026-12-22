import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';

export async function launchNativeEdgeZoom(directory, options = {}) {
  const extension = join(directory, 'zoom-extension');
  await mkdir(extension);
  await Promise.all([
    writeFile(join(extension, 'manifest.json'), JSON.stringify({
      manifest_version: 3, name: 'Fixture Zoom', version: '1', permissions: ['tabs'],
      background: { service_worker: 'zoom.js' },
    })),
    writeFile(join(extension, 'zoom.js'), 'chrome.runtime.onInstalled.addListener(() => {});'),
  ]);
  const context = await chromium.launchPersistentContext(join(directory, 'edge-profile'), {
    channel: 'msedge', headless: true, viewport: { width: 1280, height: 720 }, ...options,
    ignoreDefaultArgs: ['--disable-extensions'],
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run',
      '--enable-unsafe-extension-debugging', '--disable-extensions-except=' + extension, '--load-extension=' + extension],
  });
  try {
    const page = context.pages()[0];
    let worker = context.serviceWorkers()[0];
    if (!worker) {
      const cdp = await context.newCDPSession(page);
      const started = context.waitForEvent('serviceworker', { timeout: 12000 });
      await cdp.send('Extensions.loadUnpacked', { path: extension });
      worker = await started;
    }
    return {
      context, page,
      setZoom: zoom => worker.evaluate(async value => {
        const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
        await chrome.tabs.setZoom(tab.id, value);
        return chrome.tabs.getZoom(tab.id);
      }, zoom),
    };
  } catch (error) {
    await context.close();
    throw error;
  }
}
