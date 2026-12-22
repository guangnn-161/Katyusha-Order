const phaseLabels = {
  train: 'Train',
  validation: 'Validation',
  final_is: 'Final IS',
};

const sourceLabels = {
  brain: 'BRAIN',
  saved_pnl: 'PnL lưu',
  estimated: 'Ước tính',
  synthetic_fixture: 'Dữ liệu giả lập',
};

const checkPresentation = {
  PASS: { label: 'Đạt', tone: 'pass' },
  WARNING: { label: 'Cảnh báo (WARNING)', tone: 'warning' },
  FAIL: { label: 'Trượt (FAIL)', tone: 'fail' },
  PENDING: { label: 'Đang chờ', tone: 'pending' },
  ERROR: { label: 'Lỗi', tone: 'error' },
  UNMEASURED: { label: 'Chưa đo', tone: 'unmeasured' },
};

const correlationNames = ['SELF_CORRELATION', 'PROD_CORRELATION'];
const recheckableStatuses = new Set(['PENDING', 'ERROR', 'UNMEASURED']);
const activeQueueStatuses = new Set(['queued', 'running', 'waiting_auth', 'waiting_brain', 'reserved', 'processing', 'reconcile_required']);

export const WATCHLIST_FILTERS = Object.freeze([
  Object.freeze({ value: 'all', label: 'Tất cả' }),
  Object.freeze({ value: 'pending', label: 'Đang chờ' }),
  Object.freeze({ value: 'corr_only', label: 'Chỉ còn kiểm tra tương quan' }),
  Object.freeze({ value: 'fail', label: 'Trượt' }),
  Object.freeze({ value: 'pass', label: 'Đạt' }),
  Object.freeze({ value: 'changed', label: 'Đổi trạng thái sau khi ghim' }),
]);

export function buildDossierUrl(ref, studyId) {
  const url = `/results?source=all&alpha=${encodeURIComponent(ref)}`;
  return studyId ? `${url}&study=${encodeURIComponent(studyId)}` : url;
}

export function buildWatchlistUrl(status = 'all') {
  const url = '/results?source=all&view=watchlist';
  return status === 'all' ? url : `${url}&watch_status=${encodeURIComponent(status)}`;
}

export function parseResultsRoute(search) {
  const params = new URLSearchParams(search);
  const alphaRef = params.get('alpha') || null;
  const watchStatus = params.get('watch_status');
  return {
    source: params.get('source') || 'all',
    alphaRef,
    studyId: params.get('study') || null,
    view: params.get('view') === 'watchlist' ? 'watchlist' : alphaRef ? 'dossier' : 'library',
    watchStatus: WATCHLIST_FILTERS.some(({ value }) => value === watchStatus) ? watchStatus : 'all',
  };
}

const libraryKeys = ['q', 'source', 'kind', 'region', 'universe', 'delay', 'date_from', 'date_to', 'status'];
export const LIBRARY_PAGE_SIZE = 50;
export const LIBRARY_ROUTE = '/results?source=all';

export function readLibraryBookmark(search) {
  const params = new URLSearchParams(search);
  const filters = Object.fromEntries(libraryKeys.map(key => [key, params.get('lib_' + key)?.trim() ?? '']));
  const value = Number(params.get('lib_offset'));
  const offset = Number.isSafeInteger(value) && value > 0 && value % LIBRARY_PAGE_SIZE === 0 ? value : 0;
  return { filters, offset };
}

export function libraryQuery(filters) {
  return new URLSearchParams(libraryKeys.flatMap(key => filters[key].trim() ? [[key, filters[key].trim()]] : []));
}

export function libraryUrl(filters, offset = 0) {
  const params = new URLSearchParams({ source: 'all' });
  for (const [key, value] of libraryQuery(filters)) params.set('lib_' + key, value);
  if (offset > 0) params.set('lib_offset', String(offset));
  return '/results?' + params;
}

export function libraryReturnPath(path) {
  if (typeof path !== 'string' || !path.startsWith('/results?')) return LIBRARY_ROUTE;
  const { filters, offset } = readLibraryBookmark(path.slice('/results?'.length));
  return libraryUrl(filters, offset);
}

export function verifiedBrainUrl(overview) {
  const alphaId = overview?.alpha_id;
  const brainUrl = overview?.brain_url;
  if (!alphaId?.trim() || !brainUrl) return null;

  try {
    const url = new URL(brainUrl);
    const alphaPath = /^\/alpha\/([^/]+)\/?$/.exec(url.pathname);
    if (url.origin === 'https://platform.worldquantbrain.com' && !url.username && !url.password &&
        alphaPath && decodeURIComponent(alphaPath[1]) === alphaId) {
      return brainUrl;
    }
  } catch {
    return null;
  }
  return null;
}

function labelEvidence(evidence) {
  return { ...evidence, sourceLabel: sourceLabels[evidence.source] };
}

export function visiblePerformancePhases(pnlPerformance) {
  const phases = [];
  for (const [phase, label] of Object.entries(phaseLabels)) {
    const performance = pnlPerformance?.[phase];
    if (!performance) continue;

    phases.push({
      phase,
      label,
      pnl: performance.pnl.map(labelEvidence),
      metrics: Object.fromEntries(Object.entries(performance.metrics).map(
        ([name, measure]) => [name, labelEvidence(measure)],
      )),
    });
  }
  return phases;
}

export function buildPnlPolyline(series, width = 520, height = 160) {
  const samples = (series?.points ?? []).filter(({ value }) => Number.isFinite(value));
  const missingReason = series?.missing_reason ?? null;
  if (samples.length === 0) {
    return { points: '', coordinates: [], min: null, max: null, zeroY: null, empty: true, missingReason };
  }

  let min = samples[0].value;
  let max = min;
  for (const { value } of samples) {
    min = Math.min(min, value);
    max = Math.max(max, value);
  }

  // Include zero in the plotting range and normalize before subtracting bounds.
  const magnitude = Math.max(Math.abs(min), Math.abs(max)) || 1;
  const lower = Math.min(0, min / magnitude);
  const upper = Math.max(0, max / magnitude);
  const yFor = (value) => upper === lower ? height / 2 :
    ((upper - value / magnitude) / (upper - lower)) * height;
  const coordinates = samples.map(({ value }, index) => ({
    x: samples.length === 1 ? width / 2 : (index / (samples.length - 1)) * width,
    y: yFor(value),
  }));

  return {
    points: coordinates.map(({ x, y }) => `${x},${y}`).join(' '),
    coordinates,
    min,
    max,
    zeroY: yFor(0),
    empty: false,
    missingReason,
  };
}

export function formatMetricValue(measure) {
  if (measure?.value != null) return String(measure.value);
  return measure?.missing_reason ? `Thiếu (${measure.missing_reason})` : 'Thiếu';
}

export function formatCheckRow(check) {
  return { ...check, ...checkPresentation[check.status], valueText: check.value == null ? '—' : String(check.value) };
}

export function assessRecheckAction(dossier, queueItems = []) {
  const alphaId = dossier?.overview?.alpha_id;
  const activeQueueItems = alphaId?.trim() ? queueItems.filter(
    (item) => item.alpha_id === alphaId && activeQueueStatuses.has(item.status),
  ) : [];
  const ineligible = (code, message, checks = []) => ({
    eligible: false,
    recheckableChecks: [],
    reason: { code, message, checks },
    activeQueueItems,
  });

  if (!alphaId?.trim()) {
    return ineligible('NO_VERIFIED_ALPHA_ID', 'Chưa có Alpha ID đã xác minh.');
  }

  const checks = dossier.checks ?? [];
  const nonCorrelation = checks.filter(({ name }) => !correlationNames.includes(name));
  const presentNames = new Set(nonCorrelation.map(({ name }) => name));
  const requiredNames = dossier.required_non_correlation_checks;
  const missing = [...new Set(requiredNames)].filter((name) => !presentNames.has(name));
  if (missing.length || !presentNames.size) {
    return ineligible('MISSING_NON_CORRELATION_CHECKS', 'Thiếu kiểm tra ngoài tương quan.', missing);
  }

  const blocking = [...new Set(nonCorrelation.filter(
    ({ status }) => status !== 'PASS' && status !== 'WARNING',
  ).map(({ name }) => name))];
  if (blocking.length) {
    return ineligible('BLOCKING_NON_CORRELATION_CHECKS', 'Có kiểm tra ngoài tương quan chưa đạt điều kiện.', blocking);
  }

  // The API represents missing required correlation evidence with an UNMEASURED row.
  const queuedNames = new Set(
    activeQueueItems.flatMap((item) => item?.requested_checks ?? item?.checks ?? []),
  );
  const allRecheckable = correlationNames.filter((name) => {
    const recorded = checks.filter((check) => check.name === name);
    return recorded.length > 0 && recorded.every(({ status }) => recheckableStatuses.has(status));
  });
  if (!allRecheckable.length) {
    return ineligible('NO_RECHECKABLE_CORRELATION', 'Không có kiểm tra tương quan cần chạy lại.');
  }
  const recheckableChecks = allRecheckable.filter((name) => !queuedNames.has(name));
  if (!recheckableChecks.length) {
    return ineligible('ALREADY_QUEUED', 'Các kiểm tra tương quan còn thiếu đã nằm trong hàng chờ.', allRecheckable);
  }

  // The API does not enumerate required check names. Its corr_only status attests completeness.
  if (!requiredNames?.length && dossier.watchlist?.status !== 'corr_only') {
    return ineligible('MISSING_NON_CORRELATION_CHECKS', 'Chưa xác nhận đủ kiểm tra ngoài tương quan.');
  }

  return { eligible: true, recheckableChecks, reason: null, activeQueueItems };
}

export function sortObservations(observations) {
  return [...observations].sort((left, right) => {
    const leftTime = Date.parse(left.observed_at);
    const rightTime = Date.parse(right.observed_at);
    return (Number.isFinite(rightTime) ? rightTime : Number.MIN_SAFE_INTEGER) -
      (Number.isFinite(leftTime) ? leftTime : Number.MIN_SAFE_INTEGER);
  });
}

const componentPresentation = {
  verified: { label: 'Đã xác minh', warning: null },
  incomplete: { label: 'Chưa đầy đủ', warning: 'Thiếu bằng chứng cho một số alpha thành phần.' },
  missing: { label: 'Thiếu bằng chứng', warning: 'Chưa có bằng chứng xác minh alpha thành phần.' },
};

export function summarizeSuperComponents(superComponents) {
  if (!superComponents) return null;

  return {
    ...superComponents,
    ...componentPresentation[superComponents.state],
    countText: `${superComponents.verified_count} / ${superComponents.expected_count}`,
    verified_ids: [...superComponents.verified_ids],
  };
}

export function filterWatchlistItems(items, { status = 'all', kind, q = '' } = {}) {
  const query = q.trim().toLowerCase();
  return items.filter((item) => {
    if (item.watched === false || (kind && item.kind !== kind)) return false;

    if (status === 'changed') {
      if (!(Date.parse(item.status_changed_at) > Date.parse(item.pinned_at))) return false;
    } else if (status !== 'all' && item.status !== status) {
      return false;
    }

    if (!query) return true;
    // Search the identifiers, formulas, and notes available from the saved watch row and its optional overview.
    const fields = ['candidate_id', 'alpha_id', 'expression', 'selection', 'combo', 'note'];
    return [item.dossier_key, ...fields.flatMap((field) => [item[field], item.overview?.[field]])]
      .some((value) => value?.toLowerCase().includes(query));
  });
}
