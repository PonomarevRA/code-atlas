/** Concurrent mod startup, cooperative cancellation and browser page lifetime. */
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {loadMods, modErrors, modWorkspaces, scheduleModLoading} from '../web/mod-runtime.js';

/** Keep setup asynchronous until the test explicitly releases it. */
function gate() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

/** Host fixture with separate first-paint, idle and WebKit timer queues. */
function browser() {
  const events = new Map(), jobs = new Map();
  return {
    jobs,
    addEventListener(type, fn) { events.set(type, fn); },
    hide(persisted) { events.get('pagehide')({persisted}); },
    requestAnimationFrame(fn) { jobs.set('frame', fn); return 'frame'; },
    requestIdleCallback(fn) { jobs.set('idle', fn); return 'idle'; },
    setTimeout(fn) { jobs.set('timer', fn); return 'timer'; },
    cancelAnimationFrame: key => jobs.delete(key),
    cancelIdleCallback: key => jobs.delete(key),
    clearTimeout: key => jobs.delete(key),
    run(key) {
      const task = jobs.get(key);
      jobs.delete(key);
      return task();
    },
  };
}

/** Alphabetical order deliberately puts the consumer before its dependency. */
function catalogue(...ids) {
  const mods = ids.map(id => ({
    id, enabled: true, fingerprint: 'a'.repeat(64),
    manifest: {frontend: 'mod.js', requires: id === 'consumer' ? ['shared'] : []},
  }));
  return async () => ({ok: true, json: async () => ({mods})});
}

test('The first paint precedes optional startup and bfcache preserves the active page', async () => {
  for (const useIdle of [true, false]) {
    const host = browser();
    if (!useIdle) delete host.requestIdleCallback;
    let started = 0, closed = 0, current;
    const load = scheduleModLoading({
      host, initialize: async active => { started++; current = active; }, dispose: () => closed++,
    });
    assert.equal(started, 0);
    host.hide(true);
    host.run('frame');
    assert.equal(started, 0);
    const job = host.run(useIdle ? 'idle' : 'timer');
    assert.equal(load(), job);
    await job;
    host.hide(true);
    assert.equal(started, 1);
    assert.equal(current(), true);
    assert.equal(closed, 0);
    host.hide(false);
    assert.equal(current(), false);
    assert.equal(closed, 1);
    assert.equal(load(), undefined);
  }
});

test('Workspace URLs load immediately, history can preempt idle, disposal cancels pending work', () => {
  for (const immediate of [true, false]) {
    const host = browser();
    let started = 0;
    const load = scheduleModLoading({host, immediate, initialize: async () => started++, dispose() {}});
    assert.equal(started, Number(immediate));
    if (!immediate) host.run('frame');
    assert.equal(load(), load());
    assert.equal(host.jobs.size, 0);
    assert.equal(started, 1);
  }
  const host = browser();
  scheduleModLoading({host, initialize: () => assert.fail('late setup'), dispose() {}});
  host.hide(false);
  assert.equal(host.jobs.size, 0);
});

test('A superseded catalogue releases fetch and never mounts stale assets', async () => {
  let signal;
  const old = loadMods({fetcher: (_, options) => {
    signal = options.signal;
    return new Promise(() => {});
  }});
  await loadMods({safe: true});
  assert.ok(signal.aborted);
  assert.deepEqual(await old, []);
  const importing = gate(), module = gate();
  let activated = false;
  const stale = loadMods({fetcher: catalogue('slow'), importer: () => {
    importing.resolve();
    return module.promise;
  }});
  await importing.promise;
  await loadMods({safe: true});
  assert.deepEqual(await stale, []);
  module.resolve({activate() { activated = true; }});
  await module.promise;
  assert.equal(activated, false);
  assert.deepEqual(modErrors, []);
});

test('Supersession disposes staged effects and dependencies once, before hung activation returns', async () => {
  const began = gate(), finish = gate(), releases = [];
  let pending, completed;
  const old = loadMods({fetcher: catalogue('consumer', 'shared'), importer: async () => ({
    async activate(api) {
      api.onDispose(() => releases.push(api.modId));
      if (api.modId === 'shared') { completed = api; return; }
      api.onDispose(() => releases.push('last'));
      api.registerWorkspace({id: 'review', label: 'Review', mount() {}});
      pending = api;
      began.resolve();
      await finish.promise;
      api.registerCardDecorator(() => {});
    },
  })});
  await began.promise;
  assert.throws(() => completed.registerCardDecorator(() => {}), /activation/);
  assert.throws(() => completed.onDispose(() => {}), /activation/);
  await loadMods({safe: true});
  assert.deepEqual(await old, []);
  assert.deepEqual(releases, ['last', 'consumer', 'shared']);
  assert.ok(pending.signal.aborted && completed.signal.aborted);
  assert.throws(() => pending.onDispose(() => {}), /activation/);
  assert.throws(() => pending.registerWorkspace({}), /activation/);
  finish.resolve();
  await finish.promise;
  assert.deepEqual(modWorkspaces(), []);
  assert.deepEqual(modErrors, []);
  assert.deepEqual(releases, ['last', 'consumer', 'shared']);
});

test('Failed activation releases only its own effects and blocks its consumers', async () => {
  const hooks = new Map();
  const enabled = await loadMods({fetcher: catalogue('consumer', 'shared', 'healthy'), importer: async () => ({
    activate(api) {
      hooks.set(api.modId, api);
      if (api.modId === 'shared') throw Error('failed');
    },
  })});
  assert.deepEqual(enabled.map(item => item.id), ['healthy']);
  assert.equal(hooks.has('consumer'), false);
  assert.equal(hooks.get('healthy').signal.aborted, false);
  assert.equal(hooks.get('shared').signal.aborted, true);
  assert.equal(modErrors.length, 2);
  await loadMods({safe: true});
});

test('Dispose callback errors do not interrupt the remainder of the release stack', async () => {
  let released = false;
  await loadMods({fetcher: catalogue('single'), importer: async () => ({
    activate(api) {
      api.onDispose(() => { released = true; });
      api.onDispose(async () => { throw new Error('async disposal'); });
      api.onDispose(() => { throw new Error('sync disposal'); });
    },
  })});
  await loadMods({safe: true});
  assert.ok(released);
  assert.deepEqual(modErrors, ['Error: sync disposal', 'Error: async disposal']);
});
