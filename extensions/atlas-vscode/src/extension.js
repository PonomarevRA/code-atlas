'use strict';

const vscode = require('vscode');
const {analyze} = require('./query');
const {relativeFile, loadDocument} = require('./location');
const {Session} = require('./session');
const {MethodCache} = require('./method-cache');
const {EditorUpdates} = require('./editor-updates');
const {render} = require('./webview');

const VIEW = 'codeAtlas.dependencies';

/** Фиксирует курсор до переключения фокуса в боковую панель. */
function currentPoint(mode, depth) {
  const editor = vscode.window.activeTextEditor;
  if (!editor || editor.document.uri.scheme !== 'file' || !vscode.workspace.isTrusted) {
    throw new Error('Откройте локальный файл в доверенной рабочей области.');
  }
  const uri = editor.document.uri;
  const workspace = vscode.workspace.getWorkspaceFolder(uri)?.uri;
  const file = workspace && relativeFile(workspace.fsPath, uri.fsPath);
  if (!file) throw new Error('Откройте папку проекта в VS Code.');
  const pos = editor.selection.isEmpty ? editor.selection.active : editor.selection.start;
  return {workspace, file, line: pos.line + 1, column: pos.character + 1, mode, depth};
}

/** Единственный поставщик панели. Сообщения содержат идентификатор, путь берётся из графа. */
class DependencyView {
  /**
   * @param {object} context Контекст расширения с локальным каталогом ресурсов.
   */
  constructor(context) {
    this.extensionUri = context.extensionUri;
    this.cache = new MethodCache();
    this.updates = new EditorUpdates(vscode.workspace, (root, prefix, warning) => {
      this.cache = new MethodCache();
      const point = this.session.point;
      if (point?.workspace.fsPath !== root || !point.file.startsWith(prefix)) return;
      if (warning) void vscode.window.showWarningMessage(warning);
      if (this.session.autoRefresh) void this.session.show(point, false, true);
      else this.session.markStale();
    });
    const depth = vscode.workspace.getConfiguration('codeAtlas').get('depth', 1);
    this.session = new Session([1, 2, 3].includes(depth) ? depth : 1, state => {
      void vscode.commands.executeCommand('setContext', 'codeAtlas.canBack', state.canBack);
      this.draw();
    }, (point, signal, preview) => {
      const updating = this.updates.pending(point.workspace.fsPath, point.file, this.session.files);
      return analyze(vscode, point, signal, this.cache, preview, updating);
    });
    this.syncRefresh();
  }

  /**
   * Применяет настройку и видимость панели. При загрузке команды панель может
   * появиться уже после первого запроса.
   */
  syncRefresh() {
    const enabled = vscode.workspace.getConfiguration('codeAtlas').get('autoRefresh', true);
    this.session.setAutoRefresh(enabled && !this.hidden);
  }

  /**
   * Загружает локальные скрипты и следит за видимостью представления.
   * @param {object} view Боковая панель зависимостей VS Code.
   */
  resolveWebviewView(view) {
    this.view = view;
    view.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.extensionUri, 'media')],
    };
    const messages = view.webview.onDidReceiveMessage(message => this.handle(message));
    const visibility = view.onDidChangeVisibility(() => {
      if (this.view === view) {
        this.hidden = !view.visible;
        this.syncRefresh();
      }
    });
    view.onDidDispose(() => {
      messages.dispose();
      visibility.dispose();
      if (this.view === view) {
        this.view = undefined;
        this.hidden = true;
        this.session.setAutoRefresh(false);
      }
    });
    this.hidden = !view.visible;
    this.syncRefresh();
    this.draw();
  }

  /** Перерисовывает небольшую панель только при смене состояния запроса. */
  draw() {
    if (this.view) this.view.webview.html = render(this.view.webview, this.extensionUri, this.session.state);
  }

  /**
   * Запускает команду для текущего выбора, сохраняя историю и при наборе.
   * @param {string} mode Метод или переменная.
   * @returns {Promise<object|undefined>} Граф для актуального выбора либо undefined.
   */
  async select(mode) {
    let point;
    try {
      point = currentPoint(mode, this.session.state.depth);
    } catch (error) {
      void vscode.window.showInformationMessage(error.message);
      return;
    }
    const result = this.session.show(point, this.session.canRemember);
    await vscode.commands.executeCommand(VIEW + '.focus', {preserveFocus: true});
    return result;
  }

  /** Повторяет исследование с той же позиции, даже если после перехода сменился редактор. */
  refresh() {
    this.cache = new MethodCache();
    return this.session.point ? this.session.show(this.session.point) : this.select(this.session.state.mode);
  }

  /** Проверяет все поля из webview. Пользовательский HTML не может запускать команды редактора. */
  async handle(message) {
    if (!message || typeof message !== 'object') return;
    const {point, state} = this.session;
    switch (message.type) {
      case 'back': return this.session.back();
      case 'refresh': return this.refresh();
      case 'mode':
        if (!['method', 'variable'].includes(message.mode)) return;
        return this.select(message.mode);
      case 'depth':
        if (!point || ![1, 2, 3].includes(message.depth)) return;
        return this.session.show({...point, depth: message.depth});
      case 'open':
      case 'explore': {
        const node = state.graph?.nodes.find(item => item.id === message.id);
        if (!point || !node) return;
        if (message.type === 'explore') {
          return this.session.show({...point, file: node.file, line: node.line, column: node.column || 1}, true);
        }
        try {
          const {doc, cursor} = await loadDocument(vscode, point.workspace, node);
          if (this.session.state !== state) return;
          await vscode.window.showTextDocument(doc, {selection: new vscode.Range(cursor, cursor), preview: true});
        } catch (error) {
          void vscode.window.showWarningMessage(error.message);
        }
      }
    }
  }

  /**
   * Принимает изменения независимо от того, какая вкладка сейчас активна.
   * @param {object} document Изменённый документ редактора.
   * @param {Array} [changes] Диапазоны правок. При сохранении отсутствуют.
   * @returns {Promise<object|undefined>|undefined} Запрос немедленного обновления при сохранении.
   */
  changed(document, changes) {
    if (!changes) {
      this.cache = new MethodCache();
      void this.updates.save(document);
    }
    return this.session.changed(document.uri, changes);
  }

  /** Освобождает текущий запрос при выгрузке расширения. */
  dispose() {
    this.updates.reset();
    this.session.cancel();
  }
}

/**
 * Регистрирует команды, представление и события документов на срок жизни расширения.
 * @param {object} context Контекст VS Code, владеющий подписками.
 */
function activate(context) {
  const view = new DependencyView(context);
  const register = vscode.commands.registerCommand;
  context.subscriptions.push(view,
    vscode.window.registerWebviewViewProvider(VIEW, view),
    register('codeAtlas.method', () => view.select('method')),
    register('codeAtlas.variable', () => view.select('variable')),
    register('codeAtlas.refresh', () => view.refresh()),
    register('codeAtlas.back', () => view.session.back()),
    vscode.workspace.onDidChangeConfiguration(event => {
      if (['autoRefresh', 'useLocalAtlas', 'port'].some(key => event.affectsConfiguration('codeAtlas.' + key))) {
        view.updates.reset();
        view.cache = new MethodCache();
      }
      if (event.affectsConfiguration('codeAtlas.autoRefresh')) view.syncRefresh();
    }),
    vscode.workspace.onDidChangeTextDocument(event => {
      if (event.contentChanges.length) view.changed(event.document, event.contentChanges);
    }),
    vscode.workspace.onDidSaveTextDocument(document => view.changed(document)));
}

module.exports = {activate};
