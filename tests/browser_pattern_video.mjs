/** Real page + real scene/sector APIs in an isolated Chromium profile. Start pattern_map_fixture.py first. */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {spawn,execFileSync} from 'node:child_process';

const base=process.env.ATLAS_PATTERN_TEST_URL||'http://127.0.0.1:18432';
const output=path.resolve('outputs/pattern-video-20261118/browser');
const profile=await fs.mkdtemp(path.join(os.tmpdir(),'atlas-pattern-chromium-'));
const binary=process.env.CHROMIUM_PATH||path.join(os.homedir(),'Library/Caches/ms-playwright/chromium_headless_shell-1243/chrome-headless-shell-mac-arm64/chrome-headless-shell');
await fs.mkdir(output,{recursive:true});
const child=spawn(binary,['--remote-debugging-port=0','--no-first-run','--disable-gpu','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
const errors=[],requests=[],report={checks:[],layouts:[],readerLayouts:[],colors:[],output};
let socket,session,sequence=0;const pending=new Map();

/** Send a CDP command scoped to this owned browser, surfacing transport errors. */
function send(method,params={},sessionId=session){return new Promise((resolve,reject)=>{const id=++sequence;pending.set(id,{resolve,reject});socket.send(JSON.stringify({id,method,params,sessionId}));});}
/** Evaluate only in our fixture page; never in the user's native window or browser session. */
async function evaluate(expression){const value=await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});if(value.exceptionDetails)throw Error(JSON.stringify(value.exceptionDetails));return value.result.value;}
/** Poll a semantic outcome with a finite deadline. */
async function until(expression,timeout=15000){const start=Date.now();while(!await evaluate(expression)){if(Date.now()-start>timeout)throw Error('Timeout: '+expression);await new Promise(resolve=>setTimeout(resolve,50));}}
/** Record a measured result while retaining assertions in the test. */
function pass(name,value=true){report.checks.push({name,value});}
/** Capture actual pixels for visual review of the same tested revision. */
async function screenshot(name){await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');const result=await send('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});await fs.writeFile(path.join(output,name+'.png'),Buffer.from(result.data,'base64'));}

try{
  const endpoint=await new Promise((resolve,reject)=>{let text='';const timer=setTimeout(()=>reject(Error('Browser startup: '+text.slice(-500))),15000);child.stderr.on('data',part=>{text+=part;const match=text.match(/DevTools listening on (ws:\/\/\S+)/);if(match){clearTimeout(timer);resolve(match[1]);}});child.once('error',reject);});
  socket=new WebSocket(endpoint);await new Promise((resolve,reject)=>{socket.addEventListener('open',resolve,{once:true});socket.addEventListener('error',reject,{once:true});});
  socket.addEventListener('message',event=>{const m=JSON.parse(event.data);if(m.id){const p=pending.get(m.id);pending.delete(m.id);if(m.error)p.reject(Error(JSON.stringify(m.error)));else p.resolve(m.result);}if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails);if(m.method==='Network.requestWillBeSent')requests.push({url:m.params.request.url,body:m.params.request.postData});});
  const created=await send('Target.createTarget',{url:'about:blank'},undefined);session=(await send('Target.attachToTarget',{targetId:created.targetId,flatten:true},undefined)).sessionId;
  await send('Page.enable');await send('Runtime.enable');await send('Network.enable');
  await send('Emulation.setDeviceMetricsOverride',{width:1440,height:1000,deviceScaleFactor:1,mobile:false});
  await send('Page.navigate',{url:base+'/patterns.html?repo=fixture&snapshot=fixture-rev&name=Fixture'});
  await until('document.getElementById("pattern-video")?.disabled===false');
  await evaluate('document.getElementById("pattern-play").click()');
  const oldStep=await evaluate('document.getElementById("pattern-canvas").dataset.displayStep');
  await send('Browser.setDownloadBehavior',{behavior:'allow',downloadPath:output},undefined);
  await evaluate(`window.testTracks=[];const original=HTMLCanvasElement.prototype.captureStream;HTMLCanvasElement.prototype.captureStream=function(...args){const stream=original.apply(this,args);window.testTracks.push(...stream.getTracks());return stream;};document.getElementById('pattern-video-seconds').value=1;document.getElementById('pattern-video-step').value=30;document.getElementById('pattern-video').click()`);
  await until('document.getElementById("pattern-video-status").textContent.startsWith("Готово")',45000);
  assert.equal(await evaluate('document.getElementById("pattern-canvas").dataset.displayStep'),oldStep);
  assert.ok(await evaluate('window.testTracks.every(track=>track.readyState==="ended")'));
  assert.equal(await evaluate('document.getElementById("pattern-video").disabled'),false);pass('isolated export restores timeline and stops all tracks');
  let names=[];for(let i=0;i<60;i++){names=(await fs.readdir(output)).filter(name=>/\.(mp4|webm)$/.test(name));if(names.length)break;await new Promise(resolve=>setTimeout(resolve,100));}
  assert.ok(names.length,'download must produce a real media file');
  const video=path.join(output,names[0]);
  report.video=JSON.parse(execFileSync('ffprobe',['-v','error','-show_entries','stream=codec_name,width,height:format=duration','-of','json',video],{encoding:'utf8'}));
  assert.equal(report.video.streams[0].width,1280);assert.equal(report.video.streams[0].height,720);
  execFileSync('ffmpeg',['-v','error','-i',video,'-f','null','-'],{stdio:'pipe'});pass('download decodes fully as actual 1280x720 video');
  await evaluate('document.getElementById("pattern-video-seconds").value=12;document.getElementById("pattern-video-step").value=2400;document.getElementById("pattern-video").click()');
  await until('!document.getElementById("pattern-video-cancel").hidden');
  await evaluate('document.getElementById("pattern-video-cancel").click()');await until('document.getElementById("pattern-video-status").textContent.includes("отменена")');
  assert.equal(await evaluate('document.getElementById("pattern-canvas").dataset.displayStep'),oldStep);
  assert.ok(await evaluate('window.testTracks.every(track=>track.readyState==="ended")'));pass('cancellation restores controls/state and releases tracks');
  for(const [width,scale] of [[1440,1],[320,1],[1440,2],[320,2]]){
    await send('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
    const value=await evaluate(`(()=>{document.documentElement.style.fontSize='${16*scale}px';document.getElementById('pattern-settings').open=true;const e=document.querySelector('.pattern-video-controls'),r=e.getBoundingClientRect();e.scrollIntoView();return {width:${width},scale:${scale},body:document.body.scrollWidth,document:document.documentElement.scrollWidth,viewport:innerWidth,blockWidth:r.width,font:parseFloat(getComputedStyle(e).fontSize),overflow:[...document.querySelectorAll('body *')].filter(x=>x.getBoundingClientRect().right>innerWidth+1).slice(0,10).map(x=>({tag:x.tagName,id:x.id,width:x.getBoundingClientRect().width,right:x.getBoundingClientRect().right}))};})()`);
    const horizontal=await evaluate('(()=>{scrollTo(999999,scrollY);return {scrollX,clientWidth:document.documentElement.clientWidth};})()');Object.assign(value,horizontal);
    report.layouts.push(value);assert.equal(value.scrollX,0,JSON.stringify(value));
  }pass('video controls fit320px and real200percent text');
  await screenshot('video-controls');assert.equal(errors.length,0,JSON.stringify(errors));report.status='PASS';
}catch(error){report.status='FAIL';report.error=String(error.stack||error);try{await screenshot('failure');}catch{}throw error;}
finally{await fs.writeFile(path.join(output,'review.json'),JSON.stringify({...report,errors},null,2));socket?.close();child.kill('SIGTERM');await fs.rm(profile,{recursive:true,force:true}).catch(()=>{});console.log(JSON.stringify({status:report.status,checks:report.checks.length,output,error:report.error}));}
