import {recordCanvas,downloadVideo,videoFormat} from './video-export.js';
import {PatternTimeline} from './timeline.js';
import {PatternRenderer} from './renderer.js';
import {fitCamera} from './viewport.js';

/** Mount one bounded independent replay; the live timeline and camera are never reset or copied into physics. */
export function bindPatternVideo({root,scene,renderer,options,busy}){
  const get=id=>root.querySelector('#pattern-'+id),button=get('video'),cancel=get('video-cancel'),status=get('video-status');
  let active=null,disposed=false;
  const format=videoFormat();button.disabled=!format;
  status.textContent=format?`720p · 30 кадров/с · ${format.extension.toUpperCase()} · запись в реальном времени.`:'Запись видео недоступна в этом браузере.';
  /** Own every temporary resource and restore disabled states after success, failure or cancel. */
  async function start(){
    if(active)return;
    if(!get('video-seconds').reportValidity()||!get('video-step').reportValidity())return;
    const seconds=Number(get('video-seconds').value),end=Number(get('video-step').value);
    if(!Number.isInteger(end)||end<1||end>20000)return;
    active=new AbortController();const signal=active.signal,controls=[...root.querySelectorAll('.pattern-settings-body button,.pattern-settings-body input,.pattern-settings-body select')];
    const previous=controls.map(control=>control.disabled);for(const control of controls)control.disabled=control!==cancel;
    cancel.hidden=false;busy(true);const replay=new PatternTimeline(scene,options());
    const canvas=document.createElement('canvas'),output=new PatternRenderer(canvas,{size:{width:1280,height:720},opaque:true});
    output.fontSize=getComputedStyle(renderer.canvas).fontSize;
    output.colors=renderer.colors.map(color=>[...color]);output.background=[...renderer.background];output.foreground=[...renderer.foreground];
    try{
      const video=await recordCanvas(canvas,{seconds,signal,progress:value=>{status.textContent=`Запись: ${Math.round(value*100)}% · до шага ${end}.`;},
        async render(index,frames){
          const step=Math.round(end*index/(frames-1));replay.seek(step,'exact');
          while(replay.job){if(signal.aborted)throw new DOMException('Отменено','AbortError');replay.tick({budget:8});if(replay.job)await new Promise(resolve=>setTimeout(resolve,0));}
          fitCamera(output.camera,replay.view);output.draw(scene,replay.view,{field:get('field').checked,links:get('links').checked});
        }});
      downloadVideo(video);status.textContent=`Готово: ${video.extension.toUpperCase()} · ${(video.blob.size/1048576).toFixed(1)} МиБ · ${video.elapsedSeconds.toFixed(1)} с.`;
    }catch(error){status.textContent=error.name==='AbortError'?'Запись отменена.':error.message;}
    finally{active=null;cancel.hidden=true;for(let i=0;i<controls.length;i++)controls[i].disabled=previous[i];if(!disposed)busy(false);}
  }
  button.addEventListener('click',start);const stop=()=>active?.abort();cancel.addEventListener('click',stop);
  return ()=>{disposed=true;stop();button.removeEventListener('click',start);cancel.removeEventListener('click',stop);};
}
