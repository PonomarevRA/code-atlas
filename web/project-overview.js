import {routeStep,copyRoute} from './agent-route.js';
import {el} from './dom.js';
import {analysisDiagnosticsState,analysisIssueCard} from './analysis-diagnostics.js';
import {requestJson} from './bounded-request.js';

export const OVERVIEW_LOCALE = Object.freeze({locale:'ru', availableLocales:['ru'], fallback:'ru',contentOwner:'Atlas host chrome; captured project text is preserved without translation'});
const TASKS = [
  {id:'understand', title:'Понять проект', description:'Начните с сохранённой документации и основных областей.'},
  {id:'entrypoints', title:'Найти обработчик или запуск', description:'Откройте существующий каталог подтверждённых точек входа.'},
  {id:'impact', title:'Оценить влияние изменения', description:'Выберите файл или символ, затем изучите его входящие и исходящие связи. Это статический контекст, а не доказательство всех последствий.'},
];
const STATES = {
  ready:'Сохранённый снимок доступен.', refreshing_with_snapshot:'Карта обновляется. Показан последний доступный снимок.',
  build_failed_with_snapshot:'Обновление не удалось. Последний доступный снимок сохранён.',
  build_failed_no_snapshot:'Построение завершилось ошибкой. Доступного снимка нет.',
  building_no_snapshot:'Карта строится. Готового снимка пока нет.', missing_snapshot:'Сохранённый снимок недоступен.',
  not_built:'Проект добавлен. Карта ещё не построена.',
};
const ROLES = {source:'Исходный код',tests:'Тесты',examples:'Примеры',vendor:'Зависимости',generated:'Созданные файлы',unknown:'Назначение не определено'};

/**
 * Проверяет принадлежность обзора выбранному проекту и снимку, не интерпретируя текст как код.
 * @param {object} data Публичный ответ overview API.
 * @param {object} scope Выбранные projectId и nullable snapshotId; null не разрешает смешивать проекты.
 * @returns {object} Исходный DTO после проверки. Некорректный или чужой ответ вызывает Error.
 */
export function validateOverview(data, scope) {
  if (data?.projectId !== scope.projectId || (data.snapshotId||null)!==(scope.snapshotId||null)) {
    const error=new Error('Обзор не соответствует выбранному проекту или снимку. Обновите его.');error.status=409;throw error;
  }
  if (data.apiVersion !== 1 || !Object.hasOwn(STATES,data.state) || !Array.isArray(data.areas) || !Array.isArray(data.suggestedStarts)
      || typeof data.snapshot?.available !== 'boolean' || (data.snapshot.available&&!data.snapshotId)) throw new Error('Сервер вернул неполный обзор. Повторите чтение.');
  return data;
}

/**
 * Составляет подпись текущей области из реально выбранного scope, без вывода runtime-состояния из имён.
 * @param {object} context Проект, snapshotId, mode, file/projectLabel и выбранная подпись узла.
 * @returns {string} Краткий видимый путь; отсутствие снимка обозначено явно.
 */
export function projectScopeLabel({project,snapshotId,mode,file,projectLabel,nodeLabel} = {}) {
  if (!project) return 'Проект не выбран';
  const modeLabels = { system: 'Архитектура', groups: 'Группы', centers: 'Ключевые узлы', asgit: 'As Git' };
  const parts=[project.name || project.id, modeLabels[mode] || 'Код'];
  if (projectLabel) parts.push(projectLabel);
  if (file) parts.push(file);
  if (nodeLabel) parts.push(nodeLabel);
  parts.push(snapshotId ? 'снимок '+snapshotId.slice(0,8) : 'нет доступного снимка');
  return parts.join(' › ');
}

/** Serialize only a verified handler locator. Excerpts and commands stay in the local viewer. */
export function overviewRoute(data, start) {
  if (!data.snapshot?.available || !data.snapshotId || start.action!=='graph')return null;
  const step=routeStep(start);
  if(!step)return null;
  const source=start.provenance?.[0];
  if(source?.kind!=='snapshot-handler' || source.snapshotId!==data.snapshotId ||
     source.sourceHash!==step.sourceHash || source.path!==step.file || source.line!==step.line)return null;
  return JSON.stringify({version:1,projectId:data.projectId,snapshotId:data.snapshotId,steps:[step]});
}

/**
 * Создаёт компактный обзор с первичными задачами и закрытыми native details для доказательств/проблем.
 * @param {HTMLElement} root Единственная панель обзора с native details для подробностей; данные выводятся буквальным текстом.
 * @param {object} options request — same-origin транспорт; onAction получает разрешённое действие и текущий DTO;
 * onState получает проверенный DTO, а onLayout сообщает об изменении высоты. Запросы не выполняют rebuild.
 * @returns {object} sync/refresh/setOpen/isOpen/dispose; dispose отменяет чтение и запрещает поздний render.
 */
export function createProjectOverview(root,{request=requestJson,onAction=()=>{},onState=()=>{},onLayout=()=>{}}={}) {
  const details=root.querySelector('[data-overview-details]'),summary=details.querySelector('summary');
  const body=root.querySelector('[data-overview-body]'),notice=root.querySelector('[data-overview-status]');
  const tasks=root.querySelector('[data-overview-tasks]'),compactPurpose=root.querySelector('[data-overview-purpose]');
  const guide=root.querySelector('[data-overview-guide]');
  let chosenId=null,guideAction=null;
  const issues=root.querySelector('[data-overview-issues]'),issueList=root.querySelector('[data-overview-issue-list]');
  let scope=null,key='',data=null,error='',loading=false,controller=null,generation=0,disposed=false,signature='',stale=false;
  let panelOpen=false;
  details.addEventListener('toggle',onLayout);issues.addEventListener('toggle',onLayout);

  /** Сообщает только заранее известное действие и текущий immutable-scope DTO; источник не управляет командами. */
  function action(id,payload){if(!disposed&&data)onAction(id,payload,data);}

  /** Создаёт обычную кнопку с видимой подписью и точным обработчиком, сохраняя фокус при обновлении. */
  function button(text,id,callback){const node=el('button',text);node.type='button';node.dataset.overviewAction=id;node.addEventListener('click',callback);return node;}

  /** Keep one task and its evidence visible without placing labels or overlays on the map. */
  function renderGuide(){
    guideAction?.abort();
    guide.replaceChildren();
    guide.hidden=true;
    if(!data?.snapshot.available || stale || !Array.isArray(data.readingGuide))return;
    const choices=data.readingGuide.slice(0,6).filter(item=>item?.snapshotId===data.snapshotId &&
      item.nodeId && item.title && item.file && Number.isSafeInteger(item.line) && item.line>0);
    if(!choices.length)return;
    const picker=el('select');
    const label=el('label','Что хотите изучить?');
    for(const item of choices){
      const option=el('option',item.title);
      option.value=item.nodeId;
      picker.append(option);
    }
    const index=choices.findIndex(item=>item.nodeId===chosenId);
    picker.selectedIndex=Math.max(index,0);
    label.append(picker);
    const info=el('div',undefined,'overview-guide-info');
    const controls=el('div',undefined,'overview-guide-actions');
    const note=el('p',undefined,'small muted');
    info.setAttribute('aria-live','polite');
    /** Each change updates just the description and actions, keeping keyboard focus in the picker. */
    function select(){
      guideAction?.abort();
      const item=choices[picker.selectedIndex];
      chosenId=item.nodeId;
      /** Closing, switching goals or rerendering cancels the old navigation intent. */
      function open(id){
        if(!panelOpen || chosenId!==item.nodeId || item.snapshotId!==scope?.snapshotId)return;
        guideAction?.abort();
        guideAction=new AbortController();
        action(id,{...item,signal:guideAction.signal});
      }
      info.replaceChildren(el('strong',item.label),el('code',item.file+':'+item.line));
      note.textContent=item.reason + (data.analysisStatus==='partial'?' Снимок неполный.':'');
      controls.replaceChildren(
        button('На карте','guide-map',()=>open('guide-map')),
        button('Путь от функции','guide-path',()=>open('guide-path')),
        button('Исходник','guide-source',()=>open('guide-source'))
      );
      onLayout();
    }
    picker.addEventListener('change',select);
    guide.append(label,info,controls,note);
    guide.hidden=false;
    select();
  }

  /** Показывает ограниченный список путей доказательств; Markdown/HTML и внешние ссылки не выполняются. */
  function evidence(items){
    const list=el('ul',undefined,'overview-evidence');
    for(const source of (Array.isArray(items)?items:[]).slice(0,6)){
      if(typeof source.path!=='string')continue;
      let location=source.path;
      if(source.line)location+=':'+source.line;
      if(source.endLine>source.line)location+='–'+source.endLine;
      list.append(el('li',location));
    }
    return list;
  }

  /** Open the captured excerpt as literal text, even when no document index exists. */
  function excerpt(note) {
    const item=el('details',undefined,'overview-reference');
    item.append(el('summary',note.title),evidence(note.provenance),el('pre',note.text));
    if(note.truncated)item.append(el('small','Показана часть раздела из снимка.'));
    return item;
  }

  /** Share the specific displayed anchor only on a user gesture and block stale callbacks. */
  function routeButton(item, start) {
    const text=overviewRoute(data,start), owner=data;
    if(!text)return;
    const hint=el('small','Один шаг. Только идентификаторы, путь, строка и хеш файла.');
    hint.setAttribute('role','status');
    const copy=button('Копировать маршрут для агента','copy:'+start.id,async()=>{
      if(disposed || data!==owner || stale)return;
      await copyRoute(text,item,hint);
    });
    copy.disabled=stale;
    item.append(copy,hint);
  }

  /** Show the reader a small choice of snapshot-derived starts before the folder list. */
  function renderStarts() {
    const starts=el('section',undefined,'overview-routes');
    starts.append(el('h3','С чего начать'));
    for(const start of data.suggestedStarts.slice(0,3)){
      if(start.action==='excerpt'){
        starts.append(excerpt(start));continue;
      }
      const item=el('div',undefined,'overview-reference');
      const entry=button(start.title||'Открыть ориентир','start:'+start.id,()=>action('suggestion',start));
      entry.disabled=!data.snapshot.available;
      item.append(entry);
      if(start.reason)item.append(el('small',start.reason));
      item.append(evidence(start.provenance));
      routeButton(item,start);
      starts.append(item);
    }
    for(const note of (data.readingNotes||[]).slice(0,2))starts.append(excerpt(note));
    starts.append(button('Поиск в документации','documents',()=>action('understand')));
    body.append(starts);
  }

  /** Keep the initial DOM small. Add another page on demand and move focus to its first item. */
  function renderAreas(){
    const areas=el('section'), list=el('ul',undefined,'overview-areas');
    const directory=[...data.areas,...(data.moreAreas||[])];
    const total=data.coverage?.areaCount??directory.length;
    const heading=el('h3','Основные области');
    areas.append(heading);
    if(!directory.length)areas.append(el('p','Области не вошли в этот снимок. Это не означает, что в проекте нет кода.','muted'));
    let shown=0;
    const more=button('Показать ещё области','more-areas',()=>page(true));
    /** Render a page of at most 24 source-backed roles, preserving earlier navigation. */
    function page(moveFocus){
      const end=Math.min(shown+24,directory.length);
      let first=null;
      for(;shown<end;shown++){
        const area=directory[shown];
        const item=el('li'),canOpen=data.snapshot.available&&area.nodeIds?.length;
        const label=area.title||area.path||area.id;
        const title=canOpen?button(label,'area:'+area.id,()=>action('area',area)):el('strong',label);
        if(canOpen&&!first)first=title;
        item.append(title,el('span',area.responsibility||ROLES[area.role]||ROLES.unknown,'overview-role'));
        if(Number.isFinite(area.nodeCount))item.append(el('small',area.nodeCount.toLocaleString('ru')+' узлов'));
        list.append(item);
      }
      heading.textContent='Области · '+shown+' из '+total;
      more.hidden=shown>=directory.length;
      if(moveFocus)first?.focus();
    }
    page(false);
    areas.append(list);
    if(!more.hidden)areas.append(more);
    if(total>directory.length||(!data.coverage?.areaCount&&data.coverage?.areasTruncated)){
      areas.append(el('p','Список сокращён. Остальные файлы доступны через поиск по проекту.'));
    }
    body.append(areas);
  }

  /**
   * Показывает пропуски связей отдельно от ошибок разбора файлов текущего снимка.
   * @param {object} diagnostics Сводка для выбранного снимка с ограниченной выборкой пропусков.
   */
  function renderIssues(diagnostics){
    const failures=Array.isArray(data.diagnostics?.issues)?data.diagnostics.issues:[];
    const count=diagnostics.errorCount??failures.length;
    const imports=diagnostics.imports;
    let title='Проблемы ('+count+')';
    if(imports){
      title=count?title+' · '+imports.title:imports.title;
      issueList.append(el('p',imports.message));
      for(const sample of imports.samples){
        issueList.append(analysisIssueCard({path:sample.file,code:sample.code,message:sample.message}));
      }
      if(imports.truncated)issueList.append(el('p','Показана часть файлов с пропусками импортов.','small muted'));
    }
    issues.hidden=false;
    issues.querySelector('summary').textContent=title;
    const visible=failures.slice(0,24);
    for(const issue of visible){
      issueList.append(analysisIssueCard(issue,{projectId:data.projectId,onNode:nodeId=>action('issue',{nodeId})}));
    }
    if(data.diagnostics?.truncated||failures.length>visible.length){
      issueList.append(el('p','Список ограничен; показаны '+visible.length+'.','small muted'));
    }
  }

  /**
   * Обновляет компактное назначение/действия и раскрываемые доказательства; сохраняет фокус и отдельный статус.
   * Старые данные удерживаются только при чтении того же project/snapshot; чужое содержимое очищается в sync.
   */
  function render(){
    if(disposed)return;
    root.hidden=!scope||!panelOpen;
    if(!scope){onLayout();return;}
    const active=body.ownerDocument.activeElement,focusKey=root.contains(active)?active.dataset.overviewAction:null;
    summary.textContent='Области и источники';
    const diagnostics=analysisDiagnosticsState(data?.diagnostics);
    notice.textContent=loading?(data?'Обновляем обзор…':'Читаем обзор проекта…'):error;
    notice.hidden=!notice.textContent;
    notice.classList.toggle('error-text',Boolean(error));
    body.setAttribute('aria-busy',String(loading));body.replaceChildren();tasks.replaceChildren();issueList.replaceChildren();
    issues.hidden=true;
    renderGuide();
    const purposeText=data?.purpose?.text;
    compactPurpose.textContent=typeof purposeText==='string' && purposeText
      ? purposeText.replace(/\s+={4,}$/, '')
      : loading&&!data?'Читаем назначение проекта…':'Назначение не было сохранено. Области и источники доступны по запросу.';
    if(error)tasks.append(stale?button('Перечитать выбранную карту','reload',()=>onAction('reload',null,{projectId:scope.projectId,snapshotId:scope.snapshotId})):button('Повторить чтение обзора','retry',()=>refresh()));
    if(!data){onLayout();return;}
    for(const task of TASKS){
      const start=button(task.title,task.id,()=>{
        if(task.id==='understand' && (data.suggestedStarts.length||data.readingNotes?.length)){
          details.open=true;body.scrollTop=0;summary.focus({preventScroll:true});onLayout();
        }else action(task.id);
      });
      start.disabled=!data.snapshot.available;start.title=task.description;tasks.append(start);
    }
    if(diagnostics.partial)renderIssues(diagnostics);
    if(data.suggestedStarts.length||data.readingNotes?.length)renderStarts();
    const purpose=el('section');purpose.append(el('h3','Что делает проект'));
    purpose.append(el('p',data.purpose?.text || 'Назначение не описано в сохранённых источниках. Название папки не считается описанием проекта.'));
    purpose.append(evidence(data.purpose?.provenance));body.append(purpose);
    if(data.entrypointDiscovery?.status==='partial'){
      const coverage=data.entrypointDiscovery.coverage||{};
      const message=['Подтверждена только часть входов Python.'];
      if(Number.isFinite(coverage.readFiles)&&Number.isFinite(coverage.candidateFiles)){
        message.push('Проверено файлов '+coverage.readFiles+' из '+coverage.candidateFiles+'.');
      }
      if(coverage.unresolvedRegistrations)message.push('Не уточнено регистраций — '+coverage.unresolvedRegistrations+'.');
      body.append(el('p',message.join(' '),'small muted'));
    }
    renderAreas();
    const limits=el('p','Обзор основан на сохранённых файлах. Статические связи не доказывают выполнение кода или актуальность рабочей папки.','small muted');body.append(limits);
    for(const limitation of (data.limitations||[]).slice(0,6))if(typeof limitation==='string')body.append(el('p',limitation,'small muted'));
    const help=el('a','Как пользоваться Atlas ↗');help.href='/wiki.html?page=Explore-Code';help.target='_blank';help.rel='noopener';body.append(help,el('small','Руководство Atlas; это не документация выбранного проекта.'));
    if(focusKey)for(const node of root.querySelectorAll('[data-overview-action]'))if(node.dataset.overviewAction===focusKey)node.focus({preventScroll:true});
    onLayout();
  }

  /**
   * Читает обзор с конечным timeout через host-транспорт; каждое поколение имеет собственный AbortSignal.
   * @returns {Promise<void>} Ошибка отражается локально; поздний/отменённый ответ не меняет новый scope.
   */
  async function refresh(){
    if(!scope||disposed)return;
    controller?.abort();controller=new AbortController();const own=++generation,target={...scope};loading=true;error='';stale=false;render();
    const suffix=target.snapshotId?'?snapshotId='+encodeURIComponent(target.snapshotId):'';
    try{
      const response=await request('/api/projects/'+encodeURIComponent(target.projectId)+'/overview'+suffix,{signal:controller.signal});
      if(disposed||own!==generation)return;
      data=validateOverview(response,target);
      onState(data);
    }catch(failure){if(disposed||own!==generation||controller.signal.aborted)return;stale=failure.status===409;error=stale?'Снимок обзора изменился. Откройте проект заново.':'Не удалось прочитать обзор. Карта и её текущий контекст сохранены.';}
    finally{if(!disposed&&own===generation){loading=false;render();}}
  }

  return {
    /**
     * Новый ключ очищает только чужой обзор; повторный sync того же scope не запускает запрос заново.
     * @param {object} context project — выбранная регистрация либо null; snapshotId — принятая ревизия либо null.
     * @returns {void} Запускает отменяемое чтение без ожидания и без изменения карты.
     */
    sync({project,snapshotId,lazy=false}){
      // Loading the full graph clears progressiveMap. That changes the fetch policy,
      // not the selected snapshot, so it must not cancel the click that requested it.
      const next=project?JSON.stringify([project.id,snapshotId||null,project.status,project.error]):'';
      if(next===signature){
        if(scope && !lazy && !loading && !data && !error)void refresh();
        return;
      }
      signature=next;
      const nextKey=project?JSON.stringify([project.id,snapshotId||null]):'';
      controller?.abort();generation++;loading=false;
      if(nextKey!==key){data=null;chosenId=null;error='';stale=false;setOpen(false);details.open=false;issues.open=false;}
      key=nextKey;scope=project?{projectId:project.id,snapshotId:snapshotId||null,name:project.name||project.id}:null;
      if(scope&&(!lazy||panelOpen))void refresh();else render();
    },
    refresh,
    isOpen:()=>panelOpen,
    // A change of view can keep the overview open while invalidating its pending destination.
    cancelGuide(){guideAction?.abort();},
    setOpen,
    dispose(){disposed=true;generation++;controller?.abort();guideAction?.abort();details.removeEventListener('toggle',onLayout);issues.removeEventListener('toggle',onLayout);},
  };

  /** Переключает обзор независимо от вложенных секций, не меняя карту или камеру. */
  function setOpen(open){
    if(panelOpen===open)return;
    panelOpen=open;
    if(!open)guideAction?.abort();
    root.hidden=!scope||!open;
    onLayout();
    if(open&&scope&&!data&&!loading)void refresh();
  }
}
