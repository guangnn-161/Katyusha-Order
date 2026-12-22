import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { describe, it } from 'node:test';
import { runInNewContext } from 'node:vm';
import { fileURLToPath } from 'node:url';

import {
  DEFAULT_DISPLAY_PREFERENCES, DISPLAY_STORAGE_KEYS, readTerminalPreferences, writeTerminalPreference,
} from '../src/lib/terminalPreferences.mjs';
import { COMMAND_REGISTRY, matchCommandPath, normalizeCommandQuery, searchCommands } from '../src/app/commandRegistry.mjs';
import {
  auditTerminalContrast, contrastRatio, CONTRAST_PAIRS, relativeLuminance, TERMINAL_COLORS, validateContrastPairs,
} from '../src/styles/terminalContrast.mjs';

const read = (path) => readFile(new URL(path, import.meta.url), 'utf8');
const contractUrl = new URL('../../../specs/028-ace-bloomberg-terminal-ui/contracts/terminal-ui-contract.md', import.meta.url);
const [contract, app, shell, globalCss, auth] = await Promise.all([
  existsSync(contractUrl) ? readFile(contractUrl, 'utf8') : Promise.resolve(''),
  read('../src/app/App.tsx'), read('../src/app/shell.css'), read('../src/styles/global.css'),
  read('../src/app/LoginGate.tsx'),
]);
const cells = contract ? contract.split(/\r?\n/).filter(line => line.startsWith('| '))
  .map(line => line.slice(1, -1).split('|').map(cell => cell.trim().replace(/\x60/g, ''))) : [];
const registry = cells.length
  ? cells.filter(row => row.length === 7 && /^[A-Z]{3}$/.test(row[0]))
    .map(([mnemonic, navId, path, titleEn, titleVi, group, aliases]) =>
      ({ mnemonic, navId, path, titleEn, titleVi, group, aliases: aliases.split(', ') }))
  : COMMAND_REGISTRY;
const [campaignStyles, campaignAudit] = await Promise.all([
  read('../src/features/ops_center/campaigns/campaigns.css'),
  read('../src/features/ops_center/campaigns/HistoryAudit.tsx'),
]);
const codes = entries => entries.map(entry => entry.mnemonic);
const cssBody = (css, selector) => {
  const rule = css.match(/([^{}]+)\{([^{}]*)\}/g)?.find(block =>
    block.split('{')[0].split(',').some(part => part.trim() === selector));
  assert.ok(rule, selector);
  return rule.slice(rule.indexOf('{') + 1, -1);
};

function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial));
  const writes = [];
  return {
    getItem: key => values.get(key) ?? null,
    setItem(key, value) { writes.push([key, value]); values.set(key, value); },
    writes,
  };
}

it('keeps Campaigns under the existing Ops Center command with a keyboard-scrollable audit table', async () => {
  const { OPS_CENTER_TABS, buildOpsCenterPath } = await import('../src/features/ops_center/opsCenterModel.mjs');
  assert.equal(matchCommandPath('/ops-center/campaigns')?.mnemonic, 'OPS');
  assert.equal(OPS_CENTER_TABS.length, 6);
  assert.equal(buildOpsCenterPath(), '/ops-center');
  assert.doesNotMatch(campaignStyles, /\bzoom\s*:/);
  assert.match(campaignAudit, /<ReviewTableRegion caption="Bảng kiểm toán đã lọc">/);
  const review = await read('../src/features/ReviewWorkspace.tsx');
  assert.match(review, /role="region"\s+aria-label=\{caption\}[^>]*tabIndex=\{0\}/);
});

describe('T008 / US1 terminal preferences and native layout', () => {
  it('defaults every field and migrates legacy themes once to the existing key', () => {
    const defaults = { theme: 'dark', density: 'standard', sidebarCollapsed: false, slashShortcutEnabled: true };
    assert.deepEqual(DEFAULT_DISPLAY_PREFERENCES, defaults);
    assert.deepEqual(readTerminalPreferences(), defaults);
    assert.deepEqual(readTerminalPreferences(memoryStorage()), defaults);
    const { theme } = DISPLAY_STORAGE_KEYS;
    assert.equal(theme, 'ace2-theme');
    for (const [canonical, variants] of Object.entries({
      dark: ['dark', 'aurora', 'pixel', 'particles', 'threads', 'bloomberg', 'slate', 'obsidian', 'LIGHT', '', null],
      light: ['light', 'light-cool', 'light-soft', 'aurora-light'],
    })) {
      for (const raw of variants) {
        const storage = memoryStorage({ [theme]: raw });
        assert.equal(readTerminalPreferences(storage).theme, canonical, String(raw));
        assert.equal(storage.getItem(theme), canonical);
        assert.equal(readTerminalPreferences(storage).theme, canonical);
        assert.deepEqual(storage.writes, raw === canonical ? [] : [[theme, canonical]]);
      }
    }
  });

  it('clamps invalid values independently and persists density, rail and slash preferences', () => {
    const { density, sidebarCollapsed, slashShortcutEnabled } = DISPLAY_STORAGE_KEYS;
    assert.deepEqual([density, sidebarCollapsed, slashShortcutEnabled],
      ['ace2:ui:density', 'ace2:ui:sidebar-collapsed', 'ace2:ui:slash-shortcut-enabled']);
    for (const raw of ['1', '"true"', '{}', 'null', 'invalid']) {
      const storage = memoryStorage({ [density]: 'large', [sidebarCollapsed]: raw, [slashShortcutEnabled]: raw });
      assert.deepEqual(readTerminalPreferences(storage), DEFAULT_DISPLAY_PREFERENCES);
    }
    const storage = memoryStorage();
    for (const [field, value] of [['density', 'comfortable'], ['sidebarCollapsed', true], ['slashShortcutEnabled', false]]) {
      assert.equal(writeTerminalPreference(storage, field, value), true);
      assert.equal(storage.getItem(DISPLAY_STORAGE_KEYS[field]), String(value));
    }
    assert.deepEqual(readTerminalPreferences(storage),
      { theme: 'dark', density: 'comfortable', sidebarCollapsed: true, slashShortcutEnabled: false });
    assert.equal(writeTerminalPreference(storage, 'density', 'invalid'), false);
    assert.equal(readTerminalPreferences(storage).density, 'comfortable');
    assert.equal(writeTerminalPreference(storage, 'density', 'standard'), true);
    assert.equal(readTerminalPreferences(storage).density, 'standard');
  });

  it('recovers from blocked storage and applies in-session changes without persisting', async () => {
    const blocked = {
      getItem(key) {
        if (key === DISPLAY_STORAGE_KEYS.density) return 'comfortable';
        if (key === DISPLAY_STORAGE_KEYS.theme) return 'light-soft';
        throw new DOMException('Blocked', 'SecurityError');
      },
      setItem() { throw new DOMException('Full', 'QuotaExceededError'); },
    };
    assert.deepEqual(readTerminalPreferences(blocked),
      { ...DEFAULT_DISPLAY_PREFERENCES, theme: 'light', density: 'comfortable' });
    assert.equal(writeTerminalPreference(blocked, 'density', 'standard'), false);
    const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true, get() { throw new DOMException('Blocked', 'SecurityError'); },
    });
    try {
      const prefs = await import('../src/lib/terminalPreferences.mjs?blocked');
      const root = { dataset: {} };
      prefs.initializeTerminalPreferences(root);
      assert.equal(root.dataset.theme, 'dark');
      assert.equal(root.dataset.density, 'standard');
      prefs.setTerminalPreference('density', 'comfortable');
      assert.equal(root.dataset.density, 'comfortable');
      assert.equal(prefs.getTerminalPreferences().density, 'comfortable');
    } finally {
      if (original) Object.defineProperty(globalThis, 'localStorage', original);
      else delete globalThis.localStorage;
    }
  });

  it('keeps native browser scale and places outer workspace scrolling on main', async () => {
    const [tokens, scaler, index] = await Promise.all([
      read('../src/styles/tokens.css'), read('../src/lib/useAutoScale.ts'), read('../index.html'),
    ]);
    assert.doesNotMatch(globalCss + tokens + scaler, /\bzoom\s*:|--ui-scale\b|\.style\.zoom\b|addEventListener\(\s*['"]resize/);
    assert.match(index, /<meta name="text-scale" content="scale"\s*\/?>/);
    assert.match(index, /<meta name="color-scheme" content="dark light"\s*\/?>/);
    assert.match(app, /<main className="shell-content"[^>]*tabIndex=\{-1\}/);
    assert.match(cssBody(shell, '.shell-content'), /min-height:\s*0[\s\S]*overflow-y:\s*auto;\s*overflow-x:\s*clip;\s*scroll-padding-block-start:\s*var\(--header-h\)/);
    assert.doesNotMatch(cssBody(shell, '.shell'), /overflow(?:-y)?\s*:/);
    assert.match(cssBody(shell, '.shell'), /grid-template-rows:\s*auto minmax\(0,\s*1fr\)[\s\S]*height:\s*100vh;\s*height:\s*100dvh/);
  });

  it('gives truncated AlphaCell values native keyboard disclosure and exact copy', async () => {
    const cell = await read('../src/lib/AlphaCell.tsx');
    assert.match(cell, /<code id=\{valueId\}>\{truncated && !expanded \? value\.slice\(0, max\).*: value\}/);
    assert.match(cell, /<button[^>]*type="button"[^>]*aria-expanded=\{expanded\}[^>]*aria-controls=\{valueId\}[^>]*View full alpha expression[\s\S]*?setExpandedValue\(expanded \? null : value\)/);
    assert.match(cell, /<button type="button"[^>]*aria-label="Copy the full alpha"[\s\S]*?void copy\(\)/);
    assert.match(cell, /clipboard\.writeText\(value\)[\s\S]*catch\s*\{\s*setExpandedValue\(value\)/);
  });
});

describe('T013 / US2 palette, contrast and terminal chrome', () => {
  it('retains the 028 token roles and matches the active palette in both CSS scopes', async () => {
    const colors = cells.filter(row => row.length === 3 && row[0].startsWith('--') && row[1].startsWith('#'));
    const expectedKeys = colors.length ? colors.map(row => row[0]) : Object.keys(TERMINAL_COLORS.dark);
    assert.equal(expectedKeys.length, 29);
    const css = await read('../src/styles/tokens.css');
    for (const theme of ['dark', 'light']) {
      const expected = TERMINAL_COLORS[theme];
      assert.deepEqual(Object.keys(expected), expectedKeys);
      const scope = cssBody(css, theme === 'dark' ? ':root' : ':root[data-theme="light"]');
      for (const [token, hex] of Object.entries(expected)) {
        assert.match(scope, new RegExp(token + ':\\s*' + hex + '\\s*;'), theme + ' ' + token);
      }
    }
  });

  it('calculates WCAG luminance on each side of the sRGB boundary and contrast symmetrically', () => {
    assert.equal(relativeLuminance('#000000'), 0);
    assert.equal(relativeLuminance('#FFFFFF'), 1);
    assert.equal(contrastRatio('#FFFFFF', '#000000'), 21);
    assert.equal(contrastRatio('#000000', '#FFFFFF'), 21);
    assert.equal(contrastRatio('#888888', '#888888'), 1);
    for (const [color, expected] of [['#0A0A0A', 0.003035269835488375], ['#0B0B0B', 0.003346535763899161],
      ['#808080', 0.21586050011389926], ['#FF0000', 0.2126]]) {
      assert.ok(Math.abs(relativeLuminance(color) - expected) < 1e-12, color);
    }
  });

  it('covers the contracted 396 unrounded AA comparisons', () => {
    const manifest = cells.filter(row => /^[TU][1-4]$/.test(row[0]) && row.length === 8);
    const expected = manifest.length
      ? manifest.flatMap(([groupId, kind, minimum, fg, bg]) =>
        fg.split(', ').flatMap(foregroundToken => bg.split(', ').map(backgroundToken =>
          ({ groupId, kind, minimumRatio: Number(minimum), foregroundToken, backgroundToken }))))
      : CONTRAST_PAIRS;
    assert.deepEqual(CONTRAST_PAIRS, expected);
    assert.equal(expected.filter(pair => pair.kind === 'text').length, 93);
    assert.equal(expected.filter(pair => pair.kind === 'non-text').length, 105);
    const results = auditTerminalContrast();
    assert.deepEqual(results.map(result => [result.theme, result.checks]), [['dark', 198], ['light', 198]]);
    for (const { failures, minima } of results) {
      assert.deepEqual(failures, []);
      assert.ok(minima.text >= 4.5);
      assert.ok(minima['non-text'] >= 3);
    }
  });

  it('flags invalid, duplicate and missing pairs and a ratio that only passes after rounding', () => {
    const [first, ...rest] = CONTRAST_PAIRS;
    assert.throws(() => validateContrastPairs([{ ...first, minimumRatio: 3 }, ...rest]), /Invalid or undeclared/);
    assert.throws(() => validateContrastPairs([{ ...first, foregroundToken: '--missing' }, ...rest]), /Invalid or undeclared/);
    assert.throws(() => validateContrastPairs([...CONTRAST_PAIRS, { ...first }]), /Duplicate contrast pair: T1/);
    assert.throws(() => validateContrastPairs(CONTRAST_PAIRS.filter(pair => pair.groupId !== 'U3')), /Missing contrast pair: U3/);
    assert.throws(() => auditTerminalContrast({ ...TERMINAL_COLORS, dark: { ...TERMINAL_COLORS.dark, '--fg': '#fff' } }), /opaque #RRGGBB/);
    const dark = { ...TERMINAL_COLORS.dark, '--fg': '#777777', '--bg': '#FFFFFF' };
    const failure = auditTerminalContrast({ ...TERMINAL_COLORS, dark })[0].failures.find(item => item.pair === first);
    assert.equal(failure.ratio.toFixed(1), '4.5');
    assert.ok(failure.ratio < first.minimumRatio);
  });

  it('omits decorative shell mounts and provides visible focus and reduced motion', async () => {
    const header = await read('../src/app/layout/Header.tsx');
    assert.doesNotMatch(app + header, /ResearchBackground|DailyQuote|<footer\b|(?:Decorative|Shell|App)Footer|Creator\s*Corner/i);
    assert.match(globalCss, /:focus-visible\s*[^{}]*\{[^}]*outline\s*:[^;}]*var\(--focus\)/);
    assert.match(globalCss, /@media\s*\(prefers-reduced-motion:\s*reduce\)[\s\S]*?animation(?:-duration)?:[\s\S]*?transition(?:-duration)?:/);
  });
});

describe('T017 / US3 registry, shortcut and authenticated routes', () => {
  it('keeps the exact ordered, bilingual registry and resolves canonical routes and aliases', () => {
    assert.deepEqual(codes(registry), 'OVW CAT DAT STR PRM TPL LAB AUT MEM SIM EVO SUP GRF RES PRT OSM SUB QGR RCT OPS MYA OPR TRN SET'.split(' '));
    assert.deepEqual(COMMAND_REGISTRY, registry);
    for (const [field, total] of [['path', 24], ['navId', 24], ['mnemonic', 24]]) {
      assert.equal(new Set(COMMAND_REGISTRY.map(entry => entry[field])).size, total);
    }
    for (const entry of COMMAND_REGISTRY) assert.equal(matchCommandPath(entry.path), entry);
    assert.equal(matchCommandPath('/forge'), matchCommandPath('/autopilot'));
    for (const [base, tab] of [['submission-hub', 'staging'], ['quality-guards', 'radar'],
      ['rescue-tuner', 'combo'], ['ops-center', 'jobs']]) {
      assert.equal(matchCommandPath('/' + base + '/' + tab), matchCommandPath('/' + base));
      assert.equal(matchCommandPath('/' + base + '-other'), undefined);
    }
    assert.equal(matchCommandPath('/unknown'), undefined);
  });

  it('ranks mnemonic, title, alias and group matches and filters unavailable commands', () => {
    assert.equal(normalizeCommandQuery('  ĐỒNG  BỘ  '), 'dong bo');
    assert.deepEqual(codes(searchCommands('str')), ['STR']);
    assert.deepEqual(codes(searchCommands('os')), ['OSM', 'RES']);
    assert.deepEqual(codes(searchCommands('CAT')), ['CAT', 'OSM']);
    assert.deepEqual(codes(searchCommands('ca')).slice(0, 2), ['CAT', 'OSM']);
    assert.deepEqual(codes(searchCommands('phong chien luoc')), ['STR']);
    assert.deepEqual(codes(searchCommands('ĐỒNG BỘ')), ['CAT']);
    assert.deepEqual(codes(searchCommands('hypothesis')), ['STR']);
    assert.deepEqual(codes(searchCommands('forge')), ['AUT']);
    assert.deepEqual(codes(searchCommands('research')), ['GRF', 'CAT', 'DAT', 'STR', 'PRM']);
    assert.deepEqual(searchCommands(' '), COMMAND_REGISTRY);
    assert.deepEqual(codes(searchCommands('', [COMMAND_REGISTRY[2], COMMAND_REGISTRY[0]])), ['OVW', 'DAT']);
    assert.deepEqual(searchCommands('ops', [COMMAND_REGISTRY[0]]), []);
    assert.deepEqual(searchCommands('', []), []);
  });

  it('opens slash only when enabled and suppresses editable, modal and IME events', async () => {
    const handler = app.match(/const onKey = \(event: KeyboardEvent\) => \{([\s\S]+?)\n    \};/);
    assert.ok(handler, 'workspace keydown listener');
    class Element {
      closest(selector) { return this.role && selector.includes(this.role) ? this : null; }
    }
    function fires(options = {}, { enabled = true, login = false, modal = false } = {}) {
      let opened = 0;
      let prevented = 0;
      const event = { key: '/', preventDefault() { prevented++; }, ...options };
      runInNewContext('(event => {' + handler[1] + '})(event)', {
        event, HTMLElement: Element, slashShortcutEnabled: enabled, loginOpen: login, hasActiveModal: () => modal,
        openCommand: () => { opened++; },
      });
      assert.equal(opened, prevented);
      return opened === 1;
    }
    assert.equal(fires(), true);
    assert.equal(fires({}, { enabled: false }), false);
    assert.equal(fires({ key: 'K', ctrlKey: true }, { enabled: false }), true);
    assert.equal(fires({ key: 'k', metaKey: true }, { enabled: false }), true);
    for (const event of [{ isComposing: true }, { keyCode: 229 }, { defaultPrevented: true }, { altKey: true }, { ctrlKey: true },
      ...['input', 'textarea', 'select', 'textbox', 'searchbox', 'combobox'].map(role => ({ target: Object.assign(new Element(), { role }) })),
      { target: Object.assign(new Element(), { isContentEditable: true }) }]) assert.equal(fires(event), false);
    for (const state of [{ login: true }, { modal: true }]) {
      assert.equal(fires({}, state), false);
      assert.equal(fires({ key: 'k', ctrlKey: true }, state), false);
    }
    assert.match(app, /onSlashChange=\{\(enabled\) => setTerminalPreference\("slashShortcutEnabled", enabled\)\}/);
    assert.match(await read('../src/app/layout/Header.tsx'), /checked=\{slashEnabled\}\s+onChange=\{\(\w+\) => onSlashChange\(\w+\.target\.checked\)\}/);
  });

  it('keeps palette dispatch behind auth and readiness and retains explicit routes and fallbacks', () => {
    const [boundary, workspace] = app.split('const WorkspaceShell = memo(function WorkspaceShell()');
    assert.match(boundary, /if \(!s\.ok \|\| !account\) return <AuthLanding[\s\S]*?<ResearchProvider key=\{account\} account=\{account\}>\s*<WorkspaceShell/);
    assert.doesNotMatch(boundary + auth, /<CommandPalette\b/);
    assert.match(workspace, /commandOpen && !loginOpen && \(\s*<CommandPalette available=\{availableCommands\}/);
    assert.match(workspace, /item\.id === command\.navId && item\.path === command\.path && item\.ready/);
    assert.match(workspace, /if \(loginOpen \|\| !availableCommands\.includes\(command\)\) return;[\s\S]*?go\(command\.path, true\)/);
    assert.match(workspace, /routeItems\.map[\s\S]*?<Route\s+key=\{it\.id\}\s+path=\{it\.path\}/);
    assert.deepEqual([...workspace.matchAll(/<Route path="([^"]+)"/g)].map(match => match[1]), [
      '/forge', '/submission-hub/:tab?', '/quality-guards/:tab?', '/rescue-tuner/:tab?', '/ops-center/:tab?', '/', '/settings', '*',
    ]);
    assert.match(workspace, /path="\*" element=\{<Placeholder title="Not found" ready=\{false\}/);
    assert.match(boundary, /if \(changedAccount\)[\s\S]*?navigate\(\{ pathname: location\.pathname, search \}, \{ replace: true, state: null \}\)/);
  });
});

describe('T022 / US4 screen coverage and preserved entry points', () => {
  it('resolves 24 screen registrations to active lazy modules and mounts both auth surfaces', async () => {
    const mapping = app.match(/const SCREENS:[^{]+\{([\s\S]+?)\n\};/)[1];
    const screens = Object.fromEntries([...mapping.matchAll(/"([^"]+)": (\w+)/g)].map(([, path, name]) => [path, name]));
    assert.deepEqual(Object.keys(screens).sort(), [...registry.map(entry => entry.path), '/forge'].sort());
    assert.equal(screens['/forge'], screens['/autopilot']);
    assert.equal(new Set(Object.values(screens)).size, 24);
    const lazyModules = Object.fromEntries([...app.matchAll(/const (\w+) = lazy\(\(\) => import\("([^"]+)"\)/g)]
      .map(([, name, path]) => [name, path]));
    for (const name of new Set(Object.values(screens))) {
      assert.ok(lazyModules[name], name);
      const source = await read('../src/app/' + lazyModules[name] + '.tsx');
      assert.match(source, new RegExp('\\b(?:function|const)\\s+' + name + '\\b'), name);
    }
    assert.match(app, /import \{ AuthLanding, LoginGate \} from "\.\/LoginGate"/);
    assert.match(app, /<AuthLanding\s+checking=/);
    assert.match(app, /<LoginGate \/>/);
  });

  it('passes the active CSS, JSX and embedded-style audit', () => {
    const audit = fileURLToPath(new URL('../scripts/audit-terminal-ui.mjs', import.meta.url));
    const output = execFileSync(process.execPath, [audit], { encoding: 'utf8', stdio: 'pipe' });
    assert.match(output, /Contrast: 396\/396 WCAG AA checks passed/);
    assert.match(output, /Source audit: [1-9]\d* source files and index\.html checked/);
  });

  it('preserves route-backed tabs, allocator tabs, dossier/watchlist and auth branches', async () => {
    for (const [file, name, route, tabs] of [
      ['submission_hub/SubmissionHub', 'SubmissionHub', '/submission-hub', ['os-pool', 'eligibility', 'staging', 'genius', 'review']],
      ['quality_guards/QualityGuardsRadar', 'QualityGuardsRadar', '/quality-guards', ['preflight', 'quarantine', 'radar', 'ladder', 'failures']],
      ['rescue_tuner/RescueComboTuner', 'RescueComboTuner', '/rescue-tuner', ['clinic', 'combo', 'settings', 'robustness', 'history']],
      ['ops_center/OpsCenter', 'OpsCenter', '/ops-center', ['jobs', 'overfit', 'knowledge', 'mcp-osmosis', 'history']],
    ]) {
      assert.ok(app.includes('path="' + route + '/:tab?" element={<' + name + ' />} />'), name);
      const source = await read('../src/features/' + file + '.tsx');
      assert.match(source, /useParams|useLocation/, name);
      for (const tab of tabs) assert.match(source, new RegExp("(?:['\"]" + tab + "['\"]|\\b" + tab + "\\s*:)"), name + ' ' + tab);
    }
    const [osmosis, results, dossier, watchlist] = await Promise.all([
      read('../src/features/osmosis/OsmosisAllocator.tsx'), read('../src/features/results/ResultsAnalytics.tsx'),
      read('../src/features/results/AlphaDossier.tsx'), read('../src/features/results/WatchlistPanel.tsx'),
    ]);
    assert.match(osmosis, /OSMOSIS_TABS\.map[\s\S]*role="tab"[\s\S]*role="tabpanel"/);
    assert.match(results, /<AlphaDossier\b/);
    assert.match(results, /<WatchlistPanel\b/);
    assert.match(dossier, /\/heuristics\/alphas/);
    assert.match(watchlist, /\/heuristics\/watchlist/);
    for (const marker of ['if (!open) return null', 'BrainLoginForm renewing', 'Retry verification',
      '/settings/login/status', '/settings/login/begin', '/settings/login/complete', '/session/telegram/renew',
      'state === "biometrics"', 'Sign in to BRAIN', 'Renew session', 'Finish biometrics']) {
      assert.ok(auth.includes(marker), marker);
    }
  });
});
