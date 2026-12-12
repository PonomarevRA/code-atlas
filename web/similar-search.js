import { $, el } from './dom.js';
import { normalizedSourcePath } from './folder-overview.js';
import { MAP_PAGE_SIZE, mapDetailPage, mapPartPath } from './progressive-map.js';

const LEVELS = ['projects', 'files', 'symbols'];
const ACTIONS = ['Найти проекты', 'Найти файлы', 'Найти символы'];
const LIMIT = 10;

/** Load just the progressive page containing the chosen raw ID. Never select by label. */
export async function readSimilarPage(api, map, row, signal) {
  if (!('groupId' in row) || !Number.isSafeInteger(row.groupOffset) || row.groupOffset < 0) {
    throw new Error('Нет адреса страницы узла. Повторите поиск.');
  }
  const page = {groupId:row.groupId, projectScope:row.codeProjectId,
    offset:Math.floor(row.groupOffset / MAP_PAGE_SIZE) * MAP_PAGE_SIZE};
  const data = await api(mapPartPath(map, 'map-group', page), undefined, {signal});
  const detail = mapDetailPage(data, map, page);
  if (!detail.nodes.some(node => node.id === row.id && normalizedSourcePath(node.file || node.source_file) === row.file)) {
    throw new Error('На странице нет выбранного символа. Обновите результаты.');
  }
  return {page, detail};
}

/** Separate query and three bounded result sets. Only selecting a symbol may change the map. */
export function createSimilarSearch({api, getScope, onSelect}) {
  const panel = $('similar-panel'), query = $('similar-query'), submit = $('similar-submit');
  const results = $('similar-results'), status = $('similar-status'), back = $('similar-back');
  let key = '', active = null, selection = null, stack = [], loading = false;

  /** A snapshot switch also invalidates replies from transports that ignore AbortSignal. */
  function scopeKey() {
    const {projectId, snapshotId} = getScope();
    return projectId && snapshotId ? JSON.stringify([projectId, snapshotId]) : '';
  }
  /** Keep cancellation available while a page or a symbol is pending. */
  function controls() {
    query.disabled = !key || loading;
    submit.disabled = query.disabled || !query.value.trim() || Boolean(active);
    results.inert = Boolean(active) || loading;
    results.setAttribute('aria-busy', String(Boolean(active)));
  }
  /** Release the previous request without touching the ordinary search or the selected map. */
  function cancel() {
    active?.abort();
    active = selection = null;
    controls();
  }
  /** Map navigation takes priority over a pending selection, while a query may finish in place. */
  function cancelTransition() {
    if (!selection) return;
    cancel();
    status.textContent = 'Переход отменён.';
  }
  /** Show the selected scope independently from the editable search text. */
  function render(focus = false) {
    const frame = stack.at(-1), depth = stack.length - 1;
    submit.textContent = ACTIONS[depth];
    back.hidden = depth === 0;
    back.textContent = depth === 2 ? '← К файлам' : '← К проектам';
    $('similar-scope').textContent = [frame.project, frame.file].filter(Boolean).join(' / ');
    results.replaceChildren();
    status.textContent = frame.notice || '';
    for (const row of frame.rows || []) {
      const button = el('button', undefined, 'navigation-result');
      button.type = 'button';
      button.append(el('strong', row.label));
      const extra = [];
      if (depth === 0) {
        if (row.path && row.path !== row.label) extra.push(row.path);
        if (Number.isInteger(row.fileCount)) extra.push('Файлов ' + row.fileCount);
      } else if (depth === 1 && row.file !== row.label) extra.push(row.file);
      else if (depth === 2 && row.line) extra.push('Строка ' + row.line);
      if (row.score === 0) extra.push('Без совпадения');
      extra.push(['К файлам →', 'К символам →', 'На карте →'][depth]);
      button.append(el('small', extra.join(' · ')));
      button.addEventListener('click', () => choose(frame, row));
      results.append(button);
    }
    controls();
    if (focus) (results.children[frame.index || 0] || query).focus();
  }
  /** Invalidate previous project data before allowing any navigation. */
  function sync(options = {}) {
    loading = options.loading ?? loading;
    const next = scopeKey();
    if (!stack.length || next !== key) {
      cancel();
      key = next;
      stack = [{}];
      query.value = '';
      render();
    } else if (active && (panel.hidden || loading)) {
      cancel();
      render();
    }
    controls();
  }
  /** Send only the current level and query. Editing a term retains the chosen project and file. */
  async function search() {
    const text = query.value.trim();
    if (!key || key !== scopeKey() || !text || loading || active || panel.hidden) return;
    const frame = stack.at(-1);
    const {projectId, snapshotId} = getScope();
    const request = active = new AbortController();
    controls();
    status.textContent = 'Ищем похожие…';
    try {
      const body = {snapshotId, query:text, explore:true, limit:LIMIT,
        codeProjectId:frame.codeProjectId, file:frame.file};
      const data = await api('/projects/' + encodeURIComponent(projectId) + '/search-nodes', body, {signal:request.signal});
      if (active !== request || scopeKey() !== key) return;
      if (data.snapshotId !== snapshotId || data.level !== LEVELS[stack.length - 1]
          || data.sourceKind !== 'map-similarity' || data.approximate !== true || !Array.isArray(data.results)) {
        throw new Error('Ответ не соответствует текущей карте. Повторите поиск.');
      }
      frame.rows = data.results.slice(0, LIMIT).filter(row => row?.label && row.codeProjectId
        && (!frame.codeProjectId || row.codeProjectId === frame.codeProjectId && row.file)
        && (!frame.file || row.file === frame.file && row.id));
      frame.index = 0;
      frame.notice = frame.rows.length ? '' : 'Совпадений нет. Измените запрос.';
      if (frame.rows.length && frame.rows.every(row => row.score === 0)) {
        frame.notice = 'Совпадений нет. Показаны первые записи. Уточните запрос в этой области.';
      } else if (data.truncated && frame.rows.length) frame.notice = 'Показаны первые ' + frame.rows.length + '. Уточните запрос.';
      if (data.scopeTruncated) frame.notice += ' Поиск охватывает часть списка.';
    } catch (error) {
      if (active === request) frame.notice = error.message || 'Ошибка поиска. Повторите запрос.';
    } finally {
      if (active === request) {
        active = null;
        if (scopeKey() === key) render(panel.contains(document.activeElement) || document.activeElement === query);
        else sync();
      }
    }
  }
  /** Capture the selected row to restore keyboard focus without another network request. */
  async function choose(frame, row) {
    if (frame !== stack.at(-1) || active || panel.hidden || loading || key !== scopeKey()) return;
    frame.index = frame.rows.indexOf(row);
    frame.query = query.value;
    if (stack.length < 3) {
      const project = frame.project || row.path || row.label;
      stack.push({project, codeProjectId:row.codeProjectId, file:stack.length === 2 ? row.file : undefined});
      render();
      back.focus();
      return search();
    }
    const request = active = new AbortController();
    selection = request;
    controls();
    status.textContent = 'Открываем символ…';
    try {
      const opened = await onSelect(row, {signal:request.signal});
      if (active === request) status.textContent = opened ? 'Выбран ' + row.label : 'Переход отменён.';
    } catch (error) {
      if (active === request) status.textContent = error.message;
    } finally {
      if (active === request) { active = selection = null; controls(); }
    }
  }
  /** Return to the exact previous result set, including its original query. */
  function previous() {
    if (stack.length < 2) return;
    cancel();
    stack.pop();
    query.value = stack.at(-1).query;
    render(true);
  }
  $('similar-form').addEventListener('submit', event => { event.preventDefault(); void search(); });
  query.addEventListener('input', () => {
    cancel();
    const frame = stack.at(-1);
    frame.rows = null;
    frame.notice = '';
    render();
  });
  back.addEventListener('click', previous);
  panel.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    if (stack.length > 1) previous();
    else { cancel(); render(); query.focus(); }
  });
  sync();
  return {sync, cancelTransition};
}
