/** Exercise the real app loader and resize hook against deferred reads and pending paths. */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const source = await readFile(new URL('../web/app.js', import.meta.url), 'utf8');
const loaderStart = source.indexOf('async function ensureSearchGraph(');
const loaderEnd = source.indexOf('/** Открывает найденный код', loaderStart);
assert.ok(loaderStart >= 0 && loaderEnd > loaderStart);
const loaderCode = source.slice(loaderStart, loaderEnd);
const graph = { metadata: { snapshotId: 'snapshot' }, nodes: [{ id: 'real' }], edges: [] };

/** Supplies controlled I/O to the production functions; no replacement loader is tested. */
function fixture() {
  let resolve;
  const pending = new Promise(done => { resolve = done; });
  const state = { revision: 1, algorithm: 'graphistry', project: { id: 'repo' },
    progressiveMap: { overview: true }, graph: { nodes: [], metadata: { snapshotId: 'snapshot' } } };
  const calls = { read: 0, hidden: 0, draws: 0, commits: 0 };
  const create = new Function('state', 'api', 'progressiveMap', 'model', 'populateFilter', 'renderCodeProjects',
    'ingressController', 'navigationSearch', 'draw', 'controls', loaderCode + ';return ensureSearchGraph;');
  const ensure = create(state, () => { calls.read++; return pending; }, { hide: () => calls.hidden++ },
    { setGraph: () => calls.commits++ }, () => {}, () => {}, { catalog: { render() {} } }, { refresh() {} },
    () => calls.draws++, () => {});
  return { state, calls, ensure, resolve };
}
const scope = { projectId: 'repo', snapshotId: 'snapshot' };
for (const joinLiveSearch of [false, true]) {
  const f = fixture(), oldGraph = f.state.graph, oldOverview = f.state.progressiveMap;
  let active = true;
  const folder = f.ensure(scope, { isCurrent: () => active });
  active = false; // Back, another group or a newly selected path owns the window now.
  const search = joinLiveSearch ? f.ensure(scope) : null;
  assert.equal(f.calls.read, 1, 'Parallel consumers reuse one fetch');
  f.resolve(graph); await folder; await search;
  if (joinLiveSearch) {
    assert.equal(f.state.graph, graph); assert.equal(f.calls.commits, 1); assert.equal(f.state.progressiveMap, null);
  } else {
    assert.equal(f.state.graph, oldGraph); assert.equal(f.state.progressiveMap, oldOverview);
    assert.equal(f.calls.hidden, 0); assert.equal(f.calls.draws, 0); assert.equal(f.calls.commits, 0);
  }
}
for (const invalidate of ['snapshot', 'abort']) {
  const f = fixture(), oldGraph = f.state.graph;
  const read = f.ensure(scope);
  if (invalidate === 'snapshot') f.state.graph.metadata.snapshotId = 'new';
  else f.state.searchGraphLoad.controller.abort();
  f.resolve(graph); await read;
  assert.equal(f.state.graph, oldGraph); assert.equal(f.calls.commits, 0);
}
const resizeStart = source.indexOf('observeSummaryViewport(view, () => {');
const resizeEnd = source.indexOf('\n});', resizeStart);
assert.ok(resizeStart >= 0 && resizeEnd > resizeStart);
const resizeCode = source.slice(resizeStart, resizeEnd + 4);
for (const mode of ['summary', 'pending-path', 'ready-path', 'symbols', 'isolated']) {
  let callback, draws = 0;
  const state = { graph: { nodes: [{}] }, architecture: { level: mode === 'symbols' ? 'symbols' : 'projects' },
    pathOnGraph: mode === 'ready-path' ? {} : null, isolatedBlock: mode === 'isolated' ? {} : null };
  new Function('observeSummaryViewport', 'view', 'state', 'pathViewer', '$', 'draw', resizeCode)(
    (_, changed) => { callback = changed; }, { displayProvider: 'flow' }, state,
    { opened: mode === 'pending-path' }, () => ({ value: 'architecture' }), () => draws++);
  callback(); assert.equal(draws, mode === 'summary' ? 1 : 0, mode);
}
console.log('Full-map intent singleflight, cancelled commits and pending-path resize ownership PASS');
