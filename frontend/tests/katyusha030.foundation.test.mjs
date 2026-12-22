import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import * as display from '../src/lib/terminalPreferences.mjs';
import { workspaceContext, workspaceScopeLabel } from '../src/app/workspaceContext.ts';
import { auditTerminalContrast, TERMINAL_COLORS } from '../src/styles/terminalContrast.mjs';

test('030 palette has a cobalt focus ring and accessible foreground and action pairs', async () => {
  assert.equal(TERMINAL_COLORS.dark['--bg'], '#0D1520');
  assert.equal(TERMINAL_COLORS.dark['--acc'], '#6DE2C0');
  assert.equal(TERMINAL_COLORS.light['--acc'], '#006454');
  assert.equal(TERMINAL_COLORS.dark['--focus'], '#A9CCFF');
  for (const result of auditTerminalContrast()) assert.deepEqual(result.failures, []);
  const css = await readFile(new URL('../src/styles/global.css', import.meta.url), 'utf8');
  assert.match(css, /prefers-reduced-motion:\s*reduce/);
});

test('display retains the current preference keys and honors system motion', () => {
  assert.equal(display.DISPLAY_STORAGE_KEYS.theme, 'ace2-theme');
  assert.equal(display.DISPLAY_STORAGE_KEYS.density, 'ace2:ui:density');
  const unavailable = { getItem: () => { throw Error('storage unavailable'); } };
  assert.equal(display.readTerminalPreferences(unavailable).theme, 'dark');
  assert.equal(display.terminalMotion({ matches: true }), 'reduce');
  assert.equal(display.terminalMotion({ matches: false }), 'standard');
});

test('workspace scope does not infer missing settings, treats zero as data and clears unverified account', () => {
  assert.equal(workspaceScopeLabel(), 'Phạm vi chưa xác minh');
  const market = { region: 'USA', universe: 'TOP3000', delay: 0 };
  assert.equal(workspaceScopeLabel(market), 'USA · TOP3000 · D0');
  assert.equal(workspaceScopeLabel({ ...market, neutralization: 'INDUSTRY' }), 'USA · TOP3000 · D0 · INDUSTRY');
  const context = workspaceContext({ market, accountKey: 'fixture', sessionState: 'expired', synthetic: true });
  assert.equal(context.accountKey, null);
  assert.equal(context.environment, 'synthetic');
  assert.equal(context.sessionState, 'expired');
});
