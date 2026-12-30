/** A snapshot-scoped workspace. History retains bounded pages rather than whole project graphs. */
import {el} from './dom.js';
import {createField} from './vendor/ag-design/index.js';
import {action, fileCaption, locationOf, pager, renderTree} from './call-map-tree.js';

/** Bind once to the workspace. Search and tree requests have separate cancellation lifetimes. */
export function createCallMap(panel, request, source, shortcuts = document) {
  const part = name => panel.querySelector('.cm-' + name);
  const rows = part('rows'), scroll = part('scroll'), status = part('status');
  const matches = part('matches'), found = part('found'), suggestions = part('suggestions');
  const field = createField({id: 'call-query', type: 'search', label: 'Поиск по вызовам', placeholder: 'Метод или файл'});
  const query = field.querySelector('input');
  field.dataset.agFormField = '';
  field.querySelector('.ag-field__label').id = 'call-query-label';
  query.setAttribute('aria-labelledby', 'call-query-label');
  query.autocomplete = 'off';
  query.spellcheck = false;
  query.maxLength = 160;
  query.setAttribute('aria-keyshortcuts', '/');
  part('query').append(field);
  const previous = [], next = [];
  const back = action('←', 'Назад по вызовам', () => restore(previous, next));
  const forward = action('→', 'Вперёд по вызовам', () => restore(next, previous));
  part('history').append(back, forward, el('strong', 'Карта вызовов'));
  const filters = new Map();
  for (const [side, label] of [['both', 'Все'], ['incoming', 'Вызывают'], ['outgoing', 'Вызывает']]) {
    const button = action(label, label, () => {
      cancelTree();
      state.filter = side;
      display();
    });
    filters.set(side, button);
    part('filters').append(button);
  }
  let scope, state, treeRequest, searchRequest, timer, redraw;
  let wide;
  const observer = new ResizeObserver(() => {
    // Switch the entry list only on crossing the layout breakpoint. Keep manual toggles intact.
    const columns = getComputedStyle(panel).display === 'grid';
    if (wide !== columns) suggestions.open = columns;
    wide = columns;
    redraw?.();
  });

  /** Narrow maps share a single vertical scroller with their toolbar and finder. */
  function viewport() {
    return getComputedStyle(panel).display === 'grid' ? scroll : panel;
  }

  /** A stale server reply is not interchangeable with the same ordinal in a different snapshot. */
  async function read(params, controller) {
    const {project, snapshotId} = scope;
    const url = '/projects/' + encodeURIComponent(project) + '/map-calls?' + new URLSearchParams({snapshotId, ...params});
    const result = await request(url, undefined, {signal: controller.signal});
    if (controller.signal.aborted) return;
    if (result.snapshotId !== snapshotId) throw new Error('Снимок изменился. Откройте карту заново.');
    return result;
  }

  /** Cancel a pending navigation before changing focus, history or the direction filter. */
  function cancelTree() {
    treeRequest?.abort();
    status.replaceChildren();
    rows.removeAttribute('aria-busy');
  }

  /** Commit a navigation only when the entire new page has arrived. Keep the last good page on error. */
  async function load(params, commit) {
    cancelTree();
    const controller = treeRequest = new AbortController();
    rows.setAttribute('aria-busy', 'true');
    status.textContent = 'Загружаем вызовы…';
    try {
      const result = await read(params, controller);
      if (controller.signal.aborted) return;
      status.replaceChildren();
      commit(result);
    } catch (error) {
      if (!controller.signal.aborted) {
        const retry = action('Повторить', 'Повторить запрос карты', () => load(params, commit));
        status.replaceChildren(el('span', error.message || 'Не удалось открыть вызовы.'), retry);
      }
    } finally {
      if (!controller.signal.aborted) rows.removeAttribute('aria-busy');
    }
  }

  /** One compact declaration in the search results, entry points or recent history. */
  function link(node) {
    const button = action('Перейти', node.label + ' · ' + locationOf(node), () => visit(node));
    button.classList.add('cm-link');
    button.replaceChildren(el('bdi', node.label), fileCaption(node));
    return button;
  }

  /** Reset pending text matches independently from the focused branch. */
  function clearSearch() {
    clearTimeout(timer);
    searchRequest?.abort();
    matches.replaceChildren();
    found.textContent = '';
    suggestions.hidden = Boolean(query.value.trim());
  }

  /** Search either side of calls. A new keystroke invalidates results before the debounce timer. */
  async function search(offset = 0, focus = false) {
    clearSearch();
    const controller = searchRequest = new AbortController();
    found.textContent = 'Ищем…';
    try {
      const result = await read({query: query.value.trim(), offset}, controller);
      if (controller.signal.aborted) return;
      found.textContent = result.matches.length ? 'Результаты поиска' : 'Совпадений в вызовах нет';
      matches.replaceChildren(...result.matches.map(link));
      if (offset || result.more) matches.append(pager(offset, result.pageSize, result.more, start => search(start, true)));
      if (focus) matches.querySelector('button')?.focus();
    } catch (error) {
      if (!controller.signal.aborted) found.textContent = error.message;
    }
  }

  query.addEventListener('input', () => {
    clearSearch();
    if (query.value.trim()) timer = setTimeout(search, 240);
  });
  query.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.isComposing) matches.querySelector('button')?.click();
    if (event.key === 'Escape') { query.value = ''; clearSearch(); }
  });

  /** Keep the slash shortcut scoped to an open call map. */
  function shortcut(event) {
    if (!scope || query.disabled || event.key !== '/' || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey
        || event.target.closest?.('input,textarea,select,[contenteditable=true],dialog')) return;
    event.preventDefault();
    query.focus();
  }

  /** Position the selected method in the local scroller without moving Atlas panels or the document. */
  function focusCenter() {
    const center = part('current');
    if (!center) return;
    center.focus({preventScroll: true});
    const frame = viewport();
    frame.scrollTop += center.getBoundingClientRect().top - frame.getBoundingClientRect().top
      + (center.offsetHeight - frame.clientHeight) / 2;
  }

  /** Anchor an expanded row across reflow, especially for callers inserted above the row. */
  function display(anchor) {
    const y = anchor?.getBoundingClientRect().top;
    for (const [side, button] of filters) button.setAttribute('aria-pressed', String(state.filter === side));
    redraw = renderTree(rows, state, {visit, toggle, move, source});
    redraw();
    if (!anchor) return;
    const selector = anchor.dataset.toggle ? '[data-toggle="' + anchor.dataset.toggle + '"]' :
      '[data-page="' + anchor.dataset.page + '"]';
    const target = rows.querySelector(selector);
    if (target) {
      viewport().scrollTop += target.getBoundingClientRect().top - y;
      (target.querySelector('button:enabled') || target).focus({preventScroll: true});
    }
  }

  /** Keep the current page and direction when expanding one more generation inline. */
  function toggle(side, node, anchor) {
    if (state.branch?.side === side && state.branch.node.ord === node.ord) {
      cancelTree();
      state.branch = null;
      display(anchor);
      return;
    }
    load({ordinal: node.ord, direction: side}, result => {
      state.branch = {side, node, group: result[side]};
      display(anchor);
    });
  }

  /** Page only the requested direction. Its opposite and the focus remain visible. */
  function move(side, start, child, anchor) {
    const parent = child ? state.branch : state.page;
    load({ordinal: parent.node.ord, direction: side, [side]: start}, result => {
      if (child) parent.group = result[side];
      else {
        parent[side] = result[side];
        if (state.branch?.side === side) state.branch = null;
      }
      display(anchor);
    });
  }

  /** Rebuild recent destinations and direction controls after a successful focus change. */
  function navigate(focus) {
    query.value = '';
    clearSearch();
    back.disabled = !previous.length;
    forward.disabled = !next.length;
    const recent = part('recent');
    recent.replaceChildren();
    const seen = new Set([state.page.node.ord]);
    for (const entry of previous.slice().reverse()) {
      const {node} = entry.page;
      if (seen.has(node.ord)) continue;
      if (seen.size === 1) recent.append(el('strong', 'Недавние'));
      recent.append(link(node));
      seen.add(node.ord);
      if (seen.size === 5) break;
    }
    display();
    if (focus) focusCenter();
    else viewport().scrollTop = 0;
  }

  /** History stores at most 30 small neighborhoods per open map. */
  function visit(node) {
    if (node.ord === state?.page.node.ord) {
      cancelTree();
      navigate(true);
      return;
    }
    load({ordinal: node.ord}, page => {
      if (state) previous.push(state);
      if (previous.length > 30) previous.shift();
      next.length = 0;
      state = {page, filter: 'both'};
      navigate(true);
    });
  }

  /** Restore the entire branch and its pages without another server round trip. */
  function restore(from, to) {
    if (!from.length) return;
    cancelTree();
    to.push(state);
    state = from.pop();
    navigate(true);
  }

  /** Drop all data and subscriptions when the project, snapshot or view changes. */
  function hide() {
    if (!scope) return;
    scope = state = redraw = null;
    cancelTree();
    observer.disconnect();
    shortcuts.removeEventListener('keydown', shortcut);
    query.value = '';
    clearSearch();
    for (const name of ['recent', 'starts', 'lines', 'note', 'rows']) part(name).replaceChildren();
    previous.length = next.length = 0;
    panel.hidden = true;
    panel.parentElement.classList.remove('call-map-active');
  }

  /** An unrelated Atlas redraw must not reset the map or start another load. */
  function show(project, snapshotId) {
    if (scope && scope.project === project && scope.snapshotId === snapshotId) return;
    hide();
    if (!project || !snapshotId) return;
    scope = {project, snapshotId};
    panel.hidden = false;
    panel.parentElement.classList.add('call-map-active');
    wide = getComputedStyle(panel).display === 'grid';
    suggestions.open = wide;
    observer.observe(panel);
    shortcuts.addEventListener('keydown', shortcut);
    observer.observe(rows);
    back.disabled = forward.disabled = query.disabled = true;
    for (const button of filters.values()) button.disabled = true;
    load({}, page => {
      const partial = page.analysisStatus === 'partial' || page.omittedEdges;
      part('note').textContent = (partial ? 'Неполный снимок. ' : '') +
        'Статические вызовы · возможны предположительные связи. Строка открывает метод, + раскрывает ветку.';
      if (!page.node) {
        status.textContent = 'В этом снимке нет связей вызова. Другие связи доступны в «Ключевых узлах».';
        suggestions.hidden = true;
        return;
      }
      query.disabled = false;
      for (const button of filters.values()) button.disabled = false;
      part('starts').replaceChildren(...page.starts.map(link));
      state = {page, filter: 'both'};
      navigate(false);
    });
  }

  /** Reset to the current snapshot's entry points without reloading the workspace. */
  function reset() {
    if (!scope) return;
    const {project, snapshotId} = scope;
    hide();
    show(project, snapshotId);
  }

  return {show, hide, reset};
}
