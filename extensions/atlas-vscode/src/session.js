'use strict';

const {afterEdits, relativeFile} = require('./location');

const REFRESH_DELAY_MS = 140;

/** Webview получает ключи только текущего результата. Старые сообщения не откроют новые файлы. */
function withLocalIds(graph, generation) {
  const ids = new Map();
  const nodes = graph.nodes.map((node, index) => {
    const id = generation + '-' + index;
    ids.set(node.id, id);
    return {...node, id};
  });
  const edges = graph.edges.map(edge => ({...edge, from: ids.get(edge.from), to: ids.get(edge.to)}));
  return {...graph, rootId: ids.get(graph.rootId), nodes, edges};
}

/** Повтор по одному и тому же символу не должен добавлять лишний шаг назад. */
function samePoint(a, b) {
  return a.workspace?.fsPath === b.workspace?.fsPath && a.file === b.file &&
    a.line === b.line && a.column === b.column && a.mode === b.mode && a.depth === b.depth;
}

/**
 * Ведёт один активный запрос и историю координат без копий графов и текстов документов.
 */
class Session {
  /**
   * @param {number} depth Начальная глубина графа, от 1 до 3.
   * @param {Function} notify Обновляет панель после публикации состояния.
   * @param {Function} lookup Ищет связи по точке с поддержкой отмены и предварительного ответа.
   */
  constructor(depth, notify, lookup) {
    this.notify = notify;
    this.lookup = lookup;
    this.history = [];
    this.files = new Set();
    this.editedFiles = new Set();
    this.autoRefresh = true;
    this.generation = 0;
    this.state = {status: 'empty', mode: 'method', depth, canBack: false};
  }

  /** Автообновление не должно лишать пользователя перехода назад к выбору. */
  get canRemember() {
    return this.state.status === 'ready' || Boolean(this.timer || (this.automatic && this.request));
  }

  /**
   * Публикует выбор, глубину и граф вместе. Предпросмотр расширяет список
   * отслеживаемых файлов, пока полный ответ не уточнит состав соседей.
   * @param {string} status Состояние запроса для панели.
   * @param {object} extras Граф с признаком предпросмотра или пояснение к ошибке.
   */
  publish(status, extras = {}) {
    if (extras.graph) {
      if (!extras.partial) this.files.clear();
      for (const node of extras.graph.nodes) this.files.add(node.file);
    }
    const {mode, depth} = this.point || this.state;
    this.state = {status, mode, depth, canBack: this.history.length > 0, ...extras};
    this.notify(this.state);
  }

  /**
   * Начинает поиск и допускает к публикации только ответы последнего запроса.
   * @param {object} point Позиция от 1, рабочая папка, режим и глубина.
   * @param {boolean} remember Добавить предыдущий выбор в историю при переходе.
   * @param {boolean} automatic Разрешить отмену запроса при отключении автообновления.
   * @returns {Promise<object|undefined>} Полный граф либо undefined при отмене или ошибке.
   */
  async show(point, remember = false, automatic = false) {
    if (this.point && !samePoint(point, this.point)) {
      this.files.clear();
      this.editedFiles.clear();
      if (remember) {
        this.history.push(this.point);
        if (this.history.length > 16) this.history.shift();
      }
    }
    this.cancel();
    this.point = point;
    this.automatic = automatic;
    const request = this.request = new AbortController();
    if (!automatic || this.state.status !== 'loading') this.publish('loading');
    let timer;
    try {
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('Сервис не ответил за 30 секунд. Повторите запрос.')), 30000);
        request.signal.addEventListener('abort', () => reject(request.signal.reason), {once: true});
      });
      // Короткий локальный результат остаётся интерактивным до окончания поиска по проекту.
      const preview = graph => {
        if (this.request !== request || request.signal.aborted) return;
        this.publish('ready', {graph: withLocalIds(graph, ++this.generation), partial: true});
      };
      const graph = await Promise.race([this.lookup(point, request.signal, preview), timeout]);
      if (this.request !== request) return;
      const result = withLocalIds(graph, ++this.generation);
      this.publish('ready', {graph: result});
      return result;
    } catch (error) {
      if (this.request === request) this.publish('error', {message: error.message});
    } finally {
      clearTimeout(timer);
      if (this.request === request) this.request = undefined;
      request.abort();
    }
  }

  /** Не обращается к файлам, пока пользователь явно не вернётся назад. */
  back() {
    if (this.history.length) return this.show(this.history.pop());
  }

  /**
   * Сдвигает адреса в истории даже при отключённом автообновлении.
   * @param {string} path Абсолютный путь изменённого файла.
   * @param {Array} changes Диапазоны одной версии документа.
   */
  movePoints(path, changes) {
    let edits;
    const move = point => {
      if (relativeFile(point.workspace.fsPath, path) !== point.file) return point;
      // При нескольких курсорах все диапазоны заданы до первой вставки.
      edits ??= [...changes].sort((a, b) => b.rangeOffset - a.rangeOffset);
      return afterEdits(point, edits);
    };
    this.point = move(this.point);
    this.history = this.history.map(move);
  }

  /**
   * Приостанавливает только фоновые запросы. После возврата к панели
   * выполняет один запрос по последней позиции, если она устарела.
   * @param {boolean} enabled Панель открыта и пользователь разрешил обновления.
   */
  setAutoRefresh(enabled) {
    this.autoRefresh = enabled;
    if (enabled && this.state.stale) {
      void this.show(this.point, false, true);
    } else if (!enabled && (this.timer || (this.automatic && this.request))) {
      this.cancel();
      this.markStale();
    }
  }

  /**
   * Убирает недействительные ссылки с панели один раз за всю серию изменений.
   */
  markStale() {
    if (!this.state.stale) this.publish('error', {stale: true, message: 'Код изменился. Обновите граф для новой версии.'});
  }

  /**
   * Объединяет правки открытого графа. При сохранении сразу проверяет карту.
   * @param {object} uri URI изменённого документа.
   * @param {Array} [changes] Правки текста. При сохранении отсутствуют.
   * @returns {Promise<object|undefined>|undefined} Запрос после сохранения, если он нужен.
   */
  changed(uri, changes) {
    if (!this.point || uri.scheme !== 'file') return;
    if (changes) this.movePoints(uri.fsPath, changes);
    const file = relativeFile(this.point.workspace.fsPath, uri.fsPath);
    if (file !== this.point.file && !this.files.has(file) && !this.editedFiles.has(file)) return;
    // Временный ответ языкового сервиса может не содержать затронутого соседа.
    // Дождёмся его сохранения, чтобы вернуть приоритет карте Atlas.
    if (changes) this.editedFiles.add(file);
    else this.editedFiles.delete(file);
    if (!changes && !this.autoRefresh) return;
    if (!changes) return this.show(this.point, false, true);
    this.cancel();
    if (!this.autoRefresh) return this.markStale();
    if (this.state.status !== 'loading') this.publish('loading');
    this.timer = setTimeout(() => this.show(this.point, false, true), REFRESH_DELAY_MS);
  }

  /**
   * Снимает отложенный запуск и прекращает текущий запрос без публикации ответа.
   */
  cancel() {
    clearTimeout(this.timer);
    this.timer = undefined;
    this.request?.abort();
    this.request = undefined;
  }
}

module.exports = {Session};
