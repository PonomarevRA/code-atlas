import {test} from 'node:test';
import assert from 'node:assert/strict';
import {analyzeHierarchy} from '../web/pattern-map/groups.js';
import {selectHighlight,edgeRole,planEdges} from '../web/pattern-map/highlight.js';
import {create} from '../web/pattern-map/simulation.js';
import {PatternTimeline} from '../web/pattern-map/timeline.js';

const data={sceneToken:'test',groups:[{id:'A'},{id:'B'}],files:Array.from({length:7},(_,i)=>({id:'f'+i,g:i===6?1:0})),edges:[[0,1,2],[0,3,1],[3,4,1]],links:[[0,1,1]]};
const x=new Float64Array([0,.5,1,1.75,2.25,2.75,9]),y=new Float64Array(7);

test('a narrow bridge connects the broad spot but leaves two selectable small islands',()=>{
  const result=analyzeHierarchy(x,y);
  assert.deepEqual(result.groups[0].members,[0,1,2,3,4,5]);
  assert.deepEqual(result.small.groups.map(group=>group.members),[[0,1,2],[3,4,5]]);
  const density={step:2400,result};
  assert.deepEqual([...selectHighlight(data,density,{fileIndex:0}).members],[0,1,2]);
  assert.deepEqual([...selectHighlight(data,density,{fileIndex:3}).members],[3,4,5]);
  assert.deepEqual([...selectHighlight(data,density,{fileIndex:6}).members],[6]);
  assert.equal(selectHighlight(data,density,{fileIndex:3}).step,2400);
});

test('project labels select every captured project file; neighbor mode selects actual adjacency only',()=>{
  const density={step:0,result:analyzeHierarchy(x,y)};
  assert.deepEqual([...selectHighlight(data,density,{projectIndex:0},'small').members],[0,1,2,3,4,5]);
  const selected=selectHighlight(data,density,{fileIndex:0},'neighbors');
  assert.deepEqual([...selected.members],[0,1,3]);
  assert.equal(edgeRole([0,3,1],selected),2);assert.equal(edgeRole([1,3,1],selected),1);
  assert.equal(edgeRole([5,6,1],selected),0);
});

test('selected real edges beyond the old draw prefix are prioritized inside the same budget',()=>{
  const edges=Array.from({length:4500},()=>[4,5,1]);edges.push([0,1,1],[0,3,1]);
  const selected=selectHighlight(data,{step:0,result:analyzeHierarchy(x,y)},{fileIndex:0});
  const plan=planEdges(edges,selected,4000);
  assert.equal(plan.indices.length,4000);assert.equal(new Set(plan.indices).size,4000);
  assert.ok(plan.indices.includes(4500));assert.ok(plan.indices.includes(4501));
  assert.equal(plan.selected,1);assert.equal(plan.totalSelected,1);
  assert.equal(plan.indices.at(-1),4500);
});

test('interpolated highlights use immutable exact small-island membership and include separation in cache identity',()=>{
  const timeline=new PatternTimeline(data,{separation:0});timeline.seek(350,'interpolation');
  while(timeline.job)timeline.tick({budget:10000});
  const density=timeline.groups(),exact=timeline.cache.get(200);
  assert.strictEqual(density.result.small,exact.density.small);assert.equal(density.step,200);
  const selected=selectHighlight(data,density,{fileIndex:0});
  assert.equal(selected.step,200);assert.ok(selected.members.has(0));
  const key=timeline.cache.stats().key;timeline.reset({...timeline.options,separation:.6});
  assert.notEqual(timeline.cache.stats().key,key);assert.deepEqual(timeline.cache.stats().steps,[0]);
});

test('extra separation leaves isolated four-file islands unchanged and validates its numeric bounds',()=>{
  const island={groups:[{id:'A'}],files:Array.from({length:4},(_,i)=>({id:String(i),g:0})),edges:[],links:[]};
  const original=create(island,{transport:'graph',separation:0}),strong=create(island,{transport:'graph',separation:1.2});
  original.advance(800);strong.advance(800);
  assert.deepEqual([...original.state().x],[...strong.state().x]);assert.deepEqual([...original.state().y],[...strong.state().y]);
  for(const separation of [NaN,Infinity,-1,1.21])assert.throws(()=>create(island,{separation}),RangeError);
});

test('strong crowded-node motion remains deterministic and finite across every model and transport',()=>{
  const crowded={groups:[{id:'A'}],files:Array.from({length:50},(_,i)=>({id:String(i),g:0})),edges:[],links:[]};
  for(const model of ['schnakenberg','gierer','gray'])for(const transport of ['graph','spatial']){
    const a=create(crowded,{model,transport,separation:1.2,start:'center'}),b=create(crowded,{model,transport,separation:1.2,start:'center'});
    a.advance(800);b.advance(800);const state=a.state();
    assert.deepEqual([...state.x],[...b.state().x]);assert.deepEqual([...state.y],[...b.state().y]);
    assert.ok([...state.x,...state.y,...state.a,...state.h,...state.potential].every(Number.isFinite));
    assert.ok([...state.vx,...state.vy].every(value=>Math.abs(value)<=.12));
    assert.ok(state.bucketCapacity<=50);assert.equal(state.wallBounces,0);
  }
});
