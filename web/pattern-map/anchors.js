/** Deterministic local pattern experiment, promoted from the validated CALC prototype. */
import {INITIAL_DOMAIN,sampleGrid} from './field.js';
/**
 * Blend immutable numeric buffers into a new view buffer; neither exact anchor is modified.
 */
function blend(left,right,t,Type=Float64Array){
  const result=new Type(left.length);
  for(let i=0;i<result.length;i++)result[i]=left[i]+t*(right[i]-left[i]);
  return result;
}
/** Blend fields in a common world domain, including anchors captured before an expansion. */
function blendField(left,right,width,height,leftDomain,rightDomain,domain,t,Type=Float64Array){
  const result=new Type(left.length);
  for(let row=0;row<height;row++)for(let column=0;column<width;column++){
    const x=domain.minX+column/(width-1)*(domain.maxX-domain.minX),y=domain.minY+row/(height-1)*(domain.maxY-domain.minY);
    const a=sampleGrid(left,width,height,x,y,leftDomain,0),b=sampleGrid(right,width,height,x,y,rightDomain,0);
    result[row*width+column]=a+t*(b-a);
  }
  return result;
}
/**
 * Cache at most capacity exact frames for one experiment; use stride for missing-anchor requests.
 * analyze/envelopes are the existing pure geometry functions. Frames contain display fields only,
 * not full chemical checkpoints suitable for resuming the physical integrator.
 */
function create({analyze,envelopes,files,groupCount,stride=200,capacity=24}){
  if(!Number.isSafeInteger(stride)||stride<1||!Number.isSafeInteger(capacity)||capacity<2)throw RangeError('Positive integer stride and capacity >= 2 required');
  const frames=new Map();let key='',hits=0,misses=0;
  /**
   * Switch physics identity and fixed node order; reuse same-identity anchors across camera/reset changes.
   */
  function configure(nextKey,nextFiles=files,nextCount=groupCount){
    if(key===nextKey)return;key=nextKey;files=nextFiles;groupCount=nextCount;frames.clear();hits=0;misses=0;
  }
  /**
   * Read an exact frame, refreshing its LRU position without copying or modifying its data.
   */
  function get(step){const value=frames.get(step);if(value){frames.delete(step);frames.set(step,value);}return value;}
  /**
   * Capture current exact coordinates, display fields and DBSCAN groups once for this step.
   */
  function remember(state){
    const existing=get(state.steps);if(existing)return existing;
    const x=Float64Array.from(state.x),y=Float64Array.from(state.y);
    const frame={steps:state.steps,x,y,potential:Float64Array.from(state.potential),pigments:state.pigments.map(layer=>Float32Array.from(layer)),pigmentWidth:state.pigmentWidth,pigmentHeight:state.pigmentHeight,domain:{...(state.domain||INITIAL_DOMAIN)},wallBounces:state.wallBounces};
    frame.groups=envelopes(files,x,y,groupCount);frame.density=analyze(x,y);frame.semanticStep=state.steps;frame.semanticFrame=frame;frame.lowerStep=state.steps;frame.upperStep=state.steps;frame.approximate=false;
    frames.set(state.steps,frame);while(frames.size>capacity)frames.delete(frames.keys().next().value);return frame;
  }
  /**
   * Return a ready exact/interpolated view, or null when close enough bracketing anchors are missing.
   */
  function view(step,mode){
    const exact=get(step);if(exact){hits++;return exact;}
    if(mode!=='interpolation'){misses++;return null;}
    // A fixed grid makes the semantic source independent of other cached exact queries and LRU order.
    const {lower,upper}=bounds(step),left=get(lower),right=get(upper);
    if(!left||!right||lower===upper){misses++;return null;}
    const t=(step-lower)/(upper-lower),x=blend(left.x,right.x,t),y=blend(left.y,right.y,t);
    const domain={};for(const name of ['minX','minY','maxX','maxY'])domain[name]=left.domain[name]+t*(right.domain[name]-left.domain[name]);
    const pigments=[];
    for(let g=0;g<left.pigments.length;g++)pigments.push(blendField(left.pigments[g],right.pigments[g],left.pigmentWidth,left.pigmentHeight,left.domain,right.domain,domain,t,Float32Array));
    hits++;
    return {steps:step,x,y,groups:envelopes(files,x,y,groupCount),potential:blendField(left.potential,right.potential,80,52,left.domain,right.domain,domain,t),pigments,domain,pigmentWidth:left.pigmentWidth,pigmentHeight:left.pigmentHeight,wallBounces:left.wallBounces,density:left.density,semanticStep:lower,semanticFrame:left,lowerStep:lower,upperStep:upper,approximate:true};
  }
  /**
   * Fixed grid bounds are computed only when no suitable cached view exists; never extrapolate.
   */
  function bounds(step){return {lower:Math.floor(step/stride)*stride,upper:Math.ceil(step/stride)*stride};}
  /**
   * Report bounded typed storage; JS objects and the currently displayed view are additional overhead.
   */
  function stats(){let bytes=0;for(const frame of frames.values()){bytes+=frame.x.byteLength+frame.y.byteLength+frame.potential.byteLength+frame.density.membership.byteLength+(frame.density.small?.membership.byteLength||0);for(const layer of frame.pigments)bytes+=layer.byteLength;}return {key,size:frames.size,capacity,stride,bytes,hits,misses,steps:Array.from(frames.keys()).sort((a,b)=>a-b)};}
  return {configure,get,remember,view,bounds,stats};
}

export {create};
