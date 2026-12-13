/** Start overview reuses path surfaces while keeping membership and async layout stable. */
import assert from 'node:assert/strict';
import { GraphView } from '../web/graph.js';
import { startMapFrame, START_ENTRY_CARD } from '../web/start-map-layout.js';
import { GROUP_CARD, summaryPageCapacity } from '../web/group-overview-model.js';
import { progressiveIngressScope, ingressOverviewTargets } from '../web/ingress.js';
import { Svg } from './svg_fixture.mjs';

const items = Array.from({length:6},(_,i)=>({id:`p${i}`,label:`Project${i}`,kind:'project',nodeCount:40,
  groupSummary:{scope:'project',files:12,groups:3,navigation:'files'}}));
const entries = [
  {id:'one',kind:'http',label:'GET /orders',codeProjectId:'p0',handlerNodeIds:['handler','second']},
  {id:'two',kind:'kafka',label:'orders.created',codeProjectId:'p1',handlerNodeIds:['consumer']},
  {id:'outside',kind:'rabbit',label:'hidden',codeProjectId:'absent',handlerNodeIds:['hidden']},
];
const before = JSON.stringify({items,entries});
const map={section:{},cards:new Map(items.map(item=>[item.id,item]))};
const projection=progressiveIngressScope(map,entries);
const targets=ingressOverviewTargets(entries,projection.architecture);
assert.deepEqual(targets,[{id:'p0',count:1},{id:'p1',count:1}], 'multiple handlers do not multiply entries');

for (const width of [320,640,874,1440]) for (const textScale of [1,2]) {
  const frame=startMapFrame({width,textScale});
  const count=summaryPageCapacity({width,height:840,textScale,startOverview:true});
  assert.ok(count>=1&&count<=6);
  assert.equal(Boolean(frame.left),frame.horizontal);
  assert.equal(Boolean(frame.top),!frame.horizontal);
  const svg=new Svg('svg'),viewport=new Svg('g');viewport.setAttribute('id','viewport');svg.append(viewport);
  svg.clientWidth=width;svg.clientHeight=840;
  svg.ownerDocument={documentElement:{},defaultView:{}};
  svg.ownerDocument.documentElement.ownerDocument={defaultView:{getComputedStyle:()=>({fontSize:`${16*textScale}px`})}};
  globalThis.document={createElementNS:(_,tag)=>new Svg(tag)};
  globalThis.ResizeObserver=class{observe(){}};
  let opened=0;
  const view=new GraphView(svg,()=>{},()=>{});view.setDisplayProvider('flow');view.startOverview=true;
  view.renderOverview(items.slice(0,count),[],null);
  const positions=JSON.stringify([...view.positions]);
  for(const status of ['deferred','loading','ready','error']) {
    view.renderIngress([],()=>{throw new Error('synthetic root must not select a handler');},
      {entries:status==='ready'?entries:[],status,targets:status==='ready'?targets:[],openCatalog:()=>opened++});
    assert.equal(viewport.querySelectorAll('.ingress-layer').length,1);
    assert.equal(JSON.stringify([...view.positions]),positions,'discovery cannot move project cards');
    const root=viewport.querySelector('.start-entry-card');
    assert.equal(root.attributes.role,'button');assert.equal(root.attributes.tabindex,0);
    assert.ok(root.attributes['aria-label'].includes('Каталог'));
    if(status==='deferred') {
      assert.match(root.attributes['aria-label'], /Откройте каталог/);
      assert.match(root.textContent, /Найти входы/);
      assert.doesNotMatch(root.textContent, /поиск идёт|не обнаружены/);
    }
    if(status==='ready') {
      assert.ok(root.textContent.includes('HTTP API'));assert.ok(root.textContent.includes('Kafka'));
      root.listeners.keydown({key:'Enter',preventDefault(){}});assert.equal(opened,1);
      assert.ok(viewport.querySelectorAll('.ingress-edge').every(edge=>view.positions.has(edge.attributes['data-target'])));
    }
    const bounds=view.ingressPositions[0].cardBounds;
    for (const point of view.positions.values()) {
      assert.ok(bounds.right<=point.x-point.width/2 || bounds.bottom<=point.y-point.height/2);
      assert.equal(point.width,frame.projectWidth);
    }
    const geometry=view.geometryBounds();assert.ok(geometry.minY<=bounds.top&&geometry.maxY>=bounds.bottom);
  }
  for(const {group} of view.communityElements.values()) {
    assert.equal(group.attributes['data-reading-design'],'entry-path');
    assert.equal(group.querySelector('.flow-card-header').attributes.height,52*textScale);
    assert.ok(group.textContent.includes('Открыть папки'));
  }
  assert.equal(START_ENTRY_CARD.width,260);
}
assert.equal(JSON.stringify({items,entries}),before);
console.log('Start map: path surfaces, responsive reserved lane, truthful aggregate edges, async stability and keyboard PASS');
