'use strict';

const {selectProject, updateEditor} = require('./atlas');
const {fileHash} = require('./query');
const {relativeFile, checkedPath} = require('./location');

const SUPPORTED = /\.(?:cs|py|[cm]?[jt]s|[jt]sx)$/i;
const REBUILD = 'Для обновления Code Tree один раз перестройте основную карту в Atlas.';

/** Запрос разрешён только для сохранённого исходника в доверенной локальной папке. */
function destination(workspace, doc) {
  if (!workspace.isTrusted || doc.uri.scheme !== 'file' || doc.isDirty) return;
  const folder = workspace.getWorkspaceFolder(doc.uri)?.uri;
  if (folder?.scheme !== 'file' || /^[\\/]{2}/.test(folder.fsPath)) return;
  const file = relativeFile(folder.fsPath, doc.uri.fsPath);
  if (!file || !SUPPORTED.test(file) || Buffer.byteLength(file) > 4096) return;
  const config = workspace.getConfiguration('codeAtlas', doc.uri);
  if (!config.get('autoRefresh', true) || !config.get('useLocalAtlas', true)) return;
  const port = config.get('port', 8765);
  if (!Number.isInteger(port) || port < 1 || port > 65535) return;
  return {port, root: folder.fsPath, file};
}

/** Повторяет конфликт один раз, только для той же карты и того же файла. */
async function submit(job, selection) {
  for (let attempt = 0; attempt <= 1; attempt++) {
    if (!job.current()) return;
    try {
      return await updateEditor(job, selection);
    } catch (error) {
      if (error.status !== 409 || error.rebuild || attempt || !job.current()) throw error;
      const fresh = await selectProject(job);
      if (fresh.project.id !== selection.project.id || fresh.folder !== selection.folder ||
          fresh.file !== selection.file) throw error;
      selection = fresh;
    }
  }
}

/**
 * Сериализует изменения внутри одной карты. В очереди остаётся только последнее
 * сохранение каждого файла. Уже отправленный запрос заканчивается до следующего.
 */
class EditorUpdates {
  constructor(workspace, notify) {
    this.workspace = workspace;
    this.notify = notify;
    this.controller = new AbortController();
    this.files = new Map();
    this.projects = new Map();
  }

  /** Отмена фоновых запросов при изменении настроек и выгрузке расширения. */
  reset() {
    this.controller.abort();
    this.controller = new AbortController();
    this.files.clear();
    this.projects.clear();
  }

  /** Фоновые сохранения из другой папки не мешают поиску по открытой карте. */
  pending(root, file, neighbours) {
    for (const job of this.files.values()) {
      if (job.root === root && (job.file === file || neighbours.has(job.file))) return true;
    }
    return false;
  }

  /** Подготовка независима от выбранного символа. Новый вызывающий может быть в другом файле. */
  async save(doc) {
    const options = destination(this.workspace, doc);
    if (!options) return;
    const key = doc.uri.fsPath;
    const version = doc.version;
    const job = {...options, signal: this.controller.signal, key};
    this.files.set(key, job);
    job.current = () => !job.signal.aborted && this.files.get(key) === job;
    try {
      await checkedPath(job.root, job.file);
      if (!job.current() || doc.version !== version) return;
      job.hash = await fileHash(doc);
      if (!job.current() || doc.version !== version) return;
      const selection = await selectProject(job);
      if (!job.current()) return;
      const projectKey = job.port + ':' + selection.project.id;
      let queue = this.projects.get(projectKey);
      if (!queue) {
        queue = {pending: new Map()};
        this.projects.set(projectKey, queue);
      }
      queue.pending.set(key, {job, selection});
      queue.done ??= this.drain(projectKey, queue);
      return await queue.done;
    } catch {
      // Отсутствующий проект или старый сервер не должны мешать штатному поиску редактора.
    } finally {
      if (job.current()) this.files.delete(key);
    }
  }

  /** Использует снимок из предыдущего подтверждения, даже если GET следующего файла пришёл раньше. */
  async drain(key, queue) {
    let snapshotId;
    while (queue.pending.size) {
      const {job, selection} = queue.pending.values().next().value;
      queue.pending.delete(job.key);
      if (!job.current()) continue;
      if (snapshotId) selection.project.snapshotId = snapshotId;
      let warning;
      try {
        const receipt = await submit(job, selection);
        snapshotId = receipt?.snapshotId;
      } catch (error) {
        snapshotId = undefined;
        if (error.rebuild) warning = REBUILD;
        else if (error.status !== 404) warning = 'Не удалось обновить снимок редактора в Atlas.';
      }
      if (job.current()) {
        this.files.delete(job.key);
        // При HTTP 404 прежний сервер сохраняет возможность проверить обычный снимок.
        this.notify(job.root, selection.prefix, warning);
      }
    }
    if (this.projects.get(key) === queue) this.projects.delete(key);
  }
}

module.exports = {EditorUpdates};
