import assert from 'node:assert/strict';
import {test} from 'node:test';
import {routeEdge} from '../web/edge-routing.js';
import {recordCanvas,videoFormat} from '../web/pattern-map/video-export.js';

test('animated corridors remain monotone even with overlapping project envelopes',()=>{
  for(let i=1;i<=500;i++){
    const a={id:'a',x:Math.sin(i)*100,y:Math.cos(i)*100},b={id:'b',x:a.x+100+Math.sin(i*.2)*80,y:a.y+Math.cos(i*.3)*80};
    const box={id:'p',cx:-100,cy:200,rx:300,ry:100};
    const curve=routeEdge(a,b,{monotone:true,sourceContainer:box,targetContainer:{...box,id:'q'}});
    const values=curve.match(/[-+]?\d*\.?\d+(?:e[-+]?\d+)?/gi).map(Number),dx=b.x-a.x,dy=b.y-a.y;
    assert.equal(values.length,8);assert.ok(values.every(Number.isFinite));
    for(const [index,t] of [[2,1/3],[4,2/3]])assert.ok(Math.abs(((values[index]-a.x)*dx+(values[index+1]-a.y)*dy)/(dx*dx+dy*dy)-t)<1e-7);
  }
  assert.match(routeEdge({id:'a',x:0,y:0},{id:'b',x:0,y:0},{monotone:true}),/ L /);
  assert.match(routeEdge({id:'a',x:0,y:0},{id:'a',x:0,y:0},{monotone:true}),/ C /);
});

test('recorder validates before allocation and releases tracks after failed render or abort',async()=>{
  const original=globalThis.MediaRecorder;let stopped=0,allocations=0;
  class Recorder{
    static isTypeSupported(mime){return mime==='video/webm';}
    constructor(){this.state='inactive';}
    start(){this.state='recording';}
    stop(){this.state='inactive';this.onstop?.();}
  }
  globalThis.MediaRecorder=Recorder;
  const canvas={captureStream(){allocations++;return {getVideoTracks:()=>[{requestFrame(){}}],getTracks:()=>[{stop(){stopped++;}}]};}};
  try{
    assert.equal(videoFormat().extension,'webm');
    await assert.rejects(recordCanvas(canvas,{seconds:NaN}),RangeError);assert.equal(allocations,0);
    await assert.rejects(recordCanvas(canvas,{render(){throw Error('render failed');},seconds:1}),/render failed/);assert.equal(stopped,1);
    const abort=new AbortController();abort.abort();await assert.rejects(recordCanvas(canvas,{signal:abort.signal,seconds:1}),{name:'AbortError'});assert.equal(stopped,2);
  }finally{globalThis.MediaRecorder=original;}
});
