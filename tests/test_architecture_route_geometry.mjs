/** Compare real rendered SVG paths on fixed centers, independently of automatic placement. */
import assert from 'node:assert/strict';
import {resolve} from 'node:path';
import {readFile} from 'node:fs/promises';
import {pathToFileURL} from 'node:url';
import {GraphView} from '../web/graph.js';
import {stableArchitectureGeometry} from '../web/architecture-layout.js';
import {selectArchitectureRoutes} from '../web/architecture-route-selection.js';
import {Svg} from './svg_fixture.mjs';

class SvgElement extends Svg {
  constructor(tag) {
    super(tag);
    this.classList.add = name => this.classList.toggle(name,true);
  }
}
globalThis.document = {createElementNS: (_, tag) => new SvgElement(tag)};
globalThis.ResizeObserver = class { observe() {} };

const EPS = 1e-6;
const SAMPLES = 32;
const VECTOR = /-?\d+(?:\.\d+)?(?:e[+-]?\d+)?/gi;
const TITLES = ['community-label', 'flow-card-name'];
const kinds = {
  project: ['Проект', null], kafka: ['Kafka', 'topic'], rabbit: ['RabbitMQ', 'queue'],
  database: ['SQL', 'table'], http: ['HTTP', 'endpoint'],
};

/** Model each area as a fixed set of identical nodes, bounds and directed relations in both builds. */
function fixture(name, cards, links) {
  const points = new Map();
  const nodes = cards.map(([id, kind, x, y, label]) => {
    points.set(id, {x, y});
    return {id, kind, kindLabel:kinds[kind][0], resourceKind:kinds[kind][1], label,
      displayLabel:label, system:true, architecture:true, architectureLevel:'projects'};
  });
  const edges = links.map(([source, target, relation]) => ({source, target, relation, weight:1, system:true,
    guideKey:JSON.stringify([source, target, relation])}));
  const selected = name === 'dense' ? edges.find(edge => edge.source === 'api' && edge.target === 'audit') : edges[0];
  return {name, points, nodes, edges, selected, pinnedId:cards[0][0]};
}

const scenes = [
  fixture('chain', [
    ['api','http',0,0,'GET /orders'], ['topic','kafka',420,0,'orders.created'],
    ['worker','project',840,0,'Order processor'], ['sql','database',1260,0,'orders_history'],
  ], [['api','topic','publishes'], ['topic','worker','consumes'], ['worker','sql','writes']]),
  fixture('fan', [
    ['hub','kafka',0,0,'orders.fulfillment'], ['n1','project',520,-510,'Inventory'],
    ['n2','project',520,-255,'Customer notifications'], ['n3','project',520,0,'Billing'],
    ['n4','project',520,255,'Delivery planning'], ['n5','project',520,510,'Order observability'],
  ], [['hub','n1','consumes'], ['hub','n2','consumes'], ['hub','n3','consumes'],
    ['hub','n4','consumes'], ['hub','n5','consumes']]),
  fixture('dense', [
    ['gateway','http',0,0,'GET /order-items/enriched'], ['api','project',400,0,'Order management API'],
    ['billing','project',400,280,'Historic billing and reconciliation'], ['kafka','kafka',800,-280,'orders.fulfillment.requests'],
    ['rabbit','rabbit',800,0,'billing.notification.queue'], ['sql','database',800,280,'customer_order_audit_history'],
    ['metrics','http',800,560,'POST /billing/report-metrics'], ['notify','project',1200,-220,'Notifications'],
    ['audit','project',1200,180,'Independent audit storage'],
  ], [['gateway','api','calls'], ['gateway','billing','calls'], ['api','kafka','publishes'],
    ['api','rabbit','publishes'], ['api','sql','reads'], ['billing','kafka','publishes'],
    ['billing','rabbit','publishes'], ['billing','sql','writes'], ['billing','metrics','calls'],
    ['kafka','notify','consumes'], ['rabbit','notify','consumes'], ['rabbit','audit','consumes'],
    ['notify','metrics','calls'], ['audit','sql','reads'], ['api','audit','calls']]),
];

/** Sample each actual cubic by Bézier weights; the same resolution is used at both revisions. */
function pathPoints(path) {
  const points = [];
  for (const command of path.match(/[MLC][^MLC]*/g) || []) {
    const values = command.slice(1).match(VECTOR).map(Number);
    const end = {x:values.at(-2), y:values.at(-1)};
    if (command[0] === 'C') {
      const start = points.at(-1);
      for (let step = 1; step < SAMPLES; step++) {
        const t = step / SAMPLES, u = 1 - t;
        points.push({x:u ** 3 * start.x + 3*t*u*u*values[0] + 3*t*t*u*values[2] + t ** 3*end.x,
          y:u ** 3 * start.y + 3*t*u*u*values[1] + 3*t*t*u*values[3] + t ** 3*end.y});
      }
    }
    points.push(end);
  }
  return points;
}

function cross(x, y, a, b) { return x*b - y*a; }

/** Ignore collinear overlaps and shared graph endpoints; count pairs that cross elsewhere. */
function crossing(a, b, c, d, shared) {
  const rx=b.x-a.x, ry=b.y-a.y, sx=d.x-c.x, sy=d.y-c.y;
  const delta = cross(rx, ry, sx, sy);
  if (Math.abs(delta) < EPS) return false;
  const t = cross(c.x-a.x, c.y-a.y, sx, sy) / delta;
  const u = cross(c.x-a.x, c.y-a.y, rx, ry) / delta;
  if (t < -EPS || t > 1+EPS || u < -EPS || u > 1+EPS) return false;
  const x=a.x+t*rx, y=a.y+t*ry;
  return shared.every(point => Math.hypot(point.x-x, point.y-y) > 1);
}

/** Intersect a sampled segment with the open interior of one label box. */
function insideBox(a, b, box) {
  let entry=0, exit=1;
  for (const [start, difference, minimum, maximum] of [
    [a.x,b.x-a.x,box.left,box.right], [a.y,b.y-a.y,box.top,box.bottom],
  ]) {
    if (Math.abs(difference) < EPS) {
      if (start <= minimum+EPS || start >= maximum-EPS) return false;
      continue;
    }
    const byMin=(minimum-start)/difference, byMax=(maximum-start)/difference;
    entry=Math.max(entry,Math.min(byMin,byMax)); exit=Math.min(exit,Math.max(byMin,byMax));
    if (entry + EPS >= exit) return false;
  }
  return true;
}

/** Use a conservative fixed glyph-width estimate, with the actual SVG text anchor and line baselines. */
function labelBoxes(group, point) {
  return TITLES.flatMap(name => group.querySelectorAll('.'+name).flatMap(label => {
    const text = label.textContent.trim();
    if (!text) return [];
    const x=point.x+Number(label.attributes.x || 0), y=point.y+Number(label.attributes.y || 0);
    const width=[...text].length*(name === 'community-label' ? 10 : 8);
    const left=label.attributes['text-anchor'] === 'middle' ? x-width/2 : x;
    return [{id:point.id,left,right:left+width,top:y-16,bottom:y+4}];
  }));
}

/** Compare actual path endpoints, selected edge ambiguity and title crossings independently. */
function measure(paths, labels) {
  const ports=new Set(); let sharedPorts=0, crossings=0, selectedCrossings=0, throughLabels=0;
  for (const [index,path] of paths.entries()) {
    const {source,target,points}=path;
    for (const [id, point] of [[source,points[0]], [target,points.at(-1)]]) {
      const key=JSON.stringify([id,point.x.toFixed(2),point.y.toFixed(2)]);
      if (ports.has(key)) sharedPorts++;
      ports.add(key);
    }
    const segments=points.slice(1).map((end,step)=>[points[step],end]);
    for (const box of labels) {
      if (box.id !== source && box.id !== target && segments.some(([a,b])=>insideBox(a,b,box))) throughLabels++;
    }
    for (const peer of paths.slice(index+1)) {
      const shared=[points[0],points.at(-1)].filter(point=>([peer.points[0],peer.points.at(-1)])
        .some(other=>Math.hypot(point.x-other.x,point.y-other.y)<1));
      const crosses=segments.some(([a,b])=>peer.points.slice(1).some((d,step)=>crossing(a,b,peer.points[step],d,shared)));
      if (crosses) { crossings++; if (path.selected || peer.selected) selectedCrossings++; }
    }
  }
  let labelOverlaps = 0;
  for (const [index, box] of labels.entries()) for (const peer of labels.slice(index+1)) {
    if (box.id !== peer.id && box.left < peer.right && peer.left < box.right && box.top < peer.bottom && peer.top < box.bottom) labelOverlaps++;
  }
  return {sharedPorts,crossings,selectedCrossings,throughLabels,labelOverlaps};
}

/** Use both production renderers and route keyboard events through the actual SVG wiring. */
function render(Graph, scene, provider) {
  const svg=new SvgElement('svg'), viewport=new SvgElement('g');
  viewport.setAttribute('id','viewport'); svg.append(viewport);
  const selections=[];
  const view=new Graph(svg,()=>{},()=>{});
  view.onSystemEdge=edge=>selections.push(edge.guideKey);
  view.setDisplayProvider(provider);
  view.camera={x:37,y:-42,scale:1.15};
  const camera={...view.camera};
  const positions=new Map([...scene.points].map(([id,point])=>[id,{...point,width:0,above:0,below:0}]));
  view.renderOverview(scene.nodes,scene.edges,null,null,null,{positionHook:geometry=>
    stableArchitectureGeometry(geometry,positions,{nodes:scene.nodes,pinnedIds:new Set([scene.pinnedId])})});
  assert.deepEqual(view.camera,camera);
  for (const [id, point] of scene.points) {
    const actual = view.positions.get(id);
    assert.deepEqual({x:actual.x,y:actual.y},point,`${scene.name}/${provider}/${id} has moved`);
  }
  const labels=[...view.communityElements].flatMap(([id,record])=>labelBoxes(record.group,view.positions.get(id)));
  assert.ok(labels.length>=scene.nodes.length);
  const paths=viewport.querySelectorAll('.system-edge');
  assert.equal(paths.length,scene.edges.length);
  for (const path of paths) {
    assert.match(path.attributes['aria-label'],/ → /);
    assert.equal(path.attributes.tabindex,0);
    path.listeners.keydown({key:'Enter',preventDefault(){}});
  }
  assert.equal(new Set(selections).size,scene.edges.length);
  viewport.classList.add('architecture-route-focused');
  paths.find(path=>path.attributes['data-architecture-edge'] === scene.selected.guideKey).classList.add('architecture-guide-edge');
  return {svg, paths:paths.map(path=>({source:path.attributes['data-source'], target:path.attributes['data-target'],
    selected:path.attributes['data-architecture-edge'] === scene.selected.guideKey, points:pathPoints(path.attributes.d)})),labels};
}

/** Serialize the same renderer geometry for native Chromium font and SVG path measurement. */
function svgMarkup(element) {
  const escape = value => String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
  const attributes=Object.entries(element.attributes).map(([name,value])=>` ${name}="${escape(value)}"`).join('');
  return `<${element.tag}${attributes}>${escape(element._textContent || '')}${element.children.map(svgMarkup).join('')}</${element.tag}>`;
}

/** Measure browser-native text bounds and path lengths without starting a server. */
async function browserMetrics(page,{svg},sourceRoot) {
  const styles = await Promise.all(['styles.css','architecture-exploration.css'].map(file=>readFile(resolve(sourceRoot,'web',file),'utf8')));
  await page.setContent(`<style>${styles.join('\n')}</style>${svgMarkup(svg)}`);
  const geometry = await page.evaluate(() => {
    const paths=Array.from(document.querySelectorAll('.system-edge'),path=>{
      const length=path.getTotalLength();
      const samples=Math.max(64,Math.ceil(length/12));
      return {source:path.dataset.source,target:path.dataset.target,selected:path.classList.contains('architecture-guide-edge'),
        points:Array.from({length:samples+1},(_,index)=>{
          const {x,y}=path.getPointAtLength(length*index/samples);
          return {x,y};
        })};
    });
    const labels=Array.from(document.querySelectorAll('[data-node-id] :is(.community-label,.flow-card-name)'),label=>{
      const owner=label.closest('[data-node-id]');
      const {x,y,width,height}=label.getBBox();
      const {e,f}=owner.transform.baseVal.consolidate().matrix;
      return {id:owner.dataset.nodeId,left:x+e,right:x+e+width,top:y+f,bottom:y+f+height};
    }).filter(label=>label.left!==label.right);
    const selected=document.querySelector('.architecture-guide-edge');
    const background=document.querySelector('.system-edge:not(.architecture-guide-edge)');
    const selectedStyle=getComputedStyle(selected);
    background.focus();
    return {paths,labels,selectedWidth:selectedStyle.strokeWidth,selectedOpacity:selectedStyle.opacity,
      keyboardFocus:document.activeElement===background,focusedOpacity:getComputedStyle(background).opacity};
  });
  assert.equal(geometry.selectedWidth,'5px');
  assert.equal(geometry.selectedOpacity,'1');
  assert.equal(geometry.keyboardFocus,true);
  assert.equal(geometry.focusedOpacity,'1');
  return measure(geometry.paths,geometry.labels);
}

/** Large overviews and long paths retain the established base renderer. */
function assertBoundedComparison() {
  const base={d:'M 0 0 L 100 0'}, spread={d:'M 0 1 L 100 1'};
  assert.ok(selectArchitectureRoutes(Array.from({length:41},()=>({base,spread}))).every(route=>route===base));
  const long={d:'M 0 0' + ' C 10 0 20 0 30 0'.repeat(50)};
  assert.deepEqual(selectArchitectureRoutes([{base:long,spread},{base:long,spread}]),[long,long]);
}
assertBoundedComparison();

const pageRoot=process.env.ATLAS_ROUTE_BASELINE;
const Baseline = pageRoot ? (await import(pathToFileURL(resolve(pageRoot,'web/graph.js')))).GraphView : null;
const browserModule=process.env.ATLAS_PLAYWRIGHT_MODULE;
const browser=browserModule ? await (await import(browserModule)).chromium.launch({headless:true,executablePath:process.env.ATLAS_TEST_CHROMIUM}) : null;
try {
  const page = await browser?.newPage();
  for (const scene of scenes) for (const provider of ['topology','flow']) {
    const candidateRender = render(GraphView,scene,provider);
    const baselineRender = Baseline && render(Baseline,scene,provider);
    const current = page ? await browserMetrics(page,candidateRender,'.') : measure(candidateRender.paths,candidateRender.labels);
    const baseline = baselineRender && (page ? await browserMetrics(page,baselineRender,pageRoot) : measure(baselineRender.paths,baselineRender.labels));
    if (baseline) for (const metric of Object.keys(baseline)) {
      assert.ok(current[metric] <= baseline[metric], `${scene.name}/${provider}/${metric}: ${baseline[metric]} → ${current[metric]}`);
    }
    if (provider === 'flow' && scene.name === 'fan') assert.equal(current.sharedPorts,0);
    if (provider === 'flow' && scene.name === 'dense') {
      assert.ok(current.sharedPorts <= 4);
      assert.ok(current.crossings <= 7);
    }
    console.log(JSON.stringify({scene:scene.name,provider,baseline,current}));
  }
} finally {
  await browser?.close();
}
