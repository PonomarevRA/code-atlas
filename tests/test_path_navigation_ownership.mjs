/** Поздние операции окна не получают право перерисовать выбранный пользователем путь. */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { beginPathNavigation } from '../web/path-navigation.js';
import { createSearchNavigation } from '../web/search-navigation.js';

/** Загружает исходный baseline с его обычными зависимостями для проверки red/green. */
async function moduleUnderTest(name) {
  const root = new URL('../web/', import.meta.url);
  if (!process.env.ATLAS_WEB_SOURCE_ROOT) return import(new URL(name, root));
  let source = await readFile(resolve(process.env.ATLAS_WEB_SOURCE_ROOT, name), 'utf8');
  source = source.replace(/from '(\.\/[^']+)'/g, (_, path) => `from '${new URL(path, root).href}'`);
  return import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
}
const { NavigationHistory } = await moduleUnderTest('navigation-history.js');
const { createIngressController } = await moduleUnderTest('ingress-controller.js');
const { SystemArchitectureView } = await moduleUnderTest('system-architecture.js');

/** Обещание намеренно игнорирует AbortSignal, чтобы проверить право на публикацию. */
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

for (const ready of [false, true]) {
  const old = deferred(), scene = { value: 'overview' };
  const browser = { location: { href: 'http://localhost/?repo=calc' }, addEventListener() {},
    history: { state: null, replaceState(value) { this.state = value; }, pushState(value) { this.state = value; } } };
  const history = new NavigationHistory({ browser, getSnapshot: () => ({ route: { repo: 'calc' } }),
    restore: async (_, { isCurrent }) => { await old.promise; if (isCurrent()) scene.value = 'overview'; } });
  history.ready = ready;
  const restoring = history.restoreEntry({ route: { repo: 'calc' } });
  scene.value = 'entry-path';
  const state = { project: { id: 'calc' }, requestedProjectId: 'other', loading: false,
    pendingMapLoad: { controller: new AbortController() }, searchGraphLoad: { controller: new AbortController() } };
  const cancelled = [];
  beginPathNavigation(state, { history, search: { cancel: () => cancelled.push('search') },
    progressive: { cancel: () => cancelled.push('page') }, system: { suspend: () => cancelled.push('architecture') } });
  assert.equal(history.controller.signal.aborted, true, `restore must lose ownership, initial ready=${ready}`);
  assert.equal(history.restoring, false);
  assert.equal(history.ready, true);
  assert.equal(state.pendingMapLoad.controller.signal.aborted, true);
  assert.equal(state.searchGraphLoad.controller.signal.aborted, true);
  assert.equal(state.requestedProjectId, 'calc');
  assert.deepEqual(cancelled, ['search', 'page', 'architecture']);
  old.resolve(); await restoring;
  assert.equal(scene.value, 'entry-path');
}
// A previous semantic/search selection must not navigate to its file after the path was selected.
{
  const read = deferred(), opened = [];
  const search = createSearchNavigation({ getScope: () => ({ projectId: 'calc', snapshotId: 'one' }),
    getNode: id => ({ id }), ensureGraph: () => read.promise, navigate: node => opened.push(node.id) });
  const old = search.select('old-symbol');
  beginPathNavigation({ project: { id: 'calc' } }, { search });
  read.resolve(); assert.equal(await old, false); assert.deepEqual(opened, []);
}

class Element {
  constructor() { this.children = []; this.value = ''; this.options = []; this.listeners = {}; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute(name, value) { this[name] = value; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
}
const fields = new Map();
globalThis.document = { createElement: () => new Element(), getElementById: id => {
  if (!fields.has(id)) fields.set(id, new Element()); return fields.get(id);
} };
for (const pendingPath of [false, true]) {
  const response = deferred(), path = { snapshotId: 'one', rootNodeId: 'handler' };
  const state = { project: { id: 'calc' }, graph: { metadata: { snapshotId: 'one' }, nodes: [] },
    nodes: new Map(), ingress: { revision: 0, status: 'idle' }, pathOnGraph: pendingPath ? null : path };
  let draws = 0, ready = 0;
  const controller = createIngressController({ state, view: {}, filteredNodes: () => [], selectNode() {}, controls() {},
    hasActivePath: () => pendingPath || Boolean(state.pathOnGraph),
    draw: () => draws++, onReady: () => ready++, request: () => response.promise });
  const loading = controller.load();
  response.resolve({ snapshotId: 'one', entries: [] }); await loading;
  assert.equal(state.ingress.status, 'ready', 'facts may be cached quietly');
  assert.equal(draws, 0, 'late catalogue must not repaint either a ready or a pending path');
  assert.equal(ready, 0, 'late catalogue must not reopen node readers');
  assert.equal(state.pathOnGraph, pendingPath ? null : path);
}
// A restored large overview must leave both graph-backed entrypoint passes to an explicit action.
for (const trigger of ['catalog', 'toggle']) {
  const requests = [], response = deferred();
  const state = { project: { id: 'large' }, progressiveMap: {}, nodes: new Map(),
    graph: { metadata: { snapshotId: 'snapshot', nodeCount: 938074 }, nodes: [] },
    ingress: { revision: 0, status: 'idle' } };
  const toggle = document.getElementById('show-ingress');
  toggle.checked = true;
  let card, draws = 0;
  const controller = createIngressController({ state, filteredNodes: () => [], draw: () => draws++,
    view: { startOverview: true, renderIngress: (_entries, _select, options) => { card = options; } },
    request: url => { requests.push(url); return response.promise; } });
  if (trigger === 'catalog') void controller.load({ automatic: true });
  controller.render();
  controller.render();
  assert.equal(card.status, 'deferred');
  assert.equal(requests.length, 0, 'neither mount nor redraw may hydrate a large map');
  if (trigger === 'catalog') {
    card.openCatalog();
  } else {
    toggle.checked = false;
    toggle.listeners.change();
    assert.equal(requests.length, 0);
    toggle.checked = true;
    toggle.listeners.change();
  }
  assert.equal(requests.length, 1, trigger);
  const loading = controller.load();
  assert.equal(requests.length, 1, 'repeated requests share the explicit scan');
  const before = draws;
  state.pathOnGraph = { rootNodeId: 'handler' };
  response.resolve({ snapshotId: 'snapshot', entries: [] });
  await loading;
  assert.equal(state.ingress.status, 'ready');
  assert.equal(draws, before, 'a late explicit scan must preserve a new path');
  assert.equal(state.pathOnGraph.rootNodeId, 'handler');
}
// A progressive map loads captured entries then infrastructure once. Late work
// must preserve a deliberate camera, focused card, selection, and either path state.
for (const interaction of ['idle','canvas-focus','pan','focus','selection','block','pending-path','path']) {
  const responses=[deferred(),deferred()], requests=[];
  const nodeCount = interaction === 'idle' ? 14370 : 23743;
  const state={project:{id:'calc'},graph:{metadata:{snapshotId:'one',nodeCount,entrypointDiscovery:{}},nodes:[]},nodes:new Map(),
    progressiveMap:{},ingress:{revision:0,status:'idle'},answerRevision:0};
  let draws=0, fits=0;
  const view={camera:{x:1,y:2,scale:1},ingressPositions:[{}],fit:()=>fits++,
    svg:{contains:()=>['focus','canvas-focus'].includes(interaction)}};
  document.activeElement = interaction==='canvas-focus' ? view.svg : new Element();
  const controller=createIngressController({state,view,filteredNodes:()=>[],selectNode(){},controls(){},
    hasActivePath:()=>interaction==='path'||interaction==='pending-path',
    draw:()=>draws++,request:(url,options,budget)=>{
      if (!url.includes('capturedOnly')) assert.equal(budget.timeoutMs,120000);
      requests.push(url);return responses[requests.length-1].promise;}});
  const loading=controller.load({ automatic: true });assert.equal(controller.load(),loading);
  await Promise.resolve();
  if(interaction==='pan')view.camera.x=99;
  if(interaction==='selection')state.selected='handler';
  if(interaction==='block')state.isolatedBlock={id:'block'};
  responses[0].resolve({snapshotId:'one',entries:[]});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,2);assert.match(requests[0],/capturedOnly=true/);
  responses[1].resolve({snapshotId:'one',entries:[{id:'http',kind:'http',label:'GET /',handlerNodeIds:['handler']}]});
  await loading;
  assert.equal(fits,['idle','canvas-focus'].includes(interaction)?1:0,interaction);
  assert.equal(draws,['focus','path','pending-path'].includes(interaction)?0:2,interaction);
  assert.equal(state.ingress.data.entries.length,1);
  await controller.load();assert.equal(requests.length,2,'ready index is reused');
}
// Loading a handler is allowed by a deliberate entry click, not by opening the overview.
for (const cancelled of [false,true]) {
  const preparation=deferred();let guard;
  const state={project:{id:'calc'},graph:{metadata:{snapshotId:'one'},nodes:[]},nodes:new Map(),answerRevision:0,
    ingress:{revision:0,status:'ready',data:{entries:[]}}};
  const controller=createIngressController({state,view:{},draw(){},controls(){},selectNode(){},
    filteredNodes:()=>[...state.nodes.values()],prepareCatalog:options=>{guard=options.isCurrent;return preparation.promise;}});
  const selecting=controller.select({id:'http',kind:'http',label:'GET /',handlerNodeIds:['handler']});
  assert.equal(guard(),true);
  if(cancelled)state.answerRevision++;
  else state.nodes.set('handler',{id:'handler',label:'Handle'});
  preparation.resolve();await selecting;
  assert.equal(guard(),!cancelled);
  const buttons=document.getElementById('selection').children.filter(x=>x.textContent?.startsWith('Путь от входа'));
  assert.equal(buttons.length,cancelled?0:1);
}
// Architecture is an independent renderer; an old response must not take the canvas back.
{
  const response = deferred(), requests = [];
  document.getElementById('view-mode').value = 'system';
  const state = { project: { id: 'calc' }, graph: { metadata: { snapshotId: 'one' }, codeProjects: [] },
    nodes: new Map(), codeProjectIds: null, answerRevision: 0 };
  let paints = 0;
  const controller = new SystemArchitectureView({ state, controls() {},
    view: { renderOverview: () => paints++, fit() {}, camera: { x: 0, y: 0, scale: 1 } },
    fetcher: (_url, options) => { requests.push(options); return response.promise; } });
  const loading = controller.load();
  const before = paints;
  beginPathNavigation(state, { system: controller });
  document.getElementById('view-mode').value = 'architecture';
  assert.equal(requests[0].signal.aborted, true);
  response.resolve({ ok: true, json: async () => ({ snapshotId: 'one', nodes: [], edges: [] }) });
  await loading;
  assert.equal(paints, before);
  assert.ok(controller.data == null);
  assert.equal(controller.status, 'idle');
}
console.log('Path ownership cancels initial/history/search/map work and suppresses late catalogue repaint PASS');
