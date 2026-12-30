'use strict';

const {createHash} = require('node:crypto');
const {createReadStream} = require('node:fs');
const {realpath} = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const {checkedPath, relativeFile} = require('./location');
const {methodGraph, valueGraph, MAX_NODES, MAX_EDGES} = require('./atlas-graph');

// К лимиту Code Tree (2 МиБ) Atlas добавляет идентификаторы проекта и снимка.
const MAX_TRACE_BYTES = 2 * 1024 * 1024 + 1024;
const MAX_POSITION_BYTES = 64000;

const httpErrors = new Map([
  [404, 'Карта или нужная операция Atlas недоступна.'],
  [409, 'Снимок Atlas устарел или индекс Code Tree недоступен.'],
  [413, 'Граф превышает лимит анализа Atlas.'],
  [422, 'Atlas не нашёл отслеживаемого символа в этой позиции.'],
  [429, 'Atlas занят. Повторите запрос позже.'],
  [503, 'Сервис анализа Atlas недоступен.']
]);

/**
 * Ограничивает объём фактически прочитанных байтов и для ответов без Content-Length.
 */
async function responseJson(res, maxBytes) {
  const chunks = [];
  let size = 0;
  for await (const chunk of res) {
    size += chunk.length;
    if (size > maxBytes) throw new Error('Ответ Atlas слишком велик.');
    chunks.push(chunk);
  }
  const text = Buffer.concat(chunks).toString('utf8');
  if (res.statusCode === 200) return JSON.parse(text);
  const error = new Error(httpErrors.get(res.statusCode) || `Ошибка Atlas (HTTP ${res.statusCode}).`);
  error.status = res.statusCode;
  // Старые серверы могут вернуть обычный текст. Не показываем тело ошибки в редакторе.
  if (error.status === 409) {
    try {
      error.rebuild = JSON.parse(text)?.code === 'editor_rebuild_required';
    } catch {}
  }
  throw error;
}

/**
 * Читает JSON только с локального IPv4-адреса без перенаправлений.
 * Таймер ограничивает весь запрос, включая получение тела по частям.
 */
function request({port, signal}, route, maxBytes, body, timeout = body ? 12000 : 4000) {
  return new Promise((resolve, reject) => {
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Недопустимый порт Atlas.');
    const headers = {'X-Atlas-Editor': 'vscode'};
    if (body) headers['Content-Type'] = 'application/json';
    const req = http.request({
      hostname: '127.0.0.1', port, path: route, signal, agent: false,
      method: body ? 'POST' : 'GET', headers
    });
    const timer = setTimeout(() => req.destroy(new Error('Истекло время ожидания Atlas.')), timeout);
    req.on('close', () => clearTimeout(timer));
    req.on('error', reject);
    req.on('response', async res => {
      try {
        resolve(await responseJson(res, maxBytes));
      } catch (error) {
        reject(error);
      } finally {
        res.destroy();
      }
    });
    req.end(body && JSON.stringify(body));
  });
}

/**
 * Выбирает ближайший зарегистрированный корень файла внутри рабочей папки.
 * Даже при совпадении имён соседние проекты и родительские папки исключены.
 */
function projectFor(projects, root, target) {
  let selected;
  if (!Array.isArray(projects)) throw new Error('Atlas не вернул список проектов.');
  for (const project of projects) {
    if (typeof project?.path !== 'string' || !path.isAbsolute(project.path)) continue;
    const folder = path.resolve(project.path);
    const nested = relativeFile(root, folder);
    if (!nested && path.relative(root, folder) !== '') continue;
    const file = relativeFile(folder, target);
    if (!file) continue;
    const prefix = nested ? nested + '/' : '';
    if (!selected || prefix.length > selected.prefix.length) {
      selected = {project, folder, prefix, file};
    } else if (prefix === selected.prefix) {
      selected.ambiguous = true;
    }
  }
  if (!selected) throw new Error('В Atlas нет карты для папки этого файла.');
  if (selected.ambiguous) throw new Error('В Atlas несколько карт для одной папки.');
  const {id, snapshotId, status, snapshotAvailable} = selected.project;
  if (status !== 'completed' || snapshotAvailable === false ||
      typeof id !== 'string' || !/^[\w-]{1,128}$/.test(id) ||
      typeof snapshotId !== 'string' || !snapshotId || snapshotId.length > 128) {
    throw new Error('В Atlas нет готового снимка для проекта.');
  }
  return selected;
}

/**
 * У trace-value нет expectedSourceHash. После сверки сервером индекса с диском
 * дополнительно проверяет, что редактор запрашивал именно эти сохранённые байты.
 */
async function verifyFile(folder, file, hash, signal) {
  const target = await checkedPath(folder, file);
  const digest = createHash('sha256');
  let size = 0;
  for await (const chunk of createReadStream(target, {signal})) {
    size += chunk.length;
    if (size > 16 * 1024 * 1024) throw new Error('Файл больше 16 МиБ.');
    digest.update(chunk);
  }
  if (digest.digest('hex') !== hash) throw new Error('Файл изменился во время трассировки Atlas.');
}

/**
 * Не позволяет объединять результаты разных снимков, в том числе при повторе.
 */
async function snapshotPost(options, project, route, limit, body) {
  const data = await request(options, `/api/projects/${project.id}/${route}`, limit,
    {...body, snapshotId: project.snapshotId});
  if (data?.projectId !== project.id || data.snapshotId !== project.snapshotId) {
    throw new Error('Atlas вернул другой проект или снимок.');
  }
  return data;
}

/**
 * Читает поток значения или вызовы. Если дальний сосед скрыл все вызовы,
 * запрашивает только прямые связи с прежним хешем и полной проверкой ответа.
 */
async function readSnapshot(options, selection) {
  const {project, folder, file} = selection;
  const {line, column, mode, depth, signal} = options;
  const hash = options.hash.toLowerCase();
  if (mode === 'variable') {
    const point = `${file}:${line}:${column}`;
    const body = {points: [point], direction: 'both', budget: 120};
    const data = await snapshotPost(options, project, 'trace-value', MAX_TRACE_BYTES, body);
    await verifyFile(folder, file, hash, signal);
    return valueGraph(data.trace, point, file, depth);
  }
  const body = {file, line, direction: 'both', depth, view: 'compact',
    expectedSourceHash: hash, maxNodes: MAX_NODES, maxEdges: MAX_EDGES};
  const cached = await options.cache?.get(options, selection);
  if (cached) return cached;
  const started = Date.now();
  const data = await snapshotPost(options, project, 'position-dependencies', MAX_POSITION_BYTES, body);
  const graph = methodGraph(data, body);
  if (graph) {
    await options.cache?.put(options, selection, started, graph, data.dependencyFreshness);
    return graph;
  }
  const direct = {...body, depth: 1};
  const next = await snapshotPost(options, project, 'position-dependencies', MAX_POSITION_BYTES, direct);
  const result = methodGraph(next, direct);
  result.warnings.unshift('Дальние связи не подтверждены. Показаны только прямые вызовы (глубина 1).');
  return result;
}

/**
 * Проверяет физические границы рабочей папки и вложенной карты до чтения или обновления.
 */
async function selectProject(options) {
  const {root} = options;
  const target = await checkedPath(root, options.file);
  const list = await request(options, '/api/projects', 1024 * 1024);
  const selection = projectFor(list?.projects, root, target);
  const {folder, prefix} = selection;
  if (prefix && !relativeFile(await realpath(root), await realpath(folder))) {
    throw new Error('Папка карты Atlas находится за пределами проекта.');
  }
  if (prefix) await checkedPath(folder, selection.file);
  return selection;
}

/** Отправляет только адрес и хеш сохранённого файла. Обновление может сменить снимок. */
async function updateEditor(options, {project, file}) {
  const body = {snapshotId: project.snapshotId, file, expectedSourceHash: options.hash};
  const data = await request(options, `/api/projects/${project.id}/editor-update`, MAX_POSITION_BYTES,
    body, 120000);
  if (data?.projectId !== project.id || data.previousSnapshotId !== project.snapshotId ||
      !['updated', 'unchanged'].includes(data.status) || typeof data.snapshotId !== 'string' ||
      !data.snapshotId || data.snapshotId.length > 128) {
    throw new Error('Atlas не подтвердил обновление снимка редактора.');
  }
  return data;
}

/** Проверяет каждый уникальный путь из ответа перед переходом по графу. */
async function readGraph(options) {
  const {signal} = options;
  const selection = await selectProject(options);
  const {project, folder, prefix} = selection;
  const graph = await readSnapshot(options, selection);
  if (project.analysisStatus === 'partial' || project.failedFileCount > 0) {
    graph.warnings.push('Некоторые файлы проекта не проанализированы.');
  }
  const checked = new Set();
  for (const node of graph.nodes) {
    signal?.throwIfAborted();
    if (!checked.has(node.file)) {
      await checkedPath(folder, node.file);
      checked.add(node.file);
    }
    node.file = prefix + node.file;
  }
  signal?.throwIfAborted();
  return graph;
}

/**
 * Читает вызовы метода или поток значения C# в сохранённом файле.
 * @param {object} options Корень root, относительный file, line и column в UTF-16 от 1,
 * mode (method/variable), глубина depth 1–3, порт Atlas, signal отмены и SHA-256 hash.
 * @returns {Promise<object>} Ограниченный ориентированный граф с предупреждениями.
 * @throws {Error} При отмене, недоступной карте или непроверенных данных.
 */
async function queryAtlas(options) {
  const {root, file, line, column, mode, depth, port, hash, signal} = options;
  signal?.throwIfAborted();
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Недопустимый порт Atlas.');
  if (typeof root !== 'string' || !path.isAbsolute(root) || /^[\\/]{2}/.test(root) ||
      typeof file !== 'string' || Buffer.byteLength(file) > 4096 ||
      typeof hash !== 'string' || !/^[a-f\d]{64}$/i.test(hash) ||
      !['method', 'variable'].includes(mode) || ![1, 2, 3].includes(depth) ||
      ![line, column].every(n => Number.isInteger(n) && n > 0 && n < 0xffffffff)) {
    throw new Error('Некорректный файл, хеш или позиция запроса Atlas.');
  }
  if (mode === 'variable' && !file.endsWith('.cs')) {
    throw new Error('Atlas отслеживает значения только в файлах C#.');
  }
  try {
    return await readGraph(options);
  } catch (error) {
    signal?.throwIfAborted();
    if (error.code) throw new Error('Проверьте доступность локального Atlas и файла проекта.');
    if (error instanceof SyntaxError || error instanceof TypeError) {
      throw new Error('Atlas вернул некорректные данные.');
    }
    throw error;
  }
}

module.exports = {queryAtlas, selectProject, updateEditor};
