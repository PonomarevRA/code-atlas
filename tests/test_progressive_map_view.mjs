import {keyCardPosition} from '../web/key-map-card.js';
import assert from 'node:assert/strict';
import { createMapPageReader, mapDetailPage, mapOverviewCards, mapOverviewGraph, needsFullMap } from '../web/progressive-map.js';
import { keyMapBlockCamera, keyMapDetail } from '../web/key-map-controller.js';
import { keyMapBlockCaption, keyMapEdgePath, keyMapLandmarkCaption, keyMapPointRadius } from '../web/key-map-geometry.js';
import { placeBlockRoots, placeFileLandmarks } from '../web/key-map-landmarks.js';
import { closestPatternFile, PATTERN_UNIT } from '../web/key-map-pattern-scene.js';
import { createKeyMapWheelZoom, FULL_MAP_MAX_SCALE, keyMapZoomBand, keyMapZoomCamera,
  keyMapZoomStep, nextKeyMapZoomScale } from '../web/key-map-zoom.js';

const block = {x: 20, y: 30, width: 100, height: 80, label: 'Portfolio.Calculator.cs', total: 42};
const neighbor = {...block, x: 220};
const coordinates = keyMapEdgePath(block, neighbor, 1).split(' ').filter(part => part !== 'M' && part !== 'C').map(Number);
assert.deepEqual(coordinates.slice(0, 2), [120, 70], 'the connection starts on the right boundary');
assert.deepEqual(coordinates.slice(-2), [220, 70], 'the connection ends on the left boundary');
assert.ok(coordinates[3] > 70 && coordinates[5] > 70, 'aligned blocks still have a visible bend');
const lowerNeighbor = {...neighbor, x: block.x, y: 230};
assert.match(keyMapEdgePath(block, lowerNeighbor, 1), /^M 70 110 C .* 70 230$/);
assert.equal(keyMapEdgePath(block, block, 1), null);
const croppedBlock = {x: 0, y: 0, width: 1000, height: 500};
const crop = {x: 400, y: 100, width: 200, height: 200};
const distant = {x: 2000, y: 0, width: 100, height: 500};
assert.match(keyMapEdgePath(croppedBlock, distant, 1, {area: crop, fromVisible: true}), /^M 572 250 C /);
assert.match(keyMapEdgePath(distant, croppedBlock, 1, {area: crop, toVisible: true}), /572 250$/);

const measureCaption = text => Array.from(text).length * 6;
const caption = keyMapBlockCaption(block, 1, measureCaption);
assert.match(caption.name, /^Port.*….*\.cs$/);
assert.equal(caption.count, '42 узлов');
assert.ok(caption.width + 8 <= block.width);
assert.equal(keyMapBlockCaption({...block, level: 0, label: 'Portfolio.Calculation.CostChange'}, 1, measureCaption).name,
  'CostChange', 'a long qualified project name retains its distinguishing part');
assert.equal(keyMapBlockCaption(block, 2, measureCaption).name, block.label);
assert.equal(keyMapBlockCaption(block, .5, measureCaption).count, '');
assert.equal(keyMapBlockCaption(block, .25, measureCaption), null, 'tiny blocks need labels at their key nodes');

/** Create the indexed file rectangle with its marker centered on the given coordinates. */
function rankedFile(label, x, y) {
  return {file: `src/${label}`, label, x: x - 5, y: y - 5, width: 10, height: 10};
}
const mainFile = rankedFile('runner.ts', 110, 30);
const outerFile = rankedFile('server.ts', 295, 95);
const mapArea = {x: 0, y: 0, width: 310, height: 160};
assert.ok(keyMapPointRadius({x: 155, y: 80}, mapArea, false) > keyMapPointRadius({x: 3, y: 20}, mapArea, false));
assert.ok(keyMapPointRadius({x: 155, y: 80}, mapArea, true) > keyMapPointRadius({x: 155, y: 80}, mapArea, false));
const viewportCenter = {x: 155, y: 80};
const midRadius = keyMapPointRadius(viewportCenter, mapArea);
assert.equal(midRadius, 4 * keyMapPointRadius({x: 0, y: 80}, mapArea));
assert.equal(keyMapPointRadius({x: 0, y: 80}, mapArea), keyMapPointRadius({x: 155, y: 160}, mapArea));
assert.ok(keyMapPointRadius(viewportCenter, {...mapArea, x: -110}) < midRadius,
  'a pan changes the same point’s radius even at the same zoom');
const existingCaptions = [{x: 124, y: 15, width: 48, height: 45}];
const measureLandmark = name => keyMapLandmarkCaption(name, measureCaption);
const landmarks = placeFileLandmarks([mainFile, rankedFile('close.ts', 112, 40), rankedFile('runner.ts', 80, 140),
  rankedFile('offscreen.ts', 90, 180), outerFile], mapArea, 1, existingCaptions, measureLandmark);
assert.deepEqual(landmarks.map(entry => entry.file), [mainFile, outerFile], 'landmarks are ranked, separated and deduplicated');
assert.ok(landmarks[0].badge.x < landmarks[0].x, 'a file badge can avoid the project caption');
assert.ok(landmarks[1].badge.x < landmarks[1].x, 'the badge stays inside the viewport near its right edge');
assert.deepEqual(placeFileLandmarks([mainFile], {...mapArea, x: 220}, 1, [], measureLandmark), [],
  'panning out of a buffered window removes the old marker from view');
assert.match(measureLandmark('ReallyLongGeneratedSourceFileForTheApplication.ts').label, /….*\.ts$/);
const tiny = {id: 1, root: {x: 154, y: 71, label: 'PriceCalculator'}};
const otherTiny = {id: 2, root: {x: 154, y: 165, label: 'Outside'}};
const placements = placeBlockRoots([tiny, otherTiny], mapArea, 1, existingCaptions, landmarks, measureLandmark);
assert.equal(placements.length, 1);
assert.equal(placements[0].label, 'PriceCalculator');
assert.ok(placements[0].badge.y >= 60, 'the root label avoids the existing project and file captions');

const largeArea = {level: 1, x: 1000, y: 2000, width: 40000, height: 30000};
const leading = keyMapBlockCamera(largeArea, 800, 600, .095);
assert.equal(leading.scale, .095);
assert.equal(leading.x + largeArea.x * leading.scale, 32);
assert.equal(leading.y + largeArea.y * leading.scale, 32,
  'an area larger than the detail viewport opens where its ranked children begin');
const centered = keyMapBlockCamera({...largeArea, level: 2}, 800, 600, .095);
assert.equal(centered.x + (largeArea.x + largeArea.width / 2) * centered.scale, 400,
  'a clipped file opens around its key symbol');
assert.equal(keyMapBlockCamera({...block, level: 1}, 800, 600, .1, .25).scale, .25,
  'opening a small group cannot skip the next detail level');

for (const overview of [.003, .12, 1.6]) {
  const {thresholds: [groupsScale, filesScale, pointsScale], labelThreshold} = keyMapDetail(overview, overview);
  const stages = [overview, groupsScale, filesScale, pointsScale, labelThreshold]
    .map(scale => {
      const detail = keyMapDetail(scale, overview);
      return [detail.level, detail.labels];
    });
  assert.deepEqual(stages, [
    ['projects', false], ['areas', false], ['files', false], ['symbols', false], ['symbols', true],
  ], 'zoom crosses groups, files and points before names, even for tiny repositories');
  assert.ok(labelThreshold < 5, 'names remain reachable at the maximum shared camera zoom');

  const bounds = [overview, groupsScale, filesScale, pointsScale, labelThreshold];
  for (const [index, lower] of bounds.entries()) {
    const upper = bounds[index + 1] ?? FULL_MAP_MAX_SCALE;
    const finalBand = lower === labelThreshold;
    const band = keyMapZoomBand(lower, upper, finalBand);
    assert.equal(band.length, finalBand ? 12 : 6);
    assert.equal(band[0], lower);
    assert.equal(band.at(-1) === upper, finalBand);
    for (const [step, scale] of band.entries()) {
      assert.equal(keyMapZoomStep(band, scale), step);
      assert.equal(nextKeyMapZoomScale(band, scale, 1), band[step + 1] ?? null);
      assert.equal(nextKeyMapZoomScale(band, scale, -1), band[step - 1] ?? null);
      const detail = keyMapDetail(scale, overview);
      assert.deepEqual([detail.level, detail.labels], stages[index]);
    }
    const between = (band[2] + band[3]) / 2;
    assert.equal(nextKeyMapZoomScale(band, between, 1), band[3]);
    assert.equal(nextKeyMapZoomScale(band, between, -1), band[2]);
  }
}

const camera = {x: 200, y: -40, scale: .5};
const anchor = [260, 100];
assert.deepEqual(keyMapZoomCamera(camera, 1, anchor), {x: 140, y: -180, scale: 1});

const particles = ['isolated', 'connected', 'farther'].map(label => ({block: {label}}));
const particleFrame = {x: [0, 1, 4], y: [0, 0, 0]};
assert.equal(closestPatternFile({files: particles, edges: [[2, 1, 2]]}, particleFrame, 0, 0), particles[1].block);
assert.equal(closestPatternFile({files: particles, edges: []}, particleFrame, 4 * PATTERN_UNIT, 0), particles[2].block);

const wheel = createKeyMapWheelZoom();
const scroll = (timeStamp, deltaY, crossing = false, deltaMode = 0) =>
  wheel.step({timeStamp, deltaY, deltaMode}, Math.sign(-deltaY), crossing);
assert.equal(scroll(0, -20), false, 'small trackpad deltas accumulate');
assert.equal(scroll(8, -28), true);
assert.equal(scroll(16, -180), false, 'a burst cannot jump several stops');
assert.equal(scroll(96, -12), true);
assert.equal(scroll(180, -120, true), false, 'continuous motion stops at the last step of the layer');
assert.equal(scroll(265, -120, true), false, 'inertial deltas cannot cross the boundary');
assert.equal(scroll(430, -3, true, 1), true, 'a fresh mouse notch can enter the next layer');
assert.equal(scroll(438, 1, true, 2), true, 'changing direction starts a fresh gesture');
wheel.reset();
assert.equal(scroll(440, 1, true, 2), true);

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

// The preview stays inside a desktop or narrow viewport without covering its point.
for (const width of [800, 320, 180]) {
  for (const x of [0, width / 2, width]) {
    for (const y of [0, 150, 300]) {
      const box = keyCardPosition(x, y, width, 300);
      assert.ok(box.x >= 0 && box.x + box.width <= width);
      assert.ok(box.y >= 0 && box.y + 86 <= 300);
      assert.ok(x < box.x || x > box.x + box.width || y < box.y || y > box.y + 86);
    }
  }
}
assert.equal(keyCardPosition(-1, 200, 800, 300), null);
