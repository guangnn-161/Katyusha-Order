import { pathToFileURL } from 'node:url';
import { writeFile } from 'node:fs/promises';
import { startTerminalFixture } from './terminalUi028.fixture.mjs';
import { fixtureCampaignId } from './katyusha030.fixture.mjs';

export const fixtureSecret = 'offline-secret-sentinel-value';
export const campaignPath = '/ops-center/campaigns?region=USA&campaign=' + fixtureCampaignId;
export const fixtureOwner = 'fixture-account';
export const secondOwner = 'fixture-second';

export async function startAuthFixture(dist, demo = false) {
  let phase = demo ? 'valid' : 'none';
  let owner = fixtureOwner;
  let login = 'biometrics';
  let configured = true;
  let saved = demo;
  const offered = [];
  const publicFiles = new Set(['/session/status', '/settings/login/status', '/session/telegram/status']);
  const session = () => ({
    ok: phase === 'valid' || phase === 'renewal' || phase === 'identity',
    state: ['renewal', 'identity'].includes(phase) ? 'valid' : phase,
    remaining: phase === 'renewal' ? 240 : phase === 'valid' ? 7200 : 0,
    remaining_human: phase === 'renewal' ? '4m' : phase === 'valid' ? '2h' : '',
    renew_required: phase === 'renewal', user_id: phase === 'valid' || phase === 'renewal' ? owner : undefined,
  });
  const denied = { status: 401, body: { code: 'SESSION_REQUIRED', error: 'Fixture session required' } };
  return {
    ...await startTerminalFixture({ port: 0, dist, preview: true,
      extraRead({ endpoint, query }) {
        if (endpoint === '/session/status') return { body: session() };
        if (endpoint === '/settings/login/status') return { body: { credentials_saved: saved } };
        if (endpoint === '/session/telegram/status') return { body: { available: configured } };
        if (endpoint === '/ops-center/campaigns/scope') {
          return session().ok ? { body: { account: owner, region: 'USA', regions: ['USA'], scope_key: owner + ':USA' } } : denied;
        }
        if (endpoint.startsWith('/ops-center/campaigns')) {
          if (!session().ok) return denied;
          const campaign = { id: fixtureCampaignId, region: 'USA', state: 'RUNNING', revision: 1, draft: {},
            result: null, preview: { digest: 'offline-preview', blocked: [], candidate_count: 40, budget: 40, reserved: 0, max_groups: 4,
              settings: { universe: 'TOP3000', delay: 1, neutralization: 'INDUSTRY' } } };
          if (endpoint.endsWith('/observer')) {
            if (!demo && owner !== secondOwner) return { status: 404, body: {} };
            const now = new Date().toISOString();
            return { body: { mode: 'FULL', scope_key: owner + ':USA', bookmark: 'fixture', watermark: 1,
              more: false, campaign, nodes: [], durable: false, admission_enabled: false, jobs: [], stop_mode: 'NONE',
              rows: [], events: [], budget: { received: 28, reused: 10, held: 4, steps: {} },
              source: { updated_at: now, server_at: now, age_seconds: 0 }, funnel: [],
              account: { quota: { remaining: null, reason: 'Dữ liệu giả lập.' },
                correlation: { account_slot: 'FREE', account_waiting: 0, retry_not_before: null, hold_reason: null, items: [] },
                independent: { status: 'UNKNOWN', reason: 'Dữ liệu giả lập.', items: [], jobs: [] },
                campaigns: [{ id: fixtureCampaignId, region: 'USA', state: 'RUNNING', selected: true }] } } };
          }
          if (endpoint.endsWith('/bootstrap')) return { body: { region: 'USA', offline_available: true, durable_available: false,
            live_available: false, admission_enabled: false, profiles: [], pools: [] } };
          return { body: { items: owner === secondOwner ? [campaign] : [], cursor: null } };
        }
        if (!session().ok && !publicFiles.has(endpoint)) return denied;
        if (endpoint === '/session/profile') return { body: phase === 'identity' ? {} : { user_id: owner, display_name: 'Offline Research' } };
        if (endpoint === '/settings/keys') return { body: { status: configured ? {
          gemini: { set: true, hint: fixtureSecret, env: 'FIXTURE_KEY' },
        } : {} } };
        if (endpoint === '/settings/providers') return { body: { available: configured ? ['gemini'] : [],
          preferred: configured ? 'gemini' : '', used: configured ? ['gemini'] : [] } };
        if (endpoint.startsWith('/settings/providers/') && endpoint.endsWith('/models')) {
          return { body: { models: ['fixture-text-model', 'fixture-second-model'], current: 'fixture-text-model',
            default: 'fixture-text-model', live: query.get('live') !== 'false' } };
        }
        if (endpoint === '/memetic/telegram/status') return { body: {
          available: configured, linked: configured, masked_recipient: configured ? '••••1234' : null,
          token: fixtureSecret, notifications: false, revision: 1, state: 'LINKED',
          receiver_state: configured ? 'LISTENING' : 'STOPPED', last_delivery_state: null,
          reason: configured ? '' : 'CONFIG_UNAVAILABLE',
        } };
        if (endpoint.endsWith('/events')) return { body: {} };
      },
      extraWrite({ endpoint }) {
        if (endpoint === '/settings/login/begin') return body => {
          offered.push({ method: 'begin', credentials: !!(body.email && body.password), force: body.force });
          if (login === 'fail') return { state: 'error', message: fixtureSecret };
          if (login === 'bad_url') return { state: 'biometrics', url: 'https://example.test/' + fixtureSecret };
          if (login === 'busy' && !body.force) return { job_running: 1, error: fixtureSecret };
          if (body.email && body.password) saved = true;
          if (login === 'done') { phase = 'unknown'; return { state: 'done', remaining: 7200 }; }
          return { state: 'biometrics', url: '/__fixture/biometrics' };
        };
        if (endpoint === '/settings/login/complete') return () => {
          offered.push({ method: 'complete' });
          phase = demo ? 'valid' : 'unknown';
          return { state: 'done', remaining: 7200 };
        };
        if (endpoint === '/session/logout') return () => { phase = 'none'; return { ok: true }; };
        if (endpoint === '/session/telegram/renew') return () => { offered.push({ method: 'telegram' }); return { state: 'sent' }; };
        if (endpoint === '/settings/providers/gemini/test') return () => ({ ok: false, error: fixtureSecret, raw: fixtureSecret });
        if (endpoint === '/settings/keys') return () => ({ status: { gemini: { set: true, hint: fixtureSecret } } });
      },
    }),
    setSession(next, account = owner) { phase = next; owner = account; },
    setLogin(next) { login = next; },
    setConfigured(next) { configured = next; },
    offered,
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [dist, ready] = process.argv.slice(2);
  const fixture = await startAuthFixture(dist, true);
  await writeFile(ready, JSON.stringify({ url: fixture.url, path: '/settings?section=ai' }), { flag: 'wx' });
}
