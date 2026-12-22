import { writeFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { startTerminalFixture } from './terminalUi028.fixture.mjs';

export const campaignId = '03000000-0000-4000-8000-000000000023';
export const waitingId = '03000000-0000-4000-8000-000000000024';
export const queuedId = '03000000-0000-4000-8000-000000000025';
const root = '/ops-center/campaigns';
const owner = 'fixture-account';
const region = 'TWN';
const savedDraftId = '03000000-0000-4000-8000-000000000027';
const settings = { region, instrument: 'EQUITY', universe: 'TOP500', delay: 1, neutralization: 'INDUSTRY' };
const scope = owner + ':' + region;
const campaignPath = root + '?region=' + region + '&campaign=' + campaignId;
const now = () => new Date().toISOString();
const until = () => new Date(Date.now() + 45000).toISOString();
const waits = 'BRAIN trả 429 cho lần đọc biên nhận. Nhóm còn giữ suất.';
const expression = 'rank(ts_mean(fixture_a_000, 22))';

function group(id, status, reason, sends) {
  return { id, status, reason, stage: 'pilot', arm: 'SINGLE', digest: 'fixture-' + id.slice(-2), revision: 1,
    manifest: [{ trial: 'trial-' + id.slice(-2), candidate: { expression, settings } }],
    members: [{ trial: 'trial-' + id.slice(-2), state: 'HELD' }], sends, source_charged: 0,
    alpha_id: null, updated_at: now(), wait_until: reason ? until() : null, approval: null, warnings: [] };
}

export async function startExecutionFixture(dist, demo = false) {
  let mode = 'normal', watermark = 7, observedAt = now(), received = 2;
  const campaign = { id: campaignId, region, state: 'RUNNING', revision: 1,
    draft: { mode: 'SINGLE', budget: 40, pool_ref: 'fixture-pool' }, result: null,
    preview: { digest: 'fixture-preview', blocked: [], budget: 40, candidate_count: 34, reserved: 4, max_groups: 4, settings } };
  const jobs = [group(waitingId, 'RECONCILE_REQUIRED', waits, 1), group(queuedId, 'QUEUED', null, 0),
    group('03000000-0000-4000-8000-000000000026', 'RECEIPT_KNOWN', 'Đã lưu mã biên nhận, đang chờ đọc kết quả.', 1)];
  const changes = [];
  const observerReads = [];
  const archives = [];
  const draft = { id: savedDraftId, region, state: 'DRAFT', revision: 1,
    draft: { profile_ref: 'fixture-twn', pool_ref: 'fixture-pool', budget: 40, pilot: 15, rescue: 5, robustness: 20 },
    preview: null, result: null };
  const marketOptions = [{ ...settings, universes: ['TOP500'], neutralizations: ['INDUSTRY'] }];
  const base = () => ({ campaign, jobs, durable: true, stop_mode: campaign.state === 'DRAINING' ? 'AFTER_ROUND' : 'NONE',
    admission_enabled: mode !== 'locked' });
  function snapshot(query) {
    const stamp = mode === 'late' ? '2026-09-01T01:00:00Z' : observedAt;
    const snapshotWatermark = mode === 'late' ? 6 : watermark;
    const budget = { received: mode === 'late' ? 1 : received, reused: 3, held: jobs.filter(job => job.members[0].state === 'HELD').length, steps: { pilot: received } };
    const nodes = [{ id: 'guard', label: 'Quality Guards', lab: 'guard', count: 24, waiting: 0 },
      { id: 'pilot', label: 'Pilot', lab: 'pilot', count: 8, waiting: budget.held },
      { id: 'ladder', label: 'Ladder', lab: 'ladder', count: 5, waiting: 0 }];
    const rows = [{ id: 'guard-example', node: 'guard', arm: 'SINGLE', lab: 'guard', round: 1,
      family: 'quality', status: 'PASS', candidate_id: null, expression, job_id: null, reason: null,
      updated_at: stamp, wait_seconds: null }, ...jobs.map(job => ({
      id: job.id, node: 'pilot', arm: 'SINGLE', lab: 'pilot', round: 1, family: null, status: job.status,
      candidate_id: null, expression, job_id: job.id, reason: job.reason, updated_at: job.updated_at,
      wait_seconds: job.wait_until ? 45 : null,
    }))].filter(row => !query.get('node') || query.get('node') === row.node);
    return { ...base(), mode: mode === 'reset' ? 'RESET' : query.has('after') ? 'DELTA' : 'FULL',
      scope_key: scope, bookmark: 'fixture-event-' + snapshotWatermark, watermark: snapshotWatermark, more: false, budget, nodes, rows,
      source: { updated_at: stamp, server_at: now(), age_seconds: 0 },
      events: [{ cursor: snapshotWatermark, at: stamp }],
      funnel: [{ id: 'proposed', count: 28, denominator: 28 }, { id: 'guard', count: 24, denominator: 28 },
        { id: 'received', count: budget.received, denominator: 40 }, { id: 'fitness', count: null, denominator: null },
        { id: 'correlation', count: 0, denominator: 2 }, { id: 'brain_pass', count: 0, denominator: 2 }],
      account: { quota: { remaining: null, reason: 'Fixture không đọc quota từ BRAIN.' },
        correlation: { account_slot: 'HELD', account_waiting: 1, retry_not_before: until(), hold_reason: 'Retry-After',
          items: [{ id: 'corr-fixture', kind: 'SELF', status: 'RETRY_LATER', holds_slot: true }] },
        independent: { status: 'UNKNOWN', reason: 'Fixture chưa có số sim chính xác cho ca độc lập.', items: [], jobs: [] },
        campaigns: [{ id: campaignId, region, selected: true, state: campaign.state }] } };
  }
  function read({ endpoint, query, state }) {
    if (endpoint === '/data/options') return { body: { records: marketOptions } };
    if (!endpoint.startsWith(root)) return;
    if (state.session !== 'signed_in' || mode === 'expired') return { status: 401, body: { error: { message: 'Cần xác thực lại phiên ACE.' } } };
    if (endpoint === root + '/scope') {
      return !query.get('region') || query.get('region') === region
        ? { body: { account: owner, region, scope_key: scope, regions: [region] } }
        : { status: 403, body: { error: { message: 'Vùng ngoài quyền fixture.' } } };
    }
    if (endpoint === root) return { body: { items: demo ? [campaign, draft] : [campaign], cursor: null } };
    if (endpoint === root + '/bootstrap') return { body: { region,
      profiles: [{ ref: 'fixture-twn', label: 'TWN TOP500 D1 · INDUSTRY', ...settings, catalog_version: 'catalog-fixture' }],
      pools: [{ ref: 'fixture-pool', label: 'Nhóm công thức giả lập' }], ...base(),
      offline_available: true, live_available: false, durable_available: true } };
    if (endpoint === root + '/' + campaignId + '/observer') {
      observerReads.push({ at: Date.now(), mode, after: query.get('after'), node: query.get('node') });
      if (mode === 'throttle') return { status: 429, headers: { 'Retry-After': '6' }, body: { error: { message: waits } } };
      return { body: snapshot(query) };
    }
    if (endpoint === root + '/' + campaignId + '/jobs') return { body: base() };
    const evidence = /\/(audit|export\/csv|export\/json)$/.exec(endpoint)?.[1];
    if (evidence && endpoint.includes(campaignId)) {
      const items = jobs.filter(job => !query.get('node') || query.get('node') === 'pilot').map(job => ({
        id: job.id, kind: 'CAMPAIGN_EVENT', source: 'Sổ chiến dịch', status: job.status, node: 'pilot', arm: 'SINGLE',
        campaign_id: campaignId, job_id: job.id, reason: job.reason,
      }));
      const saved = archives.find(item => item.version === Number(query.get('version')));
      const body = { campaign_id: campaignId, region, watermark, ops_watermark: 0, as_of: observedAt,
        version: null, bookmark: 'fixture-audit-' + watermark, count: items.length, next_cursor: null, items,
        report: { overfit: null, playbook: null, repairs: null, cost: null } };
      const report = { ...(saved?.body ?? body), archives: archives.map(({ version, previous_version, created_at }) =>
        ({ version, previous_version, created_at })) };
      if (evidence === 'export/csv') return { type: 'text/csv; charset=utf-8',
        body: 'id,status,reason\r\n' + report.items.map(item =>
          [item.id, item.status, item.reason ?? ''].map(value => '"' + value.replaceAll('"', '""') + '"').join(',')).join('\r\n') };
      return { body: report };
    }
    return { status: 404, body: { error: { message: 'Fixture chưa có bản ghi cho đường này.' } } };
  }
  function write({ method, endpoint }) {
    if (demo && method === 'POST' && endpoint === root + '/' + savedDraftId + '/draft') return body => {
      draft.draft = { ...draft.draft, ...body };
      ++draft.revision;
      return draft;
    };
    if (demo && method === 'POST' && endpoint === root + '/' + savedDraftId + '/preview') return () => {
      draft.state = 'PREVIEWED';
      ++draft.revision;
      draft.preview = { ...campaign.preview, budget: draft.draft.budget, blocked: ['Bản xem thử sử dụng dữ liệu giả lập.'] };
      return draft;
    };
    if (demo && method === 'POST' && endpoint === root + '/' + campaignId + '/audit/snapshots') return () => {
      const version = archives.length + 1;
      const body = read({ endpoint: root + '/' + campaignId + '/audit', query: new URLSearchParams(),
        state: { session: 'signed_in' } }).body;
      const archive = { version, previous_version: version > 1 ? version - 1 : null, created_at: now() };
      archives.push({ ...archive, body: { ...body, version } });
      return archive;
    };
    const route = /^\/ops-center\/campaigns\/[^/]+\/(approvals|control|reconcile)$/.exec(endpoint)?.[1];
    if (method !== 'POST' || !route || !endpoint.includes(campaignId)) return;
    return body => {
      changes.push({ route, body });
      if (body.region !== region || body.expected_revision !== campaign.revision) throw Error('Fixture revision mismatch');
      const job = jobs.find(item => item.id === body.job_id);
      if (route === 'approvals' && job && body.manifest_digest === job.digest && body.job_revision === job.revision) {
        job.approval = { expires_at: until(), allowed_operations: [body.operation] };
        ++job.revision;
      } else if (route === 'control') {
        campaign.state = { PAUSE: 'PAUSED', RESUME: 'RUNNING', STOP_AFTER_ROUND: 'DRAINING', STOP_NOW: 'STOPPED' }[body.command];
      } else if (route === 'reconcile' && job && body.job_revision === job.revision &&
          job.approval?.allowed_operations.includes('RECONCILE_READ')) {
        job.status = 'RECEIPT_KNOWN';
        job.reason = 'Biên nhận đến muộn đã được ghi trong fixture.';
        job.wait_until = null;
        ++job.revision;
      } else throw Error('Fixture action mismatch');
      ++campaign.revision;
      ++watermark;
      observedAt = now();
      return campaign;
    };
  }
  const fixture = await startTerminalFixture({ port: 0, dist, preview: true, extraRead: read, extraWrite: write });
  if (demo) mode = 'locked';
  return { ...fixture, campaignPath, changes, observerReads,
    setMode(next) { mode = next; },
    markReceipt() {
      received += 1;
      ++campaign.revision;
      ++watermark;
      observedAt = now();
      jobs[0] = { ...jobs[0], status: 'RECEIVED', approval: null, reason: 'Đã ghi nhận kết quả đến muộn.',
        wait_until: null, members: jobs[0].members.map(member => ({ ...member, state: 'RECEIVED' })),
        revision: jobs[0].revision + 1, updated_at: observedAt };
    } };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [dist, ready] = process.argv.slice(2);
  const fixture = await startExecutionFixture(dist, true);
  await writeFile(ready, JSON.stringify({ url: fixture.url, path: fixture.campaignPath }), { flag: 'wx' });
}
