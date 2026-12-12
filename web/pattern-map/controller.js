import {requestJson} from '../bounded-request.js';
import {colorSchemes} from '../color-scheme.js';
import {SourceViewer} from '../source-view.js';
import {PatternTimeline} from './timeline.js';
import {PatternRenderer} from './renderer.js';
import {SectorLoader} from './sector-loader.js';
import {PatternDetails} from './details.js';
import {visibleFiles,projectPoint,fitCamera} from './viewport.js';
import {validateScene} from './scene.js';
import {bindPatternNavigation} from './navigation.js';
import {bindPatternVideo} from './video-controls.js';
import {selectHighlight} from './highlight.js';

const $=id=>document.getElementById('pattern-'+id);
const params=new URLSearchParams(location.search),scope={projectId:params.get('repo'),snapshotId:params.get('snapshot')};
const renderer=new PatternRenderer($('canvas')),camera=renderer.camera;
const reduced=matchMedia('(prefers-reduced-motion: reduce)');
let scene,timeline,pages=[],selection=null,selectedFile=-1,highlight=null,playing=!reduced.matches,dirty=true,disposed=false,onscreen=true,lastFrame=0,interval=34,lastStatus=0,sector={indices:[],total:0,close:false},disposeNavigation;
const sceneController=new AbortController();
let exporting=false,disposeVideo;
let hoverTarget=null,hoverStamp='';
const request=(url,options)=>requestJson(url,options,{activity:false});
const details=new PatternDetails($('file-list'),{file:focusFile,node:selectNode,page:(id,offset)=>loader.readFile(id,offset)});
const loader=new SectorLoader(request,{
  changed(next){pages=next;details.render(next);if(selection&&!next.some(page=>page.nodes.some(node=>node.id===selection.id)))clearSelection();dirty=true;sectorStatus();},
  busy(value){$('detail-heading').setAttribute('aria-busy',String(value));if(value)$('sector-status').textContent='Загрузка видимого сектора…';},
  failed(error){$('sector-status').textContent=error.message;$('sector-retry').hidden=false;},
});
const source=new SourceViewer($('source'),()=>({projectId:scope.projectId,snapshotId:scope.snapshotId,nodeId:selection?.id,label:selection?.label,line:selection?.line}));

/** Camera scale chooses metadata work, never simulation membership or graph scope. */
function refreshSector(){
  if(!timeline)return;
  const rect=$('canvas').getBoundingClientRect();
  camera.clip={left:Math.max(0,-rect.left),top:Math.max(0,-rect.top),right:Math.min(rect.width,innerWidth-rect.left),bottom:Math.min(rect.height,innerHeight-rect.top)};
  sector=visibleFiles(timeline.view,camera,selectedFile);
  $('sector-retry').hidden=true;
  if(!$('details').checked||!sector.close){if(loader.currentKey||pages.length)loader.hide();sectorStatus();return;}
  loader.select(sector.indices.map(index=>scene.files[index].id));sectorStatus();
}
/** Show incomplete-sector/page limits explicitly rather than implying every method is loaded. */
function sectorStatus(){
  if(!$('details').checked)$('sector-status').textContent='Загрузка деталей выключена.';
  else if(!sector.close)$('sector-status').textContent='Приблизьте карту для загрузки деталей.';
  else $('sector-status').textContent=`В секторе ${sector.total} файлов · детали ${pages.length} из ${Math.min(sector.total,12)} ближайших. До 12 символов на файл.`;
}
/** Use exact-source DBSCAN membership only as a hover hypothesis; it is not a code-quality score. */
function hover(target,force=false){
  hoverTarget=target;
  if(!target){highlight=null;hoverStamp='';$('hover').hidden=true;dirty=true;return;}
  const density=timeline.groups(),mode=$('highlight').value;
  const stamp=[target.fileIndex,target.projectIndex,target.node?.id,mode,density.step].join(':');
  if(!force&&stamp===hoverStamp)return;
  hoverStamp=stamp;highlight=selectHighlight(scene,density,target,mode);
  if(!highlight)return;
  const label=target.node?.label||scene.groups[highlight.project].label;
  const level={small:'малая группа',project:'проект',neighbors:'файл и соседи'}[highlight.mode];
  $('hover').hidden=false;$('hover').textContent=`${label} · ${level}: ${highlight.members.size} файлов · точный шаг ${highlight.step}`;dirty=true;
}
/** Keep raw source selection separate from derived file atoms. */
function clearSelection(){selection=null;$('selection').hidden=true;document.getElementById('source-open').disabled=true;}
/** Select a captured raw symbol without fetching its source until the explicit reader action. */
function selectNode(node,fileId){
  selection=node;selectedFile=scene.files.findIndex(file=>file.id===fileId);$('selection').hidden=false;
  $('node-label').textContent=node.label||node.id;$('node-position').textContent=`${node.kind||'Символ'} · ${node.file}${node.line?':'+node.line:''}`;
  document.getElementById('source-open').disabled=false;dirty=true;
  hover({fileIndex:selectedFile,node});
}
/** Center a known file and expose close-scale details without changing browser history. */
function focusFile(id){
  const index=scene.files.findIndex(file=>file.id===id);if(index<0)return;
  clearSelection();
  selectedFile=index;camera.x=timeline.view.x[index];camera.y=timeline.view.y[index];
  camera.zoom=Math.max(camera.zoom,45/Math.min(camera.width/86,camera.height/58));cameraChanged();hover({fileIndex:index});
}
/** Keyboard focus chooses the closest physical file, then exposes its bounded symbol list. */
function focusNearest(){
  let index=0,distance=Infinity;
  for(let i=0;i<scene.files.length;i++){
    const next=(timeline.view.x[i]-camera.x)**2+(timeline.view.y[i]-camera.y)**2;
    if(next<distance){index=i;distance=next;}
  }
  if(scene.files.length)focusFile(scene.files[index].id);
}
/** Canvas selection resolves a rendered hit to either a raw symbol or its derived owner file. */
function selectPoint(point){
  const target=renderer.hit(point.x,point.y);
  if(target?.projectIndex!==undefined){
    clearSelection();selectedFile=-1;
    const members=timeline.view.groups[target.projectIndex].members;
    fitCamera(camera,{x:members.map(i=>timeline.view.x[i]),y:members.map(i=>timeline.view.y[i])});cameraChanged();hover(target);
  }else if(target?.node)selectNode(target.node,scene.files[target.fileIndex].id);
  else if(target)focusFile(scene.files[target.fileIndex].id);
}
/** All camera updates fence obsolete detail requests, while leaving exact physics untouched. */
function cameraChanged(){hover(null);dirty=true;refreshSector();updateStatus();}
/** Zoom around the pointer's world location, clamping only the camera's presentation scale. */
function zoom(factor,x=camera.width/2,y=camera.height/2){
  const before=projectPoint(camera.x,camera.y,camera).scale,worldX=camera.x+(x-camera.width/2)/before,worldY=camera.y+(y-camera.height/2)/before;
  camera.zoom=Math.max(.000001,Math.min(80,camera.zoom*factor));const after=projectPoint(camera.x,camera.y,camera).scale;
  camera.x=worldX-(x-camera.width/2)/after;camera.y=worldY-(y-camera.height/2)/after;cameraChanged();
}
/** Reset only the view's model state and bounded anchors, preserving repository/snapshot identity. */
function reset(){
  timeline.reset({model:$('model').value,transport:$('transport').value,start:$('start').value,separation:Number($('separation').value)});
  clearSelection();highlight=null;selectedFile=-1;loader.hide();camera.x=40;camera.y=26;camera.zoom=1;cameraChanged();
}
/** Cached jumps have no physics tick to trigger a redraw; commit their visible sector immediately. */
function seek(step){
  playing=false;hover(null);
  if(timeline.seek(step,$('calculation').value)){dirty=true;refreshSector();}
  updateStatus();
}
/** Summarize exact versus interpolated provenance and the bounded cache without frequent live announcements. */
function updateStatus(){
  if(!timeline)return;
  const state=timeline.view,cache=timeline.cache.stats(),pause=sector.close?' · пауза для деталей':playing?'':' · пауза';
  const position=state.approximate?`≈ шаг ${state.steps} · группы из точного шага ${state.semanticStep}`:`Точный шаг ${state.steps}`;
  $('status').textContent=timeline.job?`Расчёт до шага ${timeline.job.goal}: ${timeline.engine.state().steps} · можно отменить кнопкой «Пауза».`:`${position}${pause} · ${scene.files.length} файлов`;
  $('cache').textContent=`Опоры: ${cache.size}/${cache.capacity} · каждые ${cache.stride} шагов · ${(cache.bytes/1048576).toFixed(1)} МиБ числовых буферов.`;
  $('scale').textContent=`${Math.round(camera.zoom*100)}%`;$('play').textContent=playing||timeline.job?'Пауза':'Продолжить';
}
/** Budget physics slices and redraws together; hidden/offscreen maps do not integrate or catch up. */
function frame(now){
  if(disposed)return;requestAnimationFrame(frame);
  if(document.hidden||!onscreen||!timeline||exporting||now-lastFrame<interval)return;
  lastFrame=now;const start=performance.now(),limit=$('unlimited').checked?Number.MAX_SAFE_INTEGER:2400;
  const changed=timeline.tick({playing:playing&&!sector.close,mode:$('calculation').value,limit,budget:8});
  if(timeline.view.steps>=limit&&!timeline.job)playing=false;
  if(changed){dirty=true;if(hoverTarget)hover(hoverTarget,true);else highlight=null;if(sector.close)refreshSector();}
  if(dirty){renderer.draw(scene,timeline.view,{field:$('field').checked,links:$('links').checked,pages,highlight,selectedFile,selectedNode:selection?.id});dirty=false;}
  interval=Math.max(34,Math.min(250,(performance.now()-start)*2));
  if(now-lastStatus>500){updateStatus();lastStatus=now;}
}
/** Bind native controls and pointer/keyboard navigation; arrows work only on the focused canvas. */
function bind(){
  $('play').addEventListener('click',()=>{if(timeline.job){timeline.cancel();playing=false;}else playing=!playing;updateStatus();});
  $('reset').addEventListener('click',reset);
  for(const name of ['model','transport','start','separation'])$(name).addEventListener('change',reset);
  $('highlight').addEventListener('change',()=>hover(hoverTarget||(selectedFile>=0?{fileIndex:selectedFile}:null),true));
  $('calculation').addEventListener('change',()=>seek(timeline.view.steps));
  $('seek').addEventListener('submit',event=>{event.preventDefault();if(!$('step').reportValidity())return;seek(Number($('step').value));});
  for(const name of ['field','links'])$(name).addEventListener('change',()=>{dirty=true;});
  $('details').addEventListener('change',refreshSector);$('sector-retry').addEventListener('click',refreshSector);
  $('fit').addEventListener('click',()=>{fitCamera(camera,timeline.view);cameraChanged();});
  $('zoom-in').addEventListener('click',()=>zoom(1.5));$('zoom-out').addEventListener('click',()=>zoom(1/1.5));
  document.getElementById('source-open').addEventListener('click',()=>source.open());
  disposeNavigation=bindPatternNavigation($('canvas'),{camera,ready:()=>Boolean(timeline),changed:cameraChanged,
    hover:point=>hover(point?renderer.hit(point.x,point.y):null),select:selectPoint,enter:focusNearest,zoom,fit:()=>$('fit').click()});
}
/** Load one pinned compact scene; no graph/source/sector request belongs to the overview path. */
async function start(){
  $('repository').textContent=params.get('name')||scope.projectId||'Code Atlas';
  if(scope.projectId)$('back').href='/?'+new URLSearchParams({repo:scope.projectId});
  if(!scope.projectId||!scope.snapshotId){$('status').textContent='Откройте «Узоры · анимация» в настройках готовой карты Atlas.';return;}
  try{
    scene=validateScene(await request(`/api/projects/${encodeURIComponent(scope.projectId)}/pattern-scene?`+new URLSearchParams({snapshotId:scope.snapshotId}),{signal:sceneController.signal}),scope.snapshotId);
    if(disposed)return;
    if(!scene.files.length){playing=false;$('status').textContent='В снимке нет файлов для узора.';return;}
    scope.sceneToken=scene.sceneToken;loader.reset({...scope});timeline=new PatternTimeline(scene);
    renderer.theme(scene.groups);renderer.resize();bind();
    disposeVideo=bindPatternVideo({root:document,scene,renderer,options:()=>timeline.options,busy:value=>{exporting=value;dirty=true;lastFrame=0;}});
    for(const id of ['play','reset','compute'])$(id).disabled=false;
    const m=scene.metadata||{},warnings=[];
    if(m.filesTruncated||m.projectsTruncated||m.sourceNodesOmitted||m.sourceEdgesOmitted||m.pairFactsOmitted)warnings.push('Обзор ограничен бюджетом карты; часть файлов или связей пропущена.');
    if(scene.edges.length>4000)warnings.push(`Показано до 4000 из ${scene.edges.length} связей; выбранные связи имеют приоритет. Расчёт использует все связи обзора.`);
    if(m.analysisStatus==='partial')warnings.push('Снимок содержит частичный анализ.');
    $('warning').textContent=warnings.join(' ');$('warning').hidden=!warnings.length;cameraChanged();
  }catch(error){if(!disposed)$('status').textContent=`${error.message} Вернитесь к карте кода и откройте режим снова.`;}
}

const resize=new ResizeObserver(()=>{renderer.resize();cameraChanged();});resize.observe($('canvas'));
const visibility=new IntersectionObserver(entries=>{
  onscreen=entries[0].isIntersecting;lastFrame=0;
  // Keep the last sector's readable DOM list when scrolling to it on a narrow screen.
  // Only new camera/scale changes choose another sector; offscreen maps issue no further reads.
  if(!onscreen){loader.cancel();loader.currentKey='';}
  else refreshSector();
});visibility.observe($('canvas'));
const onReduced=event=>{if(event.matches){playing=false;timeline?.cancel();updateStatus();}};reduced.addEventListener('change',onReduced);
const themes=colorSchemes();themes.ready.then(()=>{if(scene&&!disposed){renderer.theme(scene.groups);dirty=true;}}).catch(()=>{});
const unsubscribe=themes.subscribe(()=>{if(scene&&!disposed){renderer.theme(scene.groups);dirty=true;}});
if(matchMedia('(max-width:55rem)').matches)$('settings').open=false;
window.addEventListener('pagehide',()=>{disposed=true;disposeVideo?.();sceneController.abort();loader.dispose();source.close();disposeNavigation?.();resize.disconnect();visibility.disconnect();unsubscribe();reduced.removeEventListener('change',onReduced);},{once:true});
window.addEventListener('pageshow',event=>{if(event.persisted)location.reload();});
start();requestAnimationFrame(frame);
