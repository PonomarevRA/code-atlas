'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');

/** Переводит локальный путь в путь графа, не принимая соседние корни. */
function relativeFile(root, file) {
  if (!path.isAbsolute(file)) return;
  const relative = path.relative(root, file);
  if (!relative || relative === '..' || relative.startsWith('..' + path.sep) || path.isAbsolute(relative)) return;
  return relative.split(path.sep).join('/');
}

/**
 * Переносит позицию графа (от 1) через правки VS Code (от 0). Диапазоны
 * относятся к одной исходной версии, поэтому обходим их с конца документа.
 * Длины строк JavaScript и колонки редактора измеряются в единицах UTF-16.
 * @param {object} point Выбранная позиция в документе до редактирования.
 * @param {Array} changes Правки по убыванию смещения в исходной версии.
 * @returns {object} Копия точки с обновлённой строкой и колонкой.
 */
function afterEdits(point, changes) {
  let line = point.line - 1;
  let column = point.column - 1;
  for (const {range: {start, end}, text} of changes) {
    if (line < start.line || (line === start.line && column < start.character)) continue;
    if (line < end.line || (line === end.line && column < end.character)) {
      // При замене имени проверим начало вставленного текста.
      line = start.line;
      column = start.character;
      continue;
    }
    const lines = text.split(/\r\n|\r|\n/);
    if (line === end.line) {
      const tail = lines.length === 1 ? start.character + text.length : lines.at(-1).length;
      column += tail - end.character;
    }
    line += lines.length - 1 - (end.line - start.line);
  }
  return {...point, line: line + 1, column: column + 1};
}

/** Проверяет и адрес, и конечную цель символьной ссылки при каждом открытии. */
async function checkedPath(root, file) {
  if (typeof file !== 'string' || /[\\:\0-\x1f]/.test(file)
    || file.split('/').some(part => !part || part === '.' || part === '..')) {
    throw new Error('Недопустимый путь в графе.');
  }
  const target = path.resolve(root, file);
  const realRoot = await fs.realpath(root);
  if (!relativeFile(root, target) || !relativeFile(realRoot, await fs.realpath(target))) {
    throw new Error('Переход за пределы папки проекта запрещён.');
  }
  if (!(await fs.stat(target)).isFile()) throw new Error('Ожидался файл проекта.');
  return target;
}

/** Не переносит устаревшую ссылку на последнюю строку документа. */
function position(vscode, document, node) {
  const line = node.line - 1;
  const column = (node.column ?? 1) - 1;
  if (!Number.isSafeInteger(line) || line < 0 || line >= document.lineCount ||
      !Number.isSafeInteger(column) || column < 0 || column > document.lineAt(line).text.length) {
    throw new Error('Позиция устарела. Обновите граф.');
  }
  return new vscode.Position(line, column);
}

/** Открывает только проверенный файл из ранее выбранной рабочей папки. */
async function loadDocument(vscode, workspace, node) {
  const root = workspace.fsPath;
  const folder = vscode.workspace.getWorkspaceFolder(workspace);
  if (!vscode.workspace.isTrusted || folder?.uri.fsPath !== root || workspace.scheme !== 'file') {
    throw new Error('Откройте локальную папку проекта в доверенной рабочей области.');
  }
  const file = await checkedPath(root, node.file);
  const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(file));
  return {doc, cursor: position(vscode, doc, node)};
}

module.exports = {relativeFile, afterEdits, checkedPath, position, loadDocument};
