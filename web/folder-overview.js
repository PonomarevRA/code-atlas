import { codeProjectId } from './filters.js';

/** Нормализует только snapshot-relative путь; переходы к родителю не разрешаются. */
function safePath(value) {
  if (typeof value !== 'string' || value.includes('\0')) return null;
  const path = value.replace(/\\/g, '/');
  if (path.startsWith('/') || path.includes(':')) return null;
  const parts = [];
  for (const part of path.split('/')) {
    if (part === '..') return null;
    if (part && part !== '.') parts.push(part);
  }
  return parts.join('/');
}

/** Возвращает безопасный нормализованный исходный путь либо null; origin_file не используется. */
export function normalizedSourcePath(value) {
  return safePath(value) || null;
}

/** Возвращает безопасный префикс внутри проекта; недопустимый маршрут ведёт в корень проекта. */
function selectedDirectory(value, projectPrefix) {
  if (value === null || value === undefined) return { directory: null, invalidDirectory: false };
  const normalized = safePath(value);
  if (normalized === null) return { directory: null, invalidDirectory: true };
  if (!normalized || normalized + '/' === projectPrefix) return { directory: null, invalidDirectory: false };
  const prefix = normalized + '/';
  const valid = prefix.startsWith(projectPrefix);
  return { directory: valid ? prefix : null, invalidDirectory: !valid };
}

/** Проверяет raw-участника раскрытой папки; соседние префиксы, origin_file и небезопасные пути не подходят. */
export function isFolderMember(node, { projectId, directory = null } = {}) {
  if (codeProjectId(node) !== String(projectId ?? '__unassigned__')) return false;
  if (directory === null || directory === undefined) return true;
  const folder = safePath(directory);
  if (folder === null) return false;
  if (!folder) return true;
  const file = safePath(node.file || node.source_file || '');
  return Boolean(file && file.startsWith(folder + '/'));
}

/** Создаёт карточку навигации; исходные узлы и их координаты остаются без изменений. */
function bucketDescriptor(owner, path, isDirectory) {
  const id = JSON.stringify([isDirectory ? 'folder' : 'file', owner, path]);
  const displayLabel = path === null ? 'Без исходного файла' : path.replace(/\/$/, '').split('/').pop();
  return {
    id, label: path || displayLabel, displayLabel, codeProjectId: owner,
    architecture: true, architectureLevel: 'files', targetProjectId: owner,
    targetFolder: isDirectory ? path : null, targetFile: isDirectory ? null : path,
    isDirectory, nodeCount: 0, fileCount: 0, sourceNodeCount: 0,
    referenceNodeCount: 0, invalidPathCount: 0, sampleFiles: [],
  };
}

/**
 * Проецирует непосредственные папки/файлы выбранного проекта без чтения диска и обработки рёбер.
 * @param {Array<object>} nodes Исходные snapshot-узлы; объекты и порядок не изменяются.
 * @param {object} options projectId выбирает владельца; directory — repository-relative префикс.
 * @returns {object} nodes содержит raw refs текущей области; buckets/membership сохраняют каждый её ID.
 * Небезопасный путь не становится доказательством источника: узел доступен в отдельном листе без файла.
 */
export function folderProjection(nodes, { projectId, projectPath = '.', directory = null } = {}) {
  const owner = String(projectId ?? '__unassigned__');
  const project = safePath(projectPath);
  if (project === null) throw new TypeError('projectPath must be snapshot-relative');
  const projectPrefix = project ? project + '/' : '';
  const { directory: currentDirectory, invalidDirectory } = selectedDirectory(directory, projectPrefix);
  const prefix = currentDirectory || projectPrefix;
  let parentDirectory = null;
  if (currentDirectory) {
    const parent = currentDirectory.slice(0, -1).split('/').slice(0, -1).join('/');
    if (parent && parent + '/' !== projectPrefix) parentDirectory = parent + '/';
  }
  const scoped = [], buckets = new Map(), membership = new Map();
  const paths = new Map(), destinations = new Map(), filesByBucket = new Map();
  for (const node of nodes) {
    if (codeProjectId(node) !== owner) continue;
    const rawPath = node.file || node.source_file || '';
    if (!paths.has(rawPath)) paths.set(rawPath, safePath(rawPath) || null);
    const file = paths.get(rawPath);
    // В корне сохраняем файлы за границей projectPath отдельными файловыми листами.
    // При раскрытии папки соседний префикс или ссылка без файла не становятся её содержимым.
    if (currentDirectory && (!file || !file.startsWith(prefix))) continue;
    let destination = destinations.get(file);
    if (!destination) {
      let target = file, isDirectory = false;
      if (file && file.startsWith(prefix)) {
        const child = file.slice(prefix.length), separator = child.indexOf('/');
        if (separator >= 0) {
          target = prefix + child.slice(0, separator + 1);
          isDirectory = true;
        }
      }
      const id = JSON.stringify([isDirectory ? 'folder' : 'file', owner, target]);
      destination = buckets.get(id);
      if (!destination) {
        destination = bucketDescriptor(owner, target, isDirectory);
        buckets.set(id, destination);
        filesByBucket.set(id, new Set());
      }
      destinations.set(file, destination);
    }
    scoped.push(node);
    membership.set(node.id, destination.id);
    destination.nodeCount++;
    if (file) {
      destination.sourceNodeCount++;
      const files = filesByBucket.get(destination.id);
      if (!files.has(file)) {
        files.add(file);
        destination.fileCount++;
        if (destination.sampleFiles.length < 2) destination.sampleFiles.push(file);
      }
    } else if (rawPath) destination.invalidPathCount++;
    else destination.referenceNodeCount++;
  }
  return { nodes: scoped, buckets, membership, directory: currentDirectory, parentDirectory, invalidDirectory };
}
