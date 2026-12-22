import { pathToFileURL } from 'node:url';
import { writeFile } from 'node:fs/promises';
import { startTerminalFixture } from './terminalUi028.fixture.mjs';

export const fixtureRegion = 'USA';
export const fixtureCampaignId = '03000000-0000-4000-8000-000000000001';

// Actual workspace roots prevent a navigation item or a loading placeholder counting as a rendered route.
export const releaseWorkspaces = {
  '/': ['Tổng quan', '.order-overview'],
  '/catalog': ['Data Catalog', '.catalog-terminal'],
  '/data': ['Data Explorer', '.data-page'],
  '/strategies': ['Strategy Lab', '.strategy-page'],
  '/prompts': ['Prompt Library', '.prompts-page'],
  '/templates': ['Template Studio', '.templates-workbench'],
  '/generate': ['Alpha Lab', '.generation-page'],
  '/autopilot': ['AutoPilot', '.autopilot-page'],
  '/memetic': ['Memetic', '.mo-screen'],
  '/simulate': ['Simulation', '.simulation-workspace'],
  '/evolution': ['TPE + MAP-Elites', '.ev-lab'],
  '/super': ['SuperAlpha', '.super-page'],
  '/graph': ['Research Graph', '.graph-page'],
  '/results': ['Results & Analytics', '.ra'],
  '/portfolio': ['Portfolio Lab', '.portfolio-page'],
  '/osmosis': ['Osmosis Allocator', '.osmosis'],
  '/submission-hub': ['Submission Hub', '.review-workspace'],
  '/quality-guards': ['Quality Guards & Radar', '.review-workspace'],
  '/rescue-tuner': ['Rescue Combo Tuner', '.review-workspace'],
  '/ops-center': ['Ops Center', '.ops-center'],
  '/my-alphas': ['My Alphas', '.my-alphas-page'],
  '/operators': ['Operator Atlas', '.operators-page'],
  '/regions': ['Transfer Lab', '.transfer-lab'],
  '/settings': ['Settings', '.settings-workspace'],
};

const owner = 'fixture-account';
const root = '/ops-center/campaigns';
export const researchFixture = {
  field: 'fixture_a_000', dataset: 'fixture_a', model: 'offline-text-model',
  expressions: ['rank(ts_mean(fixture_a_000, 22))', 'rank(ts_delta(fixture_a_000, 10))'],
  rejected: { expr: 'rank(unavailable_field)', issues: ['Unknown field: unavailable_field'] },
};
const hypothesis = { idea: 'Persistence in fundamental quality', mechanism: 'Slow information diffusion.',
  sign: '+', horizon: '22', expression: researchFixture.expressions[0], expression_valid: true };
const draftId = '03000000-0000-4000-8000-000000000002';
const budget = { received: 28, reused: 10, held: 4, steps: {} };
const preview = { digest: 'fixture', blocked: [], candidate_count: 60, budget: 40, reserved: 4, max_groups: 4,
  settings: { universe: 'TOP3000', delay: 1, neutralization: 'INDUSTRY' } };
const campaign = { id: fixtureCampaignId, region: fixtureRegion, state: 'RUNNING', revision: 1,
  draft: {}, preview, result: null };
const nodes = [
  ['generated', 'Đề xuất', 60], ['guard', 'Quality Guards', 42], ['pilot', 'Pilot', 28],
  ['ladder', 'Ladder', 8], ['robustness', 'Robustness', 5], ['brain_check', 'BRAIN Check', 3],
].map(([id, label, count]) => ({ id, label, lab: id, count, waiting: id === 'pilot' ? 4 : 0 }));

function extraRead({ endpoint, query, state }) {
  if (endpoint.startsWith('/experiments/jobs/') && endpoint.endsWith('/events')) {
    return { body: {} };  // No background work is executed by this fixture.
  }
  if (!endpoint.startsWith(root)) return;
  if (state.session !== 'signed_in') return { status: 401, body: { error: { message: 'Cần xác minh phiên ACE.' } } };
  const region = query.get('region') ?? fixtureRegion;
  if (region !== fixtureRegion) return { status: 403, body: { error: { message: 'Vùng ngoài phạm vi giả lập.' } } };
  const scope_key = owner + ':' + region;
  if (endpoint === root + '/scope') return { body: { account: owner, region, regions: [region], scope_key } };
  if (endpoint === root + '/bootstrap') return { body: { region, offline_available: state.scenario !== 'empty',
    durable_available: false, live_available: false, admission_enabled: false, profiles: [], pools: [] } };
  if (endpoint === root) return { body: { items: state.scenario === 'empty' ? [] : [campaign], cursor: null } };
  if (endpoint === root + '/' + fixtureCampaignId + '/observer' && state.scenario !== 'empty') {
    const now = new Date().toISOString();
    return { body: { mode: 'FULL', scope_key, bookmark: 'fixture-030', watermark: 1, more: false, campaign, nodes,
      durable: false, admission_enabled: false, jobs: [], stop_mode: 'NONE', rows: [], events: [], budget,
      source: { updated_at: now, server_at: now, age_seconds: 0 },
      funnel: [{ id: 'brain_pass', count: 3, denominator: 5 }],
      account: { quota: { remaining: null, reason: 'Quota BRAIN không được đọc trong bản xem thử.' },
        correlation: { account_slot: 'FREE', account_waiting: 0, retry_not_before: null, hold_reason: null, items: [] },
        independent: { status: 'UNKNOWN', reason: 'Dữ liệu giả lập của bản xem thử.', items: [], jobs: [] },
        campaigns: [{ id: fixtureCampaignId, region, state: campaign.state, selected: true }] } } };
  }
  return { status: 404, body: { error: { message: 'Bản xem thử chưa có dữ liệu ở đích này.' } } };
}

export function startFixture(dist, initialState, researchMode = 'success') {
  let savedDraft;
  let researchField = researchFixture.field;
  let strategyField = researchFixture.field;
  let generationField = researchFixture.field;
  const firstField = body => body.fields?.[0]?.id || researchFixture.field;
  const substitute = (expression, field) => expression.replace(researchFixture.field, field);
  function read(args) {
    const { endpoint, state } = args;
    if (endpoint === '/research/providers') {
      return { body: researchMode === 'missing' ? { available: [], used: [], models: {} } :
        { available: ['fixture-ai'], used: ['fixture-ai'], models: { 'fixture-ai': researchFixture.model } } };
    }
    if (endpoint === '/research/jobs/fixture-research') {
      return { body: researchMode === 'error' ? { status: 'error', error: 'Fixture provider temporarily unavailable.' } :
        { status: 'done', result: { provider: 'fixture-ai', hypotheses: researchMode === 'empty' ? [] :
          [{ ...hypothesis, expression: substitute(hypothesis.expression, researchField) }] } } };
    }
    if (endpoint === '/generate/jobs/fixture-compose') {
      return { body: { status: 'done', result: {} } };
    }
    if (endpoint === '/generate/jobs/fixture-generate') {
      return { body: { status: 'done', result: { valid: researchFixture.expressions.map(expression => substitute(expression, generationField)),
        rejected: [researchFixture.rejected], provider: 'fixture-ai', fields_used: [generationField], operators_used: ['rank', 'ts_mean', 'ts_delta'] } } };
    }
    if (endpoint === '/strategy/jobs/fixture-strategy') {
      return { body: { status: 'done', result: { provider: 'fixture-ai', operators: ['rank', 'ts_mean'],
        items: [{ ...hypothesis, fields: [strategyField], expression: substitute(hypothesis.expression, strategyField),
          operators: ['rank', 'ts_mean'] }] } } };
    }
    if (endpoint === '/evolution/runs') return {body:{runs:[],live_enabled:false}};
    const item = extraRead(args);
    if (researchMode === 'handoff' && state.session === 'signed_in') {
      if (endpoint === root + '/bootstrap' && item?.body?.region) {
        return { body: { ...item.body, admission_enabled: true,
          profiles: [{ ref: 'fixture-profile', label: 'USA · TOP3000', catalog_version: 'fixture-catalog',
            universe: 'TOP3000', delay: 1, instrument: 'EQUITY' }], pools: [{ ref: 'fixture-pool', label: 'Fixture pool' }] } };
      }
      if (endpoint === root && Array.isArray(item?.body?.items) && savedDraft) {
        return { body: { ...item.body, items: [savedDraft, ...item.body.items] } };
      }
    }
    return item;
  }
  function write({ method, endpoint }) {
    if (method !== 'POST') return;
    if (endpoint === '/research/run' && researchMode !== 'missing') return body => {
      researchField = firstField(body);
      return { job_id: 'fixture-research' };
    };
    if (endpoint === '/generate/rewrite') return () => ({ job_id: 'fixture-compose' });
    if (endpoint === '/evolution/preview') return body => ({generated_candidates:[
      {expression:'rank(close)', parent:body.expressions[0], mutation:'rank', strategy:'typed_gp',preview_score:.5,
        settings:{universe:'TOP3000',neutralization:'INDUSTRY',decay:4,truncation:.08}}
    ],field_coverage:{},rejection_counts:{},operators_used:[]});
    if (endpoint === '/generate/plan') return body => ({seed:7, allocations:{llm:body.n}});
    if (endpoint === '/generate/run' && researchMode !== 'missing') return body => {
      generationField = firstField(body);
      return { job_id: 'fixture-generate' };
    };
    if (endpoint === '/strategy/field-intel') return body => {
      strategyField = firstField(body);
      return { job_id: 'fixture-strategy' };
    };
    if (researchMode === 'handoff' && endpoint === root + '/drafts') {
      return body => {
        const proposal_pool = body.proposal_plan ? { plan: body.proposal_plan,
          digest: 'fixture-proposal-pool', candidates: [], rejected: [], reserves: [] } : null;
        savedDraft = { id: draftId, region: fixtureRegion, state: 'DRAFT', revision: 1,
          draft: { ...body, proposal_pool }, preview: null, result: null };
        return savedDraft;
      };
    }
    if (researchMode === 'handoff' && savedDraft && endpoint === root + '/' + draftId + '/preview') {
      return () => {
        const plan = savedDraft.draft.proposal_pool?.plan;
        const count = plan?.sources.flatMap(source => source.expressions || []).length ?? 0;
        savedDraft = { ...savedDraft, revision: savedDraft.revision + 1, state: 'PREVIEWED',
          preview: { ...preview, budget: savedDraft.draft.budget, candidate_count: count,
            blocked: ['Bản xem thử chỉ xác nhận bản nháp.'] } };
        return savedDraft;
      };
    }
  }
  return startTerminalFixture({ port: 0, dist, preview: true, initialState, extraRead: read, extraWrite: write });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [dist, ready, researchMode] = process.argv.slice(2);
  if (!dist || !ready) throw new Error('Usage: katyusha030.fixture.mjs <dist> <ready-file>');
  const fixture = await startFixture(dist, undefined, researchMode);
  await writeFile(ready, JSON.stringify({ url: fixture.url, campaign: fixtureCampaignId, region: fixtureRegion }), { flag: 'wx' });
  console.log(fixture.url);
}
