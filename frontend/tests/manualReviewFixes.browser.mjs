import assert from 'node:assert/strict';
import { chromium } from 'playwright-core';
import { startTerminalFixture } from './terminalUi028.fixture.mjs';

const [dist, executablePath] = process.argv.slice(2);
const account = 'fixture-account';
const alphaId = 'fixture-robust-alpha';
const fingerprint = 'fixture-robust-fingerprint';
const hkg = { instrument: 'EQUITY', region: 'HKG', delay: 1, universe: 'TOP500' };
const glb = { ...hkg, region: 'GLB', universe: 'TOP3000' };
const expressions = Array.from({ length: 160 }, (_, i) => 'ts_rank(close, ' + (i + 2) + ')').join('\n');
const editorQueue = [{ label: 'Draft Batch HKG', expressions: [expressions.split('\n')[0]] }];
const alpha = {
  id: alphaId, alpha_id: alphaId, type: 'REGULAR', status: 'submitted', expression: 'rank(glb_field)',
  ...glb, settings: { ...glb, neutralization: 'INDUSTRY', decay: 7, truncation: .02 },
};
const options = [hkg, glb].map(market => ({ ...market, universes: [market.universe], neutralizations: ['INDUSTRY'] }));
const robustness = [];
const reruns = [];
const catalog = { datasets_ready: true, fields_ready: true, discovery_current: true };
const combo = 'ts_ir(stats.returns, 500)';
const outside = [], errors = [];
let completedEvidence = false;

const fixture = await startTerminalFixture({
  port: 0, dist, preview: true,
  extraRead({ endpoint, query }) {
    if (endpoint === '/data/options') return { body: { records: options } };
    if (endpoint === '/my-alphas') return { body: { alphas: [alpha], count: 1 } };
    if (endpoint === '/catalog/datasets') return { body: { catalog, datasets: [
      { id: query.get('region') === 'GLB' ? 'global-dataset' : 'hkg-dataset', fields_ready: true, field_status: 'ready' },
    ] } };
    if (endpoint === '/catalog/fields') {
      const fields = query.has('field_ids')
        ? [{ id: 'bounded_field', dataset_id: 'hkg-dataset', type: 'MATRIX' }]
        : [{ id: 'mounted_field', dataset_id: 'hkg-dataset', type: 'MATRIX' }];
      return { body: { fields, catalog } };
    }
    if (endpoint === '/analytics/results') return { body: { results: [{
      alpha_id: alphaId, expr: alpha.expression, region: 'TWN', delay: 1, universe: 'TOP500', passed: true,
      sharpe: 2.1, fitness: 2.0, turnover: .04, metrics: { investabilityConstrained: { sharpe: 2.24, fitness: 2.35, turnover: .0438 } },
    }] } };
    if (endpoint === '/analytics/alpha/' + alphaId + '/pnl') return { body: { pnl: null, yearly: [] } };
    if (endpoint === '/experiments/alpha/' + alphaId || endpoint === '/experiments/candidates/' + fingerprint) {
      return { body: { fingerprint, trials: [], evidence: [], lineage: [],
        evidence_debt: completedEvidence ? [] : [{ kind: 'ablation' }] } };
    }
    if (endpoint === '/experiments/candidates/' + fingerprint + '/diagnostics') return { body: {} };
    if (endpoint === '/meta/jobs/fixture-robust-job') {
      completedEvidence = true;
      return { body: { id: 'fixture-robust-job', status: 'done', kind: 'robustness',
        result: { fresh_calls: 0, cache_hits: 1, actions: [{ kind: 'ablation', status: 'unavailable', reason: 'no direct parent is recorded' }] } } };
    }
    if (endpoint === '/meta/jobs/fixture-rerun-job') return { body: { id: 'fixture-rerun-job', status: 'done', kind: 'batch-queue',
      result: { batches: [{ label: 'GLB · TOP3000', simulated: 1, passed: 1 }] } } };
  },
  extraWrite({ endpoint }) {
    if (endpoint === '/simulate/batch') return body => { reruns.push(body); return { job_id: 'fixture-rerun-job' }; };
    if (endpoint === '/experiments/candidates/' + fingerprint + '/robustness') {
      return body => { robustness.push(body); return { job_id: 'fixture-robust-job' }; };
    }
    if (endpoint === '/operators/check') return body => body.expression === 'ts_rank(close,)'
      ? { ok: false, issues: [{ code: 'PARSE', message: "unexpected token ')'" }] } : { ok: true, issues: [] };
    if (endpoint === '/super/adaptive-search/preview') return () => ({ error: 'Invalid COMBO expression' });
    if (endpoint === '/super/validate') return () => ({ combo: [
      { expr: '1', ok: true, issues: [] },
      { expr: combo, ok: false, issues: [{ code: 'UNKNOWN_OPERATOR', message: 'unknown operator ts_ir' }] },
    ] });
  },
});

let browser;
try {
  browser = await chromium.launch({
    ...(executablePath ? { executablePath } : { channel: 'msedge' }),
    headless: true, args: ['--disable-background-networking', '--disable-sync', '--no-first-run'],
  });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== fixture.url) { outside.push(url.origin); return route.abort(); }
    return route.continue();
  });
  await context.addInitScript(({account, hkg, expressions, editorQueue}) => {
    if (sessionStorage.getItem('manual-review-seeded')) return;
    sessionStorage.setItem('manual-review-seeded','1');
    localStorage.setItem('ace2-research:' + account, JSON.stringify({ ctx:hkg, selDatasets:['hkg-dataset'],
      selFields:['mounted_field','bounded_field','missing_field'], pending:['stale handoff'] }));
    const prefix = 'ace2:workspace:' + account + ':sim:';
    for (const [key, value] of Object.entries({ expr: expressions, queue: editorQueue, unis: ['TOP500'], testperiod: 'P1Y0M0D' })) {
      localStorage.setItem(prefix + (key === 'testperiod' ? key + ':v3' : key), JSON.stringify(value));
    }
  }, { account, hkg, expressions, editorQueue });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(error.message));
  page.setDefaultTimeout(10000);
  const go = (path) => page.goto(fixture.url + path);
  const checkDraft = async () => {
    await page.getByRole('heading', { name: 'Simulation', exact: true }).waitFor();
    assert.equal(await page.getByRole('textbox', { name: /Expressions \(One Per Line/ }).inputValue(), expressions);
    await page.getByText('1. Draft Batch HKG').waitFor({ state:'attached' });
    assert.equal(await page.getByRole('combobox', { name: /Test Period/i }).inputValue(), 'P1Y0M0D');
  };

  await go('/simulate');
  await checkDraft();
  await go('/my-alphas');
  await page.getByRole('button', { name:'Rerun', exact:true }).click();
  await page.getByRole('heading', { name:'My Alphas Rerun' }).waitFor();
  assert.equal(reruns.length, 0);
  await page.reload();
  await page.getByText('rank(glb_field)', { exact:false }).waitFor();
  await page.getByRole('button', { name:'Chạy lại các alpha đã chọn' }).click();
  await page.getByText('GLB · TOP3000 · PASS 1/1').waitFor();
  assert.equal(reruns.length, 1);
  assert.equal(reruns[0].batches[0].settings.region, 'GLB');
  assert.equal(reruns[0].batches[0].settings.decay, 7);
  await page.getByRole('link', { name:'Về bản nháp Simulation' }).click();
  await checkDraft();

  await go('/results');
  await page.getByRole('button', { name:alphaId, exact:true }).click();
  assert.equal(await page.getByRole('link', { name:'Open '+alphaId+' on BRAIN' }).first().getAttribute('href'),
    'https://platform.worldquantbrain.com/alpha/'+alphaId);
  await page.getByText('Sharpe 2.24 · Fitness 2.35 · Turnover 4.4%').waitFor();
  await page.getByRole('button', { name:'Analyse full record' }).click();
  await page.getByRole('dialog').getByRole('link', { name:'Open '+alphaId+' on BRAIN' }).waitFor();
  await page.getByRole('button', { name:'Close', exact:true }).click();
  await page.getByRole('button', { name:'Acquire next robustness evidence' }).click();
  await page.getByText(/1 reused · Ablation — no direct parent is recorded/).waitFor();
  assert.deepEqual(robustness, [{fresh_budget:8}]);

  await go('/operators');
  const sandbox = page.getByPlaceholder('e.g. keep(close, open, period=5)');
  const validate = page.getByRole('button', { name:'Validate', exact:true });
  await sandbox.fill('ts_rank(close, 20)');
  await validate.click();
  const valid = page.getByText('✓ valid', { exact:true });
  await valid.waitFor();
  await sandbox.fill('ts_rank(close,)');
  await valid.waitFor({ state:'hidden' });
  await validate.click();
  const invalid = page.getByText("unexpected token ')'", { exact:false });
  await invalid.waitFor();
  await sandbox.fill('ts_rank(close, 20)');
  await invalid.waitFor({ state:'hidden' });

  await go('/data');
  const region = page.locator('.dx-ctx').getByRole('combobox', { name:'Region', exact:true });
  assert.equal(await region.inputValue(),'HKG');
  await region.selectOption('GLB');
  await page.getByText('global-dataset', { exact:true }).first().waitFor();
  await region.selectOption('HKG');
  await page.getByRole('button', { name:'Mở 1 dataset', exact:true }).waitFor();
  await page.getByRole('button', { name:'Mở Alpha Lab' }).click();
  await page.getByText('2/3 field dùng được · 1 dataset').waitFor();
  await page.getByText('missing_field', { exact:true }).waitFor();

  await go('/super');
  await page.getByRole('button', { name:/Adaptive Search · TPE/ }).click();
  await page.getByRole('button', { name:'Xem dự toán' }).click();
  await page.getByRole('list', { name:'Chi tiết lỗi COMBO' }).getByText(/unknown operator ts_ir/).waitFor();

  assert.deepEqual(outside, []);
  assert.deepEqual(errors, []);
  console.log('Verified six UI changes against loopback fixtures with zero external requests.');
} finally {
  await browser?.close();
  await fixture.close();
}
