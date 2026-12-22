import assert from 'node:assert/strict';
import { chromium } from 'playwright-core';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { campaignPath, fixtureOwner, secondOwner, fixtureSecret, startAuthFixture } from './katyusha030.auth.fixture.mjs';

const [dist, out] = process.argv.slice(2);
const fixture = await startAuthFixture(dist);
const origin = fixture.url;
const allowed = new Set(['/api/data/options/sync', '/api/account-research/sync', '/api/settings/login/begin', '/api/settings/login/complete',
  '/api/session/telegram/renew', '/api/settings/providers/gemini/test', '/api/settings/keys']);
const checks = [], outside = [], blocked = [], errors = [];
let browser;
try {
  browser = await chromium.launch({ channel: 'msedge', headless: true,
    args: ['--disable-background-networking', '--disable-sync', '--no-first-run'] });
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce',
    permissions: ['clipboard-read', 'clipboard-write'] });
  await context.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) { outside.push(url.origin); return route.abort(); }
    if (request.method() !== 'GET' && !(request.method() === 'POST' && allowed.has(url.pathname))) {
      blocked.push(request.method() + ' ' + url.pathname);
      return route.abort();
    }
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  page.on('pageerror', error => errors.push(error.message));
  const log = async () => (await (await context.request.get(origin + '/__fixture/log')).json()).requests;
  const open = path => page.goto(origin + path);
  const heading = name => page.getByRole('heading', { name, exact: true });
  const button = name => page.getByRole('button', { name, exact: true });
  const signIn = () => button('Sign in to BRAIN');
  const submitLogin = async () => {
    const response = page.waitForResponse(reply => reply.url().endsWith('/api/settings/login/begin'));
    await signIn().click();
    await response;
  };
  const renew = () => page.getByRole('dialog', { name: 'Renew your BRAIN session' });
  const refresh = () => page.evaluate(() => window.dispatchEvent(new CustomEvent('ace-session-required')));
  const checkHidden = async () => {
    const src = await page.content();
    const stored = await page.evaluate(() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)]));
    assert.equal(src.includes(fixtureSecret) || stored.includes(fixtureSecret), false);
  };

  const deep = '/simulate#draft';
  await open(deep);
  await heading('Sign in to continue').waitFor();
  await page.setViewportSize({ width: 375, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.screenshot({ path: join(out, 'sign-in-375.png') });
  await page.setViewportSize({ width: 1280, height: 800 });
  assert.equal(await page.locator('.shell').count(), 0);
  assert.ok((await log()).every(req => ['/api/session/status', '/api/settings/login/status', '/api/session/telegram/status'].includes(req.path)));
  fixture.setLogin('fail');
  await page.getByLabel('Email', { exact: true }).fill('offline@example.test');
  const password = page.getByLabel('Password', { exact: true });
  assert.equal(await password.getAttribute('type'), 'password');
  assert.equal(await password.getAttribute('autocomplete'), 'current-password');
  await page.evaluate(secret => navigator.clipboard.writeText(secret), fixtureSecret);
  await password.focus();
  await page.keyboard.press('Control+v');
  assert.equal(await password.inputValue(), fixtureSecret);
  await password.press('Enter');
  await page.getByRole('alert').waitFor();
  await checkHidden();
  assert.equal(await password.getAttribute('aria-invalid'), 'true');
  assert.deepEqual(fixture.offered.at(-1), { method: 'begin', credentials: true, force: false });
  fixture.setLogin('bad_url');
  await password.fill(fixtureSecret);
  await signIn().click();
  await page.getByText('Liên kết xác minh không hợp lệ. Hãy thử lại từ ACE Studio.').waitFor();
  assert.equal(await page.getByRole('link', { name: /Open biometrics/ }).count(), 0);
  fixture.setLogin('biometrics');
  await password.fill(fixtureSecret);
  await signIn().click();
  const biometric = page.getByRole('link', { name: /Open biometrics/ });
  await biometric.waitFor();
  assert.equal(new URL(await biometric.getAttribute('href'), origin).origin, origin);
  const before = (await log()).length;
  await button('Finish biometrics').click();
  await page.getByText('Đang xác nhận tài khoản BRAIN…', { exact: true }).waitFor();
  assert.equal(await page.locator('.shell').count(), 0);
  assert.ok((await log()).slice(before).every(req => req.path.startsWith('/api/session/') || req.path.startsWith('/api/settings/login/')));
  fixture.setSession('identity');
  const profileRead = page.waitForResponse(reply => reply.url().endsWith('/api/session/profile'));
  await profileRead;
  assert.equal(await page.locator('.shell').count(), 0);
  fixture.setSession('valid');
  await heading('Simulation').waitFor();
  assert.equal(page.url(), origin + deep);
  checks.push('Cold deep link, keyboard paste/submit, scoped biometrics and server-confirmed identity');

  const formula = page.locator('main.shell-content textarea').first();
  await formula.fill('rank(fixture_saved_draft)');
  fixture.setSession('expired');
  await refresh();
  await heading('Sign in to continue').waitFor();
  assert.equal(await formula.count(), 0);
  assert.equal((await page.content()).includes('rank(fixture_saved_draft)'), false);
  fixture.setLogin('done');
  await page.getByText('Có thông tin đăng nhập đã lưu').waitFor();
  await submitLogin();
  fixture.setSession('valid');
  await heading('Simulation').waitFor();
  assert.equal(await formula.inputValue(), 'rank(fixture_saved_draft)');
  assert.equal(page.url(), origin + deep);
  checks.push('Expiry locks all content and same-account sign-in restores the draft and destination');

  fixture.setSession('expired');
  await refresh();
  await heading('Sign in to continue').waitFor();
  await page.getByText('Có thông tin đăng nhập đã lưu').waitFor();
  await submitLogin();
  fixture.setSession('valid', secondOwner);
  await heading('Simulation').waitFor();
  assert.notEqual(await formula.inputValue(), 'rank(fixture_saved_draft)');
  assert.equal(new URL(page.url()).hash, '');
  checks.push('Account change discards old navigation state and separates the draft');

  fixture.setSession('renewal', secondOwner);
  await page.reload();
  await renew().waitFor();
  await page.locator('.shell-content h1').filter({ hasText: /^Simulation$/ }).waitFor();
  await renew().getByText('Có thông tin đăng nhập đã lưu').waitFor();
  await page.screenshot({ path: join(out, 'renewal.png') });
  await page.keyboard.press('Escape');
  await renew().waitFor({ state: 'hidden' });
  await heading('Simulation').waitFor();
  assert.equal(fixture.offered.filter(entry => entry.method === 'telegram').length, 0);
  await open('/settings?section=session');
  await renew().waitFor();
  await renew().getByRole('button', { name: 'Xác thực qua Telegram', exact: true }).click();
  await renew().getByText(/Mở Telegram/).waitFor();
  assert.equal(fixture.offered.filter(entry => entry.method === 'telegram').length, 1);
  fixture.setSession('valid', secondOwner);
  await renew().waitFor({ state: 'hidden' });
  await heading('Phiên ACE').waitFor();
  assert.equal(new URL(page.url()).search, '?section=session');
  checks.push('Renewal opens once, cancels with Escape and waits for Telegram verification after an explicit click');

  const settingsStart = (await log()).length;
  await open('/settings?section=ai');
  await heading('AI & Models').waitFor();
  const key = page.getByLabel('API key', { exact: true });
  assert.equal(await key.getAttribute('type'), 'password');
  assert.equal(await key.inputValue(), '');
  await page.getByText('Đã cấu hình', { exact: true }).first().waitFor();
  assert.equal(await page.getByLabel('Model', { exact: true }).inputValue(), 'fixture-text-model');
  await checkHidden();
  assert.ok((await log()).slice(settingsStart).filter(req => req.path.endsWith('/models')).every(req => req.query.live === 'false'));
  assert.ok((await log()).slice(settingsStart).every(req => !req.path.endsWith('/test')));
  await page.screenshot({ path: join(out, 'ai-settings.png') });
  await button('Test selected provider').click();
  await page.getByText('Không xác minh được kết nối provider.', { exact: true }).waitFor();
  await checkHidden();
  await key.fill(fixtureSecret);
  await button('Save key').click();
  await page.waitForFunction(() => document.querySelector('input[type=password]')?.value === '');
  await checkHidden();
  await page.getByRole('link', { name: 'Telegram', exact: true }).click();
  await page.getByText(/Đã liên kết.*1234/).waitFor();
  for (const cmd of ['status','renew','jobs','quota','health','help']) {
    await page.getByText('/'+cmd,{exact:true}).first().waitFor();
  }
  await checkHidden();
  fixture.setConfigured(false);
  await button('Làm mới trạng thái').click();
  await page.getByText('Chưa liên kết', { exact: true }).waitFor();
  assert.ok(await button('Liên kết bot đã cấu hình').isDisabled());
  await page.getByRole('link', { name: 'AI & Models', exact: true }).click();
  await page.getByText('Chưa cấu hình', { exact: true }).first().waitFor();
  await checkHidden();
  await page.getByRole('link', { name: 'Hiển thị', exact: true }).click();
  await page.getByLabel('Giao diện', { exact: true }).selectOption('light');
  await page.getByLabel('Mật độ', { exact: true }).selectOption('comfortable');
  await page.reload();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
  assert.equal(await page.locator('html').getAttribute('data-density'), 'comfortable');
  await page.getByRole('link', { name: 'Hỗ trợ & phiên bản', exact: true }).click();
  await button('Report an issue').click();
  await page.getByRole('dialog', { name: 'Report an issue' }).waitFor();
  await page.keyboard.press('Escape');
  await page.getByRole('dialog', { name: 'Report an issue' }).waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement?.textContent === 'Report an issue');
  checks.push('AI and Telegram use masked profile data, no implicit provider test, scoped settings restore on reload');

  fixture.setSession('expired', secondOwner);
  fixture.setConfigured(true);
  const localStart = (await log()).length;
  await open(campaignPath);
  const loginLink = page.getByRole('link', { name: 'Xác minh phiên ACE' });
  await loginLink.waitFor();
  assert.ok((await log()).slice(localStart).every(req => req.path.startsWith('/api/ops-center/campaigns')));
  await loginLink.click();
  await heading('Sign in to continue').waitFor();
  fixture.setLogin('done');
  await page.getByText('Có thông tin đăng nhập đã lưu').waitFor();
  await submitLogin();
  fixture.setSession('valid', secondOwner);
  const campaign = new URL(campaignPath, origin);
  await page.waitForURL(url => url.pathname === campaign.pathname &&
    url.searchParams.get('region') === campaign.searchParams.get('region') &&
    url.searchParams.get('campaign') === campaign.searchParams.get('campaign'));
  await heading('System Observer').waitFor();
  fixture.setSession('expired', secondOwner);
  await loginLink.click();
  await heading('Sign in to continue').waitFor();
  await page.getByText('Có thông tin đăng nhập đã lưu').waitFor();
  await submitLogin();
  fixture.setSession('valid', fixtureOwner);
  await page.waitForURL(url => url.pathname === campaign.pathname && !url.searchParams.has('campaign'));
  await heading('Chiến dịch Regular').waitFor();
  await page.getByText('Chưa có chiến dịch đã lưu.').waitFor();
  assert.equal(new URL(page.url()).searchParams.has('campaign'), false);
  checks.push('LocalCampaigns keeps scoped reads, restores the same account and drops a previous account’s campaign');

  assert.deepEqual(outside, []);
  assert.deepEqual(blocked, []);
  assert.deepEqual(errors, []);
  await writeFile(join(out, 'browser.json'), JSON.stringify({ checks, outside, blocked, errors, ownerCount: 2,
    browser: browser.version(), authActions: fixture.offered.map(entry => entry.method) }, null, 2));
} finally {
  await browser?.close();
  await fixture.close();
}
