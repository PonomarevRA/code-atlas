import {projectPoint} from './viewport.js';

/**
 * Bind camera gestures to this canvas only. Changes report CSS-pixel pointer positions;
 * the camera itself retains world coordinates. Disposal releases listeners and capture state.
 */
export function bindPatternNavigation(canvas,{camera,ready,changed,hover,select,enter,zoom,fit}){
  const lifetime=new AbortController();
  let pointer=null;
  const listen=(event,handler,options={})=>canvas.addEventListener(event,handler,{...options,signal:lifetime.signal});

  /** Translate client coordinates into the actual canvas viewport, without global page offsets. */
  function point(event){const rect=canvas.getBoundingClientRect();return {x:event.clientX-rect.left,y:event.clientY-rect.top};}

  /** Zoom around the pointer while leaving browser/page scrolling available outside the map. */
  function wheel(event){
    if(!ready())return;
    event.preventDefault();
    const local=point(event),delta=Math.max(-150,Math.min(150,event.deltaY));
    zoom(Math.exp(-delta*.003),local.x,local.y);
  }

  /** Capture one primary pointer; a second finger cannot replace an active pan. */
  function down(event){
    if(!ready()||event.button!==0||pointer)return;
    canvas.focus({preventScroll:true});canvas.setPointerCapture(event.pointerId);
    pointer={id:event.pointerId,x:event.clientX,y:event.clientY,startX:event.clientX,startY:event.clientY,moved:false};
  }

  /** Convert pan displacement to world units; hover uses only the renderer's current hit targets. */
  function move(event){
    if(!ready())return;
    if(pointer?.id!==event.pointerId){hover(point(event));return;}
    const scale=projectPoint(camera.x,camera.y,camera).scale;
    camera.x-=(event.clientX-pointer.x)/scale;camera.y-=(event.clientY-pointer.y)/scale;
    pointer.moved ||= Math.hypot(event.clientX-pointer.startX,event.clientY-pointer.startY)>4;
    pointer.x=event.clientX;pointer.y=event.clientY;changed();
  }

  /** A click selects; a completed pan never opens a file or symbol accidentally. */
  function up(event){
    if(pointer?.id!==event.pointerId)return;
    const click=!pointer.moved;pointer=null;
    if(click)select(point(event));
  }

  /** Keep browser modifier shortcuts intact and provide alternatives to wheel/drag interaction. */
  function key(event){
    if(!ready()||event.altKey||event.ctrlKey||event.metaKey)return;
    if(event.key==='Escape'){event.preventDefault();hover(null);return;}
    const direction={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[event.key];
    if(direction){
      event.preventDefault();
      const distance=(event.shiftKey?240:80)/projectPoint(camera.x,camera.y,camera).scale;
      camera.x+=direction[0]*distance;camera.y+=direction[1]*distance;changed();return;
    }
    if(!['+','=','-','Home','Enter'].includes(event.key))return;
    event.preventDefault();
    if(event.key==='Home')fit();
    else if(event.key==='Enter')enter();
    else zoom(event.key==='-'?1/1.5:1.5);
  }

  listen('wheel',wheel,{passive:false});listen('pointerdown',down);listen('pointermove',move);listen('pointerup',up);
  listen('pointercancel',()=>{pointer=null;});listen('lostpointercapture',()=>{pointer=null;});
  listen('pointerleave',()=>{if(!pointer)hover(null);});listen('keydown',key);
  return ()=>{pointer=null;lifetime.abort();};
}
