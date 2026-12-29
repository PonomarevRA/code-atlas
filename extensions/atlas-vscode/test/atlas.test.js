'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const http = require('node:http');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const {queryAtlas} = require('../src/atlas');
const {analyze} = require('../src/query');
const {Session} = require('../src/session');

const file = 'Example.cs';
const source = 'class A {\n  void Show() { int x = 1; Use(x); }\n  void Use(int value) {}\n  void Run() => Show();\n}';
const hash = createHash('sha256').update(source).digest('hex');
const ids = {projectId: 'project1', snapshotId: 'snapshot1'};

/**
 * Поднимает локальный сервер только на время теста и фиксирует реальные HTTP-запросы.
 */
async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'atlas-vscode-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  await fs.writeFile(path.join(root, file), source);
  const project = {path: root, status: 'completed', id: ids.projectId, snapshotId: ids.snapshotId};
  const state = {projects: [project], requests: [], answer: methodResponse()};
  const server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    state.requests.push({url: req.url, method: req.method, body: body && JSON.parse(body)});
    if (state.respond) return state.respond(req, res);
    const result = req.url === '/api/projects' ? {projects: state.projects} : state.answer;
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify(result));
  });
  await new Promise((resolve, reject) => {
    server.on('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  t.after(() => new Promise(resolve => server.close(resolve)));
  state.options = {root, file, line: 2, column: 21, depth: 2, port: server.address().port, mode: 'method', hash};
  return state;
}

/**
 * Воспроизводит существенные поля compact-v1, включая независимую проверку соседей.
 */
function methodResponse() {
  return {
    ...ids, version: 'atlas-position-dependencies/compact-v1', view: 'compact',
    position: {file, line: 2}, status: 'resolved', anchorId: 'show', depth: 2,
    sourceProvenance: {file, snapshotId: ids.snapshotId, status: 'match',
      capturedSourceHash: hash, currentSourceHash: hash},
    dependencyFreshness: {status: 'match'}, coverage: {calls: {status: 'observed'}},
    nodes: [
      {id: 'show', label: '.Show()', kind: 'method', file, line: 2},
      {id: 'run', label: '.Run()', kind: 'method', file, line: 4},
      {id: 'use', label: '.Use()', kind: 'method', file, line: 3}
    ],
    edges: [
      {source: 'run', target: 'show', relation: 'calls', callSiteStatus: 'lexical-match'},
      {source: 'show', target: 'use', relation: 'calls', callSiteStatus: 'lexical-match'}
    ]
  };
}

/**
 * Возвращает поток с нулевым ID, предком, циклом и соседней ветвью потребления.
 */
function valueResponse() {
  const nodes = ['x', '1', 'x', 'value', 'other'].map((name, id) => ({
    id, name, file, line: 2, column: 21 + id, kind: id === 0 ? 'assignment' : 'read'
  }));
  return {...ids, trace: {
    status: 'partial', scope: 'resolved-calls', roots: [{point: file + ':2:21', node: 0, coverage: 'unknown'}],
    nodes, edges: [
      {from: 1, to: 0, relation: 'assign'}, {from: 0, to: 2, relation: 'read'},
      {from: 2, to: 3, relation: 'argument'}, {from: 3, to: 2, relation: 'read'},
      {from: 1, to: 4, relation: 'read'}
    ]
  }};
}

test('автообновление C# использует редактор до сохранения и только актуальный снимок после него', async t => {
  const {options, requests} = await fixture(t);
  const workspace = {fsPath: options.root, scheme: 'file'};
  const uri = {fsPath: path.join(options.root, file), scheme: 'file'};
  const point = {workspace, file, line: 2, column: 8, mode: 'method', depth: 2};
  let text = source;
  const doc = {
    uri, getText: () => text, version: 1, isDirty: false, lineCount: 5,
    lineAt: line => ({text: text.split('\n')[line]}),
  };
  const item = {uri, name: 'Show', kind: 1, selectionRange: {start: {line: 1, character: 7}}};
  const vscode = {
    Uri: {file: () => uri},
    Position: class { constructor(line, character) { Object.assign(this, {line, character}); } },
    workspace: {
      isTrusted: true, textDocuments: [doc], getWorkspaceFolder: () => ({uri: workspace}),
      openTextDocument: async () => doc,
      getConfiguration: () => ({get: (key, fallback) => key === 'port' ? options.port : fallback}),
    },
    SymbolKind: {File: 0},
    commands: {executeCommand: async name => name === 'vscode.prepareCallHierarchy' ? [item] : []},
  };
  let ready;
  const session = new Session(2, state => {
    if (state.status !== 'loading') ready?.(state);
  }, (point, signal, preview) => analyze(vscode, point, signal, undefined, preview));
  t.after(() => session.cancel());
  assert.equal((await session.show(point)).source, 'Atlas');
  const dirty = new Promise(resolve => { ready = resolve; });
  const end = {line: 4, character: 1};
  doc.version++;
  doc.isDirty = true;
  text = source + ' ';
  session.changed(uri, [{text: ' ', range: {start: end, end}}]);
  assert.equal((await dirty).graph.source, 'VS Code · вызовы');
  assert.equal(requests.length, 2);
  await fs.writeFile(uri.fsPath, text);
  doc.isDirty = false;
  const stale = await session.changed(uri);
  assert.equal(stale.source, 'VS Code · вызовы');
  assert.match(stale.warnings[0], /актуальность/);
  assert.equal(requests.at(-1).body.expectedSourceHash, createHash('sha256').update(text).digest('hex'));
  text = source;
  doc.version++;
  session.changed(uri, [{text: '', range: {start: end, end: {line: 4, character: 2}}}]);
  await fs.writeFile(uri.fsPath, text);
  assert.equal((await session.changed(uri)).source, 'Atlas');
  const read = ['/api/projects', '/api/projects/project1/position-dependencies'];
  assert.deepEqual(requests.map(req => req.url), [...read, ...read, ...read]);
});

test('выбор по точному пути, направления вызовов и ограничения compact-v1', async t => {
  const state = await fixture(t);
  const {root} = state.options;
  state.projects.unshift({...state.projects[0], path: root + '-copy', name: path.basename(root), id: 'other'});
  state.answer.truncated = true;
  state.answer.coverage.calls.status = 'partial';
  state.answer.edges.push({...state.answer.edges[1], source_location: 'L12'});
  const graph = await queryAtlas(state.options);
  assert.deepEqual(state.requests, [
    {method: 'GET', url: '/api/projects', body: ''},
    {method: 'POST', url: '/api/projects/project1/position-dependencies', body: {
      snapshotId: ids.snapshotId, file, line: 2, direction: 'both', depth: 2, view: 'compact',
      expectedSourceHash: hash, maxNodes: 32, maxEdges: 60
    }}
  ]);
  assert.equal(graph.source, 'Atlas');
  assert.equal(graph.title, 'Show()');
  assert.equal(graph.rootId, 'show');
  assert.deepEqual(graph.edges, [
    {from: 'run', to: 'show', label: 'вызов'}, {from: 'show', to: 'use', label: 'вызов'}
  ]);
  assert.match(graph.warnings.join(' '), /ограничил.*Часть вызовов/);
});

test('вложенный проект получает собственный путь и возвращает адреса рабочей папки', async t => {
  const state = await fixture(t);
  const folder = path.join(state.options.root, 'sub');
  await fs.mkdir(folder);
  await fs.writeFile(path.join(folder, file), source);
  state.projects.unshift({...state.projects[0], path: folder});
  state.projects[1].id = 'parent';
  const graph = await queryAtlas({...state.options, file: 'sub/' + file});
  assert.equal(state.requests[1].body.file, file);
  assert.equal(state.requests[1].url, '/api/projects/project1/position-dependencies');
  assert.ok(graph.nodes.every(node => node.file === 'sub/' + file));
});

test('позиция C# от единицы, корень 0, раздельный обход в обе стороны и цикл', async t => {
  const state = await fixture(t);
  state.answer = valueResponse();
  const options = {...state.options, mode: 'variable'};
  const graph = await queryAtlas({...options, depth: 1});
  assert.deepEqual(state.requests[1], {method: 'POST', url: '/api/projects/project1/trace-value',
    body: {snapshotId: ids.snapshotId, points: [file + ':2:21'], direction: 'both', budget: 120}});
  assert.equal(graph.rootId, '0');
  assert.equal(graph.title, 'x');
  assert.deepEqual(graph.nodes[0], {id: '0', label: 'x', file, line: 2, column: 21, kind: 'assignment'});
  assert.deepEqual(graph.edges, [
    {from: '1', to: '0', label: 'присваивание'}, {from: '0', to: '2', label: 'чтение'}
  ]);
  assert.match(graph.warnings.join(' '), /частично/);
  const deep = await queryAtlas({...options, depth: 3});
  assert.deepEqual(deep.nodes.map(node => node.id), ['0', '1', '2', '3']);
  assert.equal(deep.edges.length, 4);
});

test('ограничивает выдачу значений и сообщает об исчерпанном бюджете', async t => {
  const state = await fixture(t);
  state.answer = valueResponse();
  const trace = state.answer.trace;
  trace.status = 'budget-exhausted';
  for (let id = 5; id < 60; id++) {
    trace.nodes.push({...trace.nodes[1], id});
    trace.edges.push({from: 0, to: id, relation: 'read'});
  }
  const graph = await queryAtlas({...state.options, mode: 'variable'});
  assert.equal(graph.nodes.length, 32);
  assert.equal(graph.edges.length, 31);
  assert.match(graph.warnings.join(' '), /исчерпал.*ближайшая/);
});

test('отклоняет другой снимок, устаревшие исходники и неподтверждённые связи', async t => {
  const state = await fixture(t);
  for (const invalid of [
    {projectId: 'other'}, {snapshotId: 'old'}, {position: {file, line: 1}},
    {sourceProvenance: {...state.answer.sourceProvenance, currentSourceHash: '0'.repeat(64)}},
    {dependencyFreshness: {status: 'unknown'}}, {status: 'ambiguous'},
    {edges: [{...state.answer.edges[0], source: 'unknown'}]}, {edges: []}
  ]) {
    state.answer = {...methodResponse(), ...invalid};
    await assert.rejects(queryAtlas(state.options), /Atlas|несколько методов/);
  }
  state.answer = valueResponse();
  const options = {...state.options, mode: 'variable'};
  await assert.rejects(queryAtlas({...options, hash: '0'.repeat(64)}), /изменился/);
  state.answer.trace.roots[0].point = file + ':2:22';
  await assert.rejects(queryAtlas(options), /позицию/);
});

test('отсекает опасные пути и неподходящие настройки до отправки', async t => {
  const state = await fixture(t);
  for (const invalid of [
    {port: '8765@host'}, {port: 0}, {depth: 4}, {hash: 'tiny'}, {line: 0}, {column: -1},
    {file: '../outside.cs'}, {file: '/absolute.cs'}, {file: 'X:\\Example.cs'},
    {file: 'test.js', mode: 'variable'}
  ]) await assert.rejects(queryAtlas({...state.options, ...invalid}));
  assert.equal(state.requests.length, 0);
  state.answer.nodes[1].file = '../outside.cs';
  await assert.rejects(queryAtlas(state.options), /путь/);
});

test('проверяет конечную цель ссылки в ответе вложенного проекта', async t => {
  const state = await fixture(t);
  const root = state.options.root;
  const folder = path.join(root, 'sub');
  await fs.mkdir(folder);
  await fs.writeFile(path.join(folder, file), source);
  await fs.symlink(path.join(root, file), path.join(folder, 'outside.cs'));
  state.projects[0].path = folder;
  state.answer.nodes[1].file = 'outside.cs';
  await assert.rejects(queryAtlas({...state.options, file: 'sub/' + file}), /пределы/);
});

test('не запрашивает граф без однозначной карты и снимка', async t => {
  const state = await fixture(t);
  const project = state.projects[0];
  for (const list of [
    [], [{...project, snapshotAvailable: false}], [project, project],
    [{...project, id: '../projects'}], [{...project, path: project.path + '2'}]
  ]) {
    state.projects = list;
    await assert.rejects(queryAtlas(state.options), /Atlas/);
  }
  assert.ok(state.requests.every(req => req.method === 'GET'));
});

test('проверяет прямые вызовы на том же снимке при неизвестном дальнем вызове', async t => {
  const state = await fixture(t);
  const hidden = {...methodResponse(), status: 'unknown', anchorId: null, nodes: [], edges: [],
    dependencyFreshness: {status: 'unknown', reason: 'edge-call-site-unverified'}};
  const direct = {...methodResponse(), depth: 1};
  state.respond = (req, res) => {
    if (req.method === 'GET') return res.end(JSON.stringify({projects: state.projects}));
    res.end(JSON.stringify(state.requests.at(-1).body.depth === 1 ? direct : hidden));
  };
  const graph = await queryAtlas(state.options);
  assert.equal(state.requests.length, 3);
  assert.deepEqual(state.requests[2].body, {...state.requests[1].body, depth: 1});
  assert.match(graph.warnings[0], /только прямые вызовы/);
  direct.snapshotId = 'newer';
  await assert.rejects(queryAtlas(state.options), /снимок/);
  assert.equal(state.requests.length, 6);
  hidden.sourceProvenance.currentSourceHash = '0'.repeat(64);
  await assert.rejects(queryAtlas(state.options), /актуальность/);
  assert.equal(state.requests.length, 8);
});

test('не следует редиректам, ограничивает HTTP-ответ и обрабатывает отмену', async t => {
  const state = await fixture(t);
  state.respond = (_, res) => res.writeHead(302, {Location: '/other'}).end();
  await assert.rejects(queryAtlas(state.options), /HTTP 302/);
  assert.equal(state.requests.length, 1);
  state.respond = (_, res) => res.writeHead(409).end();
  await assert.rejects(queryAtlas(state.options), /устарел/);
  state.respond = (_, res) => res.end(' '.repeat(1024 * 1024 + 1));
  await assert.rejects(queryAtlas(state.options), /слишком велик/);
  const controller = new AbortController();
  state.respond = () => controller.abort();
  await assert.rejects(queryAtlas({...state.options, signal: controller.signal}), {name: 'AbortError'});
});

const {MethodCache} = require('../src/method-cache');

test('повторный вызов сверяет снимок и файлы, включая изменение соседа того же размера', async t => {
  const state = await fixture(t);
  const other = path.join(state.options.root, 'Other.cs');
  await fs.writeFile(other, source);
  const answer = state.answer;
  answer.nodes[2].file = 'Other.cs';
  answer.dependencyFreshness.verifiedFiles = 2;
  const options = {...state.options, cache: new MethodCache()};
  // На файловых системах с миллисекундным временем новая запись ещё считается нестабильной.
  await new Promise(resolve => setTimeout(resolve, 20));
  const first = await queryAtlas(options);
  first.nodes[0].file = 'overwritten';
  const again = await queryAtlas(options);
  assert.equal(again.nodes[0].file, file);
  assert.deepEqual(state.requests.map(req => req.method), ['GET', 'POST', 'GET']);
  await fs.writeFile(other, source.replace('Use', 'Get'));
  answer.dependencyFreshness.status = 'changed';
  await assert.rejects(queryAtlas(options), /актуальность/);
  assert.equal(state.requests.at(-1).method, 'POST');
  answer.dependencyFreshness.status = 'match';
  await new Promise(resolve => setTimeout(resolve, 20));
  await queryAtlas(options);
  state.projects[0].snapshotId = 'otherSnapshot';
  await assert.rejects(queryAtlas(options), /снимок/);
  assert.equal(state.requests.at(-1).body.snapshotId, 'otherSnapshot');
});

test('без полного перечня соседей или при смене глубины нужен новый ответ Atlas', async t => {
  const state = await fixture(t);
  const options = {...state.options, cache: new MethodCache()};
  await queryAtlas(options);
  await queryAtlas(options);
  assert.equal(state.requests.length, 4);
  state.answer.dependencyFreshness.verifiedFiles = 1;
  await new Promise(resolve => setTimeout(resolve, 20));
  await queryAtlas(options);
  state.answer.depth = 1;
  await queryAtlas({...options, depth: 1});
  assert.deepEqual(state.requests.filter(r => r.method === 'POST').map(r => r.body.depth), [2, 2, 2, 1]);
});

test('в процессе чтения сохранять кэш для изменённого файла нельзя', async t => {
  const state = await fixture(t);
  state.answer.dependencyFreshness.verifiedFiles = 1;
  const options = {...state.options, cache: new MethodCache()};
  state.respond = async (req, res) => {
    if (req.method === 'GET') return res.end(JSON.stringify({projects: state.projects}));
    await fs.writeFile(path.join(state.options.root, file), source + ' ');
    res.end(JSON.stringify(state.answer));
  };
  await queryAtlas(options);
  await queryAtlas(options);
  assert.equal(state.requests.length, 4);
});
