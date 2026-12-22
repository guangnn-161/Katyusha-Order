import assert from 'node:assert/strict';
import test from 'node:test';
import * as nav from '../src/app/commandRegistry.mjs';
import { releaseWorkspaces } from './katyusha030.fixture.mjs';

test('the 5 work groups preserve all canonical commands and their original alias destinations', () => {
  assert.equal(nav.WORKSPACE_ORDER.length, 7); // overview and settings flank the 5 work groups.
  assert.equal(nav.COMMAND_REGISTRY.length, 24);
  assert.deepEqual(Object.keys(releaseWorkspaces).sort(), nav.COMMAND_REGISTRY.map(entry => entry.path).sort());
  for (const entry of nav.COMMAND_REGISTRY) {
    assert.ok(nav.WORKSPACE_ORDER.includes(nav.workspaceGroup(entry.navId)), entry.navId);
    assert.equal(nav.matchCommandPath(entry.path), entry);
    for (const name of [entry.mnemonic, entry.titleVi, entry.titleEn, ...entry.aliases]) {
      assert.ok(nav.searchCommands(name, [entry]).includes(entry), name + ' does not find ' + entry.path);
    }
  }
  assert.equal(nav.CAMPAIGN_WORKSPACE_PATH, '/ops-center/campaigns');
  assert.equal(nav.matchCommandPath(nav.CAMPAIGN_WORKSPACE_PATH).mnemonic, 'OPS');
  assert.equal(nav.matchCommandPath('/forge').mnemonic, 'AUT');
  assert.equal(nav.matchCommandPath('/quality-guards/ladder').mnemonic, 'QGR');
  assert.equal(nav.matchCommandPath('/rescue-tuner/history').mnemonic, 'RCT');
  assert.equal(nav.matchCommandPath('/submission-hub/history').mnemonic, 'SUB');
  assert.equal(nav.workspaceGroup('generate'), 'Nghiên cứu');
  assert.equal(nav.workspaceGroup('ops-center'), 'Vận hành');
});

test('Vietnamese, English and mnemonics retain the current readiness filter', () => {
  const strategy = nav.COMMAND_REGISTRY.find(command => command.mnemonic === 'STR');
  const all = nav.COMMAND_REGISTRY;
  assert.ok(nav.searchCommands('giả thuyết', all).includes(strategy));
  assert.deepEqual(nav.searchCommands('Strategy Lab', [strategy]), [strategy]);
  assert.deepEqual(nav.searchCommands('STR', all.filter(c => c !== strategy)), []);
  const ops = all.find(command => command.mnemonic === 'OPS');
  assert.deepEqual(nav.searchCommands('Chiến dịch Regular', [ops]), [ops]);
});
