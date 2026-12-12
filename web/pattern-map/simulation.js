/** Deterministic local pattern experiment, promoted from the validated CALC prototype. */
import {INITIAL_DOMAIN,sampleGrid,gridCell,expandedDomain,remapGrid} from './field.js';
const W=80,H=52,SIZE=W*H;
const PIGMENT_W=40,PIGMENT_H=26;
const MODELS={
  schnakenberg:{label:'Шнакенберг',a:1,h:.9,da:.05,dh:2,dt:.015},
  gierer:{label:'Гирер—Майнхардт',a:1,h:.85,da:.012,dh:1.5,dt:.08},
  gray:{label:'Грей—Скотт',a:.01,h:1,da:.08,dh:.16,dt:.5}
};

/**

 * Return a private deterministic uniform generator, unrelated to browser timing.

 */
function generator(seed){return function(){seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/4294967296;};}

/**

 * Evaluate the chosen kinetics; Gray–Scott H is a feeding resource, not an inhibitor.

 */
function reaction(model,a,h){
  if(model==='schnakenberg'){const product=a*a*h;return [.1-a+product,.9-product];}
  if(model==='gierer')return [.02+.08*a*a/(h+.15)-.1*a,.02+.08*a*a-.12*h];
  const product=h*a*a;return [product-(.035+.06)*a,.035*(1-h)-product];
}

/**

 * Build symmetrized weighted transport while preserving directed edges for rendering and counts.

 */
function network(count,edges){
  const degree=new Float64Array(count),neighbors=Array.from({length:count},()=>[]);
  for(const [from,to,weight] of edges){neighbors[from].push([to,weight]);neighbors[to].push([from,weight]);degree[from]+=weight;degree[to]+=weight;}
  return {degree,neighbors};
}

/**

 * Compute a normalized graph Laplacian; uniform fields have zero diffusion.

 */
function graphLaplacian(field,net,index){
  if(!net.degree[index])return 0;let sum=0;
  for(const [other,weight] of net.neighbors[index])sum+=weight*(field[other]-field[index]);
  return sum/net.degree[index];
}

/**

 * Bilinearly sample a shared physical field in its current world-coordinate domain.

 */
function sample(field,x,y,domain=INITIAL_DOMAIN){return sampleGrid(field,W,H,x,y,domain);}

/**
 * Smooth a scalar source with no-flux boundaries, preserving a uniform field.
 * input, output and work are distinct SIZE-length arrays; output/work are reusable scratch storage.
 * Return output after the requested number of passes without changing input.
 */
function blur(input,passes,output,work){
  let a=input,b=output;
  for(let pass=0;pass<passes;pass++){
    for(let y=0;y<H;y++)for(let x=0;x<W;x++){
      const i=y*W+x;b[i]=(a[i]*4+a[y*W+Math.max(0,x-1)]+a[y*W+Math.min(W-1,x+1)]+a[Math.max(0,y-1)*W+x]+a[Math.min(H-1,y+1)*W+x])/8;
    }
    a=b;b=b===output?work:output;
  }
  if(a!==output)output.set(a);return output;
}

/**
 * Mirror a proposed coordinate into a finite axis and reverse its normal velocity at a wall.
 * @param {number} position Proposed world coordinate, including overshoot.
 * @param {number} velocity Signed displacement per physical step.
 * @param {number} minimum Lower world wall.
 * @param {number} maximum Upper world wall, strictly above minimum.
 * @returns {{position:number,velocity:number}} Reflected coordinate and outgoing velocity.
 */
function reflectAxis(position,velocity,minimum,maximum){
  const span=maximum-minimum,period=span*2;
  let offset=(position-minimum)%period;if(offset<0)offset+=period;
  if(offset===0)return {position:minimum,velocity:Math.abs(velocity)};
  if(offset===span)return {position:maximum,velocity:-Math.abs(velocity)};
  if(offset<span)return {position:minimum+offset,velocity};
  return {position:maximum-(offset-span),velocity:-velocity};
}

/**
 * Update centers and spreads in place from live x/y coordinates in world units.
 * Membership arrays remain fixed; no previous envelope versions are retained.
 */
function updateEnvelopes(groups,x,y){
  for(const group of groups){
    let sumX=0,sumY=0;
    for(const i of group.members){sumX+=x[i];sumY+=y[i];}
    const count=Math.max(1,group.members.length);group.cx=sumX/count;group.cy=sumY/count;
    let sx=0,sy=0;
    for(const i of group.members){sx+=(x[i]-group.cx)**2;sy+=(y[i]-group.cy)**2;}
    group.rx=Math.max(1.3,Math.sqrt(sx/count)*2.2+.8);group.ry=Math.max(1.3,Math.sqrt(sy/count)*2.2+.8);
  }
}

/**

 * Place project anchors in the central ring, central cloud, or near the physical screen perimeter.

 */
function startAnchors(count,start){
  const anchors=[];
  for(let i=0;i<count;i++){
    const angle=i/count*Math.PI*2-Math.PI/2;
    if(start==='center')anchors.push({x:W/2+Math.cos(angle)*.3,y:H/2+Math.sin(angle)*.3});
    else if(start==='boundary'){
      const dx=Math.cos(angle),dy=Math.sin(angle),scale=Math.min((W/2-3)/Math.max(Math.abs(dx),1e-6),(H/2-3)/Math.max(Math.abs(dy),1e-6));
      anchors.push({x:W/2+dx*scale,y:H/2+dy*scale});
    }else anchors.push({x:W/2+Math.cos(angle)*9,y:H/2+Math.sin(angle)*9});
  }
  return anchors;
}

/**

 * Derive moving project envelopes from actual files; no clipping or membership transfer occurs.

 */
function envelopes(files,x,y,count){
  const groups=Array.from({length:count},()=>({cx:0,cy:0,rx:1,ry:1,members:[]}));
  for(let i=0;i<files.length;i++){const group=groups[files[i].g];group.cx+=x[i];group.cy+=y[i];group.members.push(i);}
  for(const group of groups){group.cx/=Math.max(1,group.members.length);group.cy/=Math.max(1,group.members.length);let sx=0,sy=0;
    for(const i of group.members){sx+=(x[i]-group.cx)**2;sy+=(y[i]-group.cy)**2;}
    group.rx=Math.max(1.3,Math.sqrt(sx/Math.max(1,group.members.length))*2.2+.8);group.ry=Math.max(1.3,Math.sqrt(sy/Math.max(1,group.members.length))*2.2+.8);
  }
  return groups;
}

/**

 * Create a live two-scale experiment; all project memberships remain captured facts.

 */
function create(data,options={}){
  const model=options.model||'schnakenberg',transport=options.transport||'graph',start=options.start||'ring',config=MODELS[model];
  if(!config)throw Error('Unknown model');
  const separation=options.separation??.6;
  if(!Number.isFinite(separation)||separation<0||separation>1.2)throw RangeError('Separation must be between 0 and 1.2');
  const random=generator(options.seed||7321),chemistry=generator((options.seed||7321)+101),count=data.files.length,groupCount=data.groups.length;
  const x=new Float64Array(count),y=new Float64Array(count),vx=new Float64Array(count),vy=new Float64Array(count);
  let a=new Float64Array(count),h=new Float64Array(count),nextA=new Float64Array(count),nextH=new Float64Array(count);
  let gridA=new Float64Array(SIZE),gridH=new Float64Array(SIZE),nextGridA=new Float64Array(SIZE),nextGridH=new Float64Array(SIZE);
  const projectA=new Float64Array(groupCount),projectH=new Float64Array(groupCount);
  const net=network(count,data.edges),projectNet=network(groupCount,data.links),anchors=startAnchors(groupCount,start);
  const incoming=new Float64Array(count),outgoing=new Float64Array(count);
  for(const [from,to,weight] of data.edges){incoming[to]+=weight;outgoing[from]+=weight;}
  const members=Array.from({length:groupCount},()=>[]);
  const pigments=Array.from({length:groupCount},()=>new Float32Array(PIGMENT_W*PIGMENT_H));
  // Fixed workspaces avoid allocating grid and force buffers on every unlimited step.
  const pigmentWork=pigments.map(layer=>new Float32Array(layer.length));
  const sourceA=new Float64Array(SIZE),sourceH=new Float64Array(SIZE),broadA=new Float64Array(SIZE),broadH=new Float64Array(SIZE);
  const localA=new Float64Array(SIZE),localH=new Float64Array(SIZE),outerA=new Float64Array(SIZE),outerH=new Float64Array(SIZE),blurWork=new Float64Array(SIZE);
  const previousProjectA=new Float64Array(groupCount),previousProjectH=new Float64Array(groupCount);
  const pressureX=new Float64Array(groupCount),pressureY=new Float64Array(groupCount),forceX=new Float64Array(count),forceY=new Float64Array(count);
  // Storage is tied to active nodes and fixed grids, never to the expanding world area.
  const buckets=new Map(),bucketPool=[];
  const domain={...INITIAL_DOMAIN},remapWork=new Float64Array(SIZE),pigmentRemap=new Float32Array(PIGMENT_W*PIGMENT_H);
  for(let i=0;i<count;i++)members[data.files[i].g].push(i);
  for(let group=0;group<groupCount;group++){
    const fileMembers=members[group].filter(index=>data.files[index].kind!=='method');
    for(let rank=0;rank<fileMembers.length;rank++){
      const index=fileMembers[rank],radius=(.45+1.8*Math.sqrt(rank/Math.max(1,fileMembers.length))),angle=rank*2.3999632297+random()*.2;
      x[index]=anchors[group].x+Math.cos(angle)*radius;y[index]=anchors[group].y+Math.sin(angle)*radius;
    }
    projectA[group]=config.a+(chemistry()-.5)*.01;projectH[group]=config.h+(chemistry()-.5)*.01;
    if(model==='gray' && chemistry()<.2){projectA[group]=.25;projectH[group]=.5;}
  }
  // Methods begin near their captured owner file; they remain free particles after initialization.
  const methodRandom=generator((options.seed||7321)+303);
  for(let i=0;i<count;i++)if(data.files[i].kind==='method'){
    const parent=data.files[i].parent;if(!Number.isInteger(parent)||parent<0||parent>=count)throw Error('Unknown owner file for method');
    const angle=methodRandom()*Math.PI*2,radius=.18+methodRandom()*.3;
    x[i]=x[parent]+Math.cos(angle)*radius;y[i]=y[parent]+Math.sin(angle)*radius;
  }
  for(let i=0;i<count;i++){
    a[i]=config.a+(chemistry()-.5)*.01;h[i]=config.h+(chemistry()-.5)*.01;
    if(model==='gray' && chemistry()<.12){a[i]=.25;h[i]=.5;}
  }
  for(let i=0;i<SIZE;i++){gridA[i]=config.a+(chemistry()-.5)*.01;gridH[i]=config.h+(chemistry()-.5)*.01;}
  if(model==='gray')for(const anchor of anchors)for(let dy=-2;dy<=2;dy++)for(let dx=-2;dx<=2;dx++){
    const xx=Math.round(anchor.x)+dx,yy=Math.round(anchor.y)+dy;if(xx>=0&&xx<W&&yy>=0&&yy<H){gridA[yy*W+xx]=.25;gridH[yy*W+xx]=.5;}
  }
  const groups=envelopes(data.files,x,y,groupCount),potential=new Float64Array(SIZE);
  let steps=0,guardCount=0,domainExpansions=0;

  /** Expand ahead of moving particles, remapping chemistry and pigment into the same bounded arrays. */
  function growField(){
    const next=expandedDomain(domain,x,y);if(!next)return false;
    remapGrid(gridA,W,H,domain,next,remapWork,config.a);
    remapGrid(gridH,W,H,domain,next,remapWork,config.h);
    for(const pigment of pigments)remapGrid(pigment,PIGMENT_W,PIGMENT_H,domain,next,pigmentRemap);
    Object.assign(domain,next);domainExpansions++;return true;
  }

  /**

   * Preserve physical decay to zero and count only real negative/overflow guard intervention.

   */
  function bounded(value){if(!Number.isFinite(value))throw Error('Non-finite reaction state');if(value<0||value>30)guardCount++;return Math.max(0,Math.min(30,value));}

  /**

   * Evolve both file and project states over actual dependency adjacency.

   */
  function graphStep(){
    for(let i=0;i<count;i++){
      const [ra,rh]=reaction(model,a[i],h[i]);nextA[i]=bounded(a[i]+config.dt*(ra+config.da*graphLaplacian(a,net,i)));nextH[i]=bounded(h[i]+config.dt*(rh+config.dh*graphLaplacian(h,net,i)));
    }
    [a,nextA]=[nextA,a];[h,nextH]=[nextH,h];
    previousProjectA.set(projectA);previousProjectH.set(projectH);
    const pa=previousProjectA,ph=previousProjectH;
    for(let i=0;i<groupCount;i++){
      const [ra,rh]=reaction(model,pa[i],ph[i]);projectA[i]=bounded(pa[i]+config.dt*(ra+config.da*graphLaplacian(pa,projectNet,i)));projectH[i]=bounded(ph[i]+config.dt*(rh+config.dh*graphLaplacian(ph,projectNet,i)));
    }
  }

  /**

   * Evolve the chosen kinetics on the shared plane, with weak degree-derived moving sources.

   */
  function spatialStep(){
    sourceA.fill(0);sourceH.fill(0);
    if(model!=='gray')for(let i=0;i<count;i++){const cell=gridCell(x[i],y[i],W,H,domain);sourceA[cell]+=.001*Math.log1p(incoming[i]);sourceH[cell]+=.001*Math.log1p(outgoing[i]);}
    const inverseDx2=((W-1)/(domain.maxX-domain.minX))**2,inverseDy2=((H-1)/(domain.maxY-domain.minY))**2;
    for(let yy=0;yy<H;yy++)for(let xx=0;xx<W;xx++){
      const i=yy*W+xx,left=yy*W+Math.max(0,xx-1),right=yy*W+Math.min(W-1,xx+1),up=Math.max(0,yy-1)*W+xx,down=Math.min(H-1,yy+1)*W+xx;
      const [ra,rh]=reaction(model,gridA[i],gridH[i]);
      nextGridA[i]=bounded(gridA[i]+config.dt*(ra+sourceA[i]+config.da*((gridA[left]+gridA[right]-2*gridA[i])*inverseDx2+(gridA[up]+gridA[down]-2*gridA[i])*inverseDy2)));
      nextGridH[i]=bounded(gridH[i]+config.dt*(rh+sourceH[i]+config.dh*((gridH[left]+gridH[right]-2*gridH[i])*inverseDx2+(gridH[up]+gridH[down]-2*gridH[i])*inverseDy2)));
    }
    [gridA,nextGridA]=[nextGridA,gridA];[gridH,nextGridH]=[nextGridH,gridH];
    for(let i=0;i<count;i++){a[i]=sample(gridA,x[i],y[i],domain);h[i]=sample(gridH,x[i],y[i],domain);}
    for(let g=0;g<groupCount;g++){let sumA=0,sumH=0;for(const i of members[g]){sumA+=a[i];sumH+=h[i];}projectA[g]=sumA/members[g].length;projectH[g]=sumH/members[g].length;}
  }

  /**

   * Assemble a continuous two-scale migration potential, shared by neighboring projects.

   */
  function updatePotential(){
    if(transport==='spatial'){
      for(let i=0;i<SIZE;i++)potential[i]=model==='gray'?Math.log(gridA[i]+.02):Math.log(gridA[i]+.05)-.7*Math.log(gridH[i]+.05);
      return;
    }
    sourceA.fill(0);sourceH.fill(0);
    for(let i=0;i<count;i++){const cell=gridCell(x[i],y[i],W,H,domain);sourceA[cell]+=.2+Math.log1p(a[i]);sourceH[cell]+=.2+Math.log1p(h[i]);}
    // Wide project sources and narrow file sources coexist on one shared plane.
    broadA.fill(0);broadH.fill(0);
    for(let g=0;g<groupCount;g++){const cell=gridCell(groups[g].cx,groups[g].cy,W,H,domain);broadA[cell]+=Math.log1p(projectA[g])*5;broadH[cell]+=Math.log1p(projectH[g])*5;}
    blur(sourceA,3,localA,blurWork);blur(sourceH,16,localH,blurWork);blur(broadA,12,outerA,blurWork);blur(broadH,30,outerH,blurWork);
    for(let i=0;i<SIZE;i++)potential[i]=Math.log(.04+localA[i]+outerA[i])-.8*Math.log(.04+localH[i]+outerH[i]);
  }

  /**

   * Emit identity pigment at moving nodes, then diffuse and decay each project's independent layer.

   */
  function updatePigments(){
    for(let g=0;g<groupCount;g++){
      const layer=pigments[g],normalization=Math.sqrt(Math.max(1,members[g].length));
      for(let cell=0;cell<layer.length;cell++)layer[cell]*=.88;
      for(const i of members[g]){
        const px=Math.max(0,Math.min(PIGMENT_W-1,(x[i]-domain.minX)/(domain.maxX-domain.minX)*(PIGMENT_W-1))),py=Math.max(0,Math.min(PIGMENT_H-1,(y[i]-domain.minY)/(domain.maxY-domain.minY)*(PIGMENT_H-1)));
        const left=Math.min(PIGMENT_W-2,Math.floor(px)),top=Math.min(PIGMENT_H-2,Math.floor(py)),fx=px-left,fy=py-top,index=top*PIGMENT_W+left;
        const emission=(.08+.18*Math.log1p(a[i])/(1+.1*h[i]))*2.8/normalization;
        layer[index]+=emission*(1-fx)*(1-fy);layer[index+1]+=emission*fx*(1-fy);layer[index+PIGMENT_W]+=emission*(1-fx)*fy;layer[index+PIGMENT_W+1]+=emission*fx*fy;
      }
      let current=layer,next=pigmentWork[g];
      for(let pass=0;pass<2;pass++){
        for(let row=0;row<PIGMENT_H;row++)for(let column=0;column<PIGMENT_W;column++){
          const cell=row*PIGMENT_W+column;
          next[cell]=(current[cell]*4+current[row*PIGMENT_W+Math.max(0,column-1)]+current[row*PIGMENT_W+Math.min(PIGMENT_W-1,column+1)]+current[Math.max(0,row-1)*PIGMENT_W+column]+current[Math.min(PIGMENT_H-1,row+1)*PIGMENT_W+column])/8;
        }
        [current,next]=[next,current];
      }
      // Two swaps return the updated values to the original, externally stable layer array.
    }
  }

  /**

   * Move free files using the field, soft graph/cohesion forces and cross-project pressure.

   */
  function move(){
    // A soft shoulder opens crowded nodes after the initial arrangement. Zero preserves old forces.
    const spreadStrength=separation*Math.min(1,steps/600)*.035,contactSquared=spreadStrength>0?1.44:.49;
    updateEnvelopes(groups,x,y);pressureX.fill(0);pressureY.fill(0);
    if(options.interactions!==false)for(let g=0;g<groupCount;g++)for(let other=0;other<g;other++){
      let dx=groups[g].cx-groups[other].cx,dy=groups[g].cy-groups[other].cy,distance=Math.hypot(dx,dy);
      if(distance<.01){const angle=(g+other)*2.39996;dx=Math.cos(angle)*.01;dy=Math.sin(angle)*.01;distance=.01;}
      const reach=Math.sqrt(groups[g].rx*groups[g].ry)+Math.sqrt(groups[other].rx*groups[other].ry);
      const force=Math.max(0,reach-distance)*.006/distance;
      pressureX[g]+=dx*force;pressureY[g]+=dy*force;pressureX[other]-=dx*force;pressureY[other]-=dy*force;
    }
    for(const bucket of buckets.values())bucket.length=0;
    buckets.clear();let usedBuckets=0;
    for(let i=0;i<count;i++){
      const key=Math.floor(x[i]/1.2)+','+Math.floor(y[i]/1.2);
      let bucket=buckets.get(key);
      if(!bucket){bucket=bucketPool[usedBuckets]||(bucketPool[usedBuckets]=[]);usedBuckets++;buckets.set(key,bucket);}
      bucket.push(i);
    }
    for(let i=0;i<count;i++){
      const g=data.files[i].g,group=groups[g];
      forceX[i]=.07*(sample(potential,x[i]+.5,y[i],domain)-sample(potential,x[i]-.5,y[i],domain))+.0018*(group.cx-x[i])+pressureX[g];
      forceY[i]=.07*(sample(potential,x[i],y[i]+.5,domain)-sample(potential,x[i],y[i]-.5,domain))+.0018*(group.cy-y[i])+pressureY[g];
      const bx=Math.floor(x[i]/1.2),by=Math.floor(y[i]/1.2);
      let nearbyCount=0,spreadX=0,spreadY=0;
      for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){
        const nearby=buckets.get((bx+dx)+','+(by+dy));if(!nearby)continue;
        // Dense central starts must not turn contact into N² work. Sample at most 64 neighbors
        // per cell deterministically; camera/frame timing cannot alter this numerical model.
        const stride=Math.max(1,Math.ceil(nearby.length/64));
        for(let k=i%stride;k<nearby.length;k+=stride){const j=nearby[k];if(j===i || (options.interactions===false && data.files[j].g!==g))continue;
          const px=x[i]-x[j],py=y[i]-y[j],squared=px*px+py*py;if(squared>=contactSquared||squared<=1e-14)continue;
          const distance=Math.sqrt(squared);
          if(squared<.49){const push=(.7-distance)*.11/distance;forceX[i]+=px*push;forceY[i]+=py*push;}
          if(spreadStrength){nearbyCount++;const push=(1.2-distance)*spreadStrength/distance;spreadX+=px*push;spreadY+=py*push;}}
      }
      // Isolated small islands keep their shape; the added force targets crowded neighborhoods.
      if(nearbyCount>=4){forceX[i]+=spreadX;forceY[i]+=spreadY;}
    }
    // Real graph edges add a weak, explicit affinity; they are not fabricated spatial neighbors.
    for(const [from,to,weight] of data.edges){const dx=x[to]-x[from],dy=y[to]-y[from],distance=Math.hypot(dx,dy);if(distance<2)continue;
      const strength=.001*Math.log1p(weight)*(distance-2)/Math.max(distance,1);
      forceX[from]+=dx*strength/Math.sqrt(Math.max(1,net.degree[from]));forceY[from]+=dy*strength/Math.sqrt(Math.max(1,net.degree[from]));
      forceX[to]-=dx*strength/Math.sqrt(Math.max(1,net.degree[to]));forceY[to]-=dy*strength/Math.sqrt(Math.max(1,net.degree[to]));}
    for(let i=0;i<count;i++){
      vx[i]=Math.max(-.12,Math.min(.12,vx[i]*.86+forceX[i]));vy[i]=Math.max(-.12,Math.min(.12,vy[i]*.86+forceY[i]));
      x[i]+=vx[i];y[i]+=vy[i];
    }
    updateEnvelopes(groups,x,y);
  }

  /**

   * Advance deterministic physical steps; camera and labels never affect the simulation.

   */
  function advance(amount){for(let i=0;i<amount;i++){const grew=growField();if(transport==='graph')graphStep();else spatialStep();if(grew||steps%4===0)updatePotential();move();steps++;if(steps%8===0)updatePigments();}}
  /**
   * Return current live arrays for rendering; callers must not mutate them.
   */
  function state(){return {x,y,a,h,vx,vy,groups,potential,pigments,pigmentWidth:PIGMENT_W,pigmentHeight:PIGMENT_H,domain,domainExpansions,bucketCount:buckets.size,bucketCapacity:bucketPool.length,steps,guardCount,wallBounces:0,model,transport,start,anchors};}
  growField();updatePotential();updatePigments();return {advance,state};
}

/**

 * Map a world displacement to the Poincare disk using the exponential map at its origin.

 */
function disk(x,y,scale=30){const radius=Math.hypot(x,y);if(radius<1e-12)return {x:0,y:0};const factor=Math.tanh(radius/scale)/radius;return {x:x*factor,y:y*factor};}
/**
 * Apply a Mobius translation sending a chosen disk focus to the origin.
 */
function mobius(point,focus){
  const nr=point.x-focus.x,ni=point.y-focus.y,dr=1-focus.x*point.x-focus.y*point.y,di=focus.y*point.x-focus.x*point.y,den=dr*dr+di*di;
  return {x:(nr*dr+ni*di)/den,y:(ni*dr-nr*di)/den};
}
/**
 * Project a world point for a Euclidean camera or an actual disk focus transformation.
 */
function project(x,y,camera){
  if(camera.plane==='hyperbolic'){
    const scale=30/camera.zoom,p=disk(x-40,y-26,scale),focus=disk(camera.x-40,camera.y-26,scale),q=mobius(p,focus),radius=Math.min(camera.width,camera.height)*.47;
    const step=.01,neighbor=mobius(disk(x-40+step,y-26,scale),focus);
    return {x:camera.width/2+q.x*radius,y:camera.height/2+q.y*radius,scale:Math.hypot(neighbor.x-q.x,neighbor.y-q.y)*radius/step};
  }
  const scale=Math.min(camera.width/86,camera.height/58)*camera.zoom;
  return {x:camera.width/2+(x-camera.x)*scale,y:camera.height/2+(y-camera.y)*scale,scale};
}
/**
 * Invert the camera for field resampling; pixels outside the hyperbolic disk return null.
 */
function unproject(x,y,camera){
  if(camera.plane!=='hyperbolic'){const scale=Math.min(camera.width/86,camera.height/58)*camera.zoom;return {x:camera.x+(x-camera.width/2)/scale,y:camera.y+(y-camera.height/2)/scale};}
  const radius=Math.min(camera.width,camera.height)*.47,q={x:(x-camera.width/2)/radius,y:(y-camera.height/2)/radius};
  if(Math.hypot(q.x,q.y)>=1)return null;const scale=30/camera.zoom,focus=disk(camera.x-40,camera.y-26,scale),p=mobius(q,{x:-focus.x,y:-focus.y}),length=Math.hypot(p.x,p.y);
  if(length<1e-12)return {x:40,y:26};const factor=scale*Math.atanh(Math.min(length,1-1e-12))/length;return {x:40+p.x*factor,y:26+p.y*factor};
}

export {W,H,SIZE,MODELS,reaction,network,graphLaplacian,startAnchors,envelopes,reflectAxis,create,sample,disk,mobius,project,unproject};
