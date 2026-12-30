'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {calls} = require('../src/calls');

class Position {
  constructor(line, character) { Object.assign(this, {line, character}); }
  isEqual(pos) { return pos.line === this.line && pos.character === this.character; }
}

class Range {
  constructor(start, end) { Object.assign(this, {start, end}); }
  contains(pos) { return this.start.line <= pos.line && this.end.line >= pos.line; }
}

const kinds = {File: 0, Method: 5, Property: 6, Field: 7, Constructor: 8, Function: 11};

/** Воспроизводит раздельные ответы Roslyn для вызовов, определений и границ метода. */
async function calculator(t, body) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'atlas-csharp-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const uri = {scheme: 'file', fsPath: path.join(root, 'Portfolio.cs')};
  const math = {scheme: 'file', fsPath: path.join(root, 'Extensions.cs')};
  const lines = ['void Calculate() => privateCalculate();', 'void Added() => privateCalculate();',
    'void privateCalculate() {', ...body, '}', 'void CalculateMwr() {}', 'void Other() => Unrelated();'];
  const text = lines.join('\n');
  await fs.writeFile(uri.fsPath, text);
  await fs.writeFile(math.fsPath, 'void Combine() {}');
  const doc = {
    languageId: 'csharp', uri, isDirty: true,
    offsetAt(pos) { return lines.slice(0, pos.line).join('\n').length + Number(pos.line > 0) + pos.character; },
    positionAt(offset) {
      const before = text.slice(0, offset).split('\n');
      return new Position(before.length - 1, before.at(-1).length);
    },
    getText(range) { return text.slice(doc.offsetAt(range.start), doc.offsetAt(range.end)); }
  };
  const item = (name, line, kind = kinds.Method, file = uri) => {
    const pos = new Position(line, 5);
    return {name, kind, uri: file, range: new Range(pos, pos), selectionRange: new Range(pos, pos)};
  };
  const method = item('privateCalculate', 2);
  const caller = item('Calculate', 0);
  const added = item('Added', 1);
  const combine = item('Combine', 0, kinds.Method, math);
  const mwr = item('CalculateMwr', lines.length - 2);
  const property = item('Period', 3, kinds.Property);
  const noise = ['_logger', 'Period', '<anonymous>.Key', '<anonymous>.Value'];
  const state = {
    queries: [], incoming: [{from: caller}, {from: property}],
    outgoing: Array.from({length: 50}, (_, i) => ({to: item(noise[i % 4], i, i ? kinds.Property : kinds.Field)})),
    added, combine, mwr, doc, root, cursor: method.selectionRange.start, depth: 1, signal: new AbortController().signal,
  };
  state.vscode = {Range, SymbolKind: kinds, commands: {executeCommand: async (command, target, pos) => {
    switch (command) {
      case 'vscode.prepareCallHierarchy':
        return [method, combine, mwr, property].filter(x => x.uri === target && pos.isEqual(x.selectionRange.start));
      case 'vscode.executeDocumentSymbolProvider':
        return [{...method, children: state.children, range: new Range(method.selectionRange.start, new Position(lines.length - 3, 1))}];
      case 'vscode.provideIncomingCalls': return state.incoming;
      case 'vscode.provideOutgoingCalls': return state.outgoing;
      case 'vscode.executeDefinitionProvider': {
        const name = lines[pos.line].slice(pos.character).split('(')[0];
        state.queries.push(name);
        if (name === 'Combine') return [{targetUri: math, targetSelectionRange: combine.selectionRange}];
        if (name === 'CalculateMwr') return [{uri, range: mwr.selectionRange}];
        if (name === 'Period') return [{uri, range: property.selectionRange}];
        if (name === 'Unknown') return [{uri, range: mwr.selectionRange}, {uri: math, range: combine.selectionRange}];
        return [];
      }
      default: throw new Error('Неожиданная команда ' + command);
    }
  }}};
  return state;
}

test('добавление и удаление вызывающего не подменяет вызовы C# свойствами даже при большом числе полей', async t => {
  const f = await calculator(t, ['  Pnl.Combine(1); Pnl.Combine(2);', '  CalculateMwr();']);
  f.incoming.push({from: f.added});
  const fresh = await calls(f.vscode, f);
  assert.deepEqual(fresh.nodes.map(n => n.label), ['privateCalculate', 'Calculate', 'Added', 'Combine', 'CalculateMwr']);
  assert.deepEqual(fresh.edges.map(e => [e.from === fresh.rootId, e.to === fresh.rootId]),
    [[false, true], [false, true], [true, false], [true, false]]);
  assert.equal(fresh.nodes[3].file, 'Extensions.cs');
  f.incoming.pop();
  f.outgoing.push({to: f.combine});
  const restored = await calls(f.vscode, f);
  assert.deepEqual(restored.nodes.map(n => n.label), ['privateCalculate', 'Calculate', 'Combine', 'CalculateMwr']);
  assert.equal(restored.edges.length, 3);
});

test('текст, соседний метод, свойство-делегат и неоднозначное определение не образуют рёбер', async t => {
  const f = await calculator(t, ['  // Combine()', '  /* CalculateMwr(); */ var x = @"Combine()";',
    '  var y = """CalculateMwr()"""; var z = "Combine()";', '  if (Period()) Unknown();']);
  const result = await calls(f.vscode, f);
  assert.deepEqual(f.queries, ['Period', 'Unknown']);
  assert.deepEqual(result.nodes.map(n => n.label), ['privateCalculate', 'Calculate']);
});

test('вызов внутри локальной функции не принадлежит внешнему методу, прямой вызов рядом сохраняется', async t => {
  const nested = 'void Unused() { CalculateMwr(); }';
  for (const direct of [false, true]) {
    const f = await calculator(t, [nested + (direct ? ' CalculateMwr();' : '')]);
    f.outgoing = [];
    f.children = [{kind: kinds.Function, name: 'Unused', range: new Range(
      new Position(3, 0), new Position(3, nested.length))}];
    const graph = await calls(f.vscode, f);
    assert.deepEqual(f.queries, direct ? ['CalculateMwr'] : []);
    assert.deepEqual(graph.nodes.map(n => n.label), direct ?
      ['privateCalculate', 'Calculate', 'CalculateMwr'] : ['privateCalculate', 'Calculate']);
  }
});

test('иерархия Roslyn учитывает прямые позиции даже при общей цели с локальной функцией', async t => {
  const nested = 'void Unused() { CalculateMwr(); }';
  const line = 'Combine(); ' + nested;
  const span = start => new Range(new Position(3, start), new Position(3, start + 7));
  for (const direct of [false, true]) {
    const f = await calculator(t, [line + (direct ? ' CalculateMwr();' : '')]);
    f.children = [{kind: kinds.Method, name: 'Unused', range: new Range(
      new Position(3, line.indexOf('void')), new Position(3, line.length))}];
    const fromRanges = [span(line.indexOf('CalculateMwr'))];
    if (direct) fromRanges.push(span(line.length + 1));
    f.outgoing = [{to: f.combine, fromRanges: [span(0)]}, {to: f.mwr, fromRanges}];
    const graph = await calls(f.vscode, f);
    const expected = ['privateCalculate', 'Calculate', 'Combine'];
    if (direct) expected.push('CalculateMwr');
    assert.deepEqual(graph.nodes.map(n => n.label), expected);
    assert.deepEqual(f.queries, []);
  }
});

test('после исчерпания лимита или отмены дополнительные запросы к определениям прекращаются', async t => {
  const f = await calculator(t, Array(200).fill('  Combine();'));
  const graph = await calls(f.vscode, f);
  assert.equal(f.queries.length, 24);
  assert.match(graph.warnings.join(' '), /часть мест/);
  const controller = new AbortController();
  const execute = f.vscode.commands.executeCommand;
  f.vscode.commands.executeCommand = async (...args) => {
    if (args[0] === 'vscode.executeDefinitionProvider') controller.abort();
    return execute(...args);
  };
  await assert.rejects(calls(f.vscode, {...f, signal: controller.signal}), {name: 'AbortError'});
  assert.ok(f.queries.length <= 28);
});
