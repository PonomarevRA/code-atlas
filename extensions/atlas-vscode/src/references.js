'use strict';

const {relativeFile} = require('./location');
const {bundledCompiler, expressionGraph} = require('./expressions');

/** Нормализует оба формата DefinitionProvider и обычные ссылки VS Code. */
function location(item, root) {
  const uri = item?.targetUri || item?.uri;
  if (uri?.scheme !== 'file') return;
  const file = relativeFile(root, uri.fsPath);
  const range = item.targetSelectionRange || item.targetRange || item.range;
  if (!file || !range) return;
  const line = range.start.line + 1;
  const column = range.start.character + 1;
  return {id: file + ':' + line + ':' + column, file, line, column};
}

/** Название чтения или записи берём исключительно из разметки языкового сервиса. */
function usageKind(vscode, item, highlights, doc) {
  if (item.uri.toString() !== doc.uri.toString()) return 'Ссылка';
  const highlight = highlights.find(hit => hit.range.contains(item.range.start));
  if (highlight?.kind === vscode.DocumentHighlightKind.Write) return 'Запись';
  if (highlight?.kind === vscode.DocumentHighlightKind.Read) return 'Чтение';
  return 'Ссылка';
}

/** Общая разметка локального результата и ссылок по всему проекту. */
function buildGraph(vscode, {doc, root}, range, definitions, refs, highlights, provisional) {
  const word = doc.getText(range);
  const here = location({uri: doc.uri, range}, root);
  const definition = definitions.length === 1 ? location(definitions[0], root) : undefined;
  const origin = {...(definition || here), label: word, kind: definition ? 'Объявление' : 'Выбор'};
  const nodes = new Map([[origin.id, origin]]);
  const edges = [];
  const warnings = ['Показаны места использования. Передача значения не доказана.'];
  // Строка выбора должна оставаться видимой и у часто используемых символов.
  const locations = [{uri: doc.uri, range}, ...refs.slice(0, 512)];
  for (const item of locations) {
    if (nodes.size >= 60) break;
    const node = location(item, root);
    if (!node || nodes.has(node.id)) continue;
    const kind = usageKind(vscode, item, highlights, doc);
    const local = item.uri.toString() === doc.uri.toString();
    const text = local ? doc.lineAt(node.line - 1).text.trim().slice(0, 110) : word;
    nodes.set(node.id, {...node, label: text || word, kind});
    edges.push({from: origin.id, to: node.id, label: kind});
  }
  const limited = refs.length > 512 || nodes.size >= 60;
  if (limited || refs.length > nodes.size) warnings.push('Список ограничен местами внутри папки и размером графа.');
  const ts = !provisional && bundledCompiler(vscode, doc);
  if (ts && origin.file === here.file) {
    const local = [...nodes.values()].filter(n => n.file === here.file);
    const flow = expressionGraph(ts, doc, origin, local);
    if (flow) {
      if (limited) flow.warnings.push('Для разбора использована только часть ссылок.');
      return flow;
    }
  }
  if (!edges.length) return;
  return {title: word, source: 'VS Code · ссылки', rootId: origin.id, nodes: [...nodes.values()], edges, warnings};
}

/** Подсветка даёт ссылки только из открытого документа. Текстовые совпадения не доказывают связь. */
function localReferences(vscode, input, range, definitions, highlights) {
  const {doc} = input;
  const refs = [];
  for (const hit of highlights) {
    if (hit.kind !== vscode.DocumentHighlightKind.Read && hit.kind !== vscode.DocumentHighlightKind.Write) continue;
    if (doc.getText(hit.range) !== doc.getText(range)) continue;
    refs.push({uri: doc.uri, range: hit.range});
    if (refs.length === 60) break;
  }
  if (refs.length) return buildGraph(vscode, input, range, definitions, refs, highlights, true);
}

/**
 * Параллельно запрашивает ссылки, определение и подсветку. Если проектный поиск
 * дольше локального, показывает промежуточный граф без ожидания всех ссылок.
 * @param {object} vscode API редактора с командами языковых сервисов.
 * @param {object} input Документ, позиция, корень проекта, сигнал отмены и обработчик предпросмотра.
 * @returns {Promise<object>} Граф выражений или ссылок с указанием источника и ограничений.
 * @throws {Error} Позиция или документ изменились, нет доступных ссылок либо поиск отменён.
 */
async function references(vscode, input) {
  const {doc, cursor, signal, preview} = input;
  const range = doc.getWordRangeAtPosition(cursor);
  if (!range) throw new Error('Поставьте курсор на имя переменной.');
  const version = doc.version;
  const started = performance.now();
  const run = async name => {
    try { return await vscode.commands.executeCommand(name, doc.uri, cursor) || []; }
    catch { return []; }
  };
  const pending = run('vscode.executeReferenceProvider');
  const [definitions, highlights] = await Promise.all([
    run('vscode.executeDefinitionProvider'), run('vscode.executeDocumentHighlights'),
  ]);
  signal.throwIfAborted();
  let timer;
  if (preview && highlights.length) {
    // После паузы в наборе показываем локальные связи раньше. Поиск по всему
    // проекту уже запущен и в обоих режимах заканчивается без задержки.
    const delay = doc.isDirty ? 16 : 60;
    const wait = new Promise(resolve => {
      timer = setTimeout(resolve, Math.max(0, delay - (performance.now() - started)));
    });
    const fast = await Promise.race([pending, wait]);
    clearTimeout(timer);
    signal.throwIfAborted();
    if (!fast && doc.version === version) {
      const graph = localReferences(vscode, input, range, definitions, highlights);
      if (graph) {
        graph.warnings.unshift('Ссылки в этом файле. Идёт поиск по проекту…');
        preview(graph);
      }
    }
  }
  const refs = await pending;
  signal.throwIfAborted();
  if (doc.version !== version) throw new Error('Код изменился. Обновите граф.');
  const graph = buildGraph(vscode, input, range, definitions, refs, highlights, false);
  if (graph) return graph;
  const local = localReferences(vscode, input, range, definitions, highlights);
  if (!local) throw new Error('Для выбранной переменной нет доступных ссылок. Проверьте поддержку языка.');
  local.warnings.unshift('Доступны только ссылки в текущем файле.');
  return local;
}

module.exports = {references};
