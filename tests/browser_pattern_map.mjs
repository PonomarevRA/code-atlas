/** Real page + real scene/sector APIs in an isolated Chromium profile. Start pattern_map_fixture.py first. */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {spawn} from 'node:child_process';

const base=process.env.ATLAS_PATTERN_TEST_URL||'http://127.0.0.1:18432';
const output=process.env.ATLAS_PATTERN_TEST_OUTPUT||await fs.mkdtemp(path.join(os.tmpdir(),'atlas-pattern-review-'));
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
  await until('document.getElementById("pattern-play")?.disabled===false');await until('Number(document.getElementById("pattern-canvas").dataset.displayStep)>0');
  await evaluate('document.getElementById("pattern-play").click()');
  assert.equal(requests.filter(row=>row.url.includes('/pattern-scene')).length,1);assert.equal(requests.filter(row=>row.url.includes('/pattern-sector')||row.url.includes('/graph')).length,0);pass('overview is animated and requests no symbol details or full graph');
  await evaluate('document.getElementById("pattern-step").value=600;document.getElementById("pattern-seek").requestSubmit()');await until('document.getElementById("pattern-canvas").dataset.displayStep==="600"');
  report.canvas=await evaluate(`(()=>{const c=document.getElementById('pattern-canvas'),r=c.getBoundingClientRect(),pixels=c.getContext('2d').getImageData(0,0,c.width,c.height).data;let painted=0;for(let i=3;i<pixels.length;i+=4)if(pixels[i])painted++;return {width:c.width,height:c.height,cssWidth:r.width,cssHeight:r.height,painted,style:getComputedStyle(c).visibility,transform:c.getContext('2d').getTransform().toString()};})()`);assert.ok(report.canvas.painted>100,'canvas must contain real painted points/labels/field');
  await screenshot('overview');
  await evaluate('document.getElementById("pattern-canvas").focus()');await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter'});await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter'});
  await until('Number(document.getElementById("pattern-canvas").dataset.loadedSymbols)>0');
  let sectorRequests=requests.filter(row=>row.url.includes('/pattern-sector'));assert.ok(sectorRequests.length);assert.ok(JSON.parse(sectorRequests.at(-1).body).fileIds.length<=12);
  assert.ok(Number(await evaluate('document.getElementById("pattern-canvas").dataset.loadedSymbols'))<=144);pass('close zoom loads bounded visible sector');
  const step=await evaluate('document.getElementById("pattern-canvas").dataset.displayStep');await evaluate('document.getElementById("pattern-play").click()');await new Promise(resolve=>setTimeout(resolve,600));assert.equal(await evaluate('document.getElementById("pattern-canvas").dataset.displayStep'),step);pass('close-scale physics pauses while reading');
  await evaluate('document.querySelector(".pattern-symbol-list button").click();document.getElementById("source-open").focus();document.getElementById("source-open").click()');await until('document.querySelector("[data-source=code]").children.length>0');
  const sourceRequest=requests.findLast(row=>row.url.endsWith('/source'));assert.equal(JSON.parse(sourceRequest.body).snapshotId,'fixture-rev');assert.ok(JSON.parse(sourceRequest.body).nodeId.startsWith('n'));assert.ok(await evaluate('document.querySelector("[data-source=code]").textContent.includes("captured fixture line")'));
  await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape'});await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape'});await until('document.getElementById("pattern-source").hidden');assert.equal(await evaluate('document.activeElement.id'),'source-open');pass('raw symbol opens shared source reader and Escape restores focus');
  await evaluate('document.querySelector(".pattern-file > button").click()');await new Promise(resolve=>setTimeout(resolve,220));
  await screenshot('details');
  await evaluate('document.getElementById("pattern-fit").click()');await until('document.getElementById("pattern-canvas").dataset.loadedSymbols==="0"');pass('zoom-out unloads active symbols');
  await evaluate('if(document.getElementById("pattern-play").textContent==="Пауза")document.getElementById("pattern-play").click()');
  for(const model of ['schnakenberg','gierer','gray']){
    await evaluate(`document.getElementById('pattern-model').value='${model}';document.getElementById('pattern-model').dispatchEvent(new Event('change'));document.getElementById('pattern-step').value=200;document.getElementById('pattern-seek').requestSubmit()`);await until('document.getElementById("pattern-canvas").dataset.displayStep==="200"');
  }pass('three model controls compute actual requested states');
  await evaluate('document.getElementById("pattern-calculation").value="interpolation";document.getElementById("pattern-calculation").dispatchEvent(new Event("change"));document.getElementById("pattern-step").value=250;document.getElementById("pattern-seek").requestSubmit()');await until('document.getElementById("pattern-status").textContent.includes("≈ шаг 250")');pass('interpolation advertises exact group-source step');
  await evaluate('document.getElementById("pattern-step").value=-1;document.getElementById("pattern-compute").click()');assert.equal(await evaluate('document.activeElement.id'),'pattern-step');assert.equal(await evaluate('document.getElementById("pattern-canvas").dataset.displayStep'),'250');pass('invalid N preserves view and focuses native validation');
  await evaluate('document.getElementById("pattern-step").value=260;document.getElementById("pattern-seek").requestSubmit()');await until('document.getElementById("pattern-canvas").dataset.displayStep==="260"');
  await evaluate('document.getElementById("pattern-calculation").value="exact";document.getElementById("pattern-calculation").dispatchEvent(new Event("change"));document.getElementById("pattern-step").value=2400;document.getElementById("pattern-seek").requestSubmit()');await until('document.getElementById("pattern-canvas").dataset.displayStep==="2400"');
  await evaluate('document.getElementById("pattern-unlimited").checked=true;document.getElementById("pattern-play").click()');await until('Number(document.getElementById("pattern-canvas").dataset.displayStep)>2400');await evaluate('document.getElementById("pattern-play").click()');pass('unlimited playback advances beyond the default limit');
  await send('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]});
  await send('Page.reload');await until('document.getElementById("pattern-play")?.disabled===false');await new Promise(resolve=>setTimeout(resolve,400));assert.equal(await evaluate('document.getElementById("pattern-canvas").dataset.displayStep'),'0');pass('reduced motion starts paused');
  await evaluate('document.getElementById("pattern-canvas").focus()');await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter'});await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter'});await until('document.querySelectorAll(".pattern-file").length>0');
  // Audit the rendered form plus nested columns, not a textScale label or browser zoom surrogate.
  for(const [scenario,width,text]of [['normal',1440,1],['narrow',320,1],['text200',1440,2],['narrow-text200',320,2]]){
    await send('Emulation.setDeviceMetricsOverride',{width,height:1000,deviceScaleFactor:1,mobile:false});
    await evaluate(`document.documentElement.style.fontSize='${16*text}px';document.getElementById('pattern-settings').open=true;window.scrollTo(0,0)`);await new Promise(resolve=>setTimeout(resolve,150));
    await evaluate('document.getElementById("pattern-canvas").focus()');await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter'});await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter'});await until('document.querySelectorAll(".pattern-symbol-list button").length>0');
    const layout=await evaluate(`(async()=>{await document.fonts.ready;const {auditInterface}=await import('/__audit/audit.js');return {scenario:'${scenario}',viewport:innerWidth,scroll:document.documentElement.scrollWidth,font:parseFloat(getComputedStyle(document.body).fontSize),audit:auditInterface(document.body)};})()`);
    assert.ok(layout.scroll<=layout.viewport+1,scenario+' horizontal overflow');report.layouts.push(layout);assert.equal(layout.audit.layoutWidths.geometryGate,'pass',scenario+' width audit');
    const visible=await evaluate(`Array.from(document.querySelectorAll('button,select,input')).filter(e=>e.getClientRects().length&&!e.closest('[hidden]')).every(e=>{const r=e.getBoundingClientRect();return r.width>=24&&r.height>=24})`);assert.ok(visible,scenario+' control targets');
    await screenshot(scenario);
    await evaluate('document.querySelector(".pattern-symbol-list button").click();document.getElementById("source-open").focus();document.getElementById("source-open").click()');await until('document.querySelector("[data-source=code]").children.length>0');
    report.readerLayouts.push(await evaluate(`(async()=>{const {auditInterface}=await import('/__audit/audit.js');const root=document.querySelector('.pattern-source-body');return {scenario:'${scenario}',audit:auditInterface(root),width:root.getBoundingClientRect().width,font:parseFloat(getComputedStyle(document.querySelector('[data-source=code]')).fontSize)};})()`));
    assert.equal(report.readerLayouts.at(-1).audit.layoutWidths.geometryGate,'pass',scenario+' source reader columns');
    await evaluate('document.querySelector("[data-source=close]").click()');
  }pass('320px and actual 200% text have no overflow; root and inner-column width audits pass');
  for(const theme of ['light','dark']){
    await evaluate(`(async()=>{const {colorSchemes}=await import('/color-scheme.js');const t=colorSchemes();await t.ready;t.apply({id:'${theme}'});})()`);
    report.colors.push(await evaluate(`(()=>{const body=getComputedStyle(document.body),muted=getComputedStyle(document.getElementById('pattern-help')),button=getComputedStyle(document.getElementById('pattern-play'));return {theme:'${theme}',body:{text:body.color,background:body.backgroundColor,font:body.fontSize},muted:{text:muted.color,background:body.backgroundColor,font:muted.fontSize},button:{text:button.color,background:button.backgroundColor,font:button.fontSize}}})()`));
    await screenshot(theme);
  }
  assert.equal(await evaluate('!!window.injected'),false);assert.equal(errors.length,0,JSON.stringify(errors));pass('no runtime errors or source-label HTML execution');
  await send('Emulation.setDeviceMetricsOverride',{width:1440,height:1000,deviceScaleFactor:1,mobile:false});
  report.renderer=await evaluate(`(async()=>{document.documentElement.style.fontSize='16px';const {create}=await import('/pattern-map/simulation.js'),{PatternRenderer}=await import('/pattern-map/renderer.js');const data={groups:Array.from({length:64},(_,i)=>({id:String(i),label:'Project '+i})),files:Array.from({length:4000},(_,i)=>({id:'stress'+i,g:i%64})),edges:Array.from({length:24000},(_,i)=>[i%4000,(i*17+3)%4000,1]),links:[]};const engine=create(data,{transport:'spatial',start:'center'}),canvas=document.createElement('canvas');canvas.style.cssText='position:fixed;left:0;top:0;width:1100px;height:700px';document.body.append(canvas);const renderer=new PatternRenderer(canvas);renderer.theme(data.groups);const ms=[];for(let i=0;i<10;i++){const t=performance.now();renderer.draw(data,engine.state());ms.push(performance.now()-t);}const drawn=canvas.dataset.drawnEdges;canvas.remove();ms.sort((a,b)=>a-b);return {files:4000,sceneEdges:24000,drawnEdges:Number(drawn),p50Ms:ms[5],maxMs:ms[9]};})()`);
  // Read-only projection and controls remain usable after a stale pinned snapshot is rejected.
  await send('Page.navigate',{url:base+'/patterns.html?repo=fixture&snapshot=stale'});await until('document.getElementById("pattern-status")?.textContent.includes("Вернитесь")');assert.equal(await evaluate('document.getElementById("pattern-play").disabled'),true);pass('stale snapshot fails closed with recovery route');
  await send('Page.navigate',{url:base+'/patterns.html?repo=empty&snapshot=fixture-empty'});await until('document.getElementById("pattern-status")?.textContent.includes("нет файлов")');await new Promise(resolve=>setTimeout(resolve,700));assert.ok(await evaluate('document.getElementById("pattern-status").textContent.includes("нет файлов")'));pass('empty snapshot remains empty and does not start physics');
  report.status='PASS';
}catch(error){report.status='FAIL';report.error=String(error.stack||error);try{await screenshot('failure');}catch{}throw error;}
finally{await fs.writeFile(path.join(output,'review.json'),JSON.stringify({...report,errors},null,2));socket?.close();child.kill('SIGTERM');await fs.rm(profile,{recursive:true,force:true}).catch(()=>{});console.log(JSON.stringify({status:report.status,checks:report.checks.length,output,error:report.error}));}
