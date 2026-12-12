/** Fixed-storage grids over an expanding world; world coordinates have no particle walls. */
export const INITIAL_DOMAIN=Object.freeze({minX:0,minY:0,maxX:79,maxY:51});

/** Read a bilinear world sample. Outside values are explicit; omitted values extend the edge. */
export function sampleGrid(field,width,height,x,y,domain=INITIAL_DOMAIN,outside){
  if(outside!==undefined&&(x<domain.minX||x>domain.maxX||y<domain.minY||y>domain.maxY))return outside;
  const gx=Math.max(0,Math.min(width-1,(x-domain.minX)/(domain.maxX-domain.minX)*(width-1)));
  const gy=Math.max(0,Math.min(height-1,(y-domain.minY)/(domain.maxY-domain.minY)*(height-1)));
  const left=Math.min(width-2,Math.floor(gx)),top=Math.min(height-2,Math.floor(gy)),fx=gx-left,fy=gy-top,i=top*width+left;
  return field[i]*(1-fx)*(1-fy)+field[i+1]*fx*(1-fy)+field[i+width]*(1-fx)*fy+field[i+width+1]*fx*fy;
}

/** Map a world emission to a valid nearest grid cell, independently of the domain's origin. */
export function gridCell(x,y,width,height,domain){
  const column=Math.max(0,Math.min(width-1,Math.round((x-domain.minX)/(domain.maxX-domain.minX)*(width-1))));
  const row=Math.max(0,Math.min(height-1,Math.round((y-domain.minY)/(domain.maxY-domain.minY)*(height-1))));
  return row*width+column;
}

/** Grow only when particles enter the outer margin. No shrinking, coordinate clipping or camera input. */
export function expandedDomain(domain,x,y){
  let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
  for(let i=0;i<x.length;i++){minX=Math.min(minX,x[i]);maxX=Math.max(maxX,x[i]);minY=Math.min(minY,y[i]);maxY=Math.max(maxY,y[i]);}
  const width=domain.maxX-domain.minX,height=domain.maxY-domain.minY,marginX=width*.12,marginY=height*.12;
  if(minX>=domain.minX+marginX&&maxX<=domain.maxX-marginX&&minY>=domain.minY+marginY&&maxY<=domain.maxY-marginY)return null;
  return {minX:Math.min(domain.minX,minX-width*.25),maxX:Math.max(domain.maxX,maxX+width*.25),
    minY:Math.min(domain.minY,minY-height*.25),maxY:Math.max(domain.maxY,maxY+height*.25)};
}

/** Resample into caller-owned scratch, then replace the same stable grid buffer in place. */
export function remapGrid(field,width,height,from,to,scratch,outside=0){
  for(let row=0;row<height;row++)for(let column=0;column<width;column++){
    const x=to.minX+column/(width-1)*(to.maxX-to.minX),y=to.minY+row/(height-1)*(to.maxY-to.minY);
    scratch[row*width+column]=sampleGrid(field,width,height,x,y,from,outside);
  }
  field.set(scratch);
}

/** Fade the numerical grid fringe to transparent, so it never appears as a rectangular canvas edge. */
export function fieldFade(x,y,domain){
  const dx=Math.min(x-domain.minX,domain.maxX-x)/(domain.maxX-domain.minX);
  const dy=Math.min(y-domain.minY,domain.maxY-y)/(domain.maxY-domain.minY);
  const t=Math.max(0,Math.min(1,Math.min(dx,dy)/.12));
  return t*t*(3-2*t);
}
