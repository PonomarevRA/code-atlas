'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');
const {render} = require('../src/webview');

const webview = {
  cspSource: 'https://assets.example',
  asWebviewUri: value => 'https://assets.example/' + value,
};

/** Подменяет только Uri.joinPath на время синхронного вызова без редактора. */
function html(state) {
  const load = Module._load;
  try {
    Module._load = function (name, ...args) {
      if (name === 'vscode') return {Uri: {joinPath: (...parts) => parts.join('/')}};
      return load.call(this, name, ...args);
    };
    return render(webview, 'plugin', {mode: 'method', depth: 2, status: 'ready', ...state});
  } finally {
    Module._load = load;
  }
}

/** Два направления, общий вызываемый метод и рекурсивный вызов. */
function graph() {
  const nodes = ['root', 'caller', 'left', 'right', 'shared'].map((id, i) =>
    ({id, label: id, file: 'src/' + id + '.js', line: i + 1, column: 2}));
  const edges = [
    ['caller', 'root'], ['root', 'left'], ['root', 'right'],
    ['left', 'shared'], ['right', 'shared'], ['shared', 'shared'],
  ].map(([from, to]) => ({from, to, label: 'вызов'}));
  return {nodes, edges, title: 'root', rootId: 'root', source: 'Atlas', warnings: []};
}

test('Глубина, направления и общий узел остаются видны без бесконечного обхода', () => {
  const first = html({graph: graph(), depth: 1});
  assert.match(first, /Кто вызывает[\s\S]*src\/caller.js[\s\S]*Что вызывает[\s\S]*src\/left.js/);
  assert.doesNotMatch(first, /shared/);
  const second = html({graph: graph()});
  assert.match(second, /через left[\s\S]*через right/);
  assert.equal(second.match(/data-id="shared" data-action="open"/g).length, 2);
  const third = html({graph: graph(), depth: 3});
  assert.equal(third.match(/data-id="shared" data-action="explore"/g).length, 3);
  assert.match(third, /через shared/);
  assert.match(third, /Открыть src\/shared.js:5:2/);
  assert.doesNotMatch(third, /data-id="root" data-action="explore"/);
});

test('Ссылки без направления и одношаговые присваивания различимы', () => {
  const value = graph();
  value.source = 'VS Code · ссылки';
  value.edges = [{from: 'root', to: 'left', label: 'Чтение'}];
  const refs = html({mode: 'variable', graph: value});
  assert.match(refs, /Места использования[\s\S]*Чтение/);
  assert.doesNotMatch(refs, /Кто вызывает|Что вызывает|Откуда значение|Куда передаётся|data-depth/);
  const flow = html({mode: 'variable', graph: {...graph(), source: 'VS Code · выражения'}});
  assert.match(flow, /Откуда значение[\s\S]*caller[\s\S]*Куда передаётся[\s\S]*left/);
  assert.doesNotMatch(flow, /data-depth|shared/);
  assert.match(html({mode: 'variable', graph: graph()}), /data-depth="2" aria-pressed="true"/);
});

test('Текст проекта и ошибки остаются текстом, скрипт имеет разовый nonce', () => {
  const payload = '"><script>alert(1)</script><img src=x onerror="attack()">';
  const value = graph();
  Object.assign(value.nodes[0], {file: payload, label: payload});
  value.edges[0].label = payload;
  Object.assign(value, {source: payload, title: payload, warnings: [payload]});
  const page = html({graph: value});
  const nonce = page.match(/script-src 'nonce-([^']+)'/)[1];
  assert.ok(page.includes('nonce="' + nonce + '"'));
  assert.ok(!html({graph: value}).includes(nonce));
  assert.match(page, /default-src 'none'/);
  assert.match(page, /https:\/\/assets.example\/plugin\/media\/graph.js/);
  assert.doesNotMatch(page, /unsafe-inline|unsafe-eval/);
  for (const body of [page, html({status: 'error', message: payload})]) {
    assert.match(body, /&quot;&gt;&lt;script&gt;/);
    assert.doesNotMatch(body, /<script>|<img/);
  }
});

test('До результата и при ошибке нет переходов по устаревшему графу', () => {
  for (const status of ['empty', 'loading', 'error']) {
    const page = html({status, graph: graph()});
    assert.doesNotMatch(page, /data-depth|data-id/);
    assert.match(page, /data-action="back"[^>]*disabled/);
    if (status === 'error') assert.match(page, /role="alert"[\s\S]*Повторить/);
  }
  assert.match(html({graph: {...graph(), edges: []}}), /Связей для выбранного символа нет/);
});
