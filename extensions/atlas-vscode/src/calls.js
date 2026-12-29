'use strict';

const {relativeFile} = require('./location');

const MAX_NODES = 60;
const PER_DIRECTION = 28;
const MAX_LOOKUPS = 16;

/** Сохраняет исходные объекты CallHierarchyItem для запросов следующих уровней. */
function anchor(item, root) {
  if (item?.uri?.scheme !== 'file') return;
  const file = relativeFile(root, item.uri.fsPath);
  const start = item.selectionRange?.start;
  if (!file || !start) return;
  const line = start.line + 1;
  const column = start.character + 1;
  return {id: file + ':' + line + ':' + column, label: item.name, file, line, column};
}

/** На строке тела метода ищет самый узкий охватывающий символ, а не соседнюю функцию. */
async function enclosing(vscode, doc, cursor) {
  const symbols = await vscode.commands.executeCommand('vscode.executeDocumentSymbolProvider', doc.uri);
  const kinds = vscode.SymbolKind;
  const methods = [kinds.Method, kinds.Function, kinds.Constructor];
  let best;
  const stack = [...(symbols || [])];
  while (stack.length) {
    const symbol = stack.pop();
    if (!symbol.range?.contains(cursor)) continue;
    if (methods.includes(symbol.kind) && (!best || best.range.contains(symbol.range))) best = symbol;
    if (symbol.children) stack.push(...symbol.children);
  }
  return best?.selectionRange.start;
}

/** Обходит отдельно вызывающих и вызываемых, не добавляя соседей вызывающего. */
async function calls(vscode, {doc, root, cursor, depth, signal}) {
  const run = vscode.commands.executeCommand;
  let items = await run('vscode.prepareCallHierarchy', doc.uri, cursor);
  if (!items?.length || items[0].kind === vscode.SymbolKind.File) {
    const start = await enclosing(vscode, doc, cursor);
    signal.throwIfAborted();
    if (start) items = await run('vscode.prepareCallHierarchy', doc.uri, start);
  }
  const first = anchor(items?.[0], root);
  if (!first || items[0].kind === vscode.SymbolKind.File) {
    throw new Error('Поставьте курсор на имя метода. Для этого языка нужна поддержка иерархии вызовов.');
  }
  const nodes = new Map([[first.id, first]]);
  const warnings = new Set();
  const links = new Map();
  for (const incoming of [true, false]) {
    const command = incoming ? 'vscode.provideIncomingCalls' : 'vscode.provideOutgoingCalls';
    const visited = new Set([first.id]);
    const queue = [{item: items[0], id: first.id, level: 0}];
    for (let i = 0; i < queue.length; i++) {
      signal.throwIfAborted();
      if (i >= MAX_LOOKUPS || nodes.size >= MAX_NODES) {
        warnings.add('Достигнут предел обхода. Раскройте интересующий узел отдельно.');
        break;
      }
      const parent = queue[i];
      let neighbours;
      try {
        neighbours = await run(command, parent.item);
      } catch {
        warnings.add(incoming ? 'Сервис не вернул вызывающие методы.' : 'Сервис не вернул исходящие вызовы.');
        continue;
      }
      for (const call of neighbours || []) {
        const item = incoming ? call.from : call.to;
        const node = anchor(item, root);
        if (!node) {
          warnings.add('Внешние файлы скрыты.');
          continue;
        }
        if (visited.size > PER_DIRECTION || links.size >= 100) {
          warnings.add('Показана часть связей. Уточните начальный метод.');
          break;
        }
        const from = incoming ? node.id : parent.id;
        const to = incoming ? parent.id : node.id;
        links.set(JSON.stringify([from, to]), {from, to, label: 'Вызов'});
        if (visited.has(node.id)) continue;
        visited.add(node.id);
        nodes.set(node.id, node);
        if (parent.level + 1 < depth) queue.push({item, id: node.id, level: parent.level + 1});
      }
    }
  }
  if (!links.size) warnings.add('Языковой сервис не нашёл вызовов в этой папке.');
  return {title: first.label, source: 'VS Code · вызовы', rootId: first.id,
    nodes: [...nodes.values()], edges: [...links.values()], warnings: [...warnings]};
}

module.exports = {calls};
