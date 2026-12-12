import assert from 'node:assert/strict';
import { createMapPageReader, mapDetailPage, mapOverviewCards, mapOverviewGraph, needsFullMap } from '../web/progressive-map.js';

const scope = {projectId:'fixture',snapshotId:'revision-one',algorithm:'graphistry'};
const metadata = {snapshotId:scope.snapshotId,groupingAlgorithm:scope.algorithm,nodeCount:120,edgeCount:14};
const fixture = {
  snapshotId:scope.snapshotId, metadata, codeProjects:[{id:'api',label:'API',nodeCount:5}],
  communities:[{id:'first',label:'First',nodeCount:5},{id:'second',label:'Second',nodeCount:10}],
  communityEdges:[{source:'first',target:'second',weight:1}], groupProjects:{first:{api:4},second:{domain:2}},
};
const overview = mapOverviewGraph(fixture, scope);

assert.deepEqual(overview.nodes,[]);
assert.deepEqual(overview.edges,[]);
assert.throws(() => mapOverviewGraph({...fixture,snapshotId:'wrong'},scope),/Снимок/);
assert.equal(needsFullMap({route:{level:'projects'}}),false);
assert.equal(needsFullMap({route:{level:'symbols'}}),true);
assert.equal(needsFullMap({filters:{codeProjectIds:[]}}),true);
const groups = mapOverviewCards(overview, null, {limit:1});
assert.equal(groups.cards[0].id,'second');
assert.equal(groups.nextOffset,1);
assert.deepEqual(groups.edges,[]);
assert.equal(mapOverviewCards(overview,null).edges.length,1);
const project = mapOverviewCards(overview, 'api');
assert.deepEqual(project.cards.map(row => [row.id,row.nodeCount]), [['first',4]]);
assert.deepEqual(project.edges,[],'project subset does not inherit cross-project edges');

const a = {groupId:'first',projectScope:'api',offset:0};
const b = {groupId:'second',projectScope:null,offset:0};
/** One valid exact-revision payload with a self-edge wholly inside the page. */
function detail(page) {
  return {snapshotId:scope.snapshotId, metadata, groupId:page.groupId, projectScope:page.projectScope,
    offset:page.offset, nodes:[{id:'node'}],edges:[{source:'node',target:'node'}],total:1,nextOffset:null};
}
assert.equal(mapDetailPage(detail(a),scope,a).total,1);
assert.throws(() => mapDetailPage({...detail(a),edges:[{source:'node',target:'other'}]},scope,a),/пределами/);
assert.throws(() => mapDetailPage(detail(b),scope,a),/неполную/);
assert.throws(() => mapDetailPage({...detail(a),nextOffset:0},scope,a),/неполную/);

let currentScope = scope;
const requests = [], observed = [];
const reader = createMapPageReader((path, body, {signal}) => new Promise((resolve,reject) => {
  requests.push({path,signal,resolve,reject});
}), () => currentScope, {
  pending:page => observed.push(['pending',page.groupId]),
  commit:page => observed.push(['commit',page.groupId]),
  failed:page => observed.push(['error',page.groupId]),
});
const older = reader.read(a);
const newer = reader.read(b);
assert.match(requests[0].path,/map-group\?snapshotId=revision-one&algorithm=graphistry&groupId=first&projectScope=api&offset=0&limit=48/);
assert.equal(requests[0].signal.aborted,true);
requests[1].resolve(detail(b));
assert.equal(await newer,true);
requests[0].resolve(detail(a));
assert.equal(await older,false);
assert.deepEqual(observed,[['pending','first'],['pending','second'],['commit','second']]);

const pageLost = reader.read(a);
currentScope = {...scope,snapshotId:'revision-two'};
requests[2].resolve(detail(a));
assert.equal(await pageLost,false);
assert.notDeepEqual(observed.at(-1),['commit','first']);

currentScope = scope;
const pageFailed = reader.read(a);
requests[3].reject(new Error('unavailable'));
assert.equal(await pageFailed,false);
assert.deepEqual(observed.at(-1),['error','first']);
console.log('Progressive map summary, page scoping, coverage and obsolete reply guards PASS');

const counted = {...overview,codeProjects:[{id:'p',label:'Project',manifest:'package.json',nodeCount:7,
  fileCount:2,sourceNodeCount:3,referenceNodeCount:1,invalidPathCount:3,sampleFiles:['src/a.js','src/b.js']}]};
const summary = mapOverviewCards(counted,null,{projects:true,summaryCards:true}).cards[0];
assert.equal(summary.architectureLevel,'projects');
assert.equal(summary.targetProjectId,'p');
assert.equal(summary.groupSummary.navigation,'files');
assert.equal(summary.groupSummary.files,2);
assert.equal(summary.groupSummary.references,1);
assert.equal(summary.groupSummary.invalidPaths,3);
assert.equal(summary.sourceSubtitle,'package.json');
assert.equal(mapOverviewCards(overview,null,{projects:true,summaryCards:true}).cards[0].groupSummary,undefined,'missing inventory is not zero files');
assert.equal(mapOverviewCards({...counted,codeProjects:[{...counted.codeProjects[0],sourceNodeCount:99}]},null,{projects:true,summaryCards:true}).cards[0].groupSummary,undefined,'inconsistent inventory is not a trusted summary');

const {createProgressiveMapView} = await import('../web/progressive-map-view.js');
const {Svg} = await import('./svg_fixture.mjs');
class Element extends Svg {
  getAttribute(name) { return this.attributes[name] ?? null; }
  contains(node) { return node === this || this.children.some(child=>child.contains?.(node)); }
  focus() { document.activeElement = this; }
}
const controls = new Map();
globalThis.document = {getElementById(id) { if(!controls.has(id))controls.set(id,new Element('div'));return controls.get(id); },createElement:tag=>new Element(tag)};
const svg = new Element('svg');svg.clientWidth=1280;svg.clientHeight=840;
const rendered = [],fits=[],entered=[];
const view = {svg,displayProvider:'flow',codeReading:true,communityElements:new Map(),nodeElements:new Map(),
  renderOverview:items=>rendered.push(items),fit:options=>fits.push(options),fitCodeInitial:()=>{throw new Error('summary cards must use minimum scale');}};
const data = {...counted,codeProjects:Array.from({length:15},(_,index)=>({...counted.codeProjects[0],id:`p${index}`,label:`Project${index}`}))};
let map = {data,section:{offset:0,groups:false,projectScope:null},cards:new Map(),page:null};
let resolveOpen, openingError=null, denyOpen=false;
const controller = createProgressiveMapView({view,api:()=>{throw new Error('unexpected detail read');},getMap:()=>map,
  commitPage(page,detail) {map.page=page;map.detail=detail;controller.render(map,false,null,true);},selectNode:()=>{},openFull:()=>{},onNavigate:()=>{},
  async openProjectFiles(id,{isCurrent}) {await new Promise(resolve=>{resolveOpen=resolve;});if(openingError)throw openingError;if(!isCurrent()||denyOpen)return false;entered.push(id);return true;}});
controller.render(map,true,null,true);
assert.equal(rendered.at(-1).length,6);
assert.equal(fits.at(-1).minimumScale,1);
assert.equal(fits.at(-1).alignTop,true,'readable overview starts above its entrypoints on narrow windows');
controls.get('progressive-map-next').listeners.click();
assert.equal(map.section.offset,6);
assert.equal(rendered.at(-1).length,6);
controls.get('progressive-map-previous').listeners.click();
assert.equal(map.section.offset,0);
const staleOpen=controller.openCard(rendered.at(-1)[0].id);
controller.showOverview({groups:true});
resolveOpen();
assert.equal(await staleOpen,false);
assert.deepEqual(entered,[],'Back or another scope invalidates an older project completion');
controller.showOverview();
const validOpen=controller.openCard(rendered.at(-1)[0].id);
controller.hide();map=null;resolveOpen();
assert.equal(await validOpen,true,'successful full-map hide/commit may clear the progressive map');
assert.equal(entered.length,1);
map={data,section:{offset:0,groups:false,projectScope:null},cards:new Map(),page:null};
svg.clientWidth=400;svg.clientHeight=500;
controller.render(map,false,null,true);
assert.equal(rendered.at(-1).length,1,'stacked entry card reserves space without shrinking text');
controls.get('progressive-map-next').listeners.click();assert.equal(map.section.offset,1);
const cancelled=controller.openCard(rendered.at(-1)[0].id);controller.cancel();resolveOpen();assert.equal(await cancelled,false);
denyOpen=true;const denied=controller.openCard(rendered.at(-1)[0].id);resolveOpen();assert.equal(await denied,false);denyOpen=false;
openingError=new Error('folder transition unavailable');const failed=controller.openCard(rendered.at(-1)[0].id);resolveOpen();assert.equal(await failed,false);
assert.equal(controls.get('progressive-map-controls').getAttribute('aria-busy'),'false');
assert.equal(controls.get('progressive-map-state').textContent,'folder transition unavailable');openingError=null;
assert.equal(controls.get('progressive-map-retry').hidden,false);
controller.render(map,false,null,true);
assert.equal(controls.get('progressive-map-state').textContent,'folder transition unavailable','unrelated redraw retains the actionable error');
controls.get('progressive-map-retry').listeners.click();
assert.equal(controls.get('progressive-map-controls').getAttribute('aria-busy'),'true');
resolveOpen();await Promise.resolve();await Promise.resolve();await Promise.resolve();
assert.equal(controls.get('progressive-map-controls').getAttribute('aria-busy'),'false');
assert.equal(controls.get('progressive-map-retry').hidden,true);
controller.showOverview({groups:true});assert.equal(rendered.at(-1).length,2,'community catalogue remains the existing mode');
assert.ok(rendered.at(-1).every(item=>!item.groupSummary));
console.log('Initial progressive project cards: truthful counts, responsive page capacity, guarded full-map transition and legacy communities PASS');
