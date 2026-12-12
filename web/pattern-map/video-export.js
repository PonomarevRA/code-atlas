/** Select only codecs the current recorder actually advertises; never rename WebM to MP4. */
export function videoFormat(Recorder=globalThis.MediaRecorder){
  if(!Recorder)return null;
  for(const [mime,extension] of [['video/mp4;codecs=avc1.42001E','mp4'],['video/mp4','mp4'],['video/webm;codecs=vp9','webm'],['video/webm;codecs=vp8','webm'],['video/webm','webm']]){
    if(Recorder.isTypeSupported(mime))return {mime,extension};
  }
  return null;
}

/** Wait for real recording time while promptly releasing cancellation listeners. */
function delay(milliseconds,signal){
  return new Promise((resolve,reject)=>{
    const abort=()=>{clearTimeout(timer);signal?.removeEventListener('abort',abort);reject(new DOMException('Запись отменена','AbortError'));};
    const timer=setTimeout(()=>{signal?.removeEventListener('abort',abort);resolve();},milliseconds);
    signal?.addEventListener('abort',abort,{once:true});if(signal?.aborted)abort();
  });
}

/**
 * Record bounded Canvas construction in real time. The caller renders an isolated replay;
 * the recorder owns tracks/chunks only and never retains individual pixel frames.
 * Slow rendering extends duration; timestamps are real capture time, not offline encoding.
 */
export async function recordCanvas(canvas,{render,seconds=12,fps=30,signal,progress=()=>{},maxBytes=80*1024*1024}={}){
  const format=videoFormat();
  if(!format||!canvas.captureStream)throw Error('Запись видео недоступна в этом браузере.');
  if(!Number.isFinite(seconds)||seconds<1||seconds>60||!Number.isInteger(fps)||fps<1||fps>60)throw RangeError('Длительность: 1–60 секунд; частота: 1–60 кадров/с.');
  const stream=canvas.captureStream(0),track=stream.getVideoTracks()[0],chunks=[];
  let recorder,bytes=0,failure=null,stop,fail;
  const finished=new Promise((resolve,reject)=>{stop=resolve;fail=reject;});
  // Error events may arrive during render; retain their rejection until the main flow observes it.
  finished.catch(()=>{});
  const abort=()=>{if(recorder?.state==='recording')recorder.stop();};
  try{
    if(!track?.requestFrame)throw Error('Покадровый захват Canvas недоступен в этом браузере.');
    recorder=new MediaRecorder(stream,{mimeType:format.mime,videoBitsPerSecond:6_000_000});
    recorder.ondataavailable=event=>{if(event.data.size){bytes+=event.data.size;if(bytes>maxBytes){failure=Error('Видео превысило лимит 80 МиБ. Уменьшите длительность.');abort();}else chunks.push(event.data);}};
    recorder.onerror=event=>{failure=event.error||Error('Ошибка видеокодека');fail(failure);};
    recorder.onstop=()=>stop();signal?.addEventListener('abort',abort,{once:true});
    if(signal?.aborted)throw new DOMException('Запись отменена','AbortError');
    recorder.start(250);
    const frames=Math.ceil(seconds*fps),started=performance.now();
    for(let index=0;index<frames;index++){
      if(signal?.aborted)throw new DOMException('Запись отменена','AbortError');
      if(failure)throw failure;
      await render(index,frames);track.requestFrame();progress((index+1)/frames);
      await delay(Math.max(0,started+(index+1)*1000/fps-performance.now()),signal);
    }
    if(recorder.state==='recording')recorder.stop();await finished;
    if(failure)throw failure;
    if(signal?.aborted)throw new DOMException('Запись отменена','AbortError');
    const blob=new Blob(chunks,{type:format.mime});if(!blob.size)throw Error('Кодек вернул пустой файл.');
    return {blob,...format,frames,elapsedSeconds:(performance.now()-started)/1000};
  }finally{
    signal?.removeEventListener('abort',abort);if(recorder?.state==='recording')recorder.stop();
    for(const item of stream.getTracks())item.stop();chunks.length=0;
  }
}

/** Download a user-requested video; release the temporary object URL after dispatch. */
export function downloadVideo(video,basename='turing-construction'){
  const url=URL.createObjectURL(video.blob),anchor=document.createElement('a');anchor.href=url;anchor.download=basename+'-'+new Date().toISOString().replace(/[:.]/g,'-')+'.'+video.extension;
  document.body.append(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);
}
