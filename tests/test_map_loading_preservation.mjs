/** Exercise actual app loading functions with deferred transport and isolated committed state. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {isSnapshotView, isSystemMode} from '../web/view-modes.js';
import {beginLoading, loadingSnapshot} from '../web/loading-state.js';
import {mapOverviewGraph, mapPartPath, needsFullMap} from '../web/progressive-map.js';
import {GraphModel} from '../web/graph-model.js';
import {openCompletedMap} from '../web/map-rebuild-navigation.js';
import {beginPathNavigation} from '../web/path-navigation.js';

const source = await readFile(process.env.ATLAS_APP_SOURCE || new URL('../web/app.js', import.meta.url), 'utf8');
// app.js boots the browser immediately. Extract its owning function block,
// rather than replacing the implementation with a second test-only loader.
const apiCode = source.slice(source.indexOf('async function api('), source.indexOf('function status('));
const getBudget = new Function('requestJson', apiCode + '\nreturn api;')((_url, _options, budget) => budget.timeoutMs);
const scope = { projectId: 'p', snapshotId: 's', algorithm: 'graphistry' };
assert.equal(await getBudget(mapPartPath(scope, 'map-overview')), 120000);
assert.equal(await getBudget(mapPartPath(scope, 'map-group')), 30000);
assert.equal(await getBudget('/projects/p/graph?algorithm=graphistry'), 120000);
const mapCode = source.slice(source.indexOf('function commitProjectContext('), source.indexOf('/** Строит checklist'));
const filterCode = source.slice(source.indexOf('function populateFilter('), source.indexOf('function applyFilters('));
const drawCode = source.slice(source.indexOf('function draw('),source.indexOf('/** Переходит по архитектуре'));
assert.match(drawCode, /const progressive = system \? null : state\.progressiveMap;/,
  'draw preserves the loaded map object rather than converting it to a truthy flag');
assert.match(drawCode, /progressiveMap\.render\(progressive,/);
const catalogCode = source.slice(source.indexOf('async function refreshProjects('), source.indexOf('const updateProjectDataMaps ='));
const jobCode = source.slice(source.indexOf('async function watchJob('), source.indexOf("$('project-form').addEventListener"));
assert(mapCode.includes('async function openProject('));
assert(jobCode.includes('await monitorJob('));
const analyzeCode = source.slice(source.indexOf('function analyzePath('), source.indexOf('/** Рисует раскрываемые'));

/** A deferred promise lets a request finish out of order even when it ignores cancellation. */
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
}

/** A graph's IDs and snapshot stay distinguishable from every other project fixture. */
function graph(id, algorithm = 'old') {
  return {nodes: [{id: id + '-node', label: id + '()'}], edges: [],
    metadata: {snapshotId: id + '-snapshot', groupingAlgorithm: algorithm}};
}

/** Supply browser collaborators while executing the actual staged-load code. */
function harness({empty = false, ingress = null} = {}) {
  const projects = ['a', 'b', 'c'].map(id => ({id, name: id.toUpperCase(), path: '/' + id, snapshotId: id + '-snapshot'}));
  const original = graph('a');
  const model = new GraphModel(original);
  const state = {projects, project: empty ? null : projects[0], graph: empty ? {nodes: [], edges: []} : original,
    nodes: new Map(empty ? [] : [[original.nodes[0].id, original.nodes[0]]]), selected: empty ? null : 'a-node',
    algorithm: 'old', loadedAlgorithm: 'old', algorithms: [{id: 'old'}, {id: 'one'}, {id: 'two'}],
    revision: 7, answerRevision: 3, loading: false, pendingMapLoad: null, codeProjectIds: null,
    ingress: {revision: 0, data: {old: true}}, comparison: null};
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, {value: id === 'view-mode' ? 'architecture' : id === 'algorithm' ? 'old' : '',
      options: [], append(option) {this.options.push(option);},
      replaceChildren(...children) {
        this.options = children;
        if (id === 'kind' || id === 'relation') this.value = children[0].value;
      }});
    return elements.get(id);
  };
  const requests = [], effects = [], messages = [];
  /** Every callback must observe either a complete old scope or a complete new scope. */
  function effect(name) {
    if (state.project?.snapshotId) assert.equal(state.graph.metadata?.snapshotId, state.project.snapshotId, name);
    else if(state.project) assert.equal(state.graph.metadata?.snapshotId,undefined,name);
    effects.push(name);
  }
  const host = {state, $, projectPicker: {sync() {}}, mapLoadRevision: 0, AbortController, mapOverviewGraph, mapPartPath, needsFullMap,
    progressiveMap:{hide:()=>{},cancel:()=>{}}, pathViewer:{close:()=>effect('path.close'),open(){this.opened=true;}},
    pathWalkthrough:{clear(){}},
    beginPathNavigation, searchNavigation:{cancel(){}}, methodWorkbench:{leave(){}},
    showTestClassOverview:()=>false, selectNode:id=>{state.selected=id;}, updateDisplayProvider(){}, showStudy(){}, discoveryShell:{setOpen(){}},
    model: {setGraph(graph) {model.setGraph(graph); effect('model');}, filter: options => model.filter(options)},
    healthRefresh: {watch: () => effect('health')}, navigationHistory: {checkpoint: () => effect('checkpoint'), commit: () => effect('history')},
    wikiViewer: {close: () => effect('wiki.close')}, mapBlocks: {reset: () => effect('blocks.reset')},
    systemView: {reset: () => effect('system.reset'),suspend(){}}, ingressController: {catalog: {reset: () => effect('ingress.reset')}},
    regexSearch: {cancel: () => effect('regex.cancel')}, agentActivity: {sync: () => effect('agent.sync')},
    updateProjectDataMaps: () => effect('data.sync'), relatedRepositories: {resetForPrimary: () => effect('related.reset')},
    clearFilters: () => effect('filters.clear'), clearComparison: () => effect('comparison.clear'),
    Option: class {constructor(label, value) {this.label = label; this.value = value;}},
    el: (tag, text) => ({tag, text}), localStorage: {setItem: () => effect('persist')},
    loadIngress: options => {
      assert.equal(options?.automatic, true, 'mount must respect the automatic scan budget');
      effect('ingress.load');
      return ingress?.promise;
    }, renderCodeProjects: () => effect('projects.render'),
    status: (message, error) => messages.push({message, error}), draw: () => effect('draw'),
    controls: () => effects.push(state.loading ? 'controls.empty-busy' : 'controls.interactive'),
    isSnapshotView, isSystemMode,
    api: (path, body, options) => {
      const request = {...deferred(), path, signal: options.signal}; requests.push(request); return request.promise;
    },
  };
  const names = Object.keys(host);
  const factory = new Function(...names, 'let discoveryUserChoice = false;\n' + mapCode + '\n' + filterCode + '\n' + analyzeCode + '\nreturn {openProject,analyzePath,filteredNodes};');
  const methods = factory(...names.map(name => host[name]));
  return {state, original, requests, effects, messages, ...methods, $};
}

/** Committed references and selection must survive every unsuccessful pending operation. */
function unchanged(h, references) {
  assert.equal(h.state.project, references.project);
  assert.equal(h.state.graph, references.graph);
  assert.equal(h.state.nodes, references.nodes);
  assert.equal(h.state.selected, references.selected);
  assert.equal(h.state.revision, references.revision);
}

/** Capture references, not copies, so clearing/rebuilding the old graph cannot pass unnoticed. */
function committed(h) {
  const {project, graph, nodes, selected, revision} = h.state;
  return {project, graph, nodes, selected, revision};
}

for (const target of ['a', 'b']) {
  const h = harness(), before = committed(h);
  const loading = h.openProject(target, true);
  unchanged(h, before);
  assert.equal(h.state.loading, false);
  assert.deepEqual(h.effects, ['controls.interactive']);
  assert.equal(h.state.pendingMapLoad.project.id, target);
  // A user can read the selected old node under its original project and snapshot.
  assert.equal(h.state.nodes.get(h.state.selected).label, 'a()');
  h.requests[0].resolve(graph(target));
  assert.equal(await loading, true);
  assert.equal(h.state.project.id, target);
  assert.equal(h.state.graph.metadata.snapshotId, target + '-snapshot');
  assert.equal(h.state.pendingMapLoad, null);
}

for (const failure of ['network', 'shape']) {
  const h = harness(), before = committed(h), loading = h.openProject('b');
  if (failure === 'network') h.requests[0].reject(new Error('fixture offline'));
  else h.requests[0].resolve({nodes: null, edges: []});
  assert.equal(await loading, false);
  unchanged(h, before);
  assert(h.messages.at(-1).error);
  assert(h.messages.at(-1).message.includes('Открытая карта сохранена'));
  assert.equal(h.$('projects').value, 'a');
  assert.equal(h.state.requestedProjectId, 'b', 'a still-building target can open when its snapshot is ready');
}

{
  const h = harness(), before = committed(h), signal = new AbortController();
  const loading = h.openProject('b', false, {signal: signal.signal});
  signal.abort();
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].resolve(graph('b'));
  assert.equal(await loading, false);
  unchanged(h, before);
  assert.equal(h.state.requestedProjectId, 'a', 'cancelled navigation no longer requests the other project');
  assert.equal(h.messages.at(-1).message, 'Загрузка отменена. Открытая карта остаётся доступной.');
}

{
  const h = harness({empty: true}), signal = new AbortController();
  const loading = h.openProject('b', false, {signal: signal.signal});
  signal.abort(); h.requests[0].resolve(graph('b'));
  assert.equal(await loading, false);
  assert.equal(h.state.project, null);
  assert.equal(h.messages.at(-1).message, 'Загрузка карты отменена. Выберите проект, чтобы продолжить.');
}

{
  const h = harness(), first = h.openProject('b'), second = h.openProject('c');
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[1].resolve(graph('c')); assert.equal(await second, true);
  const committedMessage = h.messages.at(-1);
  h.requests[0].resolve(graph('b')); assert.equal(await first, false);
  assert.equal(h.state.project.id, 'c');
  assert.equal(h.$('projects').value, 'c');
  assert.equal(h.messages.at(-1), committedMessage, 'a stale abort cannot replace the accepted newer status');
}

{
  const h = harness(), first = h.openProject('a', true, {algorithm: 'one'});
  assert.equal(h.state.algorithm, 'old');
  const second = h.openProject('a', true, {algorithm: 'two'});
  const newerMessage = h.messages.at(-1);
  h.requests[0].resolve(graph('a', 'one')); assert.equal(await first, false);
  assert.equal(h.state.pendingMapLoad.algorithm, 'two');
  assert.equal(h.messages.at(-1), newerMessage, 'a superseded abort cannot replace the pending newer status');
  h.requests[1].resolve(graph('a', 'two')); assert.equal(await second, true);
  assert.equal(h.state.algorithm, 'two'); assert.equal(h.state.loadedAlgorithm, 'two');
  assert(h.requests[0].path.includes('algorithm=one') && h.requests[1].path.includes('algorithm=two'));
}

{
  const h = harness({empty: true}), loading = h.openProject('b');
  assert.equal(h.state.loading, true);
  assert.equal(h.state.project, null, 'an initial pending target is not a committed project');
  h.requests[0].resolve(graph('b')); assert.equal(await loading, true);
  assert.equal(h.state.loading, false);
}

for (const viewMode of ['system', 'centers']) {
  const h = harness();
  const loading = h.openProject('b', false, {viewMode});
  assert.equal(h.requests[0].path,'/projects');
  h.requests[0].resolve({projects:h.state.projects.map(x=>({...x,snapshotAvailable:true}))});
  assert.equal(await loading, true);
  assert.equal(h.requests.length, 1, viewMode + ' checks current metadata without fetching the full graph');
  assert.equal(h.state.project.id, 'b'); assert.equal(h.state.graph.metadata.snapshotId, 'b-snapshot');
}

{
  const h=harness(),before=committed(h),loading=h.openProject('b',false,{viewMode:'system'});
  h.requests[0].resolve({projects:h.state.projects.map(x=>({...x,snapshotAvailable:false}))});
  await Promise.resolve();
  assert(h.requests[1].path.includes('/b/graph?'),'missing current snapshot reaches the repair-enabled graph endpoint');
  unchanged(h,before);h.requests[1].resolve(graph('b'));assert.equal(await loading,true);
}

{
  const h=harness(),before=committed(h),loading=h.openProject('b',false,{viewMode:'system'});
  h.requests[0].resolve({projects:h.state.projects.filter(x=>x.id!=='b')});
  assert.equal(await loading,false);unchanged(h,before);
  assert.match(h.messages.at(-1).message,/Запись карты больше недоступна/);
}

{
  const h=harness(),first=h.openProject('b',false,{viewMode:'system'}),second=h.openProject('c');
  h.requests[1].resolve(graph('c'));assert.equal(await second,true);
  h.requests[0].resolve({projects:h.state.projects.map(x=>({...x,snapshotAvailable:false}))});
  assert.equal(await first,false);assert.equal(h.state.project.id,'c');assert.equal(h.requests.length,2);
}

/** Execute actual logical-job lifetime code against the shared loading registry. */
function jobs(requestedProjectId = null, catalogReads = null) {
  const monitors = [], state = {project: {id: 'other'}, projects:[], graph:{metadata:{}}};
  state.requestedProjectId = requestedProjectId;
  const opened = [];
  const openedOptions = [], messages = [];
  const host = {state, beginLoading, openCompletedMap, pathViewer:{opened:false}, controls: () => {}, status: message => messages.push(message), api: async () => ({}),
    refreshProjects: async () => {}, openProject: async (id,_preserve,options) => {opened.push(id);openedOptions.push(options); return true;},
    monitorJob: (_job, callbacks) => {const pending = {...deferred(), callbacks}; monitors.push(pending); return pending.promise;}};
  if (catalogReads) {
    const selector = {replaceChildren(){}, append(){}};
    const read = () => catalogReads.shift().promise;
    host.refreshProjects = new Function('state', '$', 'api', 'Option', catalogCode + '\nreturn refreshProjects;')(
      state, () => selector, read, class {});
  }
  const names = Object.keys(host);
  const watchJob = new Function(...names, 'let jobLoadingRelease = null; let jobLoadingRevision = 0;\n' + jobCode + '\nreturn watchJob;')(...names.map(name => host[name]));
  return {state, monitors, watchJob, opened, openedOptions, messages};
}

{
  const h = jobs(), pending = h.watchJob({id: 'job'});
  assert.equal(loadingSnapshot().count, 1);
  await h.monitors[0].callbacks.onState({status: 'running'});
  h.monitors[0].callbacks.onTransientError(new Error('offline'), 3000);
  assert.equal(loadingSnapshot().count, 1, 'the server job stays visible between status polls and reconnects');
  await h.monitors[0].callbacks.onState({status: 'failed', error: 'fixture failure'});
  h.monitors[0].resolve(); await pending;
  assert.equal(loadingSnapshot().count, 0);
}

{
  const h = jobs(), first = h.watchJob({id: 'first'}), second = h.watchJob({id: 'second'});
  assert.equal(loadingSnapshot().count, 1, 'replacement releases exactly the former logical job');
  assert.equal(h.monitors[0].callbacks.isCurrent('first'), false);
  h.monitors[0].resolve(); await first;
  assert.equal(loadingSnapshot().count, 1, 'stale finally cannot hide the new logical job');
  await h.monitors[1].callbacks.onState({status: 'completed', projectId: 'different'});
  h.monitors[1].resolve(); await second;
  assert.equal(loadingSnapshot().count, 0);
}

{
  const h = jobs(), pending = h.watchJob({id: 'throws'});
  h.monitors[0].reject(new Error('fixture callback failure'));
  await assert.rejects(pending, /fixture callback failure/);
  assert.equal(loadingSnapshot().count, 0);
}

for (const desired of ['new-project', 'another-project']) {
  const h = jobs(desired), pending = h.watchJob({id: 'new-build'});
  await h.monitors[0].callbacks.onState({status: 'completed', projectId: 'new-project'});
  h.monitors[0].resolve(); await pending;
  assert.deepEqual(h.opened, desired === 'new-project' ? ['new-project'] : [],
    'a completed first build opens only while it remains the requested project');
  assert.equal(loadingSnapshot().count, 0);
}

for(const desired of ['new-project','another-project',null]) {
  const h=jobs(desired),pending=h.watchJob({id:'repair-job',recovery:true});
  await h.monitors[0].callbacks.onState({status:'completed',projectId:'new-project'});
  h.monitors[0].resolve();await pending;
  assert.deepEqual(h.opened,desired==='new-project'?['new-project']:[],'recovery completion respects the latest requested selection');
}

{
  const h=jobs('new-project'),job={id:'repair-mode',recovery:true,recoveryViewMode:'architecture',recoveryAlgorithm:'one'};
  const pending=h.watchJob(job);
  Object.assign(h.state.job,{recoveryViewMode:'system',recoveryAlgorithm:'two'});
  await h.monitors[0].callbacks.onState({status:'completed',projectId:'new-project'});
  h.monitors[0].resolve();await pending;
  assert.deepEqual(h.openedOptions.map(({viewMode,algorithm})=>({viewMode,algorithm})),[{viewMode:'system',algorithm:'two'}],'latest requested recovery mode/algorithm survive publication');
}

console.log('Map loading: same/cross-project retention, failure, cancellation, supersession, algorithm fencing, initial/system scope and logical-job lifetime PASS');

/** A registered failed first project stays selected without fabricating a snapshot or starting extraction. */
{
  const h=harness({empty:true});
  const target=h.state.projects[1];target.snapshotId=null;target.snapshotAvailable=false;target.status='failed';target.error='AST extraction failed';
  const result=await h.openProject('b');
  assert.equal(result,true);assert.equal(h.state.project,target);assert.equal(h.$('projects').value,'b');
  assert.equal(h.state.graph.metadata?.snapshotId,undefined);assert.deepEqual(h.state.graph.nodes,[]);
  assert.equal(h.requests.length,0,'opening a failed registration is read-only and does not auto-rebuild');
}

{
  const ingress = deferred(), h = harness({ingress}), before = committed(h);
  const loading = h.openProject('b', false, {algorithm:'graphistry'});
  unchanged(h,before);
  assert.match(h.requests[0].path, /\/b\/map-overview\?snapshotId=b-snapshot&algorithm=graphistry/);
  h.requests[0].resolve({snapshotId:'b-snapshot',communities:[],communityEdges:[],codeProjects:[],groupProjects:{},
    metadata:{snapshotId:'b-snapshot',groupingAlgorithm:'graphistry',nodeCount:123,edgeCount:456}});
  assert.equal(await loading,true);
  assert.equal(h.requests.length,1,'compact overview never triggers full graph loading');
  assert.equal(h.state.graph.nodes.length,0);
  assert.equal(h.state.progressiveMap.projectId,'b');
  assert.equal(h.effects.filter(effect=>effect==='ingress.load').length,1,'catalog capture starts once in the background');
  assert(h.effects.includes('draw'),'compact map is drawn while the catalog is pending');
  ingress.resolve();
}

{
  const h = harness(), loading = h.openProject('b', false, {algorithm:'graphistry',full:true});
  assert.match(h.requests[0].path, /\/b\/graph\?algorithm=graphistry/);
  h.requests[0].resolve(graph('b','graphistry'));
  assert.equal(await loading,true);
  assert.equal(h.state.progressiveMap,null);
}

// The actual staged map loader must discard a response if the user started a path during that read.
{
  const h = harness(), before = committed(h);
  h.state.projects[0] = {...h.state.projects[0], snapshotId:'a-next-snapshot'};
  const path = {snapshotId:'a-snapshot', rootNodeId:'a-node', steps:[{nodeId:'a-node'}]};
  const completion = openCompletedMap({state:h.state,job:{id:'build'},projectId:'a',
    refreshProjects:async()=>{},openProject:h.openProject,hasActivePath:()=>Boolean(h.state.pathOnGraph),status:()=>{}});
  await Promise.resolve();
  assert.equal(h.requests.length,1);
  h.state.pathOnGraph = path;
  h.requests[0].resolve({...graph('a'), metadata:{snapshotId:'a-next-snapshot',groupingAlgorithm:'old'}});
  await completion;
  unchanged(h,before);
  assert.equal(h.state.pathOnGraph,path);
  assert.equal(h.state.pendingMapUpdate.snapshotId,'a-next-snapshot');
  assert.equal(h.state.loading,false);
  assert.equal(h.state.pendingMapLoad,null);
}

// A normal job-completion callback itself keeps an entry path and its pinned snapshot.
{
  const h = jobs('other');
  h.state.graph.metadata.snapshotId = 'old';
  h.state.projects = [{id:'other',snapshotId:'new'}];
  const path = {rootNodeId:'handler',snapshotId:'old'};
  h.state.pathOnGraph = path;
  const pending = h.watchJob({id:'ready-path'});
  await h.monitors[0].callbacks.onState({status:'completed',projectId:'other'});
  h.monitors[0].resolve();await pending;
  assert.deepEqual(h.opened,[]);
  assert.equal(h.state.pathOnGraph,path);
  assert.equal(h.state.graph.metadata.snapshotId,'old');
  assert.equal(h.state.pendingMapUpdate.snapshotId,'new');
  assert.equal(loadingSnapshot().count,0);
}
console.log('Actual map load and watchJob preserve the entry path through delayed rebuild commit PASS');

// A superseded watcher must not change the snapshot offered by the rebuild button, even on a late failure.
for (const lateFailure of [false, true]) {
  const older = deferred(), newer = deferred();
  const h = jobs('other', [older, newer]);
  h.state.graph.metadata.snapshotId = 'original';
  h.state.pathOnGraph = {snapshotId:'original', rootNodeId:'handler'};
  const complete = {status:'completed', projectId:'other'};
  const first = h.watchJob({id:'first'});
  const delayed = h.monitors[0].callbacks.onState(complete);
  const second = h.watchJob({id:'second'});
  const latest = h.monitors[1].callbacks.onState(complete);
  newer.resolve({projects:[{id:'other', snapshotId:'latest'}]});
  await latest;
  const message = h.messages.at(-1);
  if (lateFailure) older.reject(new Error('stale catalogue'));
  else older.resolve({projects:[{id:'other', snapshotId:'superseded'}]});
  await delayed;
  for (const monitor of h.monitors) monitor.resolve();
  await Promise.all([first, second]);
  assert.equal(h.state.pathOnGraph.snapshotId, 'original');
  assert.equal(h.state.pendingMapUpdate.snapshotId, 'latest');
  assert.equal(h.state.projects[0].snapshotId, 'latest', 'explicit acceptance reads the latest catalogue');
  assert.equal(h.messages.at(-1), message, 'a stale error must not hide the pending update');
  assert.deepEqual(h.opened, []);
  assert.equal(loadingSnapshot().count, 0);
}

// Only obsolete errors are discarded. The current watcher must still report a failed catalogue read.
{
  const catalog = deferred(), h = jobs('other', [catalog]);
  const watching = h.watchJob({id:'current'});
  const completed = h.monitors[0].callbacks.onState({status:'completed', projectId:'other'});
  catalog.reject(new Error('current failure'));
  await completed;
  h.monitors[0].resolve();
  await watching;
  assert.match(h.messages.at(-1), /current failure/);
  assert.equal(loadingSnapshot().count, 0);
}

// Completion of A cannot abort the user's staged B request while A is still committed.
{
  const h = harness(), toB = h.openProject('b');
  const requestB = h.state.pendingMapLoad;
  await openCompletedMap({state:h.state,job:{id:'a-build'},projectId:'a',refreshProjects:async()=>{},
    openProject:h.openProject,hasActivePath:()=>false,status:()=>{}});
  assert.equal(h.state.pendingMapLoad,requestB);
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].signal.aborted,false);
  h.requests[0].resolve(graph('b'));await toB;
  assert.equal(h.state.project.id,'b');
}
// Choosing B after the background A reload starts also wins when both responses arrive late.
{
  const h=harness();h.state.requestedProjectId='a';
  h.state.projects[0]={...h.state.projects[0],snapshotId:'a-next-snapshot'};
  const completion=openCompletedMap({state:h.state,job:{id:'a-build'},projectId:'a',refreshProjects:async()=>{},
    openProject:h.openProject,hasActivePath:()=>false,status:()=>{}});
  await Promise.resolve();
  const toB=h.openProject('b');
  const requestB=h.state.pendingMapLoad;
  h.requests[0].resolve({...graph('a'),metadata:{snapshotId:'a-next-snapshot',groupingAlgorithm:'old'}});
  await completion;
  assert.equal(h.state.pendingMapLoad,requestB);
  h.requests[1].resolve(graph('b'));await toB;
  assert.equal(h.state.project.id,'b');
}
console.log('Latest staged project and close intent outrank completed rebuild PASS');

// Direct map loads, not only loads initiated by watchJob, must yield to a path click.
{
  const h=harness(),before=committed(h);
  const loading=h.openProject('a',false,{full:true});
  h.analyzePath('a-node');
  assert.equal(h.requests[0].signal.aborted,true,'path click must abort the ordinary pending map request');
  const path={snapshotId:'a-snapshot',rootNodeId:'a-node',steps:[{nodeId:'a-node'}]};
  h.state.pathOnGraph=path;
  h.requests[0].resolve(graph('a'));
  assert.equal(await loading,false);
  unchanged(h,before);
  assert.equal(h.state.pathOnGraph,path);
}
console.log('Actual path click cancels ordinary pending map load before late commit PASS');

// A path is a code scene even when opened from the system architecture section.
{
  const h=harness();h.$('view-mode').value='system';
  h.analyzePath('a-node');
  assert.equal(h.$('view-mode').value,'architecture');
}
console.log('Path opened from system architecture switches the canvas to code ownership PASS');

/** Switch revisions in the same project. Only the full graph knows node kinds and relations. */
function graphistryRebuild() {
  const h = harness();
  h.state.algorithm = h.state.loadedAlgorithm = 'graphistry';
  h.state.projects[0] = {...h.state.project, snapshotId: 'a-next'};
  const metadata = {snapshotId: 'a-next', groupingAlgorithm: 'graphistry', nodeCount: 3, edgeCount: 1};
  const overview = {metadata, snapshotId: 'a-next', codeProjects: [{id: 'p', nodeCount: 3}],
    communities: [{id: 'group', nodeCount: 3}], communityEdges: [], groupProjects: {}};
  const full = {...overview, nodes: [
    {id: 'caller', kind: 'function', codeProjectId: 'p'},
    {id: 'callee', kind: 'function', codeProjectId: 'p'},
    {id: 'type', kind: 'class', codeProjectId: 'p'},
  ], edges: [{source: 'caller', target: 'callee', relation: 'calls'}]};
  const complete = () => openCompletedMap({state: h.state, job: {id: 'build'}, projectId: 'a',
    refreshProjects: async () => {}, openProject: h.openProject, hasActivePath: () => false, status() {}});
  return {...h, complete, full, overview};
}

for (const [field, value, expected] of [
  ['codeProjectIds', [], []], ['search', 'NO_MATCH', []], ['kind', 'class', ['type']],
  ['relation', 'calls', ['caller', 'callee']], ['codeProjectIds', ['p'], ['caller', 'callee', 'type']],
]) {
  const h = graphistryRebuild();
  if (field === 'codeProjectIds') h.state.codeProjectIds = value;
  else h.$(field).value = value;
  const loading = h.complete();
  await Promise.resolve();
  assert.match(h.requests[0].path, /\/a\/graph\?algorithm=graphistry/, field);
  h.requests[0].resolve(h.full);
  await loading;
  assert.equal(h.state.graph.metadata.snapshotId, 'a-next');
  assert.equal(h.state.progressiveMap, null);
  assert.deepEqual(field === 'codeProjectIds' ? h.state.codeProjectIds : h.$(field).value, value);
  assert.deepEqual(h.filteredNodes().map(node => node.id), expected);
  assert.equal(h.requests.length, 1);
}

{
  const h = graphistryRebuild(), loading = h.complete();
  await Promise.resolve();
  assert.match(h.requests[0].path, /\/a\/map-overview\?snapshotId=a-next/);
  h.requests[0].resolve(h.overview);
  await loading;
  assert.equal(h.requests.length, 1, 'an unfiltered rebuild stays compact');
  assert.equal(h.state.progressiveMap.snapshotId, 'a-next');
}

{
  const h = graphistryRebuild(), before = committed(h), loading = h.complete();
  await Promise.resolve();
  h.$('kind').value = 'class';
  h.requests[0].resolve(h.overview);
  await Promise.resolve();
  unchanged(h, before);
  assert.match(h.requests[1].path, /\/a\/graph\?algorithm=graphistry/);
  h.requests[1].resolve(h.full);
  await loading;
  assert.deepEqual(h.filteredNodes().map(node => node.id), ['type']);
}

{
  const h = graphistryRebuild(), before = committed(h);
  h.state.codeProjectIds = [];
  const loading = h.complete();
  await Promise.resolve();
  h.requests[0].resolve(graph('a', 'graphistry'));
  await loading;
  unchanged(h, before);
  assert.deepEqual(h.state.codeProjectIds, []);
}
console.log('Graphistry rebuild keeps filters, rejects obsolete revisions and retains unfiltered overview PASS');
