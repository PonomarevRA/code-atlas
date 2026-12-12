/** Завершение сборки приходит после выбора входа или во время анализа пути. */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { openCompletedMap, pendingMapUpdate } from '../web/map-rebuild-navigation.js';
import { ExecutionPathViewer } from '../web/execution-path.js';

/** Транспорт можно завершить после пользовательского действия, даже если он игнорирует abort. */
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

/** Минимальная панель запускает настоящий ExecutionPathViewer без browser boot. */
class Element {
  constructor() { this.value = ''; this.children = []; }
  addEventListener() {}
  setAttribute() {}
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
}
globalThis.document = { createElement: () => new Element() };

/** Путь, камера, раскрытия и каталог принадлежат одному и тому же старому снимку. */
function fixture() {
  const state = { project: { id: 'calc', snapshotId: 'old' }, requestedProjectId: 'calc',
    projects: [{ id: 'calc', snapshotId: 'new' }], graph: { metadata: { snapshotId: 'old' } },
    revision: 1, selected: 'handler', pathOnGraph: null, ingress: { data: { entries: ['kafka'] } } };
  const fields = new Map();
  const root = new Element();
  root.querySelector = selector => {
    if (!fields.has(selector)) fields.set(selector, new Element());
    return fields.get(selector);
  };
  const transport = deferred(), requests = [], messages = [], opened = [];
  const view = { camera: { x: 100, y: 40, scale: .8 }, expanded: new Set(['handler']) };
  const viewer = new ExecutionPathViewer(root, () => ({ projectId: state.project.id,
    snapshotId: state.graph.metadata.snapshotId, nodeId: state.selected }), {
    fetcher: (url, options) => { requests.push({ url, options }); return transport.promise; },
    onResult: result => { state.pathOnGraph = result; },
  });
  // Rendering geometry is covered by test_entry_flow_path; preserve real request/revision handling here.
  viewer.render = () => {};
  viewer.entry = { id: 'kafka', kind: 'kafka', handlerNodeIds: ['handler'] };
  const options = { state, job: { id: 'build' }, projectId: 'calc',
    refreshProjects: async () => {}, hasActivePath: () => Boolean(state.pathOnGraph || viewer.opened),
    status: message => messages.push(message), openProject: async (...args) => { opened.push(args); return true; } };
  return { state, view, viewer, transport, requests, messages, opened, options };
}

const data = { snapshotId: 'old', rootNodeId: 'handler', steps: [{ nodeId: 'handler' }], edges: [] };
for (const finishedPath of [false, true]) {
  const f = fixture(), graph = f.state.graph, ingress = f.state.ingress.data;
  const camera = structuredClone(f.view.camera), expanded = [...f.view.expanded];
  const analysis = f.viewer.open();
  assert.equal(f.viewer.opened, true);
  assert.equal(JSON.parse(f.requests[0].options.body).snapshotId, 'old');
  if (finishedPath) {
    f.transport.resolve({ ok: true, json: async () => data });
    await analysis;
  }
  await openCompletedMap(f.options);
  assert.deepEqual(f.opened, [], 'completion must not reopen/reset the path, including pending analysis');
  assert.equal(pendingMapUpdate(f.state), true);
  assert.match(f.messages.at(-1), /Текущий путь сохранён/);
  if (!finishedPath) {
    f.transport.resolve({ ok: true, json: async () => data });
    await analysis;
  }
  assert.equal(f.state.pathOnGraph, data);
  assert.equal(f.state.graph, graph);
  assert.equal(f.state.selected, 'handler');
  assert.equal(f.state.ingress.data, ingress);
  assert.equal(f.viewer.entry.id, 'kafka');
  assert.deepEqual(f.view.camera, camera);
  assert.deepEqual([...f.view.expanded], expanded);
}

// Captured entrypoints can already refer to the completed revision: no second open is needed at all.
{
  const f = fixture();
  f.state.graph.metadata.snapshotId = 'new';
  await openCompletedMap(f.options);
  assert.deepEqual(f.opened, []);
  assert.equal(pendingMapUpdate(f.state), false);
}
// A path selected while the project catalogue is pending wins over background completion.
{
  const f = fixture(), catalogue = deferred();
  f.options.refreshProjects = () => catalogue.promise;
  const completed = openCompletedMap(f.options);
  f.state.pathOnGraph = data;
  catalogue.resolve();
  await completed;
  assert.deepEqual(f.opened, []);
  assert.equal(pendingMapUpdate(f.state), true);
}
// The real loader receives a guard to recheck immediately before committing a late graph response.
{
  const f = fixture(), read = deferred();
  f.options.openProject = async (id, preserveFilters, options) => {
    f.opened.push([id, preserveFilters]);
    await read.promise;
    assert.equal(options.isCurrent(), false);
    return false;
  };
  const completed = openCompletedMap(f.options);
  await Promise.resolve();
  f.state.pathOnGraph = data;
  read.resolve();
  await completed;
  assert.deepEqual(f.opened, [['calc', true]]);
  assert.equal(f.state.pathOnGraph, data);
  assert.equal(pendingMapUpdate(f.state), true);
}
for (const stale of ['selection', 'job']) {
  const f = fixture();
  if (stale === 'selection') { f.state.project = { id: 'design' }; f.state.requestedProjectId = 'design'; }
  else f.options.isCurrent = () => false;
  await openCompletedMap(f.options);
  assert.deepEqual(f.opened, []);
  assert.equal(pendingMapUpdate(f.state), false);
}
// Staged navigation preserves the old committed project while loading B or closing the map.
for (const requested of ['design', null]) {
  const f = fixture();
  f.state.requestedProjectId = requested;
  await openCompletedMap(f.options);
  assert.equal(f.state.project.id, 'calc');
  assert.deepEqual(f.opened, []);
}
{
  const f = fixture(), read = deferred();
  f.options.openProject = async (_id, _filters, options) => {
    await read.promise;
    assert.equal(options.isCurrent(), false);
    return false;
  };
  const completed = openCompletedMap(f.options);
  await Promise.resolve();
  f.state.requestedProjectId = 'design';
  read.resolve();
  await completed;
  assert.equal(f.state.pendingMapUpdate, undefined);
}
{
  const f = fixture();
  await openCompletedMap(f.options);
  assert.equal(f.opened.length, 1, 'a new map still opens automatically when there is no active path');
  assert.equal(f.opened[0][2].isCurrent(), true);
}
// Execute the actual application button: accepting the ready map is a read, not another rebuild.
{
  const source = await readFile(new URL('../web/app.js', import.meta.url), 'utf8');
  const marker = "$('rebuild').addEventListener('click', async () => {";
  const buttonCode = source.slice(source.indexOf(marker), source.indexOf("for (const id of ['search', 'kind', 'relation'])"));
  assert.ok(buttonCode.startsWith(marker));
  const f = fixture();
  f.state.pathOnGraph = data;
  await openCompletedMap(f.options);
  let click;
  const register = { addEventListener: (_, callback) => { click = callback; } };
  const factory = new Function('state', '$', 'pendingMapUpdate', 'openProject', 'clearComparison', 'controls', 'api', 'watchJob', 'status', buttonCode);
  factory(f.state, () => register, pendingMapUpdate, f.options.openProject,
    () => assert.fail('must not clear filters'), () => {}, () => assert.fail('must not rebuild'), () => {}, () => {});
  await click();
  assert.deepEqual(f.opened.map(args => args.slice(0, 2)), [['calc', true]]);
}
console.log('Map rebuild preserves ready/pending entry paths, snapshot, camera, late navigation and explicit apply PASS');
