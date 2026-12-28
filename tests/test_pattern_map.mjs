import {test} from 'node:test';
import assert from 'node:assert/strict';
import {SectorLoader} from '../web/pattern-map/sector-loader.js';
import {visibleFiles,projectPoint,fitCamera} from '../web/pattern-map/viewport.js';
import {PatternTimeline} from '../web/pattern-map/timeline.js';
import {validateScene} from '../web/pattern-map/scene.js';
import {patternMapURL} from '../web/pattern-map-link.js';
import {create} from '../web/pattern-map/simulation.js';
import {INITIAL_DOMAIN,sampleGrid,remapGrid,fieldFade} from '../web/pattern-map/field.js';
import {create as createAnchors} from '../web/pattern-map/anchors.js';
import {analyze} from '../web/pattern-map/groups.js';
import {envelopes} from '../web/pattern-map/simulation.js';
import {bindPatternNavigation} from '../web/pattern-map/navigation.js';
import {calculatePattern, PATTERN_OPTIONS} from '../web/key-map-pattern-worker.js';
import {densityFactor, separateDenseFiles} from '../web/key-map-density.js';
import {patternDots} from '../web/key-map-pattern-scene.js';

test('dense islands use real intra-folder links and leave the simulation and sparse owners untouched', () => {
  const files = Array.from({length: 204}, (_, i) => ({g: i < 192 ? 0 : 1, block: {degree: 204 - i}}));
  const edges = [[0, 192, 999], [0, 5, 300]];
  for (let i = 1; i < files.length; i++) {
    if (i % 12) edges.push([i - 1, i, 5]);
  }
  const data = {files, groups: [{id: 'dir'}, {id: 'other'}], edges};
  const frame = {x: new Float64Array(files.length), y: new Float64Array(files.length), groups: []};
  const before = structuredClone({frame, data});
  const projected = separateDenseFiles(data, frame);
  assert.deepEqual({frame, data}, before);
  assert.deepEqual(separateDenseFiles(data, frame), projected);
  assert.equal(projected.groups.length, 16);
  assert.ok(projected.groups.every(g => g.members.length === 12 && g.members.every(i => i < 192)));
  assert.equal(projected.x[192], 0);
  assert.equal(projected.y[192], 0);
  assert.equal(new Set(projected.x.slice(0, 192)).size, 192);
  assert.equal(densityFactor(12, 0), 0);
  assert.equal(densityFactor(192, 90), 0);
  assert.ok(densityFactor(192, 3) > densityFactor(48, 3));
  assert.equal(separateDenseFiles({...data, edges: []}, frame), frame);
});

test('zoom reveals a satellite in the key-node margin without moving any underlying file', () => {
  const points = [0, 6, 70].map((x, index) => ({x, y: 0, index, priority: index ? 1 : 3,
    file: {block: {degree: 200 - index}}, anchor: !index}));
  const area = {x: -100, y: -100, width: 200, height: 200};
  assert.deepEqual(patternDots(points, area, 1, 1).map(p => p.index), [0, 2]);
  assert.deepEqual(patternDots(points, area, 4, 4).map(p => p.index), [0, 1, 2]);
  assert.deepEqual(points.map(p => p.x), [0, 6, 70]);
  points[1].pinned = true;
  points[1].priority = 5;
  assert.equal(patternDots(points, area, 1, 1)[0].index, 1);
});

const scope={projectId:'repo',snapshotId:'rev',sceneToken:'a'.repeat(64)};
const scene={...scope,groups:[{id:'A',label:'A'},{id:'B',label:'B'}],files:Array.from({length:20},(_,i)=>({id:'f'+i,g:i%2,nodes:30})),edges:[[0,1,2],[2,3,1]],links:[[0,1,3]]};
const wait=()=>new Promise(resolve=>setTimeout(resolve,8));

test('the full map runs real Turing transport and grouping through step 1200 in 200-step anchors', () => {
  const exact = new PatternTimeline(scene, PATTERN_OPTIONS);
  const steps = [];
  let first;
  calculatePattern(scene, frame => {
    if (!first) first = Array.from(frame.x);
    steps.push(frame.step);
    exact.seek(frame.step, 'exact');
    finish(exact);
    assert.deepEqual(frame.x, exact.view.x);
    assert.deepEqual(frame.y, exact.view.y);
    assert.deepEqual(frame.groups, exact.groups().result.small.groups);
    if (frame.step < 1200) return assert.equal(frame.field, undefined);
    const {light, dark, width, height, domain} = frame.field;
    assert.deepEqual(domain, exact.view.domain);
    assert.equal(light.length, width * height * 4);
    assert.equal(dark.length, light.length);
    assert.notDeepEqual(light, dark);
    assert.ok(light.some((value, index) => index % 4 === 3 && value > 0));
  });
  assert.deepEqual(steps, [0, 200, 400, 600, 800, 1000, 1200]);
  assert.notDeepEqual(first, Array.from(exact.view.x));
});
/** Match the server's compact page contract without pretending to return all symbols in a file. */
function response(ids,offset=0,identity=scope){return {...identity,files:ids.map(id=>({id,file:id+'.cs',label:id+'.cs',offset,total:30,nextOffset:offset+12<30?offset+12:null,nodes:[{id:id+':'+offset,file:id+'.cs',kind:'method'}]}))};}
/** Finish bounded foreground jobs without relying on wall-clock scheduling. */
function finish(timeline){let slices=0;while(timeline.job){timeline.tick({budget:10000});assert.ok(++slices<100);}}

test('overview has no details; camera selects only the actual visible sector and at most 12 files',()=>{
  const state={x:Float64Array.from({length:30},(_,i)=>40+i*.1),y:Float64Array.from({length:30},()=>26)},camera={x:40,y:26,zoom:1,width:860,height:580};
  assert.equal(visibleFiles(state,camera).close,false);camera.zoom=8;
  const sector=visibleFiles(state,camera,29);assert.equal(sector.indices.length,12);assert.equal(sector.indices[0],29);
  for(const index of sector.indices){const p=projectPoint(state.x[index],state.y[index],camera);assert.ok(p.x>=0&&p.x<=camera.width&&p.y>=0&&p.y<=camera.height);}
  camera.x=-100;assert.equal(visibleFiles(state,camera).indices.length,0);
  camera.x=40;camera.clip={left:0,top:0,right:camera.width/2,bottom:camera.height};
  assert.deepEqual(visibleFiles(state,camera).indices,[0]);
});

test('sector cache is bounded, paginated and reused; zoom-out does not leak loaded details',async()=>{
  let count=0;const loader=new SectorLoader(async(_url,options)=>{count++;const body=JSON.parse(options.body);return response(body.fileIds,body.offset);});loader.reset({...scope});
  assert.equal(count,0);loader.select(['f0'],{immediate:true});await wait();assert.equal(count,1);assert.equal(loader.pages[0].nodes[0].id,'f0:0');
  loader.hide();assert.equal(loader.pages.length,0);loader.select(['f0'],{immediate:true});assert.equal(count,1);
  loader.readFile('f0',12);await wait();assert.equal(loader.pages[0].offset,12);
  for(let i=1;i<40;i++){loader.readFile('f'+i);await wait();}assert.ok(loader.cache.size<=32);assert.ok(loader.bytes<=4*1024*1024);
  loader.dispose();assert.equal(loader.bytes,0);assert.equal(loader.cache.size,0);
});

test('obsolete responses cannot commit after pan, zoom-out, scope replacement or disposal',async()=>{
  const pending=[],committed=[];
  const loader=new SectorLoader((_url,options)=>new Promise(resolve=>pending.push({resolve,body:JSON.parse(options.body),signal:options.signal})),{changed:pages=>committed.push(pages.map(p=>p.id))});loader.reset({...scope});
  loader.readFile('old');await wait();loader.readFile('new');await wait();assert.ok(pending[0].signal.aborted);
  pending[1].resolve(response(['new']));await wait();pending[0].resolve(response(['old']));await wait();assert.deepEqual(loader.pages.map(p=>p.id),['new']);
  loader.readFile('hidden');await wait();loader.hide();pending[2].resolve(response(['hidden']));await wait();assert.equal(loader.pages.length,0);
  loader.readFile('stale');await wait();loader.reset({...scope,snapshotId:'next'});pending[3].resolve(response(['stale']));await wait();assert.equal(loader.cache.size,0);
  loader.readFile('disposed');await wait();loader.dispose();pending[4].resolve(response(['disposed']));await wait();assert.equal(loader.cache.size,0);
  assert.ok(!committed.some(ids=>ids.includes('old')));
});

test('malformed or wrong-snapshot pages expose retry rather than poisoning cache',async()=>{
  let error;const loader=new SectorLoader(async()=>response(['a'],0,{...scope,snapshotId:'wrong'}),{failed:value=>{error=value;}});loader.reset(scope);loader.readFile('a');await wait();assert.ok(error);assert.equal(loader.cache.size,0);assert.equal(loader.currentKey,'');loader.dispose();
});

test('interpolated coordinates retain exact membership and never resume physics from a blended frame',()=>{
  const timeline=new PatternTimeline(scene);timeline.seek(450,'interpolation');finish(timeline);
  assert.equal(timeline.view.steps,450);assert.equal(timeline.view.approximate,true);assert.equal(timeline.groups().step,400);
  assert.strictEqual(timeline.groups().result,timeline.cache.get(400).density);
  const work=timeline.integrated;timeline.seek(480,'interpolation');assert.equal(timeline.integrated,work);
  timeline.tick({playing:true,mode:'exact',limit:700,budget:10000});finish(timeline);
  const exact=create(scene,{model:'schnakenberg',transport:'spatial',start:'ring'});exact.advance(timeline.view.steps);
  assert.deepEqual(Array.from(timeline.view.x),Array.from(exact.state().x));
  timeline.reset({model:'gray',transport:'graph',start:'center'});assert.deepEqual(timeline.cache.stats().steps,[0]);assert.equal(timeline.view.steps,0);
});

test('all model/transport/start combinations stay finite without particle walls',()=>{
  for(const model of ['schnakenberg','gierer','gray'])for(const transport of ['spatial','graph'])for(const start of ['ring','center','boundary']){
    const engine=create(scene,{model,transport,start});engine.advance(300);const state=engine.state();
    for(let i=0;i<state.x.length;i++)assert.ok(Number.isFinite(state.x[i])&&Number.isFinite(state.y[i]));
    assert.equal(state.wallBounces,0);
  }
});

test('particles cross former edges in either direction while emissions and storage remain valid',()=>{
  const single={files:[{id:'one',g:0}],groups:[{id:'A'}],edges:[],links:[]};
  for(const transport of ['spatial','graph'])for(const direction of [-1,1]){
    const engine=create(single,{transport,model:'schnakenberg'}),state=engine.state();
    const potential=state.potential,pigment=state.pigments[0];
    // Place the particle far beyond the old rectangle, with outward momentum.
    state.x[0]=direction*1000;state.y[0]=direction*300;state.vx[0]=direction*.12;state.vy[0]=direction*.12;
    engine.advance(120);const result=engine.state();
    assert.ok(result.x[0]*direction>1000);assert.ok(result.y[0]*direction>300);
    assert.ok(result.domain.minX<result.x[0]&&result.domain.maxX>result.x[0]);
    assert.ok(result.domain.minY<result.y[0]&&result.domain.maxY>result.y[0]);
    assert.ok(result.domainExpansions>0);assert.equal(result.wallBounces,0);
    assert.strictEqual(result.potential,potential);assert.strictEqual(result.pigments[0],pigment);
    assert.equal(result.potential.length,80*52);assert.equal(result.pigments[0].length,40*26);
    assert.ok(result.bucketCapacity<=single.files.length);
    for(const value of [...result.potential,...result.a,...result.h,...result.pigments[0]])assert.ok(Number.isFinite(value));
    assert.ok(result.pigments[0].some(value=>value>0));
    const camera={width:860,height:580,x:40,y:26,zoom:1};fitCamera(camera,result);
    const point=projectPoint(result.x[0],result.y[0],camera);assert.equal(point.x,430);assert.equal(point.y,290);
  }
});

test('field remapping preserves world samples and fringe opacity has no abrupt rectangle edge',()=>{
  const from={minX:-10,minY:-20,maxX:10,maxY:20},to={minX:-20,minY:-40,maxX:20,maxY:40};
  const field=new Float64Array([0,10,20,30]),scratch=new Float64Array(4);
  assert.equal(sampleGrid(field,2,2,0,0,from),15);
  assert.equal(sampleGrid(field,2,2,100,0,from,0),0);
  field.fill(7);remapGrid(field,2,2,from,from,scratch,0);assert.deepEqual(Array.from(field),[7,7,7,7]);
  remapGrid(field,2,2,from,to,scratch,0);assert.deepEqual(Array.from(field),[0,0,0,0]);
  assert.equal(fieldFade(0,26,INITIAL_DOMAIN),0);assert.equal(fieldFade(-1,26,INITIAL_DOMAIN),0);
  assert.ok(fieldFade(.001,26,INITIAL_DOMAIN)<1e-6);assert.equal(fieldFade(40,26,INITIAL_DOMAIN),1);
});

test('anchor expansion is immutable and interpolation aligns fields by world position',()=>{
  const files=[{id:'one',g:0}],cache=createAnchors({analyze,envelopes,files,groupCount:1,stride:200});
  const domain={minX:0,minY:0,maxX:79,maxY:51};
  const make=(steps)=>({steps,x:new Float64Array([40]),y:new Float64Array([26]),potential:new Float64Array(80*52).fill(2),pigments:[new Float32Array(40*26).fill(3)],pigmentWidth:40,pigmentHeight:26,domain});
  cache.remember(make(0));domain.minX=-79;domain.maxX=158;cache.remember(make(200));
  assert.deepEqual(cache.get(0).domain,INITIAL_DOMAIN);
  const view=cache.view(100,'interpolation');assert.equal(view.domain.minX,-39.5);
  assert.ok(Math.abs(sampleGrid(view.potential,80,52,40,26,view.domain)-2)<1e-12);
  assert.ok(Math.abs(sampleGrid(view.pigments[0],40,26,40,26,view.domain)-3)<1e-6);
  assert.strictEqual(view.density,cache.get(0).density);assert.equal(view.semanticStep,0);
});

test('scene and entry link retain pinned scope and reject invalid numeric indices',()=>{
  assert.strictEqual(validateScene(scene,'rev'),scene);
  assert.throws(()=>validateScene({...scene,edges:[[0,9999,1]]},'rev'));
  assert.throws(()=>validateScene(scene,'other'));
  const url=new URL(patternMapURL({id:'a&b',name:'<img>'},'c#d'),'http://localhost');
  assert.equal(url.pathname,'/patterns.html');assert.equal(url.searchParams.get('repo'),'a&b');assert.equal(url.searchParams.get('snapshot'),'c#d');assert.equal(patternMapURL(null,'rev'),null);
});

test('camera gestures preserve modifier shortcuts, distinguish pan from click and release listeners',()=>{
  const canvas=new EventTarget(),camera={x:40,y:26,zoom:1,width:860,height:580};
  canvas.getBoundingClientRect=()=>({left:10,top:20});canvas.focus=()=>{};canvas.setPointerCapture=()=>{};
  let changes=0,selected=0,entered=0,zoomed=0;
  const dispose=bindPatternNavigation(canvas,{camera,ready:()=>true,changed:()=>changes++,hover:()=>{},select:()=>selected++,enter:()=>entered++,zoom:()=>zoomed++,fit:()=>{}});
  const dispatch=(type,fields)=>{const event=Object.assign(new Event(type,{cancelable:true}),fields);canvas.dispatchEvent(event);return event;};
  assert.equal(dispatch('keydown',{key:'ArrowRight',ctrlKey:true}).defaultPrevented,false);
  assert.equal(camera.x,40);dispatch('keydown',{key:'ArrowRight'});assert.equal(camera.x,48);
  dispatch('keydown',{key:'Enter'});assert.equal(entered,1);
  dispatch('pointerdown',{button:0,pointerId:1,clientX:100,clientY:100});
  dispatch('pointerdown',{button:0,pointerId:2,clientX:900,clientY:900});
  dispatch('pointermove',{pointerId:1,clientX:120,clientY:100});dispatch('pointerup',{pointerId:1,clientX:120,clientY:100});
  assert.equal(camera.x,46);assert.equal(selected,0);
  dispatch('pointerdown',{button:0,pointerId:1,clientX:100,clientY:100});dispatch('pointerup',{pointerId:1,clientX:100,clientY:100});assert.equal(selected,1);
  assert.equal(dispatch('wheel',{deltaY:20,clientX:100,clientY:100}).defaultPrevented,true);assert.equal(zoomed,1);
  dispose();const before=changes;dispatch('keydown',{key:'ArrowRight'});assert.equal(changes,before);
});
