/** A read-only inspector for one pinned snapshot. All repository text is untrusted. */
import {el} from './dom.js';
import {requestJson} from './bounded-request.js';

/** Use the host's native, keyboard-accessible buttons for navigation and retry. */
function action(label, run, className) {
  const button = el('button', label, className);
  button.type = 'button';
  button.addEventListener('click', run);
  return button;
}

/** A zero count means the captured imports gave no evidence, not proof of isolation. */
function renderCoverage(coverage) {
  const summary = coverage.partial ? 'Покрытие частичное.' : 'Статический анализ.';
  const facts = [summary, `Файлов: ${coverage.files}. Импортов: ${coverage.imports}.`];
  const headers = coverage.includeCoverage;
  if (headers?.raw) {
    facts.push(`Локальных #include: ${coverage.includes}, между блоками: ${coverage.crossBlockIncludes}.`);
    if (headers.external) facts.push(`Внешних заголовков: ${headers.external}.`);
    if (headers.unresolved) facts.push(`Не найдены в снимке: ${headers.unresolved}.`);
    if (headers.ambiguous || headers.uncertain) facts.push(`Неоднозначных или неподтверждённых #include: ${headers.ambiguous + headers.uncertain}.`);
  }
  if (coverage.unresolved) facts.push(`Не удалось разрешить: ${coverage.unresolved}.`);
  if (coverage.external) facts.push(`Внешних: ${coverage.external}.`);
  if (coverage.uncertain) facts.push(`Неоднозначных: ${coverage.uncertain}.`);
  return el('p', facts.join(' '), 'muted');
}

/** Render only the current page and retain the server's continuation offset. */
function renderList(page, load) {
  const folders = page.grouping === 'folder';
  let caption = 'Знак :: отмечает предполагаемую область по именам файлов и импортам.';
  if (folders) caption = page.depth === 1 ? 'Папки верхнего уровня.' : 'Папки до второго уровня.';
  const toggle = action(folders ? 'Выделить функциональные блоки' : 'Только папки',
    () => load({grouping:folders ? 'functional' : 'folder', depth:2}));
  const nodes = [el('p', caption), toggle];
  if (page.coverage.includeCoverage?.raw) {
    const depth = page.depth === 1 ? 2 : 1;
    nodes.push(action(depth === 1 ? 'Верхний уровень папок' : 'Два уровня папок', () => load({grouping:'folder', depth})));
  }
  nodes.push(renderCoverage(page.coverage));
  if (!page.items.length) nodes.push(el('p', 'В этом снимке блоки кода не найдены.'));
  for (const block of page.items) {
    const button = action(undefined, () => load({blockId:block.id}), 'module-block');
    button.append(el('strong', block.id === '.' ? 'Корень репозитория' : block.id),
      el('span', block.responsibility),
      el('span', `Файлов: ${block.fileCount} · Импорты · Входящих блоков: ${block.incomingCount} · Исходящих: ${block.outgoingCount}`));
    if (block.incomingIncludesCount || block.outgoingIncludesCount) {
      button.append(el('span', `#include · Входящих блоков: ${block.incomingIncludesCount} · Исходящих: ${block.outgoingIncludesCount}`));
    }
    nodes.push(button);
  }
  return nodes;
}

/** The server can shorten any page for its byte budget, so keep the actual prior offsets. */
function renderPager(page, request, load) {
  const {offset = 0, previous = []} = request;
  const nav = el('nav');
  nav.setAttribute('aria-label', 'Страницы результатов');
  if (previous.length) nav.append(action('Назад', () => load({...request, offset:previous.at(-1), previous:previous.slice(0,-1)})));
  nav.append(el('span', `${offset + 1}–${offset + page.items.length} из ${page.total}`));
  if (page.nextOffset != null) nav.append(action('Далее', () => load({...request, offset:page.nextOffset, previous:[...previous, offset]})));
  return nav;
}

/** Keep source line numbers and the target file in the original direction of the dependency. */
function renderImport(site) {
  const source = site.file + (site.line ? ':' + site.line : '');
  if (site.relation === 'includes') {
    return el('p', `${source} → ${site.targetFile} · #include · ${site.provider} · ${site.confidence}`);
  }
  return el('p', source + ' → ' + site.targetFile + (site.deferred ? ' · отложенный' : ''));
}

/** Keep direction explicit even for reciprocal imports and long repository paths. */
function renderNeighbors(heading, neighbors, load) {
  const group = el('section');
  group.append(el('h4', heading));
  if (!neighbors.length) group.append(el('p', 'Связи не найдены.', 'muted'));
  for (const edge of neighbors) {
    const label = edge.id === '.' ? 'Корень репозитория' : edge.id;
    const item = el('div', undefined, 'module-neighbor');
    item.append(action(`${label} · ${edge.count}`, () => load({blockId:edge.id})));
    if (edge.evidence?.length) {
      const examples = el('details');
      const label = edge.evidence[0].relation === 'includes' ? '#include' : 'Импорты';
      examples.append(el('summary', `${label} · ${edge.evidence.length} из ${edge.count}`));
      for (const site of edge.evidence) examples.append(renderImport(site));
      item.append(examples);
    }
    group.append(item);
  }
  return group;
}

/** Distinguish an imported symbol from an explicitly declared public interface. */
function renderInterfaces(interfaces) {
  const group = el('section');
  group.append(el('h4', 'Публичные интерфейсы'));
  if (!interfaces.length) group.append(el('p', 'Подтверждённых интерфейсов не найдено.', 'muted'));
  for (const item of interfaces) {
    const basis = item.basis === 'declared-public' ? 'Публичное объявление' : 'Импортируется из другого блока';
    const entry = el('div');
    entry.append(el('strong', item.name), el('p', basis), el('code', item.file + (item.line ? ':' + item.line : '')));
    group.append(entry);
  }
  return group;
}

/** Advice stays separate from observed files and imports. */
function renderAdvice(recommendations) {
  const group = el('section');
  group.append(el('h4', 'Варианты декомпозиции'), el('p', 'Гипотезы для проверки перед переносом кода.', 'muted'));
  for (const recommendation of recommendations) {
    group.append(el('strong', recommendation.reason));
    if (recommendation.suggestedFolder) group.append(el('p', 'Возможная папка — ' + recommendation.suggestedFolder));
    if (recommendation.files.length) group.append(el('p', 'В одной группе файлов — ' + recommendation.files.join(', ')));
    if (recommendation.functions.length) group.append(el('p', 'Связанные функции — ' + recommendation.functions.join(', ')));
  }
  return group;
}

/** Open related blocks directly, even if they belong to another page. */
function renderDetail(block, coverage, load, back) {
  const files = el('details');
  files.append(el('summary', `Файлы блока · ${block.files.length} из ${block.fileCount}`));
  for (const path of block.files) files.append(el('p', path));
  const nodes = [action('← К списку блоков', back), el('h4', block.label), el('code', block.id),
    el('p', block.responsibility), files];
  if (coverage.imports) nodes.push(action('Все импорты блока', () => load({blockId:block.id, collection:'imports'})));
  if (coverage.includes) nodes.push(action('Все #include блока', () => load({blockId:block.id, collection:'includes'})));
  if (coverage.partial || block.truncated) nodes.push(el('p', 'Данные показаны частично.', 'muted'));
  nodes.push(renderNeighbors('Кто импортирует этот блок', block.incoming, load),
    renderNeighbors('Какие блоки он импортирует', block.outgoing, load));
  if (coverage.includes) {
    nodes.push(renderNeighbors('Кто подключает его заголовки', block.incomingIncludes, load),
      renderNeighbors('Чьи заголовки он подключает', block.outgoingIncludes, load));
  }
  nodes.push(renderInterfaces(block.interfaces));
  if (block.interfaceCount > block.interfaces.length) {
    nodes.push(action(`Все интерфейсы · ${block.interfaceCount}`, () => load({blockId:block.id, collection:'interfaces'})));
  }
  if (block.recommendations.length) nodes.push(renderAdvice(block.recommendations));
  return nodes;
}

/** Commit only the most recent request. Closing the host rail stops transport and drops late results. */
export function mountModuleBlocks({projectId, snapshotId, signal, isCurrent, fetcher, title, status, content}) {
  let pending;
  let lastList, lastDetail;
  signal.addEventListener('abort', () => pending?.abort(), {once:true});

  /** Keep the current page readable until the next one has been checked. */
  async function load(request = {}) {
    if (!isCurrent()) return;
    pending?.abort();
    const controller = pending = new AbortController();
    const {blockId, offset = 0, collection, grouping = lastList?.page.grouping || 'functional'} = request;
    const depth = request.depth ?? lastList?.page.depth ?? 2;
    const visible = () => !controller.signal.aborted && isCurrent();
    if (status.contains(document.activeElement)) title.focus();
    status.textContent = blockId ? 'Загружаем связи блока…' : 'Загружаем блоки…';
    content.setAttribute('aria-busy', 'true');
    try {
      const page = await requestJson('/api/projects/' + encodeURIComponent(projectId) + '/module-blocks', {
        method:'POST', headers:{'Content-Type':'application/json'}, signal:controller.signal,
        body:JSON.stringify({snapshotId, depth, offset, limit:20, blockId, collection, grouping}),
      }, {fetcher, activity:false});
      if (!visible()) return;
      if (page.snapshotId !== snapshotId || page.grouping !== grouping || (page.depth != null && page.depth !== depth) ||
          !Array.isArray(page.items) || !page.coverage ||
          (collection && (page.collection !== collection || page.blockId !== blockId)) ||
          (blockId && !collection && page.items[0]?.id !== blockId)) throw new Error('Unexpected block response');
      const focusInContent = content.contains(document.activeElement);
      showPage(page, request);
      status.textContent = '';
      if (focusInContent) title.focus();
    } catch (error) {
      if (!visible()) return;
      if (error.status === 409) status.textContent = 'Снимок изменился. Обновите карту.';
      else if (error.status === 413) status.textContent = 'Снимок превышает лимит анализа блоков. Остальная карта доступна.';
      else status.replaceChildren(el('p', 'Не удалось загрузить блоки.'), action('Повторить', () => load(request)));
    } finally {
      if (visible()) content.setAttribute('aria-busy', 'false');
    }
  }

  /** Preserve at most one summary and one detail, never the full navigation history. */
  function showPage(page, request) {
    const {blockId, collection} = request;
    let nodes;
    if (collection) {
      nodes = [action('← К блоку', () => restore(lastDetail)), el('code', blockId)];
      if (collection === 'interfaces') nodes.push(renderInterfaces(page.items));
      else {
        const headers = collection === 'includes';
        nodes.push(el('h4', headers ? 'Локальные #include, сначала между блоками' : 'Импорты блока, включая внутренние'));
        if (!page.items.length) nodes.push(el('p', headers ? 'Локальные #include не найдены.' : 'Импорты не найдены.'));
        for (const site of page.items) nodes.push(renderImport(site));
      }
    } else if (blockId) {
      nodes = renderDetail(page.items[0], page.coverage, load, () => restore(lastList));
      lastDetail = {page, request};
    } else {
      nodes = renderList(page, load);
      lastList = {page, request};
      lastDetail = null;
    }
    if (request.previous?.length || page.nextOffset != null) nodes.push(renderPager(page, request, load));
    content.replaceChildren(...nodes);
  }

  /** Return immediately, discarding any in-flight navigation. */
  function restore({page, request}) {
    if (!isCurrent()) return;
    pending?.abort();
    showPage(page, request);
    content.setAttribute('aria-busy', 'false');
    status.textContent = '';
    title.focus();
  }

  return load();
}
