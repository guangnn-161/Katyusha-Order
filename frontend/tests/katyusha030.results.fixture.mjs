import { pathToFileURL } from 'node:url';
import { writeFile } from 'node:fs/promises';
import { startTerminalFixture } from './terminalUi028.fixture.mjs';

const first = 'fixture-account';
const second = 'fixture-second';
const date = '2026-12-07T13:30:00+07:00';
const states = ['pass', 'fail', 'warning', 'pending', 'unverified'];
const check = (name, status, value = null) => ({ name, status, value, source: 'BRAIN', updated_at: date });
const gates = status => [
  check('LOW_FITNESS', status === 'fail' ? 'FAIL' : ['corr_only', 'warning'].includes(status) ? 'WARNING' : 'PASS', 0),
  check('SELF_CORRELATION', status === 'unverified' ? 'UNMEASURED' : 'PASS', status === 'unverified' ? null : 0),
  check('PROD_CORRELATION', ['corr_only', 'pending'].includes(status) ? 'PENDING' :
    status === 'unverified' ? 'UNMEASURED' : 'PASS', null),
];
function row(id, status, region = 'TWN', overrides = {}) {
  const settings = { region, universe: region === 'TWN' ? 'TOP500' : 'TOP3000', delay: 1, neutralization: 'INDUSTRY' };
  const source = 'memetic_legacy';
  const alpha_id = id;
  return { alpha_id, alpha_type: 'REGULAR', source, sources: [source], alpha_url: 'https://platform.worldquantbrain.com/alpha/' + id,
    dossier_key: 'library:' + id, watched: false, expression: 'rank(ts_mean(fixture_quality, 22))',
    ...settings, settings, date, status: status === 'pass' ? 'pass' : 'done', check_status: status,
    sharpe: 1.27, fitness: 0, turnover: 0.11, self_corr: status === 'unverified' ? null : 0, prod_corr: null,
    records: [{ source, phase: 'train', status: 'done', run_id: 'fixture-run', date,
      checks: Object.fromEntries(gates(status).map(value => [value.name, value])) }], ...overrides };
}
const records = {
  [first]: [...Array.from({ length: 52 }, (_, i) => row('twn-sample-' + String(i + 1).padStart(2, '0'), 'corr_only')),
    ...states.map(status => row('twn-' + status, status)), row('usa-pass', 'pass', 'USA'),
    row('twn-wrong-source', 'corr_only', 'TWN', { source: 'simulation', sources: ['simulation'] }),
    row('twn-old', 'corr_only', 'TWN', { date: '2026-11-15T12:00:00+07:00' })],
  [second]: [row('other-account', 'pass', 'USA')],
};
const columns = ['alpha_id', 'region', 'universe', 'delay', 'fitness', 'self_corr', 'prod_corr', 'expression', 'check_status'];
const csv = rows => '\ufeff' + [columns.join(','), ...rows.map(item => columns.map(key => {
  const value = item[key] ?? '';
  return /[",\r\n]/.test(value) ? '"' + String(value).replaceAll('"', '""') + '"' : value;
}).join(','))].join('\r\n') + '\r\n';

export async function startResultsFixture(dist) {
  let owner = first;
  let denied = 0;
  const sent = [];
  const day = value => value.slice(0, 10);
  const path = '/results?source=all&lib_source=memetic_legacy&lib_region=TWN&lib_universe=TOP500&lib_delay=1&lib_date_from=2026-12-01';
  const fixture = await startTerminalFixture({ port: 0, dist, preview: true, extraRead({ endpoint, query, state }) {
    if (['/session', '/session/status', '/session/profile'].includes(endpoint) && state.session === 'signed_in') {
      return { body: { ok: true, state: 'valid', remaining: 7200, user_id: owner, display_name: 'Offline Research' } };
    }
    if (endpoint === '/memetic/library') {
      const format = query.get('format');
      if (denied && format) return { status: denied, body: { message: 'Phiên hoặc quyền xuất không còn hiệu lực.' } };
      const matches = records[owner].filter(item => {
        const exact = [['status', 'check_status'], ['kind', 'alpha_type'], ['region', 'region'],
          ['universe', 'universe'], ['delay', 'delay'], ['source', 'source']];
        return exact.every(([filter, field]) => !query.get(filter) || query.get(filter) === String(item[field])) &&
          (!query.get('date_from') || day(item.date) >= query.get('date_from')) &&
          (!query.get('date_to') || day(item.date) <= query.get('date_to')) &&
          (!query.get('q') || (item.alpha_id + ' ' + item.expression).includes(query.get('q')));
      });
      const offset = Number(query.get('offset')) || 0;
      if (format) {
        sent.push({ ...Object.fromEntries(query), owner, ids: matches.map(item => item.alpha_id) });
        return format === 'csv' ? { type: 'text/csv; charset=utf-8', body: csv(matches) } :
          { body: { items: matches, total: matches.length } };
      }
      return { body: { items: matches.slice(offset, offset + 50), total: matches.length,
        next_offset: offset + 50 < matches.length ? offset + 50 : null } };
    }
    if (endpoint.startsWith('/heuristics/alphas/')) {
      const ref = decodeURIComponent(endpoint.slice('/heuristics/alphas/'.length));
      const item = records[owner].find(row => row.dossier_key === ref);
      if (!item) return { status: 404, body: { error: 'Hồ sơ ngoài tài khoản hiện tại.' } };
      const measure = value => ({ value, unit: 'ratio', source: 'synthetic_fixture', start: '2021-01-01', end: '2022-12-31' });
      return { body: { overview: { kind: 'REGULAR', alpha_id: item.alpha_id, brain_url: item.alpha_url,
        expression: item.expression, profile: item.settings, sources: item.records, simulation_phase: 'train' },
        checks: gates(item.check_status),
        pnl_performance: { train: { metrics: { fitness: measure(0), sharpe: measure(1.27) }, pnl: [] } },
        parent_refs: item.alpha_id === 'twn-sample-51' ? ['library:twn-sample-01'] : [],
        observations: [{ source: 'simulation', observed_at: date, metrics: { fitness: 0 } }],
      } };
    }
    if (endpoint === '/heuristics/recheck-queue') return { body: { items: [] } };
  } });
  return { ...fixture, path, sent, switchAccount: () => { owner = second; }, denyExport: status => { denied = status; } };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [dist, ready] = process.argv.slice(2);
  const fixture = await startResultsFixture(dist);
  await writeFile(ready, JSON.stringify({ url: fixture.url, path: fixture.path }), { flag: 'wx' });
}
