'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const {createHash} = require('node:crypto');
const {EditorUpdates} = require('../src/editor-updates');

const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const uri = fsPath => ({scheme: 'file', fsPath});

/** Изолированные папки и HTTP-сервер, без обращения к установленному Atlas. */
async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'atlas-vscode-save-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const folder = path.join(root, 'src');
  await fs.mkdir(folder);
  const project = {path: folder, id: 'calc', snapshotId: 'first', status: 'completed'};
  const settings = {};
  const workspace = {
    isTrusted: true, getWorkspaceFolder: () => ({uri: uri(root)}),
    getConfiguration: () => ({get: (key, fallback) => settings[key] ?? fallback}),
  };
  const f = {root, folder, workspace, settings, project, requests: [], posts: [], events: []};
  f.document = async (name, bytes) => {
    const file = path.join(folder, name);
    await fs.writeFile(file, bytes);
    return {uri: uri(file), version: 1, isDirty: false, getText: () => bytes.replace(/^\uFEFF/, '')};
  };
  f.doc = await f.document('Portfolio.cs', '\uFEFFclass Calculator {}\r\n');
  f.updates = new EditorUpdates(workspace, (...args) => f.events.push(args));
  const server = http.createServer(async (req, res) => {
    let json = '';
    for await (const chunk of req) json += chunk;
    const body = json && JSON.parse(json);
    f.requests.push({url: req.url, method: req.method, header: req.headers['x-atlas-editor'], body});
    if (req.url === '/api/projects') return res.end(JSON.stringify({projects: [project]}));
    f.posts.push(body);
    if (f.respond && await f.respond(body, res)) return;
    res.end(JSON.stringify({projectId: project.id, previousSnapshotId: body.snapshotId,
      snapshotId: project.snapshotId = 'editor-' + f.posts.length, status: 'updated'}));
  });
  await new Promise((resolve, reject) => {
    server.on('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  settings.port = server.address().port;
  t.after(() => {
    f.updates.reset();
    server.closeAllConnections();
    server.close();
  });
  return f;
}

test('обновление редактора передаёт только путь вложенной карты и хеш сохранённых байтов с BOM и CRLF', async t => {
  const f = await fixture(t);
  await f.updates.save(f.doc);
  assert.deepEqual(f.requests, [
    {url: '/api/projects', method: 'GET', header: 'vscode', body: ''},
    {url: '/api/projects/calc/editor-update', method: 'POST', header: 'vscode',
      body: {file: 'Portfolio.cs', snapshotId: 'first', expectedSourceHash: sha('\uFEFFclass Calculator {}\r\n')}},
  ]);
  assert.deepEqual(f.events, [[f.root, 'src/', undefined]]);
});

test('отключение, чужой путь, грязный буфер, неверный порт и неподдерживаемый формат не отправляют HTTP', async t => {
  const f = await fixture(t);
  for (const key of ['autoRefresh', 'useLocalAtlas']) {
    f.settings[key] = false;
    await f.updates.save(f.doc);
    delete f.settings[key];
  }
  f.workspace.isTrusted = false;
  await f.updates.save(f.doc);
  f.workspace.isTrusted = true;
  await f.updates.save({...f.doc, uri: {...f.doc.uri, scheme: 'untitled'}});
  await f.updates.save({...f.doc, isDirty: true});
  await f.updates.save({...f.doc, getText: () => 'other'});
  await f.updates.save({...f.doc, uri: uri(path.join(f.root, '..', 'other.cs'))});
  await f.updates.save(await f.document('settings.json', '{}'));
  const port = f.settings.port;
  f.settings.port = String(port);
  await f.updates.save(f.doc);
  assert.deepEqual(f.requests, []);
});

test('одна запись на проект, последнее сохранение файла и откат до исходного текста', {timeout: 5000}, async t => {
  const f = await fixture(t);
  const original = await fs.readFile(f.doc.uri.fsPath, 'utf8');
  let hold, entered;
  const started = new Promise(resolve => { entered = resolve; });
  f.respond = async () => {
    if (f.posts.length !== 1) return;
    entered();
    await new Promise(resolve => { hold = resolve; });
  };
  const first = f.updates.save(f.doc);
  await started;
  const second = f.updates.save(await f.document('Calc.ts', 'const version = 1;'));
  const middle = f.updates.save(await f.document('Portfolio.cs', 'class Intermediate {}'));
  const latest = f.updates.save(await f.document('Portfolio.cs', 'class New {}'));
  // Ждём попадания обоих файлов в очередь на занятой карте.
  for (let i = 0; i < 100 && f.updates.projects.values().next().value?.pending.size !== 2; i++) {
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.equal(f.posts.length, 1);
  hold();
  await Promise.all([first, second, middle, latest]);
  assert.deepEqual(f.posts.map(x => x.snapshotId), ['first', 'editor-1', 'editor-2']);
  assert.deepEqual(new Set(f.posts.slice(1).map(x => x.expectedSourceHash)), new Set([sha('const version = 1;'), sha('class New {}')]));
  assert.equal(f.updates.projects.size, 0);
  assert.equal(f.updates.files.size, 0);
  await f.updates.save(await f.document('Portfolio.cs', original));
  assert.equal(f.posts.at(-1).expectedSourceHash, f.posts[0].expectedSourceHash);
  assert.equal(f.posts.at(-1).snapshotId, 'editor-3');
});

test('409 повторяет запрос на свежем снимке один раз, перестройка требует отдельного предупреждения', async t => {
  const f = await fixture(t);
  f.respond = (body, res) => {
    if (body.snapshotId === 'first') {
      f.project.snapshotId = 'other-client';
      return res.writeHead(409).end('{}');
    }
  };
  await f.updates.save(f.doc);
  assert.deepEqual(f.posts.map(body => body.snapshotId), ['first', 'other-client']);
  assert.deepEqual(f.events, [[f.root, 'src/', undefined]]);
  f.respond = (body, res) => res.writeHead(409).end('{"code":"editor_rebuild_required"}');
  await f.updates.save(f.doc);
  assert.equal(f.posts.length, 3);
  assert.match(f.events.at(-1)[2], /один раз перестройте/);
  f.respond = (body, res) => res.writeHead(409).end('{}');
  await f.updates.save(f.doc);
  assert.equal(f.posts.length, 5);
  assert.match(f.events.at(-1)[2], /Не удалось/);
});

test('старый сервер разрешает обычное чтение, чужой снимок и ошибка сервиса требуют предупреждения', async t => {
  const f = await fixture(t);
  f.respond = (body, res) => res.writeHead(404).end('unknown operation');
  await f.updates.save(f.doc);
  assert.deepEqual(f.events, [[f.root, 'src/', undefined]]);
  f.events.length = 0;
  f.respond = (body, res) => res.end(JSON.stringify({projectId: 'other', previousSnapshotId: 'first',
    status: 'updated', snapshotId: 'editor-2'}));
  await f.updates.save(f.doc);
  f.respond = (body, res) => res.writeHead(503).end('busy');
  await f.updates.save(f.doc);
  assert.equal(f.events.length, 2);
  assert.ok(f.events.every(event => event[2].includes('Не удалось')));
  f.respond = () => { f.updates.reset(); return true; };
  await f.updates.save(f.doc);
  assert.equal(f.events.length, 2);
  assert.equal(f.updates.projects.size, 0);
});

/** У каждой проверки собственные обработчики событий редактора и собственный локальный порт. */
function activate(t, f) {
  const vscode = {workspace: f.workspace, commands: {registerCommand() {}, executeCommand() {}}};
  let view, onSave;
  vscode.window = {registerWebviewViewProvider: (_, provider) => { view = provider; }};
  f.workspace.onDidChangeTextDocument = () => {};
  f.workspace.onDidChangeConfiguration = () => {};
  f.workspace.onDidSaveTextDocument = listener => { onSave = listener; };
  const load = Module._load;
  delete require.cache[require.resolve('../src/extension')];
  try {
    Module._load = function(name, ...args) {
      return name === 'vscode' ? vscode : load.call(this, name, ...args);
    };
    require('../src/extension').activate({subscriptions: []});
  } finally { Module._load = load; }
  t.after(() => view.dispose());
  const point = {workspace: uri(f.root), file: 'src/Portfolio.cs', line: 1, column: 1, mode: 'method', depth: 1};
  return {vscode, point, view, onSave};
}

test('сохранение нового вызывающего сбрасывает кэш и обновляет текущую панель без смены точки и истории', {timeout: 5000}, async t => {
  const f = await fixture(t);
  const {view, point, onSave} = activate(t, f);
  view.session.lookup = async () => ({
    title: f.project.snapshotId, rootId: '1', nodes: [{id: '1', file: point.file}], edges: [], warnings: [],
  });
  await view.session.show(point);
  const cache = view.cache;
  let changed;
  const refreshed = new Promise(resolve => { changed = resolve; });
  view.session.notify = state => { if (state.status === 'ready') changed(state.graph.title); };
  onSave(await f.document('Caller.cs', 'class NewCaller {}'));
  assert.equal(await refreshed, 'editor-1');
  assert.notEqual(view.cache, cache);
  assert.deepEqual(view.session.point, point);
  assert.equal(view.session.history.length, 0);
});

test('до подтверждения медленной записи готов граф редактора без запроса старого снимка', {timeout: 5000}, async t => {
  const f = await fixture(t);
  const {vscode, view, point, onSave} = activate(t, f);
  vscode.Position = class { constructor(line, character) { Object.assign(this, {line, character}); } };
  vscode.Uri = {file: uri};
  vscode.SymbolKind = {File: 0};
  const item = {name: 'Show', kind: 5, uri: f.doc.uri, selectionRange: {start: {line: 0, character: 0}}};
  f.workspace.openTextDocument = async () => ({...f.doc, lineCount: 2, lineAt: () => ({text: f.doc.getText()})});
  vscode.commands.executeCommand = async name => name === 'vscode.prepareCallHierarchy' ? [item] : [];
  view.session.point = point;
  let hold, entered;
  const started = new Promise(resolve => { entered = resolve; });
  f.respond = async () => {
    entered();
    await new Promise(resolve => { hold = resolve; });
  };
  const first = await onSave(f.doc);
  await started;
  assert.equal(first.source, 'VS Code · вызовы');
  assert.deepEqual(f.requests.map(r => r.url), ['/api/projects', '/api/projects/calc/editor-update']);
  assert.ok(view.updates.pending(f.root, point.file, new Set()));
  view.dispose();
  hold();
});
