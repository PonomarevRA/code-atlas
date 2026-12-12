import assert from 'node:assert/strict';
import { test } from 'node:test';
import { loadMods, modErrors, modWorkspaces } from '../web/mod-runtime.js';
import { normalizeRoute, readRoute, writeRoute } from '../web/navigation-history.js';

/** Build a bounded catalogue like the one returned by the mod store. */
function catalog(...ids) {
  return async () => ({ ok: true, json: async () => ({ mods: ids.map(id => ({
    id, enabled: id !== 'disabled', fingerprint: 'a'.repeat(64), manifest: { frontend: 'mod.js' },
  })) }) });
}

test('Only successful enabled activations publish namespaced workspaces', async () => {
  const imported = [];
  let disposal = 0, savedApi;
  await loadMods({
    fetcher: catalog('good', 'another', 'bad', 'duplicate', 'disabled'),
    importer: async url => ({
      activate(api) {
        imported.push(url);
        api.registerWorkspace({ id: 'review', label: 'Обзор', mount() {} });
        if (api.modId === 'duplicate') api.registerWorkspace({ id: 'review', label: 'Повтор', mount() {} });
        if (api.modId === 'bad') {
          api.onDispose(() => disposal++);
          throw new Error('Broken activation');
        }
        if (api.modId === 'good') {
          api.onDispose(() => disposal++);
          savedApi = api;
        }
      },
    }),
  });
  assert.equal(imported.length, 4);
  assert.equal(disposal, 1);
  assert.deepEqual(modWorkspaces().map(item => item.id), ['another.review', 'good.review']);
  assert.ok(modWorkspaces().every(Object.isFrozen));
  assert.equal(modErrors.length, 2);
  assert.throws(() => savedApi.registerWorkspace({ id: 'late', label: 'Late', mount() {} }), /activation/);
  await loadMods({ safe: true });
  assert.deepEqual(modWorkspaces(), []);
  assert.equal(disposal, 2);
});

test('Outdated async activation cannot restore removed workspace entries', async () => {
  let started, resume, releases = 0;
  const pending = new Promise(resolve => { started = resolve; });
  const pause = new Promise(resolve => { resume = resolve; });
  const old = loadMods({
    fetcher: catalog('old'),
    importer: async () => ({
      async activate(api) {
        api.registerWorkspace({ id: 'overview', label: 'Old', mount() {} });
        api.onDispose(() => releases++);
        started();
        await pause;
      },
    }),
  });
  await pending;
  await loadMods({ safe: true });
  resume();
  await old;
  assert.deepEqual(modWorkspaces(), []);
  assert.equal(releases, 1);
});

test('Atlas URLs preserve the map route and admit only namespaced workspace IDs', () => {
  const href = writeRoute({ workspace: 'fleet.dispatch', repo: 'repo', node: 'raw' }, 'http://127.0.0.1:8765/?mods=off');
  const route = readRoute(href);
  assert.equal(route.workspace, 'fleet.dispatch');
  assert.equal(route.repo, 'repo');
  assert.equal(route.node, 'raw');
  assert.equal(new URL(href).searchParams.get('mods'), 'off');
  for (const workspace of ['architecture', '../../fleet', 'fleet.dispatch\n', 'other.mod.area', 'fleet.' + 'a'.repeat(49)]) {
    assert.equal(normalizeRoute({ workspace }).workspace, null);
  }
  assert.equal(readRoute('http://127.0.0.1:8765/?workspace=fleet.dispatch').workspace, 'fleet.dispatch');
});
