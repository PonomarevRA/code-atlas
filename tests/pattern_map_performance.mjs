/** Reproducible numerical stress probe; not a browser frame-rate or production-capacity certificate. */
import assert from 'node:assert/strict';
import {performance} from 'node:perf_hooks';
import {PatternTimeline} from '../web/pattern-map/timeline.js';
import {create} from '../web/pattern-map/simulation.js';
import {analyzeHierarchy as analyze} from '../web/pattern-map/groups.js';

const data={sceneToken:'stress',groups:Array.from({length:64},(_,i)=>({id:String(i)})),files:Array.from({length:4000},(_,i)=>({g:i%64})),edges:Array.from({length:24000},(_,i)=>[i%4000,(i*17+3)%4000,1]),links:[]};
const simulation=create(data,{transport:'spatial',start:'center'}),times=[];
let start=performance.now();analyze(simulation.state().x,simulation.state().y);const clusterMs=performance.now()-start;
for(let i=0;i<100;i++){start=performance.now();simulation.advance(1);times.push(performance.now()-start);}
times.sort((a,b)=>a-b);
// A smaller representative map crosses many anchor evictions; garbage-collected heap is a separate proxy.
const representative={sceneToken:'long-run',groups:data.groups.slice(0,14),files:Array.from({length:812},(_,i)=>({g:i%14})),edges:Array.from({length:2580},(_,i)=>[i%812,(i*17+3)%812,1]),links:[]};
const timeline=new PatternTimeline(representative);global.gc?.();const before=process.memoryUsage().heapUsed;
for(let i=0;i<1200;i++)timeline.tick({playing:true,limit:Infinity,budget:10000});
global.gc?.();const after=process.memoryUsage().heapUsed,cache=timeline.cache.stats();
assert.equal(timeline.view.steps,7200);assert.ok(cache.size<=24);assert.ok(cache.bytes<4*1024*1024);
for(const value of [...timeline.view.x,...timeline.view.y])assert.ok(Number.isFinite(value));
assert.equal(timeline.view.wallBounces,0);
assert.ok(timeline.engine.state().bucketCapacity<=representative.files.length);
console.log(JSON.stringify({stress:{files:4000,projects:64,edges:24000,steps:100,p50Ms:times[50],p95Ms:times[95],maxMs:times.at(-1),initialClusterMs:clusterMs},longRun:{files:812,steps:timeline.view.steps,cacheFrames:cache.size,cacheBytes:cache.bytes,gcAvailable:!!global.gc,heapDeltaBytes:after-before,rssBytes:process.memoryUsage().rss}},null,2));
