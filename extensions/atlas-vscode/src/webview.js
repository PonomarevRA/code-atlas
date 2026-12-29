'use strict';

const {randomBytes} = require('node:crypto');

/** Экранирует данные проекта для текста и значений в двойных кавычках. */
function escape(value) {
  return String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}

const glyphs = {
  back: 'M13 8H3m5-5L3 8l5 5',
  refresh: 'M13 7a5.2 5.2 0 1 0-.7 3.7M13 3v4H9',
  explore: 'M4 5v6M4 9c0-3 8 0 8-4M2 3a2 2 0 1 0 4 0a2 2 0 1 0-4 0M2 13a2 2 0 1 0 4 0a2 2 0 1 0-4 0M10 3a2 2 0 1 0 4 0a2 2 0 1 0-4 0',
  incoming: 'M8 14V2M3 7l5-5 5 5',
  outgoing: 'M8 2v12M3 9l5 5 5-5',
  refs: 'M7 5l2-2a3 3 0 0 1 4 4l-2 2M5 7l-2 2a3 3 0 0 0 4 4l2-2M6 10l4-4',
  chevron: 'M6 3l5 5-5 5',
};

/** Иконки декоративные, имя принадлежит самой кнопке. */
function icon(name) {
  return `<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="${glyphs[name]}"/></svg>`;
}

/** Обе группы действий используют те же команды, что и меню редактора. */
function controls({mode, depth, canBack, status}, showDepth) {
  const loading = status === 'loading' ? 'disabled' : '';
  const disabled = canBack ? '' : 'disabled';
  const steps = [1, 2, 3].map(n => `
    <button data-depth="${n}" aria-pressed="${depth === n}" ${loading}>${n}</button>`).join('');
  return `<header data-ag-width="fill">
    <div class="actions">
      <button data-action="back" title="Назад" aria-label="Назад" ${disabled}>${icon('back')}</button>
      <div class="choices" role="group" aria-label="Символ">
        <button data-mode="method" aria-pressed="${mode === 'method'}" ${loading}>Метод</button>
        <button data-mode="variable" aria-pressed="${mode === 'variable'}" ${loading}>Переменная</button>
      </div>
      <button data-action="refresh" title="Обновить" aria-label="Обновить" ${loading}>${icon('refresh')}</button>
    </div>
    ${showDepth ? `<div class="steps" role="group" aria-label="Глубина">
      <span>Глубина</span>${steps}
    </div>` : ''}
  </header>`;
}

/**
 * Одно ребро даёт одну строку. Дочерние ветви раскрываются у первого
 * кратчайшего пути, поэтому видны и циклы, и оба пути к общему узлу.
 */
function branches(graph, nodes, incoming, depth) {
  const neighbors = new Map();
  for (const edge of graph.edges) {
    const parent = incoming ? edge.to : edge.from;
    const child = incoming ? edge.from : edge.to;
    if (!nodes.has(parent) || !nodes.has(child)) continue;
    if (!neighbors.has(parent)) neighbors.set(parent, []);
    neighbors.get(parent).push({node: nodes.get(child), label: edge.label});
  }
  const root = {node: nodes.get(graph.rootId), level: 0, children: []};
  const queue = [root];
  const seen = new Set([graph.rootId]);
  for (const row of queue) {
    if (row.level >= depth) continue;
    for (const entry of neighbors.get(row.node.id) || []) {
      const child = {...entry, level: row.level + 1, children: [], via: row.node.label};
      row.children.push(child);
      if (!seen.has(child.node.id)) {
        seen.add(child.node.id);
        queue.push(child);
      }
    }
  }
  return root.children;
}

/** Показывает обе координаты в подсказке, путь и номер строки всегда видны. */
function nodeMarkup({node, level, via, label}) {
  const id = escape(node.id);
  const name = escape(node.label);
  const file = escape(node.file);
  const line = escape(node.line);
  const location = file + ':' + line + (node.column ? ':' + escape(node.column) : '');
  const relation = [];
  if (label && label.toLowerCase() !== 'вызов') relation.push(escape(label));
  if (level > 1) relation.push('через ' + escape(via));
  const description = relation.length ? `<span class="relation">${relation.join(' · ')}</span>` : '';
  const explore = `Показать связи для ${name} (${location})`;
  return `<div class="node level-${level}">
    <button class="open" data-id="${id}" data-action="open" title="Открыть ${location}">
      <span class="dot" aria-hidden="true"></span>
      <span class="info" data-ag-width="content" data-ag-width-min-em="5">
        <bdi class="name"><span class="sr-only">Открыть </span>${name}</bdi>
        <span class="location"><bdi>${file}</bdi><strong>:${line}</strong></span>
        ${description}
      </span>
    </button>
    ${level ? `<button class="explore" data-id="${id}" data-action="explore"
      title="${explore}" aria-label="${explore}">${icon('explore')}</button>` : ''}
  </div>`;
}

/** Выводит строки в порядке ветвей. Индекс связывает дорожку с родителем в этой секции. */
function section(direction, title, children) {
  if (!children.length) return '';
  const rows = [];
  /** Нулевой родитель — значок в заголовке. Глубина ограничена тремя переходами. */
  function append(branch, parent) {
    for (const row of branch) {
      const index = rows.push(`<li data-parent="${parent}">${nodeMarkup(row)}</li>`);
      append(row.children, index);
    }
  }
  append(children, 0);
  return `<details open class="${direction}">
    <summary><span class="direction">${icon(direction)}</span>${title}
      <span class="count">${rows.length}</span>${icon('chevron')}</summary>
    <svg class="lanes" aria-hidden="true"></svg>
    <ol>${rows.join('')}</ol>
  </details>`;
}

/** Отделяет языковые ссылки без потока данных от направленных связей Atlas. */
function graphMarkup({graph, mode, depth}, references) {
  const nodes = new Map(graph.nodes.map(node => [node.id, node]));
  const root = nodes.get(graph.rootId);
  if (!root) return '<p role="alert">Не найден выбранный символ. Обновите граф.</p>';
  let sections;
  if (references) {
    sections = section('refs', 'Места использования', branches(graph, nodes, false, 1));
  } else {
    const method = mode === 'method';
    const limit = graph.source === 'VS Code · выражения' ? 1 : depth;
    sections = section('incoming', method ? 'Кто вызывает' : 'Откуда значение', branches(graph, nodes, true, limit));
    sections += section('outgoing', method ? 'Что вызывает' : 'Куда передаётся', branches(graph, nodes, false, limit));
  }
  const warnings = graph.warnings.map(warning => `<p class="warning">${escape(warning)}</p>`).join('');
  return `<main aria-label="${escape(graph.title)}" data-ag-width="fill">
    ${nodeMarkup({node: root, level: 0, label: references ? root.kind : ''})}
    <div class="source">${escape(graph.source)}</div>
    <div role="status">${warnings}</div>
    ${sections || '<p role="status">Связей для выбранного символа нет.</p>'}
  </main>`;
}

/** Выдаёт отдельное состояние, исключая действия со старым графом при ошибке. */
function statusMarkup({status, message}) {
  const defaults = {
    empty: 'Поставьте курсор на имя метода или переменной и выберите режим.',
    loading: 'Ищем связи…',
    error: 'Не удалось загрузить связи.',
  };
  const error = status === 'error';
  return `<main data-ag-width="fill"><p role="${error ? 'alert' : 'status'}">${escape(message || defaults[status])}</p>
    ${error ? '<button class="retry" data-action="refresh">Повторить</button>' : ''}
  </main>`;
}

/** Формирует документ WebviewView. Скрипт и стили загружаются из media расширения. */
function render(webview, extensionUri, state) {
  const {Uri} = require('vscode');
  const resource = name => escape(webview.asWebviewUri(Uri.joinPath(extensionUri, 'media', name)));
  const nonce = randomBytes(18).toString('base64');
  const ready = state.status === 'ready' && state.graph;
  const refs = ready && state.graph.source === 'VS Code · ссылки';
  const showDepth = ready && !refs && state.graph.source !== 'VS Code · выражения';
  return `<!doctype html>
<html lang="ru"><head>
  <meta charset="utf-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; style-src ${escape(webview.cspSource)}; script-src 'nonce-${nonce}'">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Зависимости</title>
  <link rel="stylesheet" href="${resource('graph.css')}">
  <script defer nonce="${nonce}" src="${resource('graph.js')}"></script>
</head><body>
  ${controls(state, showDepth)}
  ${ready ? graphMarkup(state, refs) : statusMarkup(state)}
</body></html>`;
}

module.exports = {render};
