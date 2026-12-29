'use strict';

// Запуск через --extensionTestsPath с первой открытой папкой test/workspace.
const vscode = require('vscode');
const assert = require('node:assert/strict');

/** Находит имя в фикстуре так же, как если бы пользователь выделил его мышью. */
async function select(document, token, command) {
  const editor = await vscode.window.showTextDocument(document);
  const offset = document.getText().indexOf(token);
  assert.ok(offset >= 0);
  editor.selection = new vscode.Selection(document.positionAt(offset), document.positionAt(offset + token.length));
  return vscode.commands.executeCommand('codeAtlas.' + command);
}

/** Проверяет штатные провайдеры, направления связей и возврат без локальной карты Atlas. */
async function run() {
  const root = vscode.workspace.workspaceFolders[0].uri;
  const doc = await vscode.workspace.openTextDocument(vscode.Uri.joinPath(root, 'math.ts'));
  await vscode.window.showTextDocument(doc);
  await vscode.extensions.getExtension('vscode.typescript-language-features').activate();
  // Активация расширения и готовность сервера TypeScript происходят в разное время.
  let method;
  for (let i = 0; i < 20; i++) {
    const items = await vscode.commands.executeCommand('vscode.prepareCallHierarchy', doc.uri,
      doc.positionAt(doc.getText().indexOf('price')));
    if (items?.length) {
      method = await select(doc, 'price', 'method');
      break;
    }
    await new Promise(resolve => setTimeout(resolve, 250));
  }
  assert.ok(method, 'TypeScript method lookup failed');
  assert.deepEqual(pairs(method), ['checkout>price', 'price>normalize']);
  const variable = await select(doc, 'amount', 'variable');
  assert.ok(variable, 'TypeScript variable lookup failed');
  if (variable.source === 'VS Code · выражения') {
    assert.deepEqual(pairs(variable), ['amount>doubled', 'raw>amount', 'tax>amount']);
  } else {
    assert.equal(variable.source, 'VS Code · ссылки');
    assert.ok(variable.edges.length);
  }
  const previous = await vscode.commands.executeCommand('codeAtlas.back');
  assert.deepEqual(pairs(previous), pairs(method));
}

/** Номера узлов меняются при каждом запросе, сравниваем только имена и направления. */
function pairs(graph) {
  const names = new Map(graph.nodes.map(node => [node.id, node.label]));
  return graph.edges.map(edge => names.get(edge.from) + '>' + names.get(edge.to)).sort();
}

module.exports = {run};
