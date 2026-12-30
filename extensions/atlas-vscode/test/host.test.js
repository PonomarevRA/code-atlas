'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const Module = require('node:module');
const {Session} = require('../src/session');
const {analyze, fileHash} = require('../src/query');
const {calls} = require('../src/calls');
const {references} = require('../src/references');
const {checkedPath, relativeFile, position, afterEdits} = require('../src/location');

/** Минимальные позиции и адреса с той же нумерацией, что у редактора. */
class Position {
  constructor(line, character) { Object.assign(this, {line, character}); }
}

function uri(fsPath) {
  return {fsPath, scheme: 'file', toString: () => fsPath};
}

/**
 * Создаёт изменение VS Code в координатах документа до редактирования.
 * @param {number} line Строка начала от нуля.
 * @param {number} column Колонка начала в UTF-16 от нуля.
 * @param {string} text Вставленный текст.
 * @param {Position} end Конец заменённого диапазона, по умолчанию вставка.
 * @param {number} rangeOffset Смещение в исходном тексте для нескольких правок.
 * @returns {object} Событие изменения одного диапазона.
 */
function edit(line, column, text, end = new Position(line, column), rangeOffset = 0) {
  return {range: {start: new Position(line, column), end}, text, rangeOffset};
}

/** У каждого теста свой корень проекта и соседняя папка. */
async function fixture(t) {
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), 'atlas-editor-'));
  t.after(() => fs.rm(tmp, {recursive: true, force: true}));
  const root = path.join(tmp, 'app');
  await fs.mkdir(root);
  const file = path.join(root, 'total.ts');
  const text = 'const total = 1;';
  await fs.writeFile(file, text);
  const doc = {uri: uri(file), lineCount: 1, version: 1, getText: () => text, lineAt: () => ({text})};
  const point = {workspace: uri(root), file: 'total.ts', line: 1, column: 7, mode: 'variable', depth: 1};
  const vscode = {
    Position, Uri: {file: uri},
    workspace: {
      isTrusted: true, getWorkspaceFolder: () => ({uri: point.workspace}),
      getConfiguration: () => ({get: (_, defaultValue) => defaultValue}),
      openTextDocument: async address => ({...doc, uri: address}),
    },
  };
  return {tmp, root, point, vscode, doc};
}

/** Граф с одинаковыми серверными ключами для разных запросов. */
function graph(file) {
  const nodes = [file, 'other.ts'].map((name, i) =>
    ({file: name, line: 1, column: 7, id: String(i), label: name}));
  return {title: file, rootId: '0', nodes, edges: [{from: '0', to: '1'}], warnings: []};
}

test('late provider replies cannot replace another selection or reuse its local ids', async () => {
  let release;
  const slow = new Promise(resolve => { release = resolve; });
  const session = new Session(1, () => {}, item => item.slow ? slow : graph(item.file));
  const pending = session.show({file: 'late', slow: true});
  const current = await session.show({file: 'current'});
  release(graph('late'));
  await pending;
  assert.equal(session.state.graph, current);
  const next = await session.show({file: 'next'}, true);
  assert.notEqual(current.rootId, next.rootId);
  assert.equal(next.edges[0].from, next.rootId);
  assert.equal((await session.back()).title, 'current');
  assert.equal(session.state.canBack, false);
  for (let i = 0; i < 25; i++) await session.show({file: String(i)}, true);
  assert.equal(session.history.length, 16);
  assert.ok(session.history.every(p => !p.graph));
});

test('paths reject escaping symlinks, sibling roots, and outdated positions', async t => {
  const {tmp, root, point, doc, vscode} = await fixture(t);
  const outside = path.join(tmp, 'outside.ts');
  await fs.writeFile(outside, 'other');
  assert.equal(relativeFile(root, outside), undefined);
  assert.equal(await checkedPath(root, point.file), doc.uri.fsPath);
  for (const file of ['../outside.ts', outside, 'x/../total.ts', 'C:/bad', 'file:total.ts']) {
    await assert.rejects(checkedPath(root, file));
  }
  await fs.symlink(outside, path.join(root, 'link.ts'));
  await assert.rejects(checkedPath(root, 'link.ts'), /пределы/);
  assert.throws(() => position(vscode, doc, {...point, line: 2}), /устарела/);
  assert.throws(() => position(vscode, doc, {...point, column: 999}), /устарела/);
  vscode.workspace.isTrusted = false;
  await assert.rejects(analyze(vscode, point, new AbortController().signal), /доверенной/);
});

test('Atlas queries require saved bytes and UTF-16 editor positions', async t => {
  const {doc, point, vscode} = await fixture(t);
  assert.match(await fileHash(doc), /^[0-9a-f]{64}$/);
  await assert.rejects(fileHash({...doc, isDirty: true}), /несохранённые/);
  await assert.rejects(fileHash({...doc, getText: () => 'different'}), /отличается/);
  assert.deepEqual(position(vscode, doc, point), new Position(0, 6));
});

/** Сервис с циклом и с соседом, попадающим только при смене направления обхода. */
function hierarchy(root, fanout = 0) {
  const lookup = [];
  const item = name => ({name, uri: uri(path.join(root, name + '.ts')),
    selectionRange: {start: new Position(1, 2)}});
  const vscode = {SymbolKind: {File: 0}, commands: {executeCommand: async (command, parent) => {
    if (command === 'vscode.prepareCallHierarchy') return [item('m')];
    const incoming = command === 'vscode.provideIncomingCalls';
    lookup.push([parent.name, incoming]);
    if (parent.name === 'm') {
      if (incoming && fanout) return Array.from({length: fanout}, (_, i) => ({from: item('f' + i)}));
      return incoming ? [{from: item('caller')}, {from: item('../foreign')}] : [{to: item('callee')}];
    }
    if (parent.name === 'caller') return incoming ? [{from: item('m')}] : [{to: item('wrong')}];
    return [];
  }}};
  return {vscode, lookup};
}

test('method walk keeps directions separate, terminates on cycles and bounds high fanout', async t => {
  const {root, doc} = await fixture(t);
  const input = {root, doc, depth: 3, signal: new AbortController().signal};
  const {vscode, lookup} = hierarchy(root);
  const result = await calls(vscode, input);
  assert.deepEqual(result.nodes.map(n => n.label), ['m', 'caller', 'callee']);
  assert.equal(result.edges.length, 3);
  assert.deepEqual(lookup, [['m', true], ['caller', true], ['m', false], ['callee', false]]);
  const wide = hierarchy(root, 300);
  const truncated = await calls(wide.vscode, input);
  assert.equal(truncated.nodes.length, 30);
  assert.ok(wide.lookup.length <= 32);
  assert.ok(truncated.warnings.some(w => w.includes('часть')));
});

test('references keep neutral labels without language evidence and explicit read/write hints', async t => {
  const {doc, vscode, root} = await fixture(t);
  const start = new Position(0, 6);
  const range = {start};
  doc.getWordRangeAtPosition = () => range;
  const refs = [0, 1, 2, 3].map(line => ({uri: doc.uri, range: {start: new Position(line, 6)}}));
  const responses = {
    'vscode.executeDefinitionProvider': [{targetUri: doc.uri, targetSelectionRange: range}],
    'vscode.executeReferenceProvider': refs,
    'vscode.executeDocumentHighlights': [1, 2].map(kind => ({kind, range: {contains: p => p.line === kind}})),
  };
  vscode.DocumentHighlightKind = {Read: 1, Write: 2};
  vscode.commands = {executeCommand: async name => responses[name]};
  const result = await references(vscode, {root, doc, cursor: start, signal: new AbortController().signal});
  assert.deepEqual(result.edges.map(edge => edge.label), ['Чтение', 'Запись', 'Ссылка']);
  assert.match(result.warnings[0], /не доказана/);
});

/** Подмена VS Code ограничена загрузкой точки входа внутри отдельного процесса тестов. */
function activate(vscode) {
  const load = Module._load;
  try {
    Module._load = function(name, ...args) {
      if (name === 'vscode') return vscode;
      return load.call(this, name, ...args);
    };
    require('../src/extension').activate({subscriptions: []});
  } finally { Module._load = load; }
}

test('view opens only an active graph address, reroots, goes back and invalidates after edits', async t => {
  const {root, point, vscode, doc} = await fixture(t);
  await fs.writeFile(path.join(root, 'other.ts'), doc.getText());
  let view, onChange, onSave, onConfigure;
  const commands = new Map();
  const opened = [];
  vscode.commands = {executeCommand: async () => {}, registerCommand: (key, run) => commands.set(key, run)};
  vscode.Range = class { constructor(start) { this.start = start; } };
  vscode.window = {
    activeTextEditor: {document: doc, selection: {isEmpty: false, start: new Position(0, 6)}},
    registerWebviewViewProvider: (_, provider) => { view = provider; },
    showTextDocument: async (document, opts) => opened.push([document.uri.fsPath, opts.selection.start]),
  };
  vscode.workspace.onDidChangeTextDocument = listener => { onChange = listener; };
  vscode.workspace.onDidSaveTextDocument = listener => { onSave = listener; };
  vscode.workspace.onDidChangeConfiguration = listener => { onConfigure = listener; };
  // Этот тест проверяет навигацию, поэтому не обращаемся к Atlas пользователя на стандартном порту.
  vscode.workspace.getConfiguration = () => ({get: (key, fallback) => key === 'useLocalAtlas' ? false : fallback});
  activate(vscode);
  view.session.lookup = async request => graph(request.file);
  const event = {document: doc, contentChanges: [edit(0, 0, '// 🐈\n')]};
  onChange(event);
  await onSave(doc);
  assert.equal(view.session.state.status, 'empty');
  const result = await commands.get('codeAtlas.variable')();
  assert.deepEqual(view.session.point, point);
  const id = result.nodes[1].id;
  await view.handle({type: 'open', id, file: '../outside.ts', line: 888});
  await view.handle({type: 'explore', id});
  assert.equal(view.session.point.file, 'other.ts');
  await view.handle({type: 'open', id});
  await view.handle({type: 'depth', depth: 99});
  assert.equal(view.session.point.depth, 1);
  assert.deepEqual(opened, [[path.join(root, 'other.ts'), new Position(0, 6)]]);
  await view.handle({type: 'back'});
  assert.deepEqual(view.session.point, point);
  vscode.window.activeTextEditor.document = {uri: uri(path.join(root, 'other.ts'))};
  onChange(event);
  assert.equal(view.session.state.status, 'loading');
  assert.equal(view.session.state.graph, undefined);
  await onSave(doc);
  assert.equal(view.session.state.status, 'ready');
  assert.deepEqual(view.session.point, {...point, line: 2});
  onChange(event);
  vscode.workspace.getConfiguration = () => ({get: (key, fallback) => key === 'autoRefresh' ? false : fallback});
  onConfigure({affectsConfiguration: key => key === 'codeAtlas.autoRefresh'});
  assert.equal(view.session.timer, undefined);
  await onSave(doc);
  assert.equal(view.session.state.status, 'error');
  assert.equal(view.session.state.graph, undefined);
  onChange(event);
  await commands.get('codeAtlas.refresh')();
  assert.deepEqual(view.session.point, {...point, line: 4});
  view.dispose();
});

test('edit ranges preserve UTF-16 positions through replacement, line joins and undo', () => {
  const point = {line: 2, column: 6};
  const insert = edit(1, 5, '🐈\r\n/*🐈*/');
  const shifted = afterEdits(point, [insert]);
  assert.deepEqual(shifted, {line: 3, column: 7});
  assert.deepEqual(afterEdits(shifted, [edit(1, 5, '', new Position(2, 6))]), point);
  assert.deepEqual(afterEdits(point, [edit(1, 1, '🔤')]), {line: 2, column: 8});
  assert.deepEqual(afterEdits(point, [edit(1, 6, '\n')]), point);
  assert.deepEqual(afterEdits(point, [edit(1, 3, 'sum', new Position(1, 8))]), {line: 2, column: 4});
});

test('a burst of edits in either graph file triggers one lookup at the final position', async t => {
  const {root, point, doc} = await fixture(t);
  const requests = [];
  const session = new Session(1, () => {}, item => {
    requests.push(item);
    return graph(item.file);
  });
  await session.show(point);
  t.mock.timers.enable({apis: ['setTimeout']});
  session.changed(uri(path.join(root, 'unrelated.ts')), [edit(0, 0, 'x')]);
  session.changed(uri(path.join(root, '..', point.file)), [edit(0, 0, 'x')]);
  assert.equal(session.state.status, 'ready');
  session.changed(doc.uri, [edit(0, 0, 'x\n'), edit(0, 6, '😀', undefined, 6)]);
  t.mock.timers.tick(50);
  session.changed(doc.uri, [edit(1, 3, '😀')]);
  t.mock.timers.tick(50);
  session.changed(uri(path.join(root, 'other.ts')), [edit(0, 2, 'y')]);
  assert.equal(requests.length, 1);
  t.mock.timers.tick(1000);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests, [point, {...point, line: 2, column: 11}]);
  assert.equal(session.state.status, 'ready');
  assert.equal(session.state.canBack, false);
});

test('an edit cancels pending work and ignores late previews, final replies and obsolete node IDs', async t => {
  const {point, doc} = await fixture(t);
  let publish, finish, oldSignal;
  const requests = [];
  const session = new Session(1, () => {}, (item, signal, preview) => {
    requests.push(item);
    if (requests.length > 1) return graph('fresh');
    oldSignal = signal;
    publish = preview;
    return new Promise(resolve => { finish = resolve; });
  });
  t.mock.timers.enable({apis: ['setTimeout']});
  const pending = session.show(point);
  publish(graph('preview'));
  const firstId = session.state.graph.rootId;
  session.changed(doc.uri, [edit(0, 0, '//\n')]);
  assert.ok(oldSignal.aborted);
  publish(graph('late preview'));
  assert.equal(session.state.graph, undefined);
  await session.changed(doc.uri, undefined);
  finish(graph('late'));
  await pending;
  t.mock.timers.tick(1000);
  assert.equal(requests.length, 2);
  assert.equal(session.state.graph.title, 'fresh');
  assert.notEqual(session.state.graph.rootId, firstId);
});

test('manual navigation, cancellation and back take precedence over deferred work', async t => {
  const {point, doc} = await fixture(t);
  const requests = [];
  const session = new Session(1, () => {}, item => {
    requests.push(item);
    return graph(item.file);
  });
  await session.show(point);
  t.mock.timers.enable({apis: ['setTimeout']});
  const next = {...point, file: 'third.ts'};
  session.changed(doc.uri, [edit(0, 0, '\n')]);
  await session.show(next, true);
  session.changed(doc.uri, [edit(1, 1, '🐈')]);
  t.mock.timers.tick(1000);
  assert.deepEqual(requests, [point, next]);
  await session.back();
  assert.deepEqual(requests.at(-1), {...point, line: 2, column: 9});
  session.changed(doc.uri, [edit(0, 0, '\n')]);
  session.cancel();
  t.mock.timers.tick(1000);
  assert.equal(requests.length, 3);
});

test('hidden panel defers edits and saving an edited neighbour restores a full lookup', async t => {
  const {root, point, doc} = await fixture(t);
  const neighbour = uri(path.join(root, 'other.ts'));
  const requests = [];
  const session = new Session(1, () => {}, item => {
    requests.push(item);
    const result = graph(item.file);
    if (requests.length === 2) {
      result.nodes.pop();
      result.edges = [];
    }
    return result;
  });
  await session.show(point);
  t.mock.timers.enable({apis: ['setTimeout']});
  session.setAutoRefresh(false);
  session.changed(neighbour, [edit(1, 0, 'x')]);
  session.changed(doc.uri, [edit(0, 0, '\n')]);
  session.changed(doc.uri);
  t.mock.timers.tick(1000);
  assert.equal(requests.length, 1);
  assert.equal(session.state.graph, undefined);
  session.setAutoRefresh(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(session.state.graph.nodes.length, 1);
  assert.equal((await session.changed(neighbour)).nodes.length, 2);
  assert.deepEqual(requests, [point, {...point, line: 2}, {...point, line: 2}]);
});

test('turning auto refresh off also aborts a provider already running after a save', async t => {
  const {point, doc} = await fixture(t);
  let release, signal;
  const session = new Session(1, () => {}, () => graph(point.file));
  await session.show(point);
  session.lookup = (item, active, preview) => {
    signal = active;
    preview(graph(item.file));
    return new Promise(resolve => { release = resolve; });
  };
  const saving = session.changed(doc.uri);
  assert.ok(session.state.partial);
  session.setAutoRefresh(false);
  assert.ok(signal.aborted);
  release(graph('obsolete'));
  assert.equal(await saving, undefined);
  assert.equal(session.state.graph, undefined);
});

test('repeated selections take exactly one step in back history without caching failures', async () => {
  const session = new Session(1, () => {}, point => graph(point.file));
  const method = {file:'a.cs', mode:'method', line:5, column:7, depth:1};
  const variable = {...method, mode:'variable'};
  await session.show(method);
  await session.show({...method},true);
  assert.equal(session.state.canBack, false);
  await session.show(variable,true);
  await session.show({...variable},true);
  await session.back();
  assert.equal(session.state.mode,'method');
  assert.equal(session.state.canBack,false);
});

test('local read/write hints precede slow project references and exclude text-only matches', async t => {
  const {root, doc, vscode} = await fixture(t);
  const cursor = new Position(0, 6);
  const range = {start: cursor};
  doc.getWordRangeAtPosition = () => range;
  const refs = [0, 1, 2, 3].map(line => ({uri: doc.uri, range: {start: new Position(line, 6)}}));
  vscode.DocumentHighlightKind = {Read: 1, Write: 2, Text: 0};
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const highlights = refs.slice(0, 3).map((item, i) =>
    ({kind: [2, 1, 0][i], range: {...item.range, contains: p => p.line === i}}));
  const answers = {
    'vscode.executeDefinitionProvider': [refs[0]],
    'vscode.executeReferenceProvider': pending,
    'vscode.executeDocumentHighlights': highlights,
  };
  vscode.commands = {executeCommand: async name => answers[name]};
  let local;
  const preview = result => { local = result; release(refs); };
  const final = await references(vscode, {root, doc, cursor, signal: new AbortController().signal, preview});
  assert.deepEqual(local.nodes.map(n => n.line), [1, 2]);
  assert.match(local.warnings[0], /Идёт поиск/);
  assert.equal(final.nodes.length, 4);
  assert.doesNotMatch(final.warnings.join(' '), /Идёт поиск/);
});

test('late previews cannot revive an obsolete graph', async () => {
  let preview;
  const session = new Session(1, () => {}, (point, signal, local) => {
    if (point.file === 'old') preview = local;
    return graph(point.file);
  });
  await session.show({file:'old'});
  await session.show({file:'new'});
  preview(graph('old'));
  assert.equal(session.state.graph.title, 'new');
});
