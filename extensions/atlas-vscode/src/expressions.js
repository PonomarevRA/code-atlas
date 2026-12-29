'use strict';

const path = require('node:path');

/** Не загружает модули из репозитория. При отсутствии штатного компилятора остаются ссылки. */
function bundledCompiler(vscode, doc) {
  const languages = ['javascript', 'typescript', 'javascriptreact', 'typescriptreact'];
  if (!languages.includes(doc.languageId) || !vscode.env?.appRoot || doc.lineCount > 15000) return;
  const lib = path.join(vscode.env.appRoot, 'extensions/node_modules/typescript/lib/typescript.js');
  try { return require(lib); }
  catch { return undefined; }
}

/** Прямые операнды выражения. Не пересекает тела функций, свойства объектов и вложенные записи. */
function operands(ts, expression) {
  const stack = [expression];
  const result = [];
  let truncated = false;
  while (stack.length && result.length < 24) {
    const node = stack.pop();
    if (ts.isIdentifier(node)) result.push(node);
    else if (ts.isBinaryExpression(node) && node.operatorToken.kind < ts.SyntaxKind.FirstAssignment) {
      stack.push(node.right, node.left);
    } else if (ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isNonNullExpression(node)) {
      stack.push(node.expression);
    } else if (ts.isCallExpression(node)) {
      // Участие в правой части не гарантирует влияния каждого аргумента на результат вызова.
      if (node.arguments.length > 20) truncated = true;
      stack.push(...node.arguments.slice(0, 20), node.expression);
    } else if (ts.isConditionalExpression(node)) {
      stack.push(node.whenFalse, node.whenTrue, node.condition);
    }
  }
  return {tokens: result, truncated: truncated || stack.length > 0};
}

/** Привязывает простые присваивания к позициям, подтверждённым провайдером ссылок. */
function expressionGraph(ts, doc, origin, occurrences) {
  const text = doc.getText();
  if (text.length > 512000 || origin.file !== occurrences[0]?.file) return;
  const source = ts.createSourceFile(origin.file, text, ts.ScriptTarget.Latest, false);
  if (source.parseDiagnostics?.length) return;
  const points = new Set(occurrences.map(o => o.line + ':' + o.column));
  const nodes = new Map([[origin.id, origin]]);
  const links = [];
  const stack = [source];
  let truncated = false;

  /** Идентификатор позиции нужен вместо сравнения имён при затенении переменных. */
  function locate(token) {
    const pos = source.getLineAndCharacterOfPosition(token.getStart(source));
    const line = pos.line + 1;
    const column = pos.character + 1;
    const key = line + ':' + column;
    return {id: origin.file + ':' + key, label: token.text, file: origin.file, line, column, selected: points.has(key)};
  }

  while (stack.length && links.length < 36) {
    const node = stack.pop();
    ts.forEachChild(node, child => { stack.push(child); });
    let target;
    let value;
    if (ts.isVariableDeclaration(node) && node.initializer && ts.isIdentifier(node.name)) {
      target = node.name;
      value = node.initializer;
    } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isIdentifier(node.left)) {
      target = node.left;
      value = node.right;
    } else continue;
    const lhs = locate(target);
    const {tokens, truncated: partial} = operands(ts, value);
    if (partial && (lhs.selected || tokens.some(token => locate(token).selected))) truncated = true;
    for (const token of tokens) {
      if (links.length >= 36) {
        truncated = true;
        break;
      }
      const rhs = locate(token);
      if (lhs.selected === rhs.selected) continue;
      const other = lhs.selected ? rhs : lhs;
      if (nodes.has(other.id)) continue;
      nodes.set(other.id, other);
      links.push(lhs.selected
        ? {from: other.id, to: origin.id, label: 'Правая часть'}
        : {from: origin.id, to: other.id, label: 'Использование'});
    }
  }
  if (!links.length) return;
  const warnings = ['Один шаг по простым присваиваниям в текущем файле. Условия выполнения не проверяются.'];
  if (truncated || stack.length) warnings.push('Достигнут предел разбора выражений.');
  return {title: origin.label, source: 'VS Code · выражения', rootId: origin.id,
    nodes: [...nodes.values()], edges: links, warnings};
}

module.exports = {bundledCompiler, expressionGraph};
