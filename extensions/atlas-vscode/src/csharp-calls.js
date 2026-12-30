'use strict';

const {checkedPath, relativeFile} = require('./location');

const MAX_CHARS = 96000;
const MAX_DEFINITIONS = 24;
const CONTROL = new Set(['if', 'for', 'foreach', 'while', 'using', 'lock', 'switch', 'catch',
  'when', 'checked', 'unchecked', 'sizeof', 'typeof', 'nameof', 'default', 'return', 'new']);

/** В C# провайдер иерархии также отдаёт обращения к полям и свойствам. */
function callable(kinds, item) {
  return item?.kind != null && [kinds.Method, kinds.Function, kinds.Constructor, kinds.Operator].includes(item.kind);
}

/** Диапазоны дочерних функций в смещениях UTF-16 документа, правая граница исключена. */
function nestedFunctions(kinds, doc, method) {
  const ranges = [];
  for (const child of method?.children || []) {
    if (!callable(kinds, child) || !child.range) continue;
    ranges.push({start: doc.offsetAt(child.range.start), end: doc.offsetAt(child.range.end)});
  }
  return ranges;
}

/** Roslyn может объединить прямой и вложенный вызовы одной цели в одном ребре. */
function directCalls(doc, neighbours, nested) {
  if (!nested.length) return neighbours;
  return neighbours.filter(call => {
    if (!call.fromRanges?.length) return true;
    for (const site of call.fromRanges) {
      const offset = doc.offsetAt(site.start);
      if (!nested.some(range => range.start <= offset && offset < range.end)) return true;
    }
    return false;
  });
}

/** Идентификатор в месте вызова ещё не доказывает существование метода. Сохраняем смещения UTF-16. */
function candidates(text, start, doc, covered, nested, warnings) {
  const clean = text.replace(/\/\/[^\r\n]*|\/\*[\s\S]*?(?:\*\/|$)|("{3,})[\s\S]*?\1|@"(?:""|[^"])*"|"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'/g,
    token => ' '.repeat(token.length));
  const body = clean.search(/\{|=>/);
  if (body === -1) return [];
  const found = [];
  const invocation = /(?<![\p{L}\p{N}_@])@?[\p{L}_][\p{L}\p{N}_]*(?=\s*(?:<[^;(){}<>]+>\s*)?\()/gu;
  invocation.lastIndex = body;
  for (const match of clean.matchAll(invocation)) {
    if (CONTROL.has(match[0])) continue;
    const offset = start + match.index;
    if (nested.some(range => range.start <= offset && offset < range.end)) continue;
    const pos = doc.positionAt(offset);
    if (covered.has(pos.line + ':' + pos.character)) continue;
    if (found.length >= MAX_DEFINITIONS) {
      warnings.add('Проверена только часть мест вызова в C#.');
      break;
    }
    found.push(pos);
  }
  return found;
}

/**
 * Принимает единственное определение в проекте с совпадающим объявлением метода.
 * Переход к переменной-делегату и выбор одной из неоднозначных перегрузок запрещены.
 */
async function resolve(vscode, doc, root, pos, signal) {
  const run = vscode.commands.executeCommand;
  const locations = await run('vscode.executeDefinitionProvider', doc.uri, pos);
  signal.throwIfAborted();
  if (locations?.length !== 1) return;
  const target = locations[0];
  const uri = target.targetUri || target.uri;
  const start = (target.targetSelectionRange || target.range || target.targetRange)?.start;
  const file = uri?.scheme === 'file' && relativeFile(root, uri.fsPath);
  if (!file || !start || (uri.fsPath === doc.uri.fsPath && pos.isEqual(start))) return;
  await checkedPath(root, file);
  signal.throwIfAborted();
  const items = await run('vscode.prepareCallHierarchy', uri, start);
  if (items?.length !== 1) return;
  const item = items[0];
  if (item.uri?.scheme !== 'file' || item.uri.fsPath !== uri.fsPath ||
      !item.selectionRange?.start || !start.isEqual(item.selectionRange.start)) return;
  if (callable(vscode.SymbolKind, item)) return {to: item};
}

/** Возвращает прямые исходящие вызовы текущего метода из иерархии и подтверждённых определений. */
async function supplement(vscode, {doc, root, item, signal, warnings, neighbours, enclosing}) {
  if (item.uri.fsPath !== doc.uri.fsPath) return neighbours;
  const start = item.selectionRange.start;
  // Некоторые версии Roslyn ограничивают range именем метода. Запрашиваем границы тела отдельно.
  const symbol = await enclosing(vscode, doc, start);
  signal.throwIfAborted();
  const method = symbol?.selectionRange?.start?.isEqual(start) ? symbol : undefined;
  const range = method?.range || item.range;
  if (!range?.end || !range.contains(start)) return neighbours;
  const nested = nestedFunctions(vscode.SymbolKind, doc, method);
  const direct = directCalls(doc, neighbours, nested);
  const offset = doc.offsetAt(start);
  if (doc.offsetAt(range.end) - offset > MAX_CHARS) {
    warnings.add('Метод слишком велик для дополнительной проверки вызовов C#.');
    return direct;
  }
  const covered = new Set();
  for (const call of direct) {
    if (!callable(vscode.SymbolKind, call.to)) continue;
    for (const {start} of call.fromRanges || []) covered.add(start.line + ':' + start.character);
  }
  const text = doc.getText(new vscode.Range(start, range.end));
  const positions = candidates(text, offset, doc, covered, nested, warnings);
  const additions = [];
  // Не ставим в очередь языкового сервера сразу все запросы после каждой правки.
  for (let i = 0; i < positions.length; i += 4) {
    signal.throwIfAborted();
    const batch = positions.slice(i, i + 4);
    const results = await Promise.allSettled(batch.map(pos => resolve(vscode, doc, root, pos, signal)));
    signal.throwIfAborted();
    for (const result of results) {
      if (result.value) additions.push(result.value);
      if (result.status === 'rejected') warnings.add('Не все определения C# удалось проверить.');
    }
  }
  return direct.concat(additions);
}

module.exports = {callable, supplement};
