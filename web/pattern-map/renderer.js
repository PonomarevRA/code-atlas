import {routeEdge,localRoutingRegions} from '../edge-routing.js';
import {palette,pixel} from './palette.js';
import {INITIAL_DOMAIN,sampleGrid,fieldFade} from './field.js';
import {projectPoint,symbolPosition} from './viewport.js';
import {edgeRole,planEdges} from './highlight.js';

const MAX_DRAW_EDGES=4000;

/** Canvas renderer for cheap overview atoms and only the currently loaded visible-sector symbols. */
export class PatternRenderer {
  /** Canvas is host-owned; source strings are only drawn as text, never inserted as HTML. */
  constructor(canvas,{size=null,opaque=false}={}){
    this.fixedSize=size;this.opaque=opaque;
    this.canvas=canvas;this.ctx=canvas.getContext('2d');this.camera={x:40,y:26,zoom:1,width:800,height:600};this.points=[];this.hits=[];
    this.heat=document.createElement('canvas');this.heat.width=96;this.heat.height=64;this.heatCtx=this.heat.getContext('2d');
  }
  /** Resolve host theme tokens before passing colors to Canvas2D; no independent light/dark palette. */
  theme(groups){
    const resolve=name=>{const probe=document.createElement('span');probe.style.color=`var(${name})`;this.canvas.parentElement.append(probe);const color=getComputedStyle(probe).color;probe.remove();const c=document.createElement('canvas');c.width=c.height=1;const x=c.getContext('2d');x.fillStyle=color;x.fillRect(0,0,1,1);return Array.from(x.getImageData(0,0,1,1).data).slice(0,3);};
    this.background=resolve('--atlas-surfaceAlt');this.foreground=resolve('--atlas-text');this.colors=palette(groups,this.background,resolve('--atlas-accent'));
  }
  /** Resize raster storage only on an actual CSS-size/DPR change. */
  resize(){const r=this.fixedSize||this.canvas.getBoundingClientRect(),dpr=this.fixedSize?1:Math.min(devicePixelRatio||1,2);this.camera.width=Math.max(1,r.width);this.camera.height=Math.max(1,r.height);const w=Math.round(r.width*dpr),h=Math.round(r.height*dpr);if(this.canvas.width!==w||this.canvas.height!==h){this.canvas.width=w;this.canvas.height=h;}this.ctx.setTransform(dpr,0,0,dpr,0,0);}
  /** Resample only the viewport; fade the distant grid fringe instead of drawing a finite field rectangle. */
  field(state,highlight){
    const width=this.heat.width,height=this.heat.height,image=this.heatCtx.createImageData(width,height),domain=state.domain||INITIAL_DOMAIN;
    const scale=projectPoint(this.camera.x,this.camera.y,this.camera).scale;
    if(this.fieldSamples?.length!==state.pigments.length)this.fieldSamples=state.pigments.map(()=>new Float32Array(1));
    let mean=0;for(const value of state.potential)mean+=value;mean/=state.potential.length;
    for(let row=0;row<height;row++)for(let column=0;column<width;column++){
      const x=this.camera.x+(column/(width-1)-.5)*this.camera.width/scale,y=this.camera.y+(row/(height-1)-.5)*this.camera.height/scale;
      const fade=fieldFade(x,y,domain);if(!fade)continue;
      for(let g=0;g<state.pigments.length;g++)this.fieldSamples[g][0]=sampleGrid(state.pigments[g],state.pigmentWidth,state.pigmentHeight,x,y,domain,0);
      const color=pixel(this.fieldSamples,0,this.colors,sampleGrid(state.potential,80,52,x,y,domain,0)-mean);color[3]=Math.round(color[3]*fade);image.data.set(color,(row*width+column)*4);
    }
    this.heatCtx.putImageData(image,0,0);this.ctx.globalAlpha=highlight ? .3 : 1;
    this.ctx.drawImage(this.heat,0,0,this.camera.width,this.camera.height);this.ctx.globalAlpha=1;
  }
  /** Add only local soft focus around selected files; project boundaries are never outlined. */
  glow(data,state,highlight){
    if(!highlight)return;
    const ctx=this.ctx;
    for(const index of highlight.members){
      const p=this.points[index],radius=Math.max(8,Math.min(28,p.scale*.55));
      if(p.x<-radius||p.y<-radius||p.x>this.camera.width+radius||p.y>this.camera.height+radius)continue;
      const gradient=ctx.createRadialGradient(p.x,p.y,0,p.x,p.y,radius),group=data.files[index].g;
      gradient.addColorStop(0,this.color(group,.12));gradient.addColorStop(1,this.color(group,0));
      ctx.fillStyle=gradient;ctx.fillRect(p.x-radius,p.y-radius,radius*2,radius*2);
    }
  }
  /** Draw overview paths through the existing Atlas router, with transparent project gateway geometry. */
  edges(data,state,highlight){
    const boxes=state.groups.map((g,index)=>{const p=projectPoint(g.cx,g.cy,this.camera),s=p.scale;return{id:data.groups[index].id,cx:p.x,cy:p.y,x:p.x-g.rx*s,y:p.y-g.ry*s,width:g.rx*s*2,height:g.ry*s*2,rx:g.rx*s,ry:g.ry*s};});
    const regions=localRoutingRegions(this.points,boxes),ctx=this.ctx,bounds={minX:-this.camera.width,maxX:this.camera.width*2,minY:-this.camera.height,maxY:this.camera.height*2};
    const plan=planEdges(data.edges,highlight,MAX_DRAW_EDGES);this.drawnEdges=plan.indices.length;
    this.canvas.dataset.drawnSelectedEdges=String(plan.selected);this.canvas.dataset.totalSelectedEdges=String(plan.totalSelected);
    for(const i of plan.indices){
      const [a,b]=data.edges[i];
      const from=this.points[a],to=this.points[b],g=data.files[a].g,role=edgeRole(data.edges[i],highlight);
      const curve=routeEdge(from,to,{key:from.id+'>'+to.id,bounds,sourceContainer:boxes[g],targetContainer:boxes[data.files[b].g],sourceRegion:regions.get(from.id),targetRegion:regions.get(to.id),bundled:true,monotone:true});
      let opacity=.2;
      if(highlight){opacity=.025;if(role===1)opacity=.16;if(role===2)opacity=.72;}
      ctx.strokeStyle=this.color(g,opacity);ctx.lineWidth=role===2?1.1:.65;ctx.stroke(new Path2D(curve));
    }
  }
  /** Format the theme-derived source-project hue without changing its identity on selection. */
  color(group,alpha=1){return `rgba(${this.colors[group].join(',')},${alpha})`;}
  /** Draw free file nodes, bounded sector symbols and nonoverlapping project/file labels. */
  draw(data,state,{field=true,links=true,pages=[],highlight=null,selectedFile=-1,selectedNode=null}={}){
    this.resize();const ctx=this.ctx,{width,height}=this.camera;if(!this.colors)this.theme(data.groups);if(this.opaque){ctx.fillStyle=`rgb(${this.background.join(',')})`;ctx.fillRect(0,0,width,height);}else ctx.clearRect(0,0,width,height);if(field)this.field(state,highlight);
    this.points=data.files.map((file,i)=>({...projectPoint(state.x[i],state.y[i],this.camera),id:file.id,codeProjectId:data.groups[file.g].id,r:2}));this.hits=[];this.labelHits=[];
    if(field)this.glow(data,state,highlight);
    if(links)this.edges(data,state,highlight);
    else{this.canvas.dataset.drawnSelectedEdges='0';this.canvas.dataset.totalSelectedEdges='0';}
    for(let i=0;i<this.points.length;i++){
      const p=this.points[i];if(p.x<-8||p.y<-8||p.x>width+8||p.y>height+8)continue;
      const active=highlight?.members.has(i),radius=Math.max(1.5,Math.min(6,p.scale*.15))*(i===selectedFile?1.3:1);
      ctx.fillStyle=this.color(data.files[i].g,highlight&&!active ? .18 : .95);ctx.beginPath();ctx.arc(p.x,p.y,radius,0,Math.PI*2);ctx.fill();
      if(active){ctx.strokeStyle=this.color(data.files[i].g,.85);ctx.lineWidth=.8;ctx.beginPath();ctx.arc(p.x,p.y,radius+1.5,0,Math.PI*2);ctx.stroke();}
      this.hits.push({x:p.x,y:p.y,fileIndex:i,r:Math.max(radius,7)});
    }
    const fontSize=this.fontSize||getComputedStyle(this.canvas).fontSize||'12px';
    ctx.font=`400 ${fontSize} system-ui`;ctx.textBaseline='middle';const occupied=[];
    const label=(text,x,y)=>this.label(text,x,y,parseFloat(fontSize)+6,occupied);
    for(let g=0;g<data.groups.length;g++){
      const p=projectPoint(state.groups[g].cx,state.groups[g].cy,this.camera),box=label(data.groups[g].label.replace(/^HistoricPortfolioCalculation\./,''),p.x,p.y-18);
      if(box)this.labelHits.push({...box,projectIndex:g});
    }
    const indices=new Map(data.files.map((file,i)=>[file.id,i]));
    for(const page of pages){
      const fileIndex=indices.get(page.id);if(fileIndex===undefined)continue;const p=this.points[fileIndex],g=data.files[fileIndex].g,muted=highlight&&!highlight.members.has(fileIndex);if(!muted)label(page.label,p.x,p.y-15);
      for(let rank=0;rank<page.nodes.length;rank++){
        const node=page.nodes[rank],world=symbolPosition(node,{x:state.x[fileIndex],y:state.y[fileIndex]},rank),q=projectPoint(world.x,world.y,this.camera);
        if(q.x<0||q.y<0||q.x>width||q.y>height)continue;
        const membershipOpacity=muted ? .07 : (highlight ? .6 : .3);
        ctx.strokeStyle=this.color(g,membershipOpacity);ctx.setLineDash([2,3]);ctx.beginPath();ctx.moveTo(p.x,p.y);ctx.lineTo(q.x,q.y);ctx.stroke();ctx.setLineDash([]);
        const r=node.id===selectedNode?5:3;ctx.fillStyle=this.color(g,muted ? .15 : 1);ctx.beginPath();ctx.moveTo(q.x,q.y-r);ctx.lineTo(q.x+r,q.y);ctx.lineTo(q.x,q.y+r);ctx.lineTo(q.x-r,q.y);ctx.closePath();ctx.fill();
        this.hits.unshift({x:q.x,y:q.y,r:7,fileIndex,node});if(!muted&&(this.camera.zoom>=7||node.id===selectedNode))label(String(node.label||node.id).slice(0,70),q.x,q.y-12);
      }
    }
    this.canvas.dataset.displayStep=String(state.steps);this.canvas.dataset.points=String(data.files.length);this.canvas.dataset.loadedSymbols=String(pages.reduce((sum,page)=>sum+page.nodes.length,0));this.canvas.dataset.drawnEdges=links?String(this.drawnEdges):'0';
    this.canvas.dataset.highlightMode=highlight?.mode||'';this.canvas.dataset.highlightCount=String(highlight?.members.size||0);this.canvas.dataset.highlightStep=String(highlight?.step??'');
    this.canvas.dataset.highlightSymbols=String(pages.reduce((sum,page)=>sum+(highlight?.members.has(indices.get(page.id))?page.nodes.length:0),0));
    this.canvas.dataset.fieldDomain=JSON.stringify(state.domain||INITIAL_DOMAIN);
  }
  /** Place a plain-text label only if its measured box fits and does not cover an earlier label. */
  label(text,x,y,height,occupied){
    const ctx=this.ctx,width=ctx.measureText(text).width+8,box={x:x-width/2,y:y-height/2,w:width,h:height};
    if(box.x<0||box.y<0||box.x+width>this.camera.width||box.y+height>this.camera.height)return;
    for(const other of occupied)if(box.x<other.x+other.w&&box.x+width>other.x&&box.y<other.y+other.h&&box.y+height>other.y)return;
    occupied.push(box);ctx.fillStyle=`rgba(${this.background.join(',')},.92)`;ctx.fillRect(box.x,box.y,width,height);
    ctx.fillStyle=`rgb(${this.foreground.join(',')})`;ctx.textAlign='center';ctx.fillText(text,x,y);
    return box;
  }
  /** Resolve a pointer to an actually rendered hit target; symbols take priority over their file. */
  hit(x,y){
    for(const box of this.labelHits||[])if(x>=box.x&&x<=box.x+box.w&&y>=box.y&&y<=box.y+box.h)return {projectIndex:box.projectIndex};
    let best=null,distance=Infinity;for(const target of this.hits){const d=Math.hypot(x-target.x,y-target.y);if(d<=target.r&&d<distance){best=target;distance=d;}}return best;
  }
}
