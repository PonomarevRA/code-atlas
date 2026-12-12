/** Bound file detail work to the actual camera sector, independently of the moving pattern. */
export const DETAIL_SCALE = 38;
export const VISIBLE_FILE_LIMIT = 12;

/**
 * Project world coordinates through the flat focus camera, retaining its local pixel scale.
 * camera uses world x/y, zoom, width and height in CSS pixels; the world has no finite frame.
 */
export function projectPoint(x,y,camera){
  const scale=Math.min(camera.width/86,camera.height/58)*camera.zoom;
  return {x:camera.width/2+(x-camera.x)*scale,y:camera.height/2+(y-camera.y)*scale,scale};
}

/** Fit the actual moving particles, including coordinates beyond the original starting area. */
export function fitCamera(camera,state){
  let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
  for(let i=0;i<state.x.length;i++){minX=Math.min(minX,state.x[i]);maxX=Math.max(maxX,state.x[i]);minY=Math.min(minY,state.y[i]);maxY=Math.max(maxY,state.y[i]);}
  if(!state.x.length){camera.x=40;camera.y=26;camera.zoom=1;return;}
  camera.x=(minX+maxX)/2;camera.y=(minY+maxY)/2;
  const base=Math.min(camera.width/86,camera.height/58),width=Math.max(12,maxX-minX+8),height=Math.max(12,maxY-minY+8);
  camera.zoom=Math.min(1,camera.width/(width*base),camera.height/(height*base));
}

/** Return only visible file indices, nearest first, with an optional visible selected-file priority. */
export function visibleFiles(state,camera,selected=-1,limit=VISIBLE_FILE_LIMIT){
  const center=projectPoint(camera.x,camera.y,camera);
  if(center.scale<DETAIL_SCALE)return {indices:[],total:0,close:false};
  const candidates=[];
  const clip=camera.clip||{left:0,top:0,right:camera.width,bottom:camera.height};
  for(let i=0;i<state.x.length;i++){
    const p=projectPoint(state.x[i],state.y[i],camera);
    if(p.x<clip.left||p.y<clip.top||p.x>clip.right||p.y>clip.bottom)continue;
    candidates.push({index:i,distance:i===selected?-1:(p.x-camera.width/2)**2+(p.y-camera.height/2)**2});
  }
  candidates.sort((a,b)=>a.distance-b.distance||a.index-b.index);
  return {indices:candidates.slice(0,limit).map(row=>row.index),total:candidates.length,close:true};
}

/** Place a captured symbol near its file without inventing a new source identifier or graph edge. */
export function symbolPosition(node,filePoint,rank){
  let hash=2166136261;for(const char of node.id)hash=Math.imul(hash^char.charCodeAt(0),16777619)>>>0;
  const angle=(hash%10000)/10000*Math.PI*2,radius=.4+Math.sqrt(rank+1)*.22;
  return {x:filePoint.x+Math.cos(angle)*radius,y:filePoint.y+Math.sin(angle)*radius};
}
