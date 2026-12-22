import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { dossierLinkUrl } from '../src/features/heuristics/heuristicsModel.mjs';
import {
  assessRecheckAction,
  buildDossierUrl,
  buildPnlPolyline,
  buildWatchlistUrl,
  filterWatchlistItems,
  formatCheckRow,
  formatMetricValue,
  parseResultsRoute,
  sortObservations,
  summarizeSuperComponents,
  verifiedBrainUrl,
  visiblePerformancePhases,
} from '../src/features/results/dossierModel.mjs';

const appOrigin = 'https://katyusha.test';
const brainOrigin = 'https://platform.worldquantbrain.com';
const candidateId = 'candidate-022';
const alphaId = 'Ab12Cd34';
const alphaUrl = `${brainOrigin}/alpha/${alphaId}`;

function restoreRoute(link) {
  const url = new URL(link, appOrigin);
  assert.equal(url.pathname, '/results');
  return parseResultsRoute(new URL(url.href).search);
}

describe('T022 / US3 / SC-008 dossier routes', () => {
  for (const [stage, ref] of [['pre-ID candidate_id', candidateId], ['post-ID alpha_id', alphaId]]) {
    it(`restores the ${stage} from AlphaLibrary and StudyDetail / AdaptiveSearch`, () => {
      for (const studyId of [null, 'study-022', 'study 022 / arm+a']) {
        const fromLibrary = buildDossierUrl(ref, studyId);
        const fromStudy = dossierLinkUrl(ref, studyId);
        if (studyId === null || studyId === 'study-022') {
          const expected = `/results?source=all&alpha=${ref}${studyId ? `&study=${studyId}` : ''}`;
          assert.equal(fromLibrary, expected);
          assert.equal(fromStudy, expected);
        }

        const route = { source: 'all', alphaRef: ref, studyId, view: 'dossier', watchStatus: 'all' };
        assert.deepEqual(restoreRoute(fromLibrary), route);
        assert.deepEqual(restoreRoute(fromStudy), route);
      }
    });
  }

  it('round-trips the watchlist URL and its optional status on reload', () => {
    const watchlistUrl = '/results?source=all&view=watchlist';
    const route = { source: 'all', alphaRef: null, studyId: null, view: 'watchlist', watchStatus: 'all' };
    assert.equal(buildWatchlistUrl(), watchlistUrl);
    assert.equal(buildWatchlistUrl('all'), watchlistUrl);
    assert.deepEqual(restoreRoute(watchlistUrl), route);
    assert.equal(buildWatchlistUrl('corr_only'), `${watchlistUrl}&watch_status=corr_only`);
    assert.deepEqual(restoreRoute(buildWatchlistUrl('corr_only')), { ...route, watchStatus: 'corr_only' });
    assert.deepEqual(restoreRoute(`${watchlistUrl}&watch_status=unknown`), route);
  });

  it('opens BRAIN only when the direct HTTPS alpha URL verifies the assigned ID', () => {
    const overview = { candidate_id: candidateId, alpha_id: alphaId, brain_url: alphaUrl };
    assert.equal(verifiedBrainUrl(overview), alphaUrl);
    for (const unassignedId of [undefined, null, '', '  ']) {
      assert.equal(verifiedBrainUrl({ ...overview, alpha_id: unassignedId }), null);
    }

    for (const invalidUrl of [
      null,
      'not a URL',
      `/alpha/${alphaId}`,
      `http://platform.worldquantbrain.com/alpha/${alphaId}`,
      `https://example.test/alpha/${alphaId}`,
      `${brainOrigin}.example.test/alpha/${alphaId}`,
      `https://user@platform.worldquantbrain.com/alpha/${alphaId}`,
      `${brainOrigin}/alphas/${alphaId}`,
      `${brainOrigin}/alpha/${alphaId}/history`,
      `${brainOrigin}/alpha/OtherId`,
      `${brainOrigin}/alpha/%ZZ`,
    ]) {
      assert.equal(verifiedBrainUrl({ ...overview, brain_url: invalidUrl }), null, String(invalidUrl));
    }
  });
});

describe('T022 / SC-009 PnL and metric evidence', () => {
  it('shows Train and Validation from the pre-lock payload and Final IS from the post-lock payload', () => {
    const train = {
      pnl: [{ source: 'brain', points: [{ value: 3 }], observed_days: 10, missing_reason: null }],
      metrics: { sharpe: { source: 'brain', value: 0, observed_days: 10, missing_reason: null } },
    };
    const validation = {
      pnl: [{ source: 'saved_pnl', points: [{ value: -1 }], observed_days: 4, missing_reason: 'partial' }],
      metrics: {
        sharpe: { source: 'estimated', value: null, observed_days: 4, missing_reason: 'insufficient_history' },
      },
    };
    const final = {
      pnl: [{ source: 'estimated', points: [], observed_days: 0, missing_reason: 'awaiting_pnl' }],
      metrics: { sharpe: { source: 'saved_pnl', value: 1.25, observed_days: 6, missing_reason: null } },
    };
    const preLockPhases = [
      {
        phase: 'train',
        label: 'Train',
        pnl: [{ ...train.pnl[0], sourceLabel: 'BRAIN' }],
        metrics: { sharpe: { ...train.metrics.sharpe, sourceLabel: 'BRAIN' } },
      },
      {
        phase: 'validation',
        label: 'Validation',
        pnl: [{ ...validation.pnl[0], sourceLabel: 'PnL lưu' }],
        metrics: { sharpe: { ...validation.metrics.sharpe, sourceLabel: 'Ước tính' } },
      },
    ];

    assert.deepEqual(visiblePerformancePhases({ validation, train }), preLockPhases);
    assert.deepEqual(visiblePerformancePhases({ final_is: final, validation, train }), [
      ...preLockPhases,
      {
        phase: 'final_is',
        label: 'Final IS',
        pnl: [{ ...final.pnl[0], sourceLabel: 'Ước tính' }],
        metrics: { sharpe: { ...final.metrics.sharpe, sourceLabel: 'PnL lưu' } },
      },
    ]);
  });

  it('plots finite multi-point coordinates with a zero line and ignores non-finite samples', () => {
    const series = { points: [2, NaN, 0, Infinity, -2].map((value) => ({ value })) };
    assert.deepEqual(buildPnlPolyline(series, 100, 80), {
      points: '0,0 50,40 100,80',
      coordinates: [{ x: 0, y: 0 }, { x: 50, y: 40 }, { x: 100, y: 80 }],
      min: -2,
      max: 2,
      zeroY: 40,
      empty: false,
      missingReason: null,
    });
  });

  it('centers single samples horizontally and handles a flat zero range', () => {
    for (const [value, y, zeroY] of [[7, 0, 80], [-7, 80, 0], [0, 40, 40]]) {
      assert.deepEqual(buildPnlPolyline({ points: [{ value }] }, 100, 80), {
        points: `50,${y}`,
        coordinates: [{ x: 50, y }],
        min: value,
        max: value,
        zeroY,
        empty: false,
        missingReason: null,
      });
    }
  });

  it('returns empty SVG geometry and keeps the missing reason when no samples can be plotted', () => {
    for (const points of [[], [{ value: null }, { value: NaN }]]) {
      assert.deepEqual(buildPnlPolyline({ points, missing_reason: 'awaiting_pnl' }), {
        points: '',
        coordinates: [],
        min: null,
        max: null,
        zeroY: null,
        empty: true,
        missingReason: 'awaiting_pnl',
      });
    }
  });

  it('formats zero and other numeric metric values and marks null evidence missing', () => {
    assert.match(formatMetricValue({ value: 0, missing_reason: 'partial' }), /^(?:0|0\.00)$/);
    assert.equal(formatMetricValue({ value: -0.25, missing_reason: null }), '-0.25');
    assert.equal(formatMetricValue({ value: null, missing_reason: 'awaiting_pnl' }), 'Thiếu (awaiting_pnl)');
    assert.equal(formatMetricValue({ value: null, missing_reason: null }), 'Thiếu');
  });
});

describe('T022 / SC-009 check rows and recheck eligibility', () => {
  const pass = { name: 'LOW_TURNOVER', status: 'PASS', value: 0 };
  const warning = Object.freeze({ name: 'LOW_SHARPE', status: 'WARNING', value: 0 });
  const self = { name: 'SELF_CORRELATION', status: 'PENDING', value: null };
  const prod = { name: 'PROD_CORRELATION', status: 'ERROR', value: null };
  const dossier = {
    overview: { alpha_id: alphaId, brain_url: alphaUrl },
    required_non_correlation_checks: [pass.name, warning.name],
    checks: [pass, warning, self, prod],
  };
  const activeSelf = {
    alpha_id: alphaId,
    status: 'queued',
    checks: [self.name],
  };

  it('preserves zero and gives each of the six statuses its own label and tone', () => {
    const presentations = [
      ['PASS', 'Đạt', 'pass'],
      ['WARNING', 'Cảnh báo (WARNING)', 'warning'],
      ['FAIL', 'Trượt (FAIL)', 'fail'],
      ['PENDING', 'Đang chờ', 'pending'],
      ['ERROR', 'Lỗi', 'error'],
      ['UNMEASURED', 'Chưa đo', 'unmeasured'],
    ];
    for (const [status, label, tone] of presentations) {
      const check = { name: pass.name, status, value: 0 };
      assert.deepEqual(formatCheckRow(check), { ...check, label, tone, valueText: '0' });
    }
    assert.equal(formatCheckRow(self).valueText, '—');
  });

  it('allows either correlation check in each recheckable state and keeps the original WARNING', () => {
    for (const status of ['PENDING', 'ERROR', 'UNMEASURED']) {
      const candidate = {
        ...dossier,
        checks: [pass, warning, { ...self, status }, { ...prod, status }],
      };
      assert.deepEqual(assessRecheckAction(candidate), {
        eligible: true,
        recheckableChecks: [self.name, prod.name],
        reason: null,
        activeQueueItems: [],
      });
      assert.equal(candidate.checks[1].status, 'WARNING');
      assert.equal(formatCheckRow(candidate.checks[1]).tone, 'warning');
    }
  });

  it('identifies blocking non-correlation checks and gives a reason for each blocking status', () => {
    for (const status of ['FAIL', 'PENDING', 'UNMEASURED']) {
      const candidate = { ...dossier, checks: [pass, { ...warning, status }, self, prod] };
      const assessment = assessRecheckAction(candidate);
      assert.equal(assessment.eligible, false, status);
      assert.deepEqual(assessment.recheckableChecks, []);
      assert.equal(assessment.reason.code, 'BLOCKING_NON_CORRELATION_CHECKS');
      assert.match(assessment.reason.message, /ngoài tương quan/);
      assert.deepEqual(assessment.reason.checks, [warning.name]);
    }
  });

  it('requires an assigned Alpha ID, even when the candidate has a BRAIN URL', () => {
    for (const unassignedId of [undefined, null, '', '  ']) {
      const candidate = {
        ...dossier,
        overview: { candidate_id: candidateId, brain_url: alphaUrl, alpha_id: unassignedId },
      };
      const assessment = assessRecheckAction(candidate, [activeSelf]);
      assert.equal(assessment.eligible, false);
      assert.deepEqual(assessment.recheckableChecks, []);
      assert.equal(assessment.reason.code, 'NO_VERIFIED_ALPHA_ID');
      assert.match(assessment.reason.message, /Alpha ID đã xác minh/);
      assert.deepEqual(assessment.activeQueueItems, []);
    }
  });

  it('surfaces only active queue items for the same alpha and lists each check once', () => {
    const waiting = { ...activeSelf, status: 'waiting_auth' };
    const running = { ...activeSelf, status: 'running' };
    const waitingBrain = { ...activeSelf, status: 'waiting_brain' };
    const finished = { ...activeSelf, status: 'completed' };
    const otherAlpha = { ...activeSelf, alpha_id: 'OtherId' };
    const candidate = { ...dossier, checks: [...dossier.checks, { ...prod }] };
    const assessment = assessRecheckAction(candidate, [
      activeSelf, finished, waiting, otherAlpha, running, waitingBrain,
    ]);
    assert.deepEqual(assessment.activeQueueItems, [activeSelf, waiting, running, waitingBrain]);
    assert.equal(assessment.recheckableChecks.filter((check) => check === prod.name).length, 1);
    assert.equal(new Set(assessment.recheckableChecks).size, assessment.recheckableChecks.length);
  });

  it('offers only unqueued correlation checks', () => {
    const assessment = assessRecheckAction(dossier, [activeSelf]);
    assert.deepEqual(assessment.activeQueueItems, [activeSelf]);
    assert.equal(assessment.eligible, true);
    assert.deepEqual(assessment.recheckableChecks, [prod.name]);
  });

  it('locks each shared-queue check through reconciliation and releases it on cancellation', () => {
    for (const status of ['reserved', 'processing', 'reconcile_required']) {
      const items = [self, prod].map(({ name }) => ({ alpha_id: alphaId, status, requested_checks: [name] }));
      assert.equal(assessRecheckAction(dossier, items).eligible, false);
      assert.equal(assessRecheckAction(dossier, items.map(item => ({ ...item, status: 'cancelled' }))).eligible, true);
    }
  });
});

describe('T022 timeline and T037 / US6 SuperAlpha components', () => {
  it('sorts newest-first and retains each study, arm, and attribution for the same candidate', () => {
    const fresh = Object.freeze({
      candidate_id: candidateId, study_id: 'study-1', arm_id: 'arm-a', attribution: 'fresh',
      observed_at: '2026-12-01T00:00:00Z',
    });
    const shared = Object.freeze({
      ...fresh, study_id: 'study-2', attribution: 'shared', observed_at: '2026-12-02T00:00:00Z',
    });
    const reused = Object.freeze({
      ...shared, arm_id: 'arm-b', attribution: 'reused', observed_at: '2026-12-03T00:00:00Z',
    });
    const observations = Object.freeze([shared, fresh, reused]);
    assert.deepEqual(sortObservations(observations), [reused, shared, fresh]);
  });

  it('restores the SuperAlpha trial from its study link and presents actual component evidence', () => {
    const trialRef = 'super-trial-037';
    const studyId = 'study-037';
    const fromStudy = dossierLinkUrl(trialRef, studyId);
    assert.equal(fromStudy, buildDossierUrl(trialRef, studyId));
    assert.deepEqual(restoreRoute(fromStudy), {
      source: 'all', alphaRef: trialRef, studyId, view: 'dossier', watchStatus: 'all',
    });

    const componentCases = [
      {
        state: 'verified', verified_ids: ['ComponentA', 'ComponentB'], countText: '2 / 2',
        label: 'Đã xác minh', warning: null,
      },
      {
        state: 'incomplete', verified_ids: ['ComponentA'], countText: '1 / 2',
        label: 'Chưa đầy đủ', warning: 'Thiếu bằng chứng cho một số alpha thành phần.',
      },
      {
        state: 'missing', verified_ids: [], countText: '0 / 2',
        label: 'Thiếu bằng chứng', warning: 'Chưa có bằng chứng xác minh alpha thành phần.',
      },
    ];
    for (const { state, verified_ids, countText, label, warning } of componentCases) {
      const evidence = { state, verified_count: verified_ids.length, expected_count: 2, verified_ids };
      const summary = summarizeSuperComponents(evidence);
      assert.deepEqual(summary, { ...evidence, countText, label, warning });
      assert.notStrictEqual(summary.verified_ids, verified_ids);
    }
    assert.equal(summarizeSuperComponents(null), null);
  });
});

describe('T022 watchlist filters', () => {
  const pinnedAt = '2026-12-02T00:00:00Z';
  const pending = Object.freeze({
    candidate_id: candidateId, kind: 'REGULAR', status: 'pending', watched: true,
    expression: 'rank(close)', note: 'Review after earnings', pinned_at: pinnedAt,
    status_changed_at: '2026-12-01T00:00:00Z',
  });
  const corrOnly = Object.freeze({
    alpha_id: alphaId, kind: 'REGULAR', status: 'corr_only', watched: true,
    pinned_at: pinnedAt, status_changed_at: '2026-12-03T00:00:00Z',
  });
  const fail = Object.freeze({
    candidate_id: 'candidate-fail', kind: 'REGULAR', status: 'fail', watched: true,
    pinned_at: pinnedAt, status_changed_at: pinnedAt,
  });
  const pass = Object.freeze({
    dossier_key: 'super-trial-037', kind: 'SUPER', status: 'pass', watched: true,
    overview: Object.freeze({ alpha_id: 'SuperAb12', combo: 'normalize(signal)' }),
    pinned_at: pinnedAt, status_changed_at: '2026-12-04T00:00:00Z',
  });
  const unwatched = Object.freeze({ ...pending, candidate_id: 'candidate-removed', watched: false });
  const items = Object.freeze([pending, corrOnly, fail, pass, unwatched]);

  it('filters status, kind, expression, and IDs synchronously with zero fetch, simulation, or recheck calls', (t) => {
    const unexpectedRequest = t.mock.method(globalThis, 'fetch', () => {
      assert.fail('Watchlist filtering attempted a network, simulation, or recheck request');
    });
    const cases = [
      [{ status: 'all' }, [pending, corrOnly, fail, pass]],
      [{ status: 'pending' }, [pending]],
      [{ status: 'corr_only' }, [corrOnly]],
      [{ status: 'fail' }, [fail]],
      [{ status: 'pass' }, [pass]],
      [{ status: 'changed' }, [corrOnly, pass]],
      [{ kind: 'REGULAR' }, [pending, corrOnly, fail]],
      [{ kind: 'SUPER' }, [pass]],
      [{ q: '  RANK(CLOSE)  ' }, [pending]],
      [{ q: 'CANDIDATE-022' }, [pending]],
      [{ q: alphaId.toLowerCase() }, [corrOnly]],
      [{ q: 'superab12' }, [pass]],
      [{ q: 'normalize(signal)' }, [pass]],
      [{ q: 'super-trial-037' }, [pass]],
      [{ q: 'unknown' }, []],
      [{ status: 'changed', kind: 'SUPER', q: 'SIGNAL' }, [pass]],
      [{ status: 'pending', kind: 'SUPER' }, []],
    ];
    for (const [filters, expected] of cases) {
      assert.deepEqual(filterWatchlistItems(items, filters), expected, JSON.stringify(filters));
    }
    assert.equal(unexpectedRequest.mock.callCount(), 0);
  });

  it('finds a watched row by a case-insensitive note substring', () => {
    assert.deepEqual(filterWatchlistItems(items, { q: ' AFTER EARNINGS ' }), [pending]);
  });
});
