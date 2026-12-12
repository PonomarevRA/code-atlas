import * as core from './simulation.js';
import {analyzeHierarchy as analyze} from './groups.js';
import {create as createAnchors} from './anchors.js';

/** Own exact physics, bounded exact anchors and display-only interpolated views for one scene. */
export class PatternTimeline {
  /** Data are compact file atoms/weighted relations, never raw source bodies or executable extensions. */
  constructor(data,options={}){
    this.data=data;this.cache=createAnchors({analyze,envelopes:core.envelopes,files:data.files,groupCount:data.groups.length});
    this.reset(options);
  }
  /** Reset deterministic geometry; same-scene settings may reuse exact anchors, changed settings cannot. */
  reset(options=this.options){
    this.options={model:options.model||'schnakenberg',transport:options.transport||'spatial',start:options.start||'ring',separation:options.separation??.6};
    this.cache.configure(JSON.stringify([this.data.sceneToken,this.options,7321]),this.data.files,this.data.groups.length);
    this.engine=core.create(this.data,this.options);this.view=this.engine.state();this.cache.remember(this.view);this.job=null;this.density=null;this.integrated=0;
  }
  /** Request a finite absolute N; a cached coordinate view is never used as physical initial state. */
  seek(step,mode='exact',requirePhysics=false){
    if(!Number.isSafeInteger(step)||step<0)throw RangeError('Ожидается целый номер шага от 0.');
    this.job=null;
    const cached=this.cache.view(step,mode);
    if(cached&&(!requirePhysics||this.engine.state().steps===step)){this.view=cached;return true;}
    const bounds=mode==='interpolation'?this.cache.bounds(step):{lower:step,upper:step};
    const physical=this.engine.state();
    if(this.view.x===physical.x)this.view=this.cache.remember(physical);
    if(physical.steps>bounds.upper||physical.steps>bounds.lower&&!this.cache.get(bounds.lower))this.engine=core.create(this.data,this.options);
    this.cache.remember(this.engine.state());this.job={step,mode,goal:bounds.upper};return false;
  }
  /** Stop preparation while retaining the last coherent visible snapshot. */
  cancel(){this.job=null;}
  /**
   * Advance one bounded foreground slice. A whole physics step is indivisible; camera and sector
   * selection never affect it. Interpolated playback integrates only when new exact anchors are needed.
   */
  tick({playing=false,mode='exact',limit=2400,budget=8,clock=()=>performance.now()}={}){
    if(!this.job&&!playing)return false;
    if(!this.job&&mode==='interpolation'){
      const next=Math.min(this.view.steps+6,limit);if(next<=this.view.steps)return false;
      if(this.seek(next,'interpolation'))return true;
    }
    if(!this.job&&this.engine.state().steps!==this.view.steps){if(!this.seek(this.view.steps,'exact',true))return false;}
    const start=clock(),goal=this.job?this.job.goal:Math.min(this.engine.state().steps+6,limit);let batch=0;
    while(this.engine.state().steps<goal&&batch<256){
      this.engine.advance(1);this.integrated++;batch++;
      if(this.engine.state().steps%200===0)this.cache.remember(this.engine.state());
      if(clock()-start>=budget)break;
    }
    if(this.job){
      if(this.engine.state().steps<goal)return false;
      const job=this.job;this.cache.remember(this.engine.state());this.view=this.cache.view(job.step,job.mode);this.job=null;
      if(!this.view)throw Error('Не удалось подготовить точную опору.');return true;
    }
    this.view=this.engine.state();return batch>0;
  }
  /** Return exact-source group membership, never groups recalculated from approximate coordinates. */
  groups(){
    if(this.view.density)return {step:this.view.semanticStep,result:this.view.density};
    if(!this.density||Math.abs(this.view.steps-this.density.step)>=24)this.density={step:this.view.steps,result:analyze(this.view.x,this.view.y)};
    return this.density;
  }
}
