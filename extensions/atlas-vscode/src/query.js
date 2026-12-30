'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs/promises');
const {queryAtlas} = require('./atlas');
const {calls} = require('./calls');
const {references} = require('./references');
const {loadDocument, relativeFile} = require('./location');

/** Для карты используются только сохранённые байты, совпадающие с текстом редактора. */
async function fileHash(doc) {
  if (doc.isDirty) throw new Error('Есть несохранённые изменения.');
  const file = doc.uri.fsPath;
  if ((await fs.stat(file)).size > 16 * 1024 * 1024) throw new Error('Файл больше 16 МиБ.');
  const bytes = await fs.readFile(file);
  if (bytes.toString('utf8').replace(/^\uFEFF/, '') !== doc.getText()) {
    throw new Error('Текст редактора отличается от UTF-8 на диске.');
  }
  return crypto.createHash('sha256').update(bytes).digest('hex');
}

/** Пока запись Code Tree не подтверждена, выдаёт связи редактора без ожидания блокировки карты. */
async function analyze(vscode, point, signal, cache, preview, updating = false) {
  const {workspace, file, line, column, mode, depth} = point;
  const {doc, cursor} = await loadDocument(vscode, workspace, point);
  const version = doc.version;
  const config = vscode.workspace.getConfiguration('codeAtlas', doc.uri);
  const root = workspace.fsPath;
  const useAtlas = config.get('useLocalAtlas', true) && (mode === 'method' || file.endsWith('.cs'));
  let problem;
  let graph;
  if (useAtlas && updating) {
    problem = 'Показаны связи редактора для сохранённых изменений.';
  } else if (useAtlas) {
    try {
      const hash = await fileHash(doc);
      signal.throwIfAborted();
      graph = await queryAtlas({root, file, line, column, mode, depth, hash, signal, cache,
        port: config.get('port', 8765)});
      for (const buffer of vscode.workspace.textDocuments || []) {
        if (!buffer.isDirty || buffer.uri.scheme !== 'file') continue;
        const path = relativeFile(root, buffer.uri.fsPath);
        if (graph.nodes.some(node => node.file === path)) {
          throw new Error('В связанном файле есть несохранённые изменения.');
        }
      }
    } catch (error) {
      graph = undefined;
      problem = 'Atlas: ' + error.message;
    }
  }
  signal.throwIfAborted();
  if (!graph) {
    try {
      const lookup = mode === 'method' ? calls : references;
      const publishLocal = graph => {
        if (doc.version !== version || signal.aborted) return;
        if (problem) graph.warnings.unshift(problem);
        preview?.(graph);
      };
      graph = await lookup(vscode, {root, doc, cursor, depth, signal, preview: publishLocal});
      if (problem) graph.warnings.unshift(problem);
    } catch (error) {
      throw new Error([problem, error.message].filter(Boolean).join(' '));
    }
  }
  signal.throwIfAborted();
  if (doc.version !== version) throw new Error('Код изменился. Обновите граф.');
  return graph;
}

module.exports = {analyze, fileHash};
